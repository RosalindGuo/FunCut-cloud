"""Offline HTTP checks for phone login, legacy binding and the local-only gate."""
from contextlib import ExitStack
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import auth, credits, main, payments, phone_auth


class PhoneLoginRouteTests(unittest.TestCase):
    phone = "13812345678"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[2] / "audit/phone-login-local-20261119/route-data"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.folder / "isolated.db"
        for module in (auth, credits):
            self.stack.enter_context(patch.object(module, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(main.settings, "storage_dir", str(self.folder)))
        self.stack.enter_context(patch.object(main.settings, "port", 8001))
        self.stack.enter_context(patch.object(main.settings.sms, "enabled", False))
        self.stack.enter_context(patch.object(main.app.state, "local_phone_test", True, create=True))
        self.stack.enter_context(patch.dict("os.environ", {"FUNCUT_LOCAL_PHONE_TEST": "1", "FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "1"}))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        self.network = self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No outbound requests allowed")))
        phone_auth.init_db()
        payments.init_db()
        self.admin = self.seed("admin@example.test", role="admin")
        self.client = self.client_for()

    def cleanup(self):
        if self.folder.resolve().parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated route data")
        shutil.rmtree(self.folder)

    def client_for(self, host="127.0.0.1", peer="127.0.0.1"):
        client = TestClient(main.app, base_url=f"http://{host}:8001", client=(peer, 50000))
        self.addCleanup(client.close)
        return client

    def seed(self, email="legacy@example.test", role="user"):
        with auth._connect() as conn:
            user_id = conn.execute("INSERT INTO users(email,password_hash,status,role) VALUES (?,'phone_only$disabled','active',?)",
                                   (email, role)).lastrowid
        return auth.CurrentUser(user_id, email, role)

    def send(self, purpose="login", client=None, **kwargs):
        return (client or self.client).post("/api/auth/phone/code", json={"phone": self.phone, "purpose": purpose}, **kwargs)

    def verify(self, code, client=None, **kwargs):
        return (client or self.client).post("/api/auth/phone/login", json={"phone": self.phone, "code": code}, **kwargs)

    def test_new_phone_application_approval_session_and_trial_once(self):
        status = self.client.get("/api/auth/phone/status")
        self.assertTrue(status.json()["test_mode"])
        self.assertEqual(status.headers["cache-control"], "no-store")
        sent = self.send()
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertRegex(sent.json()["test_code"], r"^[0-9]{6}$")
        self.assertEqual(sent.headers["cache-control"], "no-store")
        application = self.verify(sent.json()["test_code"])
        self.assertEqual(application.status_code, 200, application.text)
        self.assertTrue(application.json()["registration_pending"])
        self.assertNotIn("set-cookie", application.headers)
        user = application.json()["user"]
        self.assertEqual((user["email"], user["phone"], user["status"]), ("", "+86" + self.phone, "pending"))
        self.assertNotIn("phone.clipflow.invalid", application.text)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        with credits._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_accounts").fetchone()[0], 0)
        auth.admin_review_user(user["id"], "approve", self.admin)
        auth.admin_review_user(user["id"], "approve", self.admin)
        self.clock.return_value += 61
        code = self.send().json()["test_code"]
        login = self.verify(code)
        self.assertEqual(login.status_code, 200, login.text)
        self.assertIn("set-cookie", login.headers)
        self.assertEqual(login.json()["credits"]["balance"], 30)
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["id"], user["id"])
        self.assertEqual(self.verify(code).status_code, 400)
        transactions = self.client.get("/api/credits/me").json()["transactions"]
        self.assertEqual([item["type"] for item in transactions], ["trial_grant"])
        self.assertNotIn("phone.clipflow.invalid", str(transactions))
        self.network.assert_not_called()

    def test_existing_session_binding_then_phone_login_retains_account_and_assets(self):
        legacy = self.seed()
        credits.ensure_account(legacy.id)
        auth.bind_job("historic-job", legacy.id)
        with credits._connect() as conn:
            conn.execute("UPDATE credit_accounts SET balance=83, frozen=7 WHERE user_id=?", (legacy.id,))
            conn.execute("INSERT INTO payment_orders(out_trade_no,user_id,plan_id,plan_name,amount_fen,credits,appid,mchid,status,created_at,expires_at,updated_at) VALUES ('historic-payment',?,'topup_59','historic',590,59,'test-app','test-merchant','SUCCESS','2026-01-01','2026-01-02','2026-01-01')", (legacy.id,))
        token = "existing-canonical-session"
        with auth._connect() as conn:
            conn.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES (?,?,?)",
                         (token, legacy.id, int(self.clock.return_value) + 3600))
        self.client.cookies.set(auth.SESSION_COOKIE, token, domain="127.0.0.1", path="/")
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["id"], legacy.id)
        code = self.send("bind").json()["test_code"]
        bound = self.client.post("/api/auth/phone/bind", json={"phone": self.phone, "code": code})
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual(bound.json()["user"]["id"], legacy.id)
        self.assertEqual(bound.json()["credits"]["balance"], 83)
        self.assertEqual(bound.json()["credits"]["frozen"], 7)
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["phone"], "+86" + self.phone)
        self.client.post("/api/auth/logout")
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.clock.return_value += 61
        login = self.verify(self.send().json()["test_code"])
        self.assertEqual(login.json()["user"]["id"], legacy.id)
        self.assertEqual(login.json()["credits"]["balance"], 83)
        self.assertTrue(auth.can_access_job("historic-job", auth.get_current_user(self.client.cookies.get(auth.SESSION_COOKIE))))
        with credits._connect() as conn:
            self.assertEqual(conn.execute("SELECT user_id FROM payment_orders WHERE out_trade_no='historic-payment'").fetchone()[0], legacy.id)
        self.network.assert_not_called()

    def assert_gate_denied(self, client=None, headers=None):
        client = client or self.client
        status = client.get("/api/auth/phone/status", headers=headers)
        self.assertEqual((status.json()["enabled"], status.json()["test_mode"]), (False, False))
        response = self.send(client=client, headers=headers)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertNotIn("test_code", response.text)
        self.assertEqual(self.verify("123456", client=client, headers=headers).status_code, 503)
        with auth._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phone_otp_sends").fetchone()[0], 0)

    def test_mock_requires_explicit_environment_wrapper_and_test_port(self):
        for target, attribute, value in ((main.app.state, "local_phone_test", False),
                                         (main.settings, "port", 8000)):
            with self.subTest(attribute=attribute), patch.object(target, attribute, value):
                self.assert_gate_denied()
        with patch.dict("os.environ", {"FUNCUT_LOCAL_PHONE_TEST": "0"}):
            self.assert_gate_denied()

    def test_remote_peers_public_hosts_and_proxy_headers_cannot_get_codes(self):
        for host, peer in (("funcut.example.test", "127.0.0.1"), ("127.0.0.1", "192.0.2.30"),
                           ("127.0.0.1", "testclient")):
            with self.subTest(host=host, peer=peer):
                self.assert_gate_denied(self.client_for(host, peer))
        for header in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Anything"):
            with self.subTest(header=header):
                self.assert_gate_denied(headers={header: "127.0.0.1"})
        self.network.assert_not_called()

    def test_mutations_enforce_origin_json_scope_and_server_controlled_test_mode(self):
        for headers in ({"Origin": "https://attacker.example.test"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.send(headers=headers).status_code, 403)
            self.assertEqual(self.verify("123456", headers=headers).status_code, 403)
        self.assertEqual(self.send("bind").status_code, 401)
        self.assertEqual(self.client.post("/api/auth/phone/bind", json={"phone": self.phone, "code": "123456"}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/phone/code", data={"phone": self.phone}).status_code, 422)
        self.assertEqual(self.client.post("/api/auth/phone/code", json={"phone": self.phone, "local_test": True}).status_code, 422)
        self.assertEqual(self.client.post("/api/auth/phone/login", json={"phone": self.phone, "code": ""}).status_code, 422)
        self.assertEqual(self.client.post("/api/auth/phone/code", json={"phone": "123456"}).status_code, 400)
        good = self.send(headers={"Origin": "http://127.0.0.1:8001"})
        self.assertEqual(good.status_code, 200, good.text)
        self.network.assert_not_called()

    def open_phone_registration(self):
        self.stack.enter_context(patch.dict("os.environ", {"FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "0"}))

    def test_local_open_phone_creates_active_account_and_grants_trial_only_once(self):
        self.open_phone_registration()
        self.assertFalse(self.client.get("/api/auth/phone/status").json()["registration_review_required"])
        result = self.verify(self.send().json()["test_code"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse(result.json().get("registration_pending", False))
        user = result.json()["user"]
        self.assertEqual(user["status"], "active")
        self.assertEqual(result.json()["credits"]["balance"], 30)
        self.assertIn("set-cookie", result.headers)
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["id"], user["id"])
        self.client.post("/api/auth/logout")
        self.clock.return_value += 61
        again = self.verify(self.send().json()["test_code"])
        self.assertEqual(again.json()["user"]["id"], user["id"])
        self.assertEqual(again.json()["credits"]["balance"], 30)
        with auth._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_reviews").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_transactions WHERE user_id=?", (user["id"],)).fetchone()[0], 1)
        self.network.assert_not_called()

    def test_local_open_also_allows_previously_pending_phone_after_fresh_verification(self):
        pending = self.verify(self.send().json()["test_code"]).json()["user"]
        self.assertEqual(pending["status"], "pending")
        self.open_phone_registration()
        self.clock.return_value += 61
        result = self.verify(self.send().json()["test_code"])
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((result.json()["user"]["id"], result.json()["user"]["status"]), (pending["id"], "active"))
        self.assertEqual(result.json()["credits"]["balance"], 30)

    def test_removed_email_endpoints_do_not_create_accounts_or_sessions(self):
        self.open_phone_registration()
        for endpoint in ("register", "login", "reset-password"):
            response = self.client.post("/api/auth/" + endpoint,
                                        data={"email": "admin@example.test", "password": "unused-password"})
            self.assertEqual(response.status_code, 404, response.text)
            self.assertNotIn("set-cookie", response.headers)
        with auth._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        self.network.assert_not_called()




if __name__ == "__main__":
    unittest.main()
