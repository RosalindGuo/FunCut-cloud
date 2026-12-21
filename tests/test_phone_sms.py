"""Isolated remote-SMS challenge state machine; no SMS or network is sent.

Phone fixtures are generated synthetic values, never the user's test number.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
import shutil
import sqlite3
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from app import auth, credits, payments, phone_auth, sms_client


class PhoneSMSTests(unittest.TestCase):
    @staticmethod
    def phone(index=0):
        return f"139{index:08d}"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[1] / ".test-tmp" / "phone-sms"
        self.root = self.base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.root / "clipflow.db"
        self.stack.enter_context(patch.object(auth.settings, "storage_dir", str(self.root)))
        self.stack.enter_context(patch.object(auth, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits, "DB_PATH", self.db))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        self.configured = self.stack.enter_context(patch.object(sms_client, "configured", return_value=True))
        self.send = self.stack.enter_context(patch.object(sms_client, "send_code", return_value=None))
        self.verify = self.stack.enter_context(patch.object(sms_client, "verify_code", return_value=None))
        self.http = self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No real network in SMS tests")))
        phone_auth.init_db()
        payments.init_db()
        with auth._connect() as conn:
            conn.execute("CREATE TABLE write_probe(value INTEGER)")

    def cleanup(self):
        target = self.root.resolve()
        if target.parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated SMS tests")
        shutil.rmtree(target)

    def rows(self, sql, args=()):
        with auth._connect() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def challenge(self, phone=None):
        return self.rows("SELECT * FROM phone_sms_challenges WHERE phone=?", ("+86" + (phone or self.phone()),))[0]

    def request(self, phone=None, purpose="login", user_id=None, requester_key="isolated-client"):
        return phone_auth.request_code(phone or self.phone(), purpose, user_id, requester_key=requester_key)

    def login(self, code="654321", phone=None):
        return phone_auth.verify_login(phone or self.phone(), code)

    def seed(self, email="legacy@example.test", status="active", phone=None, role="user"):
        with auth._connect() as conn:
            user_id = conn.execute("INSERT INTO users(email,password_hash,status,phone,role) VALUES (?,?,?,?,?)",
                                   (email, 'phone_only$disabled', status, phone, role)).lastrowid
        return auth.CurrentUser(int(user_id), email, role, status, phone)

    def assert_http(self, status, method, *args, **kwargs):
        with self.assertRaises(HTTPException) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.status_code, status, caught.exception.detail)
        return caught.exception

    def external_write(self):
        # A second short-timeout connection proves no writer is held by the
        # calling thread during a mocked network operation.
        with closing(sqlite3.connect(self.db, timeout=.05)) as conn, conn:
            conn.execute("INSERT INTO write_probe VALUES (1)")

    def test_real_send_reserves_metadata_without_storing_a_remote_code(self):
        self.assertEqual(self.request(), {"sent": True, "retry_after": 60, "expires_in": 300})
        self.send.assert_called_once_with("+86" + self.phone())
        row = self.challenge()
        self.assertEqual((row["state"], row["purpose"], row["user_id"], row["attempts"]), ("ready", "login", 0, 0))
        self.assertEqual(row["expires_at"] - row["sent_at"], 300)
        self.assertFalse(any("code" in key or "hash" in key or "salt" in key for key in row))
        self.assertEqual(self.rows("SELECT * FROM phone_otp_codes"), [])
        self.assertEqual(self.rows("SELECT * FROM phone_otp_sends"), [])

    def test_unconfigured_provider_fails_without_mock_fallback(self):
        self.configured.return_value = False
        self.assert_http(503, self.request)
        self.assert_http(503, self.login)
        self.send.assert_not_called()
        self.verify.assert_not_called()
        self.assertEqual(self.rows("SELECT * FROM phone_sms_challenges"), [])
        self.assertEqual(self.rows("SELECT * FROM phone_otp_codes"), [])

    def test_local_mock_and_remote_challenges_are_separate(self):
        mock = phone_auth.request_code(self.phone(), local_test=True)
        self.send.assert_not_called()
        self.assert_http(400, self.login, mock["test_code"])
        self.verify.assert_not_called()
        self.request()
        different = "000000" if mock["test_code"] != "000000" else "111111"
        self.assert_http(400, phone_auth.verify_login, self.phone(), different, local_test=True)
        result = self.login()
        self.assertTrue(result["pending"])
        self.assertEqual(self.challenge()["state"], "consumed")
        self.assert_http(400, self.login)
        self.verify.assert_called_once()

    def test_remote_initialization_keeps_old_mock_schema_checks_and_rows_unchanged(self):
        phone_auth.request_code(self.phone(), local_test=True)
        tables = ("phone_otp_codes", "phone_otp_sends")
        schema = self.rows("SELECT name,sql FROM sqlite_master WHERE name IN (?,?) ORDER BY name", tables)
        rows = {table: self.rows(f"SELECT * FROM {table}") for table in tables}
        self.assertIn("mode = 'local_mock'", next(item["sql"] for item in schema if item["name"] == "phone_otp_codes"))
        self.request(self.phone(1))
        self.assertTrue(self.login(phone=self.phone(1))["pending"])
        phone_auth.init_db()
        self.assertEqual(self.rows("SELECT name,sql FROM sqlite_master WHERE name IN (?,?) ORDER BY name", tables), schema)
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in tables}, rows)

    def test_no_site_challenge_or_wrong_phone_purpose_user_can_trigger_remote_verify(self):
        first, second = self.seed(), self.seed("second@example.test")
        self.assert_http(400, self.login)
        self.request(purpose="bind", user_id=first.id)
        self.assert_http(400, self.login)
        self.assert_http(400, self.login, phone=self.phone(1))
        self.assert_http(400, phone_auth.bind_phone, second, self.phone(), "654321")
        self.verify.assert_not_called()
        self.assertEqual(self.challenge()["attempts"], 0)

    def test_success_creates_one_pending_user_without_session_or_credit(self):
        self.request()
        result = self.login()
        self.assertTrue(result["created"])
        self.assertEqual((result["user"]["status"], result["user"]["email"], result["user"]["role"]), ("pending", "", "user"))
        for table in ("sessions", "credit_accounts", "credit_transactions"):
            self.assertEqual(self.rows(f"SELECT * FROM {table}"), [])
        self.assert_http(400, self.login)
        self.assertEqual(len(self.rows("SELECT * FROM users")), 1)
        self.verify.assert_called_once_with("+86" + self.phone(), "654321")

    def test_approval_still_grants_once_and_real_login_retains_the_same_id(self):
        admin = self.seed("admin@example.test", role="admin")
        self.request()
        pending = self.login()["user"]
        self.assertTrue(auth.admin_review_user(pending["id"], "approve", admin)["trial_granted"])
        self.assertFalse(auth.admin_review_user(pending["id"], "approve", admin)["trial_granted"])
        self.clock.return_value += 60
        self.request()
        active = self.login()
        self.assertEqual((active.id, active.status), (pending["id"], "active"))
        self.assertEqual(self.rows("SELECT balance FROM credit_accounts WHERE user_id=?", (active.id,)), [{"balance": 30}])
        self.assertEqual(len(self.rows("SELECT * FROM credit_transactions WHERE user_id=?", (active.id,))), 1)

    def test_send_and_verify_release_the_sqlite_writer_before_network(self):
        self.send.side_effect = lambda phone: self.external_write()
        self.request()
        self.verify.side_effect = lambda phone, code: self.external_write()
        self.assertTrue(self.login()["pending"])
        self.assertEqual(len(self.rows("SELECT * FROM write_probe")), 2)

    def test_concurrent_verify_is_exclusive_and_consumes_only_once(self):
        self.request()
        started, release = Event(), Event()
        self.verify.side_effect = lambda *args: (started.set(), release.wait(3))
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.login)
            try:
                self.assertTrue(started.wait(2))
                self.assert_http(409, self.login)
                self.assertEqual(self.verify.call_count, 1)
            finally:
                release.set()
            self.assertTrue(future.result(timeout=3)["pending"])
        self.assertEqual(len(self.rows("SELECT * FROM users")), 1)
        self.assertEqual(self.challenge()["state"], "consumed")

    def test_send_reservation_blocks_other_purpose_and_verification_inflight(self):
        user = self.seed()
        started, release = Event(), Event()
        self.send.side_effect = lambda phone: (started.set(), release.wait(3))
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(2))
                self.assert_http(409, self.request, purpose="bind", user_id=user.id)
                self.assert_http(409, self.login)
                self.verify.assert_not_called()
                self.assertEqual(len(self.rows("SELECT * FROM phone_sms_sends")), 1)
            finally:
                release.set()
            self.assertTrue(future.result(timeout=3)["sent"])

    def test_verify_inflight_blocks_resend_even_after_cooldown(self):
        self.request()
        started, release = Event(), Event()
        self.verify.side_effect = lambda *args: (started.set(), release.wait(3))
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.login)
            try:
                self.assertTrue(started.wait(2))
                self.clock.return_value += 60
                self.assert_http(409, self.request)
                self.assertEqual(self.send.call_count, 1)
            finally:
                release.set()
            self.assertTrue(future.result(timeout=3)["pending"])

    def test_wrong_code_attempts_commit_and_fifth_locks_the_challenge(self):
        self.request()
        self.verify.side_effect = sms_client.SMSCodeRejected()
        for attempt in range(1, 6):
            self.assert_http(429 if attempt == 5 else 400, self.login)
            self.assertEqual(self.challenge()["attempts"], attempt)
        self.assertEqual(self.challenge()["state"], "locked")
        self.assert_http(429, self.login)
        self.assertEqual(self.verify.call_count, 5)

    def test_provider_expired_code_is_terminal(self):
        self.request()
        self.verify.side_effect = sms_client.SMSCodeRejected(code_expired=True)
        self.assert_http(400, self.login)
        self.assertEqual((self.challenge()["state"], self.challenge()["attempts"]), ("expired", 1))
        self.assert_http(400, self.login)
        self.verify.assert_called_once()

    def test_malformed_codes_use_local_attempt_budget_without_network(self):
        self.request()
        for index, code in enumerate((None, "", "abc123", "１２３４５６", "1234567"), 1):
            self.assert_http(429 if index == 5 else 400, self.login, code)
            self.assertEqual(self.challenge()["attempts"], index)
        self.verify.assert_not_called()
        self.assertEqual(self.challenge()["state"], "locked")

    def test_local_expiry_and_expiry_during_success_are_not_login_proofs(self):
        self.request()
        self.clock.return_value += 300
        self.assert_http(400, self.login)
        self.verify.assert_not_called()
        self.assertEqual(self.challenge()["state"], "expired")
        self.request()
        self.verify.side_effect = lambda *args: setattr(self.clock, "return_value", self.clock.return_value + 300)
        self.assert_http(400, self.login)
        self.assertEqual(self.challenge()["state"], "consumed")
        self.assertEqual(self.rows("SELECT * FROM users"), [])

    def test_unknown_verify_failures_are_uncertain_and_never_replayed(self):
        for index, failure in enumerate((HTTPException(503, "unavailable"), HTTPException(429, "limited"),
                                         HTTPException(400, "unclassified response"), RuntimeError("raw provider failure"))):
            with self.subTest(failure=type(failure).__name__, index=index):
                phone = self.phone(index)
                self.request(phone)
                self.verify.side_effect = failure
                self.assert_http(failure.status_code if isinstance(failure, HTTPException) else 503, self.login, phone=phone)
                self.assertEqual((self.challenge(phone)["state"], self.challenge(phone)["attempts"]), ("uncertain", 1))
                calls = self.verify.call_count
                self.assert_http(400, self.login, phone=phone)
                self.assertEqual(self.verify.call_count, calls)
        self.assertEqual(self.rows("SELECT * FROM users"), [])

    def test_failed_send_keeps_reservation_and_does_not_enable_verification(self):
        self.send.side_effect = HTTPException(503, "unavailable")
        self.assert_http(503, self.request)
        self.assertEqual(self.challenge()["state"], "uncertain")
        self.assert_http(400, self.login)
        self.assert_http(429, self.request)
        self.assertEqual(len(self.rows("SELECT * FROM phone_sms_sends")), 1)
        self.send.assert_called_once()
        self.verify.assert_not_called()

    def test_latest_site_send_replaces_scope_instead_of_accepting_an_older_purpose(self):
        user = self.seed()
        self.request()
        self.clock.return_value += 60
        self.request(purpose="bind", user_id=user.id)
        self.assert_http(400, self.login)
        self.verify.assert_not_called()
        bound = phone_auth.bind_phone(user, self.phone(), "654321")
        self.assertEqual(bound.id, user.id)
        self.assertEqual(bound.phone, "+86" + self.phone())

    def test_phone_daily_cap_is_natural_day_and_midnight_does_not_bypass_cooldown(self):
        start = phone_auth._sms_day_start(int(self.clock.return_value))
        self.clock.return_value = start + 86400 - 700
        for _ in range(10):
            self.request()
            self.clock.return_value += 60
        self.assert_http(429, self.request)
        self.clock.return_value += 101
        self.assertTrue(self.request()["sent"])
        self.assertEqual(self.send.call_count, 11)
        other = self.phone(1)
        self.clock.return_value = phone_auth._sms_day_start(int(self.clock.return_value)) + 86400 - 30
        self.request(other)
        self.clock.return_value += 31
        self.assert_http(429, self.request, other)
        self.clock.return_value += 29
        self.assertTrue(self.request(other)["sent"])

    def test_requester_limit_is_reserved_before_the_first_network_call_finishes(self):
        started, release = Event(), Event()
        self.send.side_effect = lambda phone: (started.set(), release.wait(3))
        with patch.object(phone_auth, "REQUESTER_HOURLY_LIMIT", 1), ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.request)
            try:
                self.assertTrue(started.wait(2))
                self.assert_http(429, self.request, self.phone(1))
                self.assertEqual(self.send.call_count, 1)
            finally:
                release.set()
            self.assertTrue(future.result(timeout=3)["sent"])

    def test_disabled_and_conflicting_accounts_are_rejected_before_remote_verification(self):
        user = self.seed(phone="+86" + self.phone())
        self.request()
        with auth._connect() as conn:
            conn.execute("UPDATE users SET status='disabled' WHERE id=?", (user.id,))
        self.assert_http(401, self.login)
        self.verify.assert_not_called()
        binder = self.seed("binder@example.test")
        self.request(self.phone(1), "bind", binder.id)
        with auth._connect() as conn:
            conn.execute("UPDATE users SET phone=? WHERE id=?", ("+86" + self.phone(1), user.id))
        self.assert_http(409, phone_auth.bind_phone, binder, self.phone(1), "654321")
        self.verify.assert_not_called()

    def test_user_status_is_rechecked_after_provider_success_and_proof_is_consumed(self):
        user = self.seed(phone="+86" + self.phone())
        self.request()
        def disable(*args):
            with auth._connect() as conn:
                conn.execute("UPDATE users SET status='disabled' WHERE id=?", (user.id,))
        self.verify.side_effect = disable
        self.assert_http(401, self.login)
        self.assertEqual(self.challenge()["state"], "consumed")
        self.assert_http(400, self.login)
        self.verify.assert_called_once()

    def test_binding_collision_after_provider_success_does_not_merge_or_change_ids(self):
        binder, other = self.seed(), self.seed("other@example.test")
        self.request(purpose="bind", user_id=binder.id)
        def claim_elsewhere(*args):
            with auth._connect() as conn:
                conn.execute("UPDATE users SET phone=? WHERE id=?", ("+86" + self.phone(), other.id))
        self.verify.side_effect = claim_elsewhere
        self.assert_http(409, phone_auth.bind_phone, binder, self.phone(), "654321")
        self.assertEqual(self.challenge()["state"], "consumed")
        self.assertEqual(self.rows("SELECT phone FROM users WHERE id=?", (binder.id,)), [{"phone": None}])
        self.assertEqual(len(self.rows("SELECT * FROM users")), 2)

    def test_stale_success_cannot_finalize_a_newer_operation(self):
        self.request()
        def replace(*args):
            with auth._connect() as conn:
                conn.execute("UPDATE phone_sms_challenges SET operation_id='newer-operation',state='ready',operation='' WHERE phone=?", ("+86" + self.phone(),))
        self.verify.side_effect = replace
        self.assert_http(409, self.login)
        self.assertEqual((self.challenge()["operation_id"], self.challenge()["state"]), ("newer-operation", "ready"))
        self.assertEqual(self.rows("SELECT * FROM users"), [])

    def test_stale_send_response_cannot_mark_a_replacement_challenge_ready(self):
        def replace(*args):
            with auth._connect() as conn:
                conn.execute("UPDATE phone_sms_challenges SET operation_id='newer-operation',state='uncertain',operation='' WHERE phone=?", ("+86" + self.phone(),))
        self.send.side_effect = replace
        self.assert_http(409, self.request)
        self.assertEqual((self.challenge()["operation_id"], self.challenge()["state"]), ("newer-operation", "uncertain"))

    def test_local_failure_after_remote_success_remains_nonreusable(self):
        self.request()
        with auth._connect() as conn:
            conn.execute("CREATE TRIGGER fail_sms_user BEFORE INSERT ON users BEGIN SELECT RAISE(ABORT,'isolated insert failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.login()
        self.assertEqual(self.challenge()["state"], "uncertain")
        self.assertEqual(self.rows("SELECT * FROM users"), [])
        self.assert_http(400, self.login)
        self.verify.assert_called_once()

    def test_verified_binding_preserves_legacy_assets_and_status(self):
        user = self.seed()
        credits.ensure_account(user.id)
        with auth._connect() as conn:
            conn.execute("UPDATE credit_accounts SET balance=91,frozen=7,trial_granted_at='old-grant' WHERE user_id=?", (user.id,))
            conn.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES ('existing-session',?,?)", (user.id, int(self.clock.return_value) + 3600))
            conn.execute("INSERT INTO job_owners(job_id,user_id) VALUES ('historic-job',?)", (user.id,))
            conn.execute("INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after) VALUES (?,'recharge',98,91,7)", (user.id,))
            conn.execute("INSERT INTO payment_orders(out_trade_no,user_id,plan_id,plan_name,amount_fen,credits,appid,mchid,status,created_at,expires_at,updated_at) VALUES ('historic-payment',?,'old-plan','historic',590,59,'fake-app','fake-merchant','PAID','old-created','old-expires','old-updated')", (user.id,))
        tables = ("sessions", "job_owners", "credit_accounts", "credit_transactions", "payment_orders")
        before = {table: self.rows(f"SELECT * FROM {table}") for table in tables}
        old_user = self.rows("SELECT * FROM users WHERE id=?", (user.id,))[0]
        self.request(purpose="bind", user_id=user.id)
        bound = phone_auth.bind_phone(user, self.phone(), "654321")
        self.assertEqual((bound.id, bound.email, bound.status), (user.id, user.email, user.status))
        self.assertEqual(self.rows("SELECT * FROM users WHERE id=?", (user.id,)), [{**old_user, "phone": "+86" + self.phone()}])
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in tables}, before)
        self.assertEqual(auth.get_current_user("existing-session").id, user.id)
        self.http.assert_not_called()


if __name__ == "__main__":
    unittest.main()
