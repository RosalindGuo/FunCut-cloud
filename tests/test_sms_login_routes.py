"""Offline HTTP contracts for shared SMS delivery and local-only mock selection."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth, credits, main, phone_auth, sms_client


class SMSLoginRouteTests(unittest.TestCase):
    # Fictional fixtures only; the externally supplied test number is not used.
    phone = "13800000000"
    canonical_phone = "+8613800000000"
    code = "012345"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[1] / ".test-tmp" / "sms-login-routes"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        database = self.folder / "isolated.db"
        for module in (auth, credits):
            self.stack.enter_context(patch.object(module, "DB_PATH", database))
        self.stack.enter_context(patch.object(main.settings, "storage_dir", str(self.folder)))
        self.stack.enter_context(patch.object(main.settings, "port", 8001))
        self.sms = SimpleNamespace(enabled=True, base_url="https://sms.example.test",
                                   sign_key_file="unused-offline-key", timeout=5)
        self.stack.enter_context(patch.object(main.settings, "sms", self.sms))
        self.stack.enter_context(patch.object(main.app.state, "local_phone_test", True, create=True))
        self.stack.enter_context(patch.dict(os.environ, {
            "FUNCUT_LOCAL_PHONE_TEST": "1", "FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "1",
        }))
        self.configured = self.stack.enter_context(patch.object(sms_client, "configured", return_value=True))
        self.network = self.stack.enter_context(patch(
            "requests.sessions.Session.request", side_effect=AssertionError("External requests forbidden")))
        auth.init_db()
        credits.init_db()
        self.client = self.client_for()

    def cleanup(self):
        if self.folder.resolve().parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated SMS route data")
        shutil.rmtree(self.folder)

    def client_for(self, host="127.0.0.1", peer="127.0.0.1"):
        client = TestClient(main.app, base_url=f"http://{host}:8001", client=(peer, 50000))
        self.addCleanup(client.close)
        return client

    def request_for(self, host="127.0.0.1", peer="127.0.0.1", headers=None):
        values = [(b"host", f"{host}:8001".encode())]
        values.extend((name.lower().encode(), value.encode()) for name, value in (headers or {}).items())
        return Request({"type": "http", "method": "GET", "scheme": "http",
                        "path": "/api/auth/phone/status", "query_string": b"",
                        "headers": values, "server": (host, 8001),
                        "client": (peer, 50000) if peer is not None else None,
                        "app": main.app})

    def seed(self, status="active", phone=None):
        with auth._connect() as connection:
            user_id = connection.execute(
                "INSERT INTO users(email,password_hash,status,phone) VALUES (?,'offline-disabled',?,?)",
                (f"offline-{uuid4().hex}@example.test", status, phone),
            ).lastrowid
            row = connection.execute("SELECT id,email,role,status,phone FROM users WHERE id=?", (user_id,)).fetchone()
        return auth._user_from_row(row)

    def authenticate_client(self, user):
        token = "offline-route-session-" + str(user.id)
        with auth._connect() as connection:
            connection.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES (?,?,?)",
                               (token, user.id, int(time.time()) + 3600))
        self.client.cookies.set(auth.SESSION_COOKIE, token)

    def login(self, client=None, **kwargs):
        return (client or self.client).post("/api/auth/phone/login",
                                          json={"phone": self.phone, "code": self.code}, **kwargs)

    def test_legacy_public_ip_resolves_to_https_without_consuming_codes(self):
        official = "https://funcut.example.test"
        legacy = TestClient(main.app, base_url="http://8.136.41.163:3000")
        self.addCleanup(legacy.close)
        with (patch.object(main.settings.temp_media, "public_base_url", official),
              patch.object(main.settings.temp_media, "signing_secret", "offline-signing-key-for-test-only")):
            for method, path, target in (("GET", "/?view=jobs", "/?view=jobs"),
                                         ("HEAD", "/admin/", "/admin"),
                                         ("GET", "/static/admin.html", "/admin")):
                response = legacy.request(method, path, follow_redirects=False)
                self.assertEqual(response.status_code, 307)
                self.assertEqual(response.headers["location"], official + target)
            with patch.object(sms_client, "send_code") as send, patch.object(sms_client, "verify_code") as verify:
                for path, data in (("code", {"phone": self.phone}),
                                   ("login", {"phone": self.phone, "code": self.code})):
                    response = legacy.post(f"/api/auth/phone/{path}", json=data, follow_redirects=False)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json()["login_url"], official + "/")
                    self.assertNotIn("set-cookie", response.headers)
                send.assert_not_called()
                verify.assert_not_called()
            fixture = self.folder / "test.wav"
            fixture.write_bytes(b"test media")
            signed_path = main.temp_media.server_url(fixture).removeprefix(official)
            media = legacy.get(signed_path, follow_redirects=False)
            self.assertEqual(media.status_code, 200)
            self.assertEqual(media.content, b"test media")
            expired = legacy.get("/api/internal/media/test.wav?expires=1&signature=unused", follow_redirects=False)
            self.assertEqual(expired.status_code, 403)

            # TLS terminates at Caddy, so the official hostname may reach the app over HTTP.
            proxied = self.client_for(host="funcut.example.test")
            self.assertEqual(proxied.get("/", follow_redirects=False).status_code, 200)
            self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 200)

    def test_trusted_context_retains_every_local_boundary(self):
        request = self.request_for()
        self.assertTrue(main._trusted_local_phone_context(request))
        # Real SMS suppresses the mock without removing the trusted local context.
        self.assertFalse(main._local_phone_test(request))
        for target, field, value in ((main.app.state, "local_phone_test", False),
                                     (main.settings, "port", 8000)):
            with self.subTest(field=field), patch.object(target, field, value):
                self.assertFalse(main._trusted_local_phone_context(request))
        with patch.dict(os.environ):
            os.environ.pop("FUNCUT_LOCAL_PHONE_TEST", None)
            self.assertFalse(main._trusted_local_phone_context(request))
        for host, peer in (("public.example.test", "127.0.0.1"),
                           ("127.0.0.1", "192.0.2.10"),
                           ("127.0.0.1", "testclient"), ("127.0.0.1", None)):
            with self.subTest(host=host, peer=peer):
                self.assertFalse(main._trusted_local_phone_context(self.request_for(host, peer)))
        for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host",
                     "X-Forwarded-Proto", "X-Forwarded-Anything"):
            with self.subTest(header=name):
                self.assertFalse(main._trusted_local_phone_context(
                    self.request_for(headers={name: "127.0.0.1"})))
        self.network.assert_not_called()

    def test_mock_is_available_only_when_sms_is_disabled_and_context_is_trusted(self):
        self.sms.enabled = False
        self.configured.return_value = False
        status = self.client.get("/api/auth/phone/status")
        self.assertEqual((status.json()["enabled"], status.json()["test_mode"]), (True, True))
        with patch.object(phone_auth, "request_code", return_value={
                "sent": True, "retry_after": 60, "expires_in": 300, "test_code": self.code}) as request:
            sent = self.client.post("/api/auth/phone/code", json={"phone": self.phone})
        self.assertEqual(sent.status_code, 200)
        self.assertIs(request.call_args.kwargs["local_test"], True)
        self.assertEqual(sent.json()["test_code"], self.code)
        public = self.client_for("public.example.test")
        status = public.get("/api/auth/phone/status").json()
        self.assertEqual((status["enabled"], status["test_mode"]), (False, False))
        self.network.assert_not_called()

    def test_enabled_but_misconfigured_sms_cannot_fall_back_to_local_mock(self):
        self.configured.return_value = False
        status = self.client.get("/api/auth/phone/status").json()
        self.assertEqual((status["enabled"], status["test_mode"]), (False, False))
        with patch.object(phone_auth.secrets, "randbelow", side_effect=AssertionError("Mock fallback forbidden")), \
             patch.object(phone_auth, "_consume_code", side_effect=AssertionError("Mock verification forbidden")):
            sent = self.client.post("/api/auth/phone/code", json={"phone": self.phone})
            verified = self.login()
        self.assertEqual(sent.status_code, 503)
        self.assertEqual(verified.status_code, 503)
        self.assertNotIn("test_code", sent.json())
        self.network.assert_not_called()

    def test_real_routes_pass_local_test_false_and_do_not_return_test_codes(self):
        user = self.seed(phone=self.canonical_phone)
        credits.ensure_account(user.id)
        with credits._connect() as connection:
            connection.execute("UPDATE credit_accounts SET balance=83,frozen=7 WHERE user_id=?", (user.id,))
        status = self.client.get("/api/auth/phone/status")
        self.assertEqual((status.json()["enabled"], status.json()["test_mode"]), (True, False))
        self.assertTrue(status.json()["registration_review_required"])
        self.assertEqual(status.headers["cache-control"], "no-store")
        self.assertNotIn(self.sms.base_url, status.text)
        self.assertNotIn(self.sms.sign_key_file, status.text)
        with patch.object(phone_auth, "request_code", return_value={
                "sent": True, "retry_after": 60, "expires_in": 300}) as send, \
             patch.object(phone_auth, "verify_login", return_value=user) as verify, \
             patch.object(phone_auth, "bind_phone", return_value=user) as bind:
            sent = self.client.post("/api/auth/phone/code", json={"phone": self.phone})
            logged_in = self.login()
            bound = self.client.post("/api/auth/phone/bind", json={"phone": self.phone, "code": self.code})
            binding_code = self.client.post("/api/auth/phone/code",
                                            json={"phone": self.phone, "purpose": "bind"})
        for response in (sent, logged_in, bound, binding_code):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("test_code", response.json())
        for call in send.call_args_list:
            self.assertIs(call.kwargs["local_test"], False)
        self.assertEqual(send.call_args.args[1:], ("bind", user.id))
        self.assertIs(verify.call_args.kwargs["local_test"], False)
        self.assertIs(bind.call_args.kwargs["local_test"], False)
        self.assertEqual(bind.call_args.args[0].id, user.id)
        self.assertEqual(bound.json()["user"]["id"], user.id)
        self.assertEqual((bound.json()["credits"]["balance"], bound.json()["credits"]["frozen"]), (83, 7))
        self.network.assert_not_called()

    def test_opt_out_real_sms_activates_pending_user_after_fresh_code_once(self):
        user = self.seed(status="pending", phone=self.canonical_phone)
        now = int(time.time())
        with patch.dict(os.environ, {"FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "0"}), \
             patch.object(sms_client, "send_code"), patch.object(sms_client, "verify_code"):
            self.assertEqual(self.client.post("/api/auth/phone/code", json={"phone": self.phone}).status_code, 200)
            first = self.login()
            self.assertEqual(self.login().status_code, 400)
            with patch.object(phone_auth.time, "time", return_value=now + 61):
                self.assertEqual(self.client.post("/api/auth/phone/code", json={"phone": self.phone}).status_code, 200)
                second = self.login()
        for result in (first, second):
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual((result.json()["user"]["id"], result.json()["user"]["status"]), (user.id, "active"))
            self.assertEqual(result.json()["credits"]["balance"], credits.TRIAL_CREDITS)
        with auth._connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM credit_transactions WHERE user_id=? AND type='trial_grant'",
                                                (user.id,)).fetchone()[0], 1)
        self.network.assert_not_called()

    def test_public_real_sms_keeps_pending_review_despite_local_review_off_configuration(self):
        user = self.seed(status="pending", phone=self.canonical_phone)
        public = self.client_for("public.example.test")
        status = public.get("/api/auth/phone/status").json()
        self.assertEqual((status["enabled"], status["test_mode"]), (True, False))
        self.assertTrue(status["registration_review_required"])
        with patch.object(phone_auth, "verify_login", return_value={
                "pending": True, "user": auth.user_payload(user), "message": "Pending"}) as verify:
            response = self.login(public)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["registration_pending"])
        self.assertNotIn("set-cookie", response.headers)
        self.assertIs(verify.call_args.kwargs["local_test"], False)
        with auth._connect() as connection:
            self.assertEqual(connection.execute("SELECT status FROM users WHERE id=?", (user.id,)).fetchone()[0], "pending")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM credit_accounts").fetchone()[0], 0)
        self.network.assert_not_called()

    def test_review_policy_is_server_controlled_for_public_and_local_status(self):
        public = self.client_for("public.example.test")
        for value, expected in (("1", True), ("0", False)):
            with patch.dict(os.environ, {"FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": value}):
                for client in (self.client, public):
                    response = client.get("/api/auth/phone/status")
                    self.assertEqual(response.status_code, 200)
                    self.assertIs(response.json()["registration_review_required"], expected)
                    self.assertFalse(response.json()["test_mode"])
        self.network.assert_not_called()

    def test_real_mutations_reject_cross_origin_and_client_controlled_delivery_flags(self):
        user = self.seed()
        self.authenticate_client(user)
        with patch.object(phone_auth, "request_code") as send, \
             patch.object(phone_auth, "verify_login") as verify, \
             patch.object(phone_auth, "bind_phone") as bind:
            for endpoint in ("code", "login", "bind"):
                payload = {"phone": self.phone}
                if endpoint != "code":
                    payload["code"] = self.code
                for headers in ({"Origin": "https://other.example.test"}, {"Origin": "null"},
                                {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "cross-site"}):
                    response = self.client.post("/api/auth/phone/" + endpoint, json=payload, headers=headers)
                    self.assertEqual(response.status_code, 403)
                for name in ("provider", "local_test", "review"):
                    response = self.client.post("/api/auth/phone/" + endpoint, json={**payload, name: True})
                    self.assertEqual(response.status_code, 422)
                response = self.client.post("/api/auth/phone/" + endpoint, data=payload)
                self.assertEqual(response.status_code, 422)
        send.assert_not_called()
        verify.assert_not_called()
        bind.assert_not_called()
        self.network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
