"""Phone-only HTTP authentication and server-owned roles, with all SMS mocked."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import auth, credits, main, payments, phone_auth, sms_client


class PhoneOnlyAuthTests(unittest.TestCase):
    code = "001234"
    phone = "13900000071"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[1] / ".test-tmp/phone-only-auth"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.folder / "clipflow.db"
        for target, name, value in (
            (auth, "DB_PATH", self.db), (credits, "DB_PATH", self.db),
            (main.settings, "storage_dir", str(self.folder)), (main.settings, "port", 8000),
            (main.settings.sms, "enabled", True),
        ):
            self.stack.enter_context(patch.object(target, name, value))
        self.stack.enter_context(patch.dict(os.environ, {"FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "0"}))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        self.stack.enter_context(patch.object(sms_client, "configured", return_value=True))
        self.send = self.stack.enter_context(patch.object(sms_client, "send_code", return_value=None))

        def verify(phone, code):
            if code != self.code:
                raise sms_client.SMSCodeRejected()

        self.verify = self.stack.enter_context(patch.object(sms_client, "verify_code", side_effect=verify))
        self.network = self.stack.enter_context(patch(
            "requests.sessions.Session.request", side_effect=AssertionError("External HTTP forbidden")))
        phone_auth.init_db()
        credits.init_db()
        payments.init_db()
        self.client = TestClient(main.app, base_url="https://funcut.example.test")
        self.addCleanup(self.client.close)

    def cleanup(self):
        assert self.folder.resolve().parent == self.base.resolve()
        shutil.rmtree(self.folder)

    def rows(self, query, args=()):
        with auth._connect() as conn:
            return [dict(row) for row in conn.execute(query, args)]

    def seed(self, user_id, *, role="user", status="active", phone=None, email=None):
        email = email or f"phone-fixture-{user_id}@{auth.PHONE_EMAIL_DOMAIN}"
        with auth._connect() as conn:
            conn.execute(
                "INSERT INTO users(id,email,password_hash,role,status,phone) "
                "VALUES (?,?,'phone_only$disabled',?,?,?)", (user_id, email, role, status, phone))
            row = conn.execute("SELECT id,email,role,status,phone FROM users WHERE id=?", (user_id,)).fetchone()
        return auth._user_from_row(row)

    def session(self, user):
        token = f"offline-phone-only-{user.id}"
        with auth._connect() as conn:
            conn.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES (?,?,?)",
                         (token, user.id, int(self.clock.return_value) + 3600))
        self.client.cookies.set(auth.SESSION_COOKIE, token)
        return token

    def phone_login(self, phone=None):
        phone = phone or self.phone
        sent = self.client.post("/api/auth/phone/code", json={"phone": phone})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertNotIn("test_code", sent.json())
        return self.client.post("/api/auth/phone/login", json={"phone": phone, "code": self.code})

    def test_email_routes_and_password_authentication_are_removed_without_side_effects(self):
        self.seed(71, email="legacy-admin@example.test")
        before = self.rows("SELECT * FROM users")
        routes = {route.path for route in main.app.routes}
        for path in ("/api/auth/register", "/api/auth/login", "/api/auth/reset-password"):
            self.assertNotIn(path, routes)
            for method in ("GET", "POST"):
                response = self.client.request(method, path, data={
                    "email": "legacy-admin@example.test", "password": "unused-fixture"},
                    headers={"Origin": "https://untrusted.example.test", "Sec-Fetch-Site": "cross-site"})
                self.assertIn(response.status_code, (404, 405))
                self.assertNotIn("set-cookie", response.headers)
        for name in ("ADMIN_EMAILS", "_role_for_email", "create_user", "authenticate", "reset_password",
                     "_normalize_email", "_hash_password", "_verify_password", "activate_local_user"):
            self.assertFalse(hasattr(auth, name), name)
        self.assertEqual(self.rows("SELECT * FROM users"), before)
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])
        self.send.assert_not_called()
        self.verify.assert_not_called()
        self.network.assert_not_called()

    def test_database_admin_role_survives_session_and_fresh_phone_login(self):
        admin = self.seed(71, role="admin", phone="+86" + self.phone)
        self.session(admin)
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["role"], "admin")
        self.assertEqual(self.client.get("/api/admin/users").status_code, 200)
        result = self.phone_login()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((result.json()["user"]["id"], result.json()["user"]["role"]), (admin.id, "admin"))
        self.assertEqual(self.rows("SELECT role FROM users WHERE id=?", (admin.id,)), [{"role": "admin"}])

    def test_only_exact_database_admin_role_grants_privileges_and_changes_apply_next_request(self):
        user = self.seed(71, email="legacy-admin@example.test")
        self.session(user)
        for role in ("user", "ADMIN", "administrator", "", "admin"):
            with auth._connect() as conn:
                conn.execute("UPDATE users SET role=? WHERE id=?", (role, user.id))
            me = self.client.get("/api/auth/me").json()["user"]
            self.assertEqual(me["role"], "admin" if role == "admin" else "user")
            self.assertEqual(self.client.get("/api/admin/users").status_code, 200 if role == "admin" else 403)
        with auth._connect() as conn:
            conn.execute("UPDATE users SET role='user' WHERE id=?", (user.id,))
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)
        self.assertEqual(self.rows("SELECT role FROM users"), [{"role": "user"}])

    def test_client_identity_and_role_fields_cannot_create_or_promote_an_account(self):
        for extra in ({"role": "admin"}, {"user_id": 71}, {"email": "legacy-admin@example.test"}):
            response = self.client.post("/api/auth/phone/login", json={
                "phone": self.phone, "code": self.code, **extra})
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.rows("SELECT * FROM users"), [])
        self.verify.assert_not_called()
        response = self.phone_login()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["role"], "user")
        self.assertEqual(response.json()["credits"]["balance"], 30)
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)

    def test_revoked_session_never_falls_back_to_an_email_or_another_account(self):
        source = self.seed(71, email="retired@example.test")
        target = self.seed(72, role="admin", phone="+86" + self.phone)
        token = self.session(source)
        with auth._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE user_id=?", (source.id,))
        self.assertEqual(self.client.get("/api/auth/me", params={"user_id": target.id}).status_code, 401)
        self.assertEqual(self.rows("SELECT * FROM sessions WHERE token=?", (token,)), [])
        self.session(target)
        me = self.client.get("/api/auth/me").json()["user"]
        self.assertEqual((me["id"], me["role"]), (target.id, "admin"))

    def test_blocked_account_is_denied_even_with_a_stored_admin_role(self):
        admin = self.seed(71, role="admin", phone="+86" + self.phone)
        self.session(admin)
        for status, expected in (("pending", 403), ("rejected", 403), ("disabled", 401), ("deleted", 401)):
            with auth._connect() as conn:
                conn.execute("UPDATE users SET status=? WHERE id=?", (status, admin.id))
            self.assertEqual(self.client.get("/api/auth/me").status_code, expected)
            self.assertEqual(self.client.get("/api/admin/users").status_code, expected)

    def test_new_audit_labels_and_identity_views_omit_email_and_preserve_historical_notes(self):
        admin = self.seed(71, role="admin", phone="+86" + self.phone, email="legacy-admin@example.test")
        target = self.seed(72, status="pending", email="legacy-user@example.test")
        result = auth.admin_review_user(target.id, "approve", admin)
        self.assertEqual(result["reviewed_by"], f"admin#{admin.id}")
        self.assertEqual(self.rows("SELECT reviewer_email FROM user_reviews"), [{"reviewer_email": f"admin#{admin.id}"}])
        with auth._connect() as conn:
            conn.execute("INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after,note) "
                         "VALUES (?,'historic',0,30,0,'historic actor@example.test')", (target.id,))
        credits.admin_adjust(target.id, 5, "fixture adjustment", admin)
        notes = self.rows("SELECT note FROM credit_transactions ORDER BY id")
        self.assertIn({"note": "historic actor@example.test"}, notes)
        self.assertEqual(notes[-1]["note"], f"fixture adjustment / 管理员#{admin.id}")
        item = credits.list_transactions(user_id=target.id)[0]
        self.assertEqual((item["email"], item["display_name"]), ("", f"用户#{target.id}"))
        self.assertEqual(auth.user_payload(admin)["display_name"], admin.phone)
        self.assertEqual(auth.user_payload(admin)["email"], "")
        self.assertEqual(credits.account_payload(target)["balance"], 35)


if __name__ == "__main__":
    unittest.main()
