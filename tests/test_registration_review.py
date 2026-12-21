"""Registration review uses isolated SQLite databases and no live worker or model calls.

Run from funcut-local: python -m unittest discover -s tests -p test_registration_review.py
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sqlite3
import os
import shutil
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app import auth, credits, main, phone_auth


class RegistrationReviewTests(unittest.TestCase):
    password = "review-test-password"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.test_base = Path(__file__).resolve().parents[2] / "audit" / "registration-review-20261102" / "test-data"
        self.root = self.test_base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup_test_data)
        self.db = self.root / "clipflow.db"
        self.stack.enter_context(patch.object(main.settings, "storage_dir", str(self.root)))
        self.stack.enter_context(patch.object(main, "ROOT", self.root))
        self.stack.enter_context(patch.object(auth, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(main.settings, "port", 8001))
        self.stack.enter_context(patch.object(main.settings.sms, "enabled", False))
        self.stack.enter_context(patch.object(main.app.state, "local_phone_test", True, create=True))
        self.stack.enter_context(patch.dict(os.environ, {"FUNCUT_LOCAL_PHONE_TEST": "1", "FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "1"}))
        self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No external HTTP")))
        self.seed_count = 0
        self.registration_count = 0
        self.worker = self.stack.enter_context(patch.object(main.orchestrator, "start_worker"))
        self.submit = self.stack.enter_context(patch.object(main.orchestrator, "submit", side_effect=AssertionError("No worker submissions permitted")))
        main.settings.jobs_root.mkdir(parents=True)
        phone_auth.init_db()
        credits.init_db()
        self.admin = self.seed_existing_user("admin@example.test", role="admin")
        self.ordinary = self.seed_existing_user("existing@example.test")
        self.admin_token = self.seed_session(self.admin.id)
        self.ordinary_token = self.seed_session(self.ordinary.id)
        # Deliberately do not enter TestClient's context: production startup and its
        # worker are not part of this isolated HTTP contract test.
        self.client = TestClient(main.app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)

    def cleanup_test_data(self):
        # Only delete the explicitly verified directory created by this test.
        target = self.root.resolve()
        if target.parent != self.test_base.resolve():
            raise AssertionError("Refusing cleanup outside isolated test-data directory")
        shutil.rmtree(target)

    @contextmanager
    def database(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def seed_existing_user(self, email, role="user", status="active"):
        self.seed_count += 1
        phone = "+861390001" + f"{self.seed_count:04d}"
        with self.database() as conn:
            user_id = conn.execute(
                "INSERT INTO users (email,password_hash,role,status,created_at,phone) VALUES (?,'phone_only$disabled',?,?,?,?)",
                (email, role, status, "2026-01-01 01:02:03", phone),
            ).lastrowid
        return auth.CurrentUser(int(user_id), email, role, status, phone)

    def seed_session(self, user_id):
        token = f"isolated-session-{user_id}"
        with self.database() as conn:
            conn.execute("INSERT INTO sessions (token,user_id,expires_at) VALUES (?,?,?)", (token, user_id, int(time.time()) + 3600))
        return token

    def headers(self, token=None):
        return {"Cookie": f"{auth.SESSION_COOKIE}={token}"} if token else {}

    def rows(self, statement, args=()):
        with self.database() as conn:
            return [dict(row) for row in conn.execute(statement, args).fetchall()]

    def register(self, label=None):
        self.registration_count += 1
        phone = "1380000" + f"{self.registration_count:04d}"
        sent = self.client.post("/api/auth/phone/code", json={"phone": phone})
        self.assertEqual(sent.status_code, 200, sent.text)
        response = self.client.post("/api/auth/phone/login", json={"phone": phone, "code": sent.json()["test_code"]})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def review(self, user_id, decision="approve", note="", token=None):
        return self.client.post("/api/admin/users/review", data={"user_id": user_id, "decision": decision, "note": note}, headers=self.headers(token or self.admin_token))

    def test_registration_is_pending_without_cookie_session_or_credits(self):
        response = self.register("  New@Example.test  ")
        body = response.json()
        user_id = body["user"]["id"]
        self.assertTrue(body["registration_pending"])
        self.assertEqual(body["user"]["status"], "pending")
        self.assertEqual(body["user"]["email"], "")
        self.assertTrue(body["user"]["phone"].startswith("+86"))
        self.assertIn("审核", body["message"])
        self.assertNotIn("credits", body)
        self.assertNotIn("set-cookie", response.headers)
        for table in ("sessions", "credit_accounts", "credit_transactions"):
            self.assertEqual(self.rows(f"SELECT * FROM {table} WHERE user_id=?", (user_id,)), [])
        self.worker.assert_not_called()
        self.submit.assert_not_called()

    def test_removed_email_endpoints_do_not_mutate_users_or_sessions(self):
        before = {table: self.rows(f"SELECT * FROM {table} ORDER BY 1") for table in ("users", "sessions")}
        for endpoint in ("register", "login", "reset-password"):
            response = self.client.post("/api/auth/" + endpoint,
                                        data={"email": "admin@example.test", "password": "unused-password"})
            self.assertEqual(response.status_code, 404, response.text)
            self.assertNotIn("set-cookie", response.headers)
        self.assertEqual({table: self.rows(f"SELECT * FROM {table} ORDER BY 1") for table in before}, before)



    def test_review_requires_authenticated_admin(self):
        user_id = self.register().json()["user"]["id"]
        data = {"user_id": user_id, "decision": "approve"}
        for token, expected in ((None, 401), (self.ordinary_token, 403)):
            with self.subTest(expected=expected):
                result = self.client.post("/api/admin/users/review", data=data, headers=self.headers(token))
                self.assertEqual(result.status_code, expected, result.text)
        self.assertEqual(self.rows("SELECT status FROM users WHERE id=?", (user_id,))[0]["status"], "pending")
        self.assertEqual(self.rows("SELECT * FROM user_reviews WHERE user_id=?", (user_id,)), [])

    def test_pending_and_rejected_forged_sessions_cannot_access_protected_routes(self):
        user_id = self.register().json()["user"]["id"]
        get_paths = ("/api/auth/me", "/api/credits/me", "/api/jobs", "/api/jobs/pretend", "/api/jobs/pretend/download", "/api/admin/users", "/api/admin/overview")
        for state in ("pending", "rejected"):
            if state == "rejected":
                self.assertEqual(self.review(user_id, "reject").status_code, 200)
            token = self.seed_session(user_id)
            for path in get_paths:
                with self.subTest(state=state, path=path):
                    result = self.client.get(path, headers=self.headers(token))
                    self.assertEqual(result.status_code, 403, result.text)
            result = self.client.post("/api/jobs", files={"videos": ("sample.mp4", b"invalid-not-real-media", "video/mp4")}, headers=self.headers(token))
            self.assertEqual(result.status_code, 403, result.text)
            result = self.review(self.ordinary.id, token=token)
            self.assertEqual(result.status_code, 403, result.text)
        self.submit.assert_not_called()
        self.assertEqual(self.rows("SELECT * FROM credit_accounts WHERE user_id=?", (user_id,)), [])
        self.assertEqual(list(main.settings.jobs_root.iterdir()), [])

    def test_approval_grants_30_only_then_allows_login_and_account_access(self):
        user_id = self.register().json()["user"]["id"]
        forged = self.seed_session(user_id)
        response = self.review(user_id, note="首批内测")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["status"], "active")
        self.assertTrue(response.json()["trial_granted"])
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(forged)).status_code, 401)
        phone = self.rows("SELECT phone FROM users WHERE id=?", (user_id,))[0]["phone"]
        later = int(time.time()) + 61
        with patch.object(phone_auth.time, "time", return_value=later):
            sent = self.client.post("/api/auth/phone/code", json={"phone": phone})
            self.assertEqual(sent.status_code, 200, sent.text)
            login = self.client.post("/api/auth/phone/login", json={"phone": phone, "code": sent.json()["test_code"]})
        self.assertEqual(login.status_code, 200, login.text)
        self.assertIn(auth.SESSION_COOKIE, login.headers["set-cookie"])
        self.assertEqual(login.json()["credits"]["balance"], 30)
        self.assertEqual(self.client.get("/api/credits/me").json()["account"]["balance"], 30)
        self.assertEqual(len(self.rows("SELECT * FROM credit_transactions WHERE user_id=? AND type='trial_grant'", (user_id,))), 1)

    def test_rejection_persists_reason_without_trial_and_may_be_reconsidered(self):
        user_id = self.register().json()["user"]["id"]
        rejected = self.review(user_id, "reject", "请补充内测用途")
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "rejected")
        self.assertFalse(rejected.json()["trial_granted"])
        self.assertEqual(self.rows("SELECT * FROM credit_accounts WHERE user_id=?", (user_id,)), [])
        self.assertEqual(self.review(user_id, "approve", "用途已确认").status_code, 200)
        history = self.rows("SELECT * FROM user_reviews WHERE user_id=? ORDER BY id", (user_id,))
        self.assertEqual([(r["previous_status"], r["new_status"]) for r in history], [("pending", "rejected"), ("rejected", "active")])
        self.assertEqual([r["note"] for r in history], ["请补充内测用途", "用途已确认"])
        self.assertTrue(all(r["reviewer_id"] == self.admin.id and r["reviewer_email"] == f"admin#{self.admin.id}" and r["created_at"] for r in history))

    def test_repeated_and_concurrent_approval_delivers_one_trial_and_one_audit(self):
        user_id = self.register().json()["user"]["id"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: auth.admin_review_user(user_id, "approve", self.admin, "并发审核"), range(6)))
        self.assertTrue(all(r["status"] == "active" for r in results))
        self.assertEqual(sum(bool(r["trial_granted"]) for r in results), 1)
        self.assertEqual(self.review(user_id).status_code, 200)
        self.assertEqual(self.rows("SELECT balance,frozen FROM credit_accounts WHERE user_id=?", (user_id,)), [{"balance": 30, "frozen": 0}])
        self.assertEqual(len(self.rows("SELECT * FROM credit_transactions WHERE user_id=?", (user_id,))), 1)
        self.assertEqual(len(self.rows("SELECT * FROM user_reviews WHERE user_id=?", (user_id,))), 1)

    def test_review_and_grant_are_rolled_back_together_on_ledger_failure(self):
        user_id = self.register().json()["user"]["id"]
        with self.database() as conn:
            conn.execute("CREATE TRIGGER fail_trial BEFORE INSERT ON credit_transactions BEGIN SELECT RAISE(ABORT,'test ledger failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            auth.admin_review_user(user_id, "approve", self.admin)
        self.assertEqual(self.rows("SELECT status FROM users WHERE id=?", (user_id,))[0]["status"], "pending")
        self.assertEqual(self.rows("SELECT * FROM credit_accounts WHERE user_id=?", (user_id,)), [])
        self.assertEqual(self.rows("SELECT * FROM user_reviews WHERE user_id=?", (user_id,)), [])

    def test_generic_status_cannot_bypass_review_directly_or_by_disabling_first(self):
        for state in ("pending", "rejected"):
            user_id = self.register(f"{state}@example.test").json()["user"]["id"]
            if state == "rejected":
                self.assertEqual(self.review(user_id, "reject").status_code, 200)
            for requested in ("active", "disabled", "deleted"):
                with self.subTest(state=state, requested=requested):
                    result = self.client.post("/api/admin/users/status", data={"user_id": user_id, "status": requested}, headers=self.headers(self.admin_token))
                    self.assertEqual(result.status_code, 409, result.text)
                    self.assertEqual(self.rows("SELECT status FROM users WHERE id=?", (user_id,))[0]["status"], state)

    def test_review_protects_admins_and_will_not_revive_disabled_or_deleted_accounts(self):
        other_admin = self.seed_existing_user("other-admin@example.test", role="admin")
        for target, expected in ((self.admin, 400), (other_admin, 400), (self.seed_existing_user("disabled@example.test", status="disabled"), 409), (self.seed_existing_user("deleted@example.test", status="deleted"), 409)):
            for decision in ("approve", "reject"):
                with self.subTest(target=target.email, decision=decision):
                    response = self.review(target.id, decision)
                    self.assertEqual(response.status_code, expected, response.text)
                    self.assertEqual(self.rows("SELECT status FROM users WHERE id=?", (target.id,))[0]["status"], target.status)

    def test_existing_active_accounts_balances_and_sessions_are_not_migrated_or_gifted(self):
        credits.ensure_account(self.ordinary.id)
        with self.database() as conn:
            conn.execute("UPDATE credit_accounts SET balance=95,frozen=5,updated_at='2026-01-01 01:02:03' WHERE user_id=?", (self.ordinary.id,))
            conn.execute("INSERT INTO job_owners (job_id,user_id) VALUES ('historic-job',?)", (self.ordinary.id,))
        tables = ("users", "sessions", "job_owners", "credit_accounts", "credit_transactions")
        snapshot = {t: self.rows(f"SELECT * FROM {t} ORDER BY 1") for t in tables}
        phone_auth.init_db()
        credits.init_db()
        self.assertEqual({t: self.rows(f"SELECT * FROM {t} ORDER BY 1") for t in tables}, snapshot)
        response = self.client.get("/api/auth/me", headers=self.headers(self.ordinary_token))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["credits"]["balance"], 95)
        self.assertEqual(response.json()["credits"]["frozen"], 5)
        self.assertEqual(self.review(self.ordinary.id).status_code, 409)
        self.assertEqual({t: self.rows(f"SELECT * FROM {t} ORDER BY 1") for t in tables}, snapshot)

    def test_admin_lists_show_pending_first_and_latest_review_without_creating_trial_accounts(self):
        rejected_id = self.register("reject@example.test").json()["user"]["id"]
        self.assertEqual(self.review(rejected_id, "reject", "待确认").status_code, 200)
        pending_id = self.register("pending@example.test").json()["user"]["id"]
        response = self.client.get("/api/admin/users", headers=self.headers(self.admin_token))
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()
        self.assertEqual(items[0]["id"], pending_id)
        rejected = next(r for r in items if r["id"] == rejected_id)
        self.assertEqual(rejected["review_note"], "待确认")
        self.assertEqual(rejected["reviewed_by"], f"admin#{self.admin.id}")
        self.assertEqual(rejected["review_decision"], "reject")
        self.assertTrue(rejected["reviewed_at"])
        overview = self.client.get("/api/admin/overview", headers=self.headers(self.admin_token))
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(overview.json()["summary"]["pending_users"], 1)
        self.assertEqual(self.rows("SELECT * FROM credit_accounts WHERE user_id IN (?,?)", (pending_id, rejected_id)), [])
        auth.init_db()
        persisted = next(r for r in auth.admin_list_users() if r["id"] == rejected_id)
        self.assertEqual(persisted["review_note"], "待确认")

    def test_bad_review_does_not_mutate_accounts(self):
        user_id = self.register().json()["user"]["id"]
        original = self.rows("SELECT * FROM users WHERE id=?", (user_id,))
        for kwargs, expected in (({"decision": "active"}, 400), ({"note": "x" * 1001}, 400), ({"user_id": 999999}, 404)):
            args = {"user_id": user_id, **kwargs}
            response = self.review(**args)
            self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(self.rows("SELECT * FROM users WHERE id=?", (user_id,)), original)
        self.assertEqual(self.rows("SELECT * FROM user_reviews WHERE user_id=?", (user_id,)), [])

    def test_removed_password_reset_preserves_accounts_and_existing_sessions(self):
        before_users = self.rows("SELECT * FROM users ORDER BY id")
        before_sessions = self.rows("SELECT * FROM sessions ORDER BY token")
        for email in (self.ordinary.email, self.admin.email, "unknown@example.test"):
            response = self.client.post("/api/auth/reset-password", data={"email": email, "password": "unused-password"})
            self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.rows("SELECT * FROM users ORDER BY id"), before_users)
        self.assertEqual(self.rows("SELECT * FROM sessions ORDER BY token"), before_sessions)
        response = self.client.get("/api/auth/me", headers=self.headers(self.ordinary_token))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["id"], self.ordinary.id)


if __name__ == "__main__":
    unittest.main()
