"""Secure session cookies and fixed expiry, using isolated accounts and no SMS I/O."""
from contextlib import ExitStack
from http.cookies import SimpleCookie
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import Request, Response
from fastapi.testclient import TestClient

from app import auth, credits, main, payments, phone_auth, sms_client


class SessionCookieTests(unittest.TestCase):
    phone = "13900000081"
    code = "001234"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[1] / ".test-tmp/session-cookies"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.folder / "clipflow.db"
        for target, name, value in (
            (auth, "DB_PATH", self.db), (credits, "DB_PATH", self.db),
            (main.settings, "storage_dir", str(self.folder)), (main.settings, "port", 8001),
            (main.settings.sms, "enabled", True), (main.app.state, "local_phone_test", True),
        ):
            self.stack.enter_context(patch.object(target, name, value, create=True))
        self.stack.enter_context(patch.dict(os.environ, {
            "FUNCUT_LOCAL_PHONE_TEST": "1", "FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "0"}))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        self.stack.enter_context(patch.object(sms_client, "configured", return_value=True))
        self.stack.enter_context(patch.object(sms_client, "send_code", return_value=None))

        def verify(phone, code):
            if code != self.code:
                raise sms_client.SMSCodeRejected()

        self.stack.enter_context(patch.object(sms_client, "verify_code", side_effect=verify))
        self.network = self.stack.enter_context(patch(
            "requests.sessions.Session.request", side_effect=AssertionError("External HTTP forbidden")))
        phone_auth.init_db()
        credits.init_db()
        payments.init_db()

    def cleanup(self):
        assert self.folder.resolve().parent == self.base.resolve()
        shutil.rmtree(self.folder)

    def client(self, url="https://funcut.example.test", peer="203.0.113.81"):
        client = TestClient(main.app, base_url=url, client=(peer, 50000))
        self.addCleanup(client.close)
        return client

    def cookie(self, response, *, secure=True, deleted=False):
        cookies = SimpleCookie()
        cookies.load(response.headers["set-cookie"])
        cookie = cookies[auth.SESSION_COOKIE]
        self.assertEqual(bool(cookie["secure"]), secure)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"].lower(), "lax")
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(cookie["max-age"], "0" if deleted else str(30 * 24 * 60 * 60))
        if deleted:
            self.assertEqual(cookie.value, "")
        return cookie

    def rows(self, sql, args=()):
        with auth._connect() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def seed(self):
        with auth._connect() as conn:
            user_id = conn.execute(
                "INSERT INTO users(email,password_hash,role,status) "
                "VALUES ('phone-cookie@phone.clipflow.invalid','phone_only$disabled','user','active')").lastrowid
        return auth.CurrentUser(user_id, "")

    def login(self, client, headers=None):
        sent = client.post("/api/auth/phone/code", json={"phone": self.phone}, headers=headers)
        self.assertEqual(sent.status_code, 200, sent.text)
        code = sent.json().get("test_code", self.code)
        result = client.post("/api/auth/phone/login", json={"phone": self.phone, "code": code}, headers=headers)
        self.assertEqual(result.status_code, 200, result.text)
        return result

    def request(self, *, scheme="http", host="localhost", peer="127.0.0.1", headers=None):
        values = {"host": f"{host}:8001", **(headers or {})}
        return Request({"type": "http", "scheme": scheme, "path": "/", "root_path": "",
                        "query_string": b"", "server": (host, 8001), "client": (peer, 50000),
                        "app": main.app, "headers": [(key.lower().encode(), value.encode()) for key, value in values.items()]})

    def test_two_argument_helpers_default_to_secure_and_persistent_cookies(self):
        user = self.seed()
        response = Response()
        auth.create_session(response, user)
        cookie = self.cookie(response)
        self.assertEqual(self.rows("SELECT user_id,expires_at FROM sessions WHERE token=?", (cookie.value,)),
                         [{"user_id": user.id, "expires_at": int(self.clock.return_value) + 30 * 24 * 60 * 60}])
        cleared = Response()
        auth.clear_session(cleared, cookie.value)
        self.cookie(cleared, deleted=True)
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])
        anonymous = Response()
        auth.clear_session(anonymous)
        self.cookie(anonymous, deleted=True)

    def test_https_login_and_logout_revoke_only_the_current_session(self):
        client = self.client()
        result = self.login(client)
        first = self.cookie(result)
        self.assertEqual(client.get("/api/auth/me").status_code, 200)
        user_id = result.json()["user"]["id"]
        other = Response()
        auth.create_session(other, auth.CurrentUser(user_id, ""))
        second = self.cookie(other)
        logout = client.post("/api/auth/logout")
        self.assertEqual(logout.status_code, 200)
        self.cookie(logout, deleted=True)
        self.assertEqual(client.get("/api/auth/me").status_code, 401)
        self.assertEqual(client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={first.value}"}).status_code, 401)
        self.assertEqual(client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={second.value}"}).status_code, 200)
        self.assertEqual(self.rows("SELECT user_id FROM sessions"), [{"user_id": user_id}])

    def test_external_http_and_forwarded_headers_cannot_downgrade_cookies(self):
        for url, peer, headers in (
            ("http://funcut.example.test", "203.0.113.81", {}),
            ("http://localhost:8001", "203.0.113.81", {}),
            ("http://localhost:8001", "127.0.0.1", {"X-Forwarded-Proto": "http"}),
            ("http://localhost:8001", "127.0.0.1", {"Forwarded": "for=127.0.0.1;proto=http"}),
        ):
            with self.subTest(url=url, peer=peer, headers=headers):
                client = self.client(url, peer)
                self.cookie(self.login(client, headers))
                self.assertEqual(client.get("/api/auth/me").status_code, 401)
                self.cookie(client.post("/api/auth/logout", headers=headers), deleted=True)
                self.clock.return_value += 61
        self.network.assert_not_called()

    def test_trusted_local_http_cookie_round_trip_and_logout(self):
        with patch.object(main.settings.sms, "enabled", False):
            client = self.client("http://localhost:8001", "127.0.0.1")
            result = self.login(client)
            token = self.cookie(result, secure=False).value
            self.assertEqual(client.get("/api/auth/me").status_code, 200)
            logout = client.post("/api/auth/logout")
            self.cookie(logout, secure=False, deleted=True)
            self.assertEqual(client.get("/api/auth/me").status_code, 401)
            self.assertEqual(self.rows("SELECT * FROM sessions WHERE token=?", (token,)), [])
        self.network.assert_not_called()

    def test_every_local_trust_condition_and_http_scheme_are_required_for_exception(self):
        self.assertFalse(main._session_cookie_secure(self.request()))
        self.assertTrue(main._session_cookie_secure(self.request(scheme="https")))
        self.assertTrue(main._session_cookie_secure(self.request(host="funcut.example.test")))
        self.assertTrue(main._session_cookie_secure(self.request(peer="203.0.113.81")))
        for header in ("Forwarded", "X-Forwarded-Proto", "X-Forwarded-Host", "X-Forwarded-For"):
            self.assertTrue(main._session_cookie_secure(self.request(headers={header: "http"})))
        with patch.dict(os.environ, {"FUNCUT_LOCAL_PHONE_TEST": "0"}):
            self.assertTrue(main._session_cookie_secure(self.request()))
        with patch.object(main.app.state, "local_phone_test", False):
            self.assertTrue(main._session_cookie_secure(self.request()))
        with patch.object(main.settings, "port", 3000):
            self.assertTrue(main._session_cookie_secure(self.request()))

    def test_expiry_is_exactly_thirty_days_and_valid_requests_do_not_renew(self):
        user = self.seed()
        response = Response()
        auth.create_session(response, user)
        token = self.cookie(response).value
        created = int(self.clock.return_value)
        client = self.client()
        header = {"Cookie": f"{auth.SESSION_COOKIE}={token}"}
        self.clock.return_value = created + 30 * 24 * 60 * 60 - 1
        current = client.get("/api/auth/me", headers=header)
        self.assertEqual(current.status_code, 200)
        self.assertNotIn("set-cookie", current.headers)
        self.assertEqual(self.rows("SELECT expires_at FROM sessions"), [{"expires_at": created + 30 * 24 * 60 * 60}])
        self.clock.return_value += 1
        self.assertEqual(client.get("/api/auth/me", headers=header).status_code, 401)
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])


if __name__ == "__main__":
    unittest.main()
