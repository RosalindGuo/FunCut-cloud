"""Payment HTTP contracts with an isolated database and a strictly offline gateway."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import auth, credits, main, payments
from app.config import WechatPaySettings
from app.wechatpay import WeChatPayVerificationError


class PaymentRouteTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[2] / "audit" / "wechatpay-local-20261112" / "route-tests"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.folder / "isolated.db"
        self.stack.enter_context(patch.object(auth, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(main.settings, "storage_dir", str(self.folder)))
        self.config = WechatPaySettings(enabled=True, appid="wx0123456789abcdef", mchid="1234567890")
        self.stack.enter_context(patch.object(payments.settings, "wechatpay", self.config))
        self.network = self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No network allowed")))
        self.orders = {}
        self.query_count = 0
        self.notification = None
        self.client_type = self.stack.enter_context(patch.object(payments, "WeChatPayClient", return_value=self))
        auth.init_db()
        payments.init_db()
        with credits._connect() as conn:
            for user_id, status in ((1, "active"), (2, "active"), (3, "pending"), (4, "disabled")):
                conn.execute("INSERT INTO users(id,email,password_hash,status) VALUES (?,?,?,?)",
                             (user_id, f"u{user_id}@example.test", "not-used", status))
                conn.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES (?,?,?)",
                             (f"route-{user_id}", user_id, int(time.time()) + 3600))
        # Avoid the normal startup's real job worker and model configuration.
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def cleanup(self):
        if self.folder.resolve().parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated route tests")
        shutil.rmtree(self.folder)

    def headers(self, user_id=1, **extra):
        return {"Cookie": f"{auth.SESSION_COOKIE}=route-{user_id}", **extra}

    # Offline gateway methods. Protocol cryptography has independent real RSA/AES tests.
    def create_native_order(self, out_trade_no, description, total_fen, expires_at):
        self.orders[out_trade_no] = {
            "appid": self.config.appid, "mchid": self.config.mchid, "out_trade_no": out_trade_no,
            "trade_type": "NATIVE", "trade_state": "NOTPAY", "amount": {"total": total_fen, "currency": "CNY"},
        }
        return {"code_url": "weixin://wxpay/bizpayurl?pr=OFFLINE-" + out_trade_no}

    def query_order(self, out_trade_no):
        self.query_count += 1
        return deepcopy(self.orders[out_trade_no])

    def parse_notification(self, raw_body, headers):
        self.notification = (raw_body, dict(headers))
        if headers.get("wechatpay-signature") != "offline-fixture":
            raise WeChatPayVerificationError("fixture rejects unauthenticated notifications")
        return json.loads(raw_body)

    def pay(self, order_no):
        self.orders[order_no].update(trade_state="SUCCESS", transaction_id="OFFLINE-" + order_no,
                                     success_time=payments._iso())
        return self.orders[order_no]

    def create(self, plan="topup_59", user_id=1, **extra_headers):
        return self.client.post("/api/payments/orders", json={"plan_id": plan}, headers=self.headers(user_id, **extra_headers))

    def test_disabled_and_incomplete_configuration_never_creates_an_order(self):
        for config in (WechatPaySettings(), WechatPaySettings(enabled=True)):
            with self.subTest(enabled=config.enabled):
                # Use the real configuration validator, not our gateway fixture.
                from app.wechatpay import WeChatPayClient
                with patch.object(payments.settings, "wechatpay", config), patch.object(payments, "WeChatPayClient", WeChatPayClient):
                    status = self.client.get("/api/payments/status")
                    self.assertEqual(status.json(), {"enabled": False, "reason": "暂未开放支付"})
                    self.assertEqual(self.create().status_code, 503)
                    self.assertNotIn("file", status.text)
        self.network.assert_not_called()
        with credits._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)

    def test_requires_approved_login_and_same_origin_json(self):
        self.assertEqual(self.client.post("/api/payments/orders", json={"plan_id": "topup_59"}).status_code, 401)
        for user_id, status in ((3, 403), (4, 401)):
            self.assertEqual(self.create(user_id=user_id).status_code, status)
        self.assertEqual(self.create(Origin="https://attacker.example.test").status_code, 403)
        self.assertEqual(self.create(Origin="null").status_code, 403)
        self.assertEqual(self.create(**{"Sec-Fetch-Site": "same-site"}).status_code, 403)
        self.assertEqual(self.client.post("/api/payments/orders", data={"plan_id": "topup_59"}, headers=self.headers()).status_code, 422)
        good = self.create(Origin="http://testserver")
        self.assertEqual(good.status_code, 200, good.text)
        self.assertEqual(good.headers["cache-control"], "no-store")

    def test_only_server_plan_is_accepted_and_owner_controls_order_and_qr(self):
        for extra in ({"amount_fen": 1}, {"credits": 99999}, {"user_id": 2}):
            result = self.client.post("/api/payments/orders", json={"plan_id": "topup_59", **extra}, headers=self.headers())
            self.assertEqual(result.status_code, 422)
        self.assertEqual(self.create("no-such-plan").status_code, 400)
        result = self.create().json()
        self.assertEqual((result["amount_fen"], result["credits"]), (590, 59))
        order_no = result["out_trade_no"]
        base = f"/api/payments/orders/{order_no}"
        for path in (base, base + "/qrcode"):
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, headers=self.headers(2)).status_code, 404)
        self.assertEqual(self.client.post(base + "/refresh", json={}, headers=self.headers(2)).status_code, 404)
        qr = self.client.get(result["qr_url"], headers=self.headers())
        self.assertEqual(qr.status_code, 200, qr.text)
        self.assertTrue(qr.headers["content-type"].startswith("image/svg+xml"))
        self.assertEqual(qr.headers["cache-control"], "no-store")
        self.assertIn("<svg", qr.text)
        self.assertEqual(self.query_count, 0)
        self.network.assert_not_called()

    def test_https_origin_after_tls_proxy_uses_only_the_configured_public_host(self):
        public_origin = "https://funcut.example.test"
        with patch.object(main.settings.temp_media, "public_base_url", public_origin):
            # Construct without the context manager: do not start any real worker.
            client = TestClient(main.app, base_url="http://funcut.example.test")
            self.addCleanup(client.close)
            for origin,status in ((public_origin,400),("http://funcut.example.test",403),("https://attacker.example.test",403)):
                result = client.post("/api/payments/orders",json={"plan_id":"_nonexistent_"},
                                     headers=self.headers(Origin=origin))
                self.assertEqual(result.status_code,status,result.text)
            wrong_host = self.client.post("/api/payments/orders",json={"plan_id":"_nonexistent_"},
                                          headers=self.headers(Origin=public_origin,**{"X-Forwarded-Proto":"https"}))
            self.assertEqual(wrong_host.status_code,403)
        self.network.assert_not_called()

    def test_manual_query_credits_once_and_local_get_never_queries_provider(self):
        order = self.create("month").json()
        path = f"/api/payments/orders/{order['out_trade_no']}"
        self.pay(order["out_trade_no"])
        self.assertEqual(self.client.get(path, headers=self.headers()).json()["status"], "NOTPAY")
        self.assertEqual(self.query_count, 0)
        self.assertEqual(self.client.post(path + "/refresh", json={}, headers=self.headers(Origin="https://wrong.test")).status_code, 403)
        for _ in range(2):
            paid = self.client.post(path + "/refresh", json={}, headers=self.headers()).json()
            self.assertEqual(paid["status"], "SUCCESS")
            self.assertTrue(paid["credited"])
        account = self.client.get("/api/credits/me", headers=self.headers()).json()
        self.assertEqual(account["account"]["balance"], 360)
        self.assertEqual([x["type"] for x in account["transactions"]], ["payment_topup"])
        self.assertEqual(self.query_count, 1)
        self.assertEqual(self.client.get(order["qr_url"], headers=self.headers()).status_code, 409)

    def test_notification_keeps_raw_bytes_is_auth_independent_and_idempotent(self):
        order = self.create("starter").json()
        raw = json.dumps(self.pay(order["out_trade_no"]), ensure_ascii=False, indent=2).encode()
        bad = self.client.post("/api/payments/wechat/notify", content=raw)
        self.assertEqual(bad.status_code, 400)
        headers = {"Wechatpay-Signature": "offline-fixture", "Content-Type": "application/json"}
        for _ in range(2):
            result = self.client.post("/api/payments/wechat/notify", content=raw, headers=headers)
            self.assertEqual(result.status_code, 204, result.text)
        self.assertEqual(self.notification[0], raw)
        account = self.client.get("/api/credits/me", headers=self.headers()).json()
        self.assertEqual(account["account"]["balance"], 150)
        self.assertEqual(len(account["transactions"]), 1)
        status = self.client.get("/api/payments/status", headers=self.headers()).json()
        self.assertEqual(status["purchased_plan_ids"], ["starter"])
        self.assertEqual(self.client.get("/api/payments/status").json()["purchased_plan_ids"], [])
        self.assertEqual(self.create("starter").status_code, 409)

    def test_notification_size_is_bounded_before_decryption(self):
        result = self.client.post("/api/payments/wechat/notify", content=b"x" * (1024 * 1024 + 1))
        self.assertEqual(result.status_code, 400)
        self.assertIsNone(self.notification)


if __name__ == "__main__":
    unittest.main()
