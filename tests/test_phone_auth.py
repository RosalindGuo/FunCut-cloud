"""Isolated phone OTP, migration and legacy-account integrity checks.

Run: python -m unittest discover -s tests -p test_phone_auth.py
No SMS/network, worker, production database, or provider credentials are used.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import json
import shutil
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Response

from app import auth, credits, jobstore, payments, phone_auth


class PhoneAuthTests(unittest.TestCase):
    phone = "13812345678"
    other_phone = "13912345678"
    password = "legacy-password"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.test_base = Path(__file__).resolve().parents[2] / "audit" / "phone-auth-local" / "test-data"
        self.root = self.test_base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup_test_data)
        self.db = self.root / "clipflow.db"
        self.stack.enter_context(patch.object(auth.settings, "storage_dir", str(self.root)))
        self.stack.enter_context(patch.object(auth, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits, "DB_PATH", self.db))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        phone_auth.init_db()
        credits.init_db()
        payments.init_db()

    def cleanup_test_data(self):
        target = self.root.resolve()
        if target.parent != self.test_base.resolve():
            raise AssertionError("Refusing cleanup outside isolated phone-auth test-data")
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

    def rows(self, statement, args=()):
        with self.database() as conn:
            return [dict(row) for row in conn.execute(statement, args)]

    def advance(self, seconds):
        self.clock.return_value += seconds

    def seed(self, email="legacy@example.test", status="active", role="user", phone=None):
        with self.database() as conn:
            user_id = conn.execute(
                "INSERT INTO users(email,password_hash,status,role,phone) VALUES (?,?,?,?,?)",
                (email, 'phone_only$disabled', status, role, phone),
            ).lastrowid
        return auth.CurrentUser(int(user_id), email, role, status, phone)

    def request(self, phone=None, purpose="login", user_id=None, **kwargs):
        return phone_auth.request_code(phone or self.phone, purpose, user_id, local_test=True, **kwargs)

    def login(self, code, phone=None):
        return phone_auth.verify_login(phone or self.phone, code, local_test=True)

    def assert_http(self, status, function, *args, **kwargs):
        with self.assertRaises(HTTPException) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status_code, status, caught.exception.detail)
        return caught.exception

    def test_every_nonlocal_operation_fails_closed_without_writing_codes(self):
        user = self.seed()
        for flag in (False, None, "true", 1):
            for method, args in (
                (phone_auth.request_code, (self.phone,)),
                (phone_auth.verify_login, (self.phone, "123456")),
                (phone_auth.bind_phone, (user, self.phone, "123456")),
            ):
                self.assert_http(503, method, *args, local_test=flag)
        self.assertEqual(self.rows("SELECT * FROM phone_otp_codes"), [])
        self.assertEqual(self.rows("SELECT * FROM phone_otp_sends"), [])

    def test_mainland_phone_normalization_and_rejection(self):
        for value in (self.phone, "+86 " + self.phone, "0086" + self.phone, "138-1234-5678"):
            self.assertEqual(phone_auth.normalize_phone(value), "+86" + self.phone)
        for value in ("", "123456", "+1" + self.phone, "12812345678", "１３８１２３４５６７８", None, self.phone * 5):
            self.assert_http(400, phone_auth.normalize_phone, value)

    def test_additive_migration_preserves_table_identity_rows_and_positional_user(self):
        legacy_db = self.root / "pre-phone.db"
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT,email TEXT NOT NULL UNIQUE,password_hash TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'user',status TEXT NOT NULL DEFAULT 'active',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            conn.execute("INSERT INTO users(id,email,password_hash,status) VALUES (57,'old@example.test','existing-hash','disabled')")
            before = conn.execute("SELECT * FROM users").fetchall()
            rootpage = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='users'").fetchone()[0]
        with patch.object(auth, "DB_PATH", legacy_db):
            auth.init_db()
            auth.init_db()
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT id,email,password_hash,role,status,created_at FROM users").fetchall(), before)
            self.assertEqual(conn.execute("SELECT rootpage FROM sqlite_master WHERE name='users'").fetchone()[0], rootpage)
            self.assertIsNone(conn.execute("SELECT phone FROM users WHERE id=57").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='idx_users_phone'").fetchone()[0], 1)
        self.assertEqual(auth.CurrentUser(5, "legacy@example.test", "admin", "active").phone, None)

    def test_codes_are_random_salted_hashed_and_send_cooldown_is_persistent(self):
        with patch.object(phone_auth.secrets, "randbelow", return_value=481729) as random_code:
            sent = self.request(requester_key="loopback-client")
        random_code.assert_called_once_with(1_000_000)
        self.assertEqual(sent, {"sent": True, "retry_after": 60, "expires_in": 300, "test_code": "481729"})
        row = self.rows("SELECT * FROM phone_otp_codes")[0]
        self.assertNotIn(sent["test_code"], str(row))
        self.assertEqual(len(row["salt"]), 32)
        self.assertEqual(len(row["code_hash"]), 64)
        self.assertNotIn("loopback-client", str(self.rows("SELECT * FROM phone_otp_sends")))
        phone_auth.init_db()
        error = self.assert_http(429, self.request, "+86" + self.phone)
        self.assertEqual(error.headers["Retry-After"], "60")
        self.assertNotIn(sent["test_code"], str(error.detail))
        self.advance(59)
        self.assert_http(429, self.request)
        self.advance(1)
        self.assertTrue(self.request()["sent"])

    def test_wrong_attempts_survive_exceptions_and_lock_out_the_correct_code(self):
        code = self.request()["test_code"]
        wrong = ("0" if code[0] != "0" else "1") + code[1:]
        for attempt in range(1, 6):
            error = self.assert_http(429 if attempt == 5 else 400, self.login, wrong)
            self.assertNotIn(code, str(error.detail))
            self.assertEqual(self.rows("SELECT attempts FROM phone_otp_codes")[0]["attempts"], attempt)
        phone_auth.init_db()
        self.assert_http(429, self.login, code)
        self.assertEqual(self.rows("SELECT * FROM users"), [])

    def test_malformed_codes_count_as_attempts(self):
        self.request()
        for code in (None, "", "x" * 100, "１２３４５６"):
            self.assert_http(400, self.login, code)
        self.assertEqual(self.rows("SELECT attempts FROM phone_otp_codes")[0]["attempts"], 4)

    def test_code_expiry_at_five_minutes_is_persisted(self):
        code = self.request()["test_code"]
        self.advance(300)
        self.assert_http(400, self.login, code)
        self.assertIsNotNone(self.rows("SELECT consumed_at FROM phone_otp_codes")[0]["consumed_at"])
        self.assertEqual(self.rows("SELECT * FROM users"), [])
        fresh = self.request()["test_code"]
        self.assertTrue(self.login(fresh)["pending"])

    def test_resend_replaces_old_code_and_resets_attempt_counter(self):
        with patch.object(phone_auth.secrets, "randbelow", side_effect=(481729, 526810)):
            old = self.request()["test_code"]
            self.assert_http(400, self.login, "000000")
            self.advance(60)
            fresh = self.request()["test_code"]
        self.assertEqual(self.rows("SELECT attempts FROM phone_otp_codes")[0]["attempts"], 0)
        self.assert_http(400, self.login, old)
        self.assertTrue(self.login(fresh)["pending"])

    def test_code_is_bound_to_phone_purpose_and_authenticated_user(self):
        first, second = self.seed(), self.seed("other@example.test")
        code = self.request(purpose="bind", user_id=first.id)["test_code"]
        self.assert_http(400, self.login, code)
        self.assert_http(400, self.login, code, phone=self.other_phone)
        self.assert_http(400, phone_auth.bind_phone, second, self.phone, code, local_test=True)
        bound = phone_auth.bind_phone(first, self.phone, code, local_test=True)
        self.assertEqual((bound.id, bound.phone), (first.id, "+86" + self.phone))
        self.assert_http(400, phone_auth.bind_phone, first, self.phone, code, local_test=True)
        self.advance(60)
        login_code = self.request()["test_code"]
        self.assert_http(400, phone_auth.bind_phone, first, self.phone, login_code, local_test=True)
        self.assertEqual(self.login(login_code).id, first.id)

    def test_invalid_purpose_and_bind_identity_are_rejected(self):
        for purpose, user_id in (("reset", None), ("bind", None), ("bind", True), ("bind", 0), ("login", 5)):
            self.assert_http(400, self.request, purpose=purpose, user_id=user_id)
        self.assert_http(401, self.request, purpose="bind", user_id=99999)
        self.assertEqual(self.rows("SELECT * FROM phone_otp_sends"), [])

    def test_verification_creates_one_pending_account_without_session_or_trial(self):
        code = self.request()["test_code"]
        result = self.login(code)
        self.assertTrue(result["pending"])
        self.assertTrue(result["created"])
        public = result["user"]
        self.assertEqual(public["email"], "")
        self.assertEqual(public["status"], "pending")
        self.assertEqual(public["phone"], "+86" + self.phone)
        self.assertEqual(public["display_name"], public["phone"])
        self.assertEqual(public["role"], "user")
        for table in ("sessions", "credit_accounts", "credit_transactions"):
            self.assertEqual(self.rows(f"SELECT * FROM {table}"), [])
        self.assert_http(400, self.login, code)
        self.advance(60)
        again = self.login(self.request()["test_code"])
        self.assertFalse(again["created"])
        self.assertEqual(again["user"]["id"], public["id"])
        self.assertEqual(len(self.rows("SELECT * FROM users")), 1)

    def test_concurrent_verification_consumes_once_and_never_creates_duplicate_users(self):
        code = self.request()["test_code"]

        def verify(_):
            try:
                return self.login(code)
            except HTTPException as exc:
                return exc.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(verify, range(6)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertEqual(results.count(400), 5)
        self.assertEqual(len(self.rows("SELECT * FROM users")), 1)

    def test_admin_approval_grants_30_once_and_then_phone_login_works(self):
        admin = self.seed("admin@example.test", role="admin")
        pending = self.login(self.request()["test_code"])["user"]
        first = auth.admin_review_user(pending["id"], "approve", admin)
        again = auth.admin_review_user(pending["id"], "approve", admin)
        self.assertTrue(first["trial_granted"])
        self.assertFalse(again["trial_granted"])
        self.assertEqual(first["phone"], "+86" + self.phone)
        self.assertEqual(first["user"]["phone"], first["phone"])
        self.assertEqual(first["email"], "")
        self.assertEqual(self.rows("SELECT balance,frozen FROM credit_accounts WHERE user_id=?", (pending["id"],)), [{"balance": 30, "frozen": 0}])
        self.assertEqual(len(self.rows("SELECT * FROM credit_transactions WHERE user_id=?", (pending["id"],))), 1)
        self.advance(60)
        user = self.login(self.request()["test_code"])
        self.assertIsInstance(user, auth.CurrentUser)
        self.assertEqual(user.id, pending["id"])
        self.assertEqual(user.email, "")
        response = Response()
        auth.create_session(response, user)
        token = self.rows("SELECT token FROM sessions WHERE user_id=?", (user.id,))[0]["token"]
        session_user = auth.get_current_user(token)
        self.assertEqual(auth.user_payload(session_user)["display_name"], "+86" + self.phone)

    def test_rejected_disabled_deleted_and_pending_accounts_cannot_be_logged_in(self):
        user = self.seed(phone="+86" + self.phone)
        for state, status in (("pending", None), ("rejected", 403), ("disabled", 401), ("deleted", 401)):
            with self.database() as conn:
                conn.execute("UPDATE users SET status=? WHERE id=?", (state, user.id))
            code = self.request()["test_code"]
            if state == "pending":
                self.assertTrue(self.login(code)["pending"])
            else:
                self.assert_http(status, self.login, code)
            self.assert_http(400, self.login, code)
            self.advance(60)
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])
        self.assertEqual(self.rows("SELECT * FROM credit_accounts"), [])

    def test_legacy_binding_preserves_id_password_status_sessions_jobs_ledger_and_payments(self):
        user = self.seed()
        credits.ensure_account(user.id)
        with self.database() as conn:
            conn.execute("UPDATE credit_accounts SET balance=91,frozen=7,trial_granted_at='2026-01-01' WHERE user_id=?", (user.id,))
            conn.execute("INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after,note) VALUES (?,'recharge',98,91,7,'historic')", (user.id,))
            conn.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES ('historic-session',?,?)", (user.id, int(self.clock.return_value) + 3600))
            conn.execute("INSERT INTO job_owners(job_id,user_id) VALUES ('historic-job',?)", (user.id,))
            conn.execute("INSERT INTO job_charges(job_id,user_id,amount,status) VALUES ('historic-job',?,7,'frozen')", (user.id,))
            conn.execute("INSERT INTO payment_orders(out_trade_no,user_id,plan_id,plan_name,amount_fen,credits,appid,mchid,status,created_at,expires_at,updated_at) VALUES ('historic-payment',?,'topup_59','historic',590,59,'test-app','test-merchant','PAID','2026-01-01','2026-01-02','2026-01-01')", (user.id,))
        tables = ("sessions", "job_owners", "job_charges", "credit_accounts", "credit_transactions", "payment_orders")
        snapshot = {table: self.rows(f"SELECT * FROM {table}") for table in tables}
        before = self.rows("SELECT * FROM users WHERE id=?", (user.id,))[0]
        bound = phone_auth.bind_phone(user, self.phone, self.request(purpose="bind", user_id=user.id)["test_code"], local_test=True)
        after = self.rows("SELECT * FROM users WHERE id=?", (user.id,))[0]
        self.assertEqual({k: v for k, v in before.items() if k != "phone"}, {k: v for k, v in after.items() if k != "phone"})
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in tables}, snapshot)
        self.assertEqual((bound.id, bound.email, bound.status), (user.id, user.email, "active"))
        self.assertEqual(auth.get_current_user("historic-session").phone, "+86" + self.phone)
        self.assertEqual(auth.get_current_user("historic-session").id, user.id)
        self.assertTrue(auth.can_access_job("historic-job", bound))
        self.advance(60)
        logged_in = self.login(self.request()["test_code"])
        self.assertEqual(logged_in.id, user.id)
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in tables}, snapshot)

    def test_phone_uniqueness_never_merges_existing_accounts(self):
        first, second = self.seed(), self.seed("second@example.test")
        first_code = self.request(purpose="bind", user_id=first.id)["test_code"]
        self.advance(60)
        second_code = self.request(purpose="bind", user_id=second.id)["test_code"]
        phone_auth.bind_phone(first, self.phone, first_code, local_test=True)
        self.assert_http(409, phone_auth.bind_phone, second, self.phone, second_code, local_test=True)
        self.assert_http(400, phone_auth.bind_phone, second, self.phone, second_code, local_test=True)
        self.assertEqual(len(self.rows("SELECT * FROM users")), 2)
        self.assertEqual(self.rows("SELECT phone FROM users WHERE id=?", (second.id,)), [{"phone": None}])
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database() as conn:
                conn.execute("UPDATE users SET phone=? WHERE id=?", ("+86" + self.phone, second.id))

    def test_concurrent_bind_reserves_one_phone_without_merging(self):
        first, second = self.seed(), self.seed("second@example.test")
        first_code = self.request(purpose="bind", user_id=first.id)["test_code"]
        self.advance(60)
        second_code = self.request(purpose="bind", user_id=second.id)["test_code"]

        def bind(item):
            try:
                return phone_auth.bind_phone(item[0], self.phone, item[1], local_test=True)
            except HTTPException as exc:
                return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(bind, ((first, first_code), (second, second_code))))
        self.assertEqual(sum(isinstance(result, auth.CurrentUser) for result in results), 1)
        self.assertEqual(results.count(409), 1)
        self.assertEqual(len(self.rows("SELECT * FROM users WHERE phone IS NOT NULL")), 1)

    def test_binding_rechecks_active_status_and_will_not_replace_an_existing_phone(self):
        user = self.seed()
        code = self.request(purpose="bind", user_id=user.id)["test_code"]
        with self.database() as conn:
            conn.execute("UPDATE users SET status='disabled' WHERE id=?", (user.id,))
        self.assert_http(401, phone_auth.bind_phone, user, self.phone, code, local_test=True)
        self.assertEqual(self.rows("SELECT phone FROM users WHERE id=?", (user.id,)), [{"phone": None}])
        with self.database() as conn:
            conn.execute("UPDATE users SET status='active',phone=? WHERE id=?", ("+86" + self.other_phone, user.id))
        self.assert_http(409, phone_auth.bind_phone, user, self.phone, code, local_test=True)
        self.assertEqual(self.rows("SELECT phone FROM users WHERE id=?", (user.id,)), [{"phone": "+86" + self.other_phone}])

    def test_same_user_binding_is_idempotent_with_a_fresh_code(self):
        user = self.seed(phone="+86" + self.phone)
        code = self.request(purpose="bind", user_id=user.id)["test_code"]
        self.assertEqual(phone_auth.bind_phone(user, self.phone, code, local_test=True).id, user.id)
        self.assertEqual(len(self.rows("SELECT * FROM users")), 1)

    def test_database_admin_role_is_retained_on_phone_and_session_login(self):
        admin = self.seed("canonical-admin@phone.clipflow.invalid", role="admin", phone="+86" + self.phone)
        logged_in = self.login(self.request()["test_code"])
        self.assertEqual((logged_in.id, logged_in.role), (admin.id, "admin"))
        auth.create_session(Response(), logged_in)
        token = self.rows("SELECT token FROM sessions WHERE user_id=?", (admin.id,))[0]["token"]
        self.assertEqual(auth.get_current_user(token).role, "admin")
        self.assertEqual(self.rows("SELECT role FROM users WHERE id=?", (admin.id,)), [{"role": "admin"}])

    def test_phone_only_accounts_start_as_users_with_hidden_internal_identity(self):
        pending = self.login(self.request()["test_code"])["user"]
        row = self.rows("SELECT * FROM users WHERE id=?", (pending["id"],))[0]
        self.assertTrue(row["email"].endswith("@phone.clipflow.invalid"))
        self.assertEqual(row["password_hash"], "phone_only$disabled")
        self.assertEqual((row["role"], pending["role"]), ("user", "user"))
        self.assertNotIn(row["email"], str(pending))

    def test_email_text_cannot_promote_a_database_user_role(self):
        user = self.seed("admin@example.test", role="user", phone="+86" + self.phone)
        logged_in = self.login(self.request()["test_code"])
        self.assertEqual((logged_in.id, logged_in.role), (user.id, "user"))
        self.assertEqual(self.rows("SELECT role FROM users WHERE id=?", (user.id,)), [{"role": "user"}])

    def test_admin_lists_reviews_and_job_owners_expose_phone_and_display_name(self):
        admin = self.seed("admin@example.test", role="admin")
        pending = self.login(self.request()["test_code"])["user"]
        item = next(item for item in auth.admin_list_users() if item["id"] == pending["id"])
        self.assertEqual((item["email"], item["display_name"]), ("", "+86" + self.phone))
        auth.bind_job("phone-job", pending["id"])
        owner = auth.admin_job_owners()["phone-job"]
        self.assertEqual(owner["display_name"], pending["phone"])
        reviewed = auth.admin_review_user(pending["id"], "reject", admin, "test review")
        self.assertEqual(reviewed["display_name"], pending["phone"])
        self.assertEqual(reviewed["user"]["phone"], pending["phone"])
        self.assertEqual(reviewed["user"]["status"], "rejected")

    def test_admin_job_rows_hide_email_and_expose_phone_identity(self):
        legacy = self.seed()
        phone_user = self.login(self.request()["test_code"])["user"]
        for job_id, user_id in (("phone-job", phone_user["id"]), ("legacy-job", legacy.id), ("unowned-job", None)):
            directory = auth.settings.jobs_root / job_id
            directory.mkdir(parents=True)
            (directory / "job.json").write_text(json.dumps({"id": job_id, "status": "done", "options": {"mode": "beat"}}), encoding="utf-8")
            if user_id is not None:
                auth.bind_job(job_id, user_id)
        jobs = {item["id"]: item for item in jobstore.list_admin_jobs(auth.admin_job_owners())}
        self.assertEqual(jobs["phone-job"]["owner_email"], "")
        self.assertEqual(jobs["phone-job"]["owner_phone"], "+86" + self.phone)
        self.assertEqual(jobs["phone-job"]["owner_display_name"], "+86" + self.phone)
        self.assertEqual(jobs["phone-job"]["owner_user_id"], phone_user["id"])
        self.assertEqual(jobs["legacy-job"]["owner_email"], "")
        self.assertEqual(jobs["legacy-job"]["owner_phone"], "")
        self.assertEqual(jobs["legacy-job"]["owner_display_name"], f"用户#{legacy.id}")
        self.assertEqual(jobs["unowned-job"]["owner_display_name"], "")
        self.assertNotIn("@phone.clipflow.invalid", str(jobs))
        # A pre-phone caller's map still supplies a usable display name.
        old_map = {"legacy-job": {"user_id": legacy.id, "email": legacy.email}}
        old_job = next(item for item in jobstore.list_admin_jobs(old_map) if item["id"] == "legacy-job")
        self.assertEqual(old_job["owner_display_name"], legacy.email)

    def test_credit_transaction_rows_expose_identity_without_internal_phone_emails(self):
        legacy = self.seed()
        phone_user = self.login(self.request()["test_code"])["user"]
        with self.database() as conn:
            for user_id, amount in ((legacy.id, 91), (phone_user["id"], 59)):
                conn.execute(
                    "INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after,note) VALUES (?,'recharge',?,?,0,'identity fixture')",
                    (user_id, amount, amount),
                )
        entries = {item["user_id"]: item for item in credits.list_transactions()}
        self.assertEqual(entries[legacy.id]["email"], "")
        self.assertEqual(entries[legacy.id]["phone"], "")
        self.assertEqual(entries[legacy.id]["display_name"], f"用户#{legacy.id}")
        self.assertEqual(entries[phone_user["id"]]["email"], "")
        self.assertEqual(entries[phone_user["id"]]["phone"], "+86" + self.phone)
        self.assertEqual(entries[phone_user["id"]]["display_name"], "+86" + self.phone)
        self.assertEqual(entries[phone_user["id"]]["amount"], 59)
        self.assertNotIn("@phone.clipflow.invalid", str(entries))
        self.assertEqual([item["user_id"] for item in credits.list_transactions(user_id=legacy.id, limit=1)], [legacy.id])

    def test_credit_transaction_identity_supports_minimal_old_users_table(self):
        legacy_db = self.root / "minimal-ledger.db"
        with patch.object(credits, "DB_PATH", legacy_db):
            credits.init_db()
            with credits._connect() as conn:
                conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY,email TEXT NOT NULL)")
                conn.execute("INSERT INTO users(id,email) VALUES (1,'minimal@example.test'),(2,'phone-internal@phone.clipflow.invalid')")
                for user_id in (1, 2):
                    conn.execute("INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after) VALUES (?,'recharge',59,59,0)", (user_id,))
            entries = {item["user_id"]: item for item in credits.list_transactions()}
            self.assertEqual(entries[1]["display_name"], "用户#1")
            self.assertEqual(entries[1]["email"], "")
            self.assertEqual(entries[1]["phone"], "")
            self.assertEqual(entries[2]["display_name"], "用户#2")
            self.assertEqual(entries[2]["email"], "")
            self.assertNotIn("@phone.clipflow.invalid", str(entries))
            with credits._connect() as conn:
                self.assertEqual([row["name"] for row in conn.execute("PRAGMA table_info(users)")], ["id", "email"])

    def test_phone_hourly_send_cap_and_requester_cap_survive_restart(self):
        for _ in range(phone_auth.PHONE_HOURLY_LIMIT):
            self.request()
            self.advance(60)
        phone_auth.init_db()
        self.assert_http(429, self.request)
        self.advance(3600)
        self.assertTrue(self.request()["sent"])
        with patch.object(phone_auth, "REQUESTER_HOURLY_LIMIT", 2):
            self.request("13612345678", requester_key="same-client")
            self.request("13712345678", requester_key="same-client")
            self.assert_http(429, self.request, "13512345678", requester_key="same-client")
            self.assertTrue(self.request("13512345678", requester_key="different-client")["sent"])


if __name__ == "__main__":
    unittest.main()
