"""Verified-phone activation invariants in isolated SQLite; no email auth or HTTP."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from app import auth, credits, phone_auth


class LocalRegistrationAuthTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.test_base = Path(__file__).resolve().parents[1] / ".test-tmp" / "local-registration-auth"
        self.root = self.test_base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup_test_data)
        database = self.root / "clipflow.db"
        self.stack.enter_context(patch.object(auth.settings, "storage_dir", str(self.root)))
        self.stack.enter_context(patch.object(auth, "DB_PATH", database))
        self.stack.enter_context(patch.object(credits, "DB_PATH", database))
        self.stack.enter_context(patch.dict(os.environ, {"FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED": "0"}))
        self.clock = self.stack.enter_context(patch.object(phone_auth.time, "time", return_value=2_000_000_000))
        self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("No external HTTP")))
        phone_auth.init_db()
        credits.init_db()
        self.counter = 0

    def cleanup_test_data(self):
        target = self.root.resolve()
        if target.parent != self.test_base.resolve():
            raise AssertionError("Refusing cleanup outside isolated registration fixtures")
        shutil.rmtree(target)

    def rows(self, sql, args=()):
        with auth._connect() as connection:
            return [dict(row) for row in connection.execute(sql, args)]

    def seed(self, status="pending", role="user"):
        self.counter += 1
        phone = "+861380001" + f"{self.counter:04d}"
        with auth._connect() as connection:
            user_id = connection.execute(
                "INSERT INTO users(email,password_hash,status,role,phone) VALUES (?,'phone_only$disabled',?,?,?)",
                (f"fixture-{self.counter}@phone.clipflow.invalid", status, role, phone),
            ).lastrowid
            row = connection.execute("SELECT id,email,role,status,phone FROM users WHERE id=?", (user_id,)).fetchone()
        return auth._user_from_row(row)

    def issued_code(self, user):
        return phone_auth.request_code(user.phone, local_test=True)["test_code"]

    def activate(self, user):
        return phone_auth.verify_login(user.phone, self.issued_code(user), local_test=True)

    def test_pending_activation_requires_a_fresh_valid_phone_proof(self):
        user = self.seed()
        self.issued_code(user)
        with self.assertRaises(HTTPException):
            phone_auth.verify_login(user.phone, "invalid", local_test=True)
        self.assertEqual(self.rows("SELECT status FROM users"), [{"status": "pending"}])
        self.assertEqual(self.rows("SELECT * FROM credit_accounts"), [])
        self.clock.return_value += 61
        active = self.activate(user)
        self.assertEqual((active.id, active.role, active.status), (user.id, "user", "active"))
        self.assertEqual(self.rows("SELECT balance,frozen FROM credit_accounts"), [{"balance": credits.TRIAL_CREDITS, "frozen": 0}])
        self.assertEqual(self.rows("SELECT * FROM sessions"), [])
        self.assertEqual(self.rows("SELECT * FROM user_reviews"), [])

    def test_repeated_and_concurrent_verification_grants_once(self):
        user = self.seed()
        code = self.issued_code(user)
        def verify(_):
            try:
                return phone_auth.verify_login(user.phone, code, local_test=True)
            except HTTPException:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(verify, range(6)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.clock.return_value += 61
        self.assertEqual(self.activate(user).id, user.id)
        self.assertEqual(len(self.rows("SELECT * FROM credit_transactions")), 1)
        self.assertEqual(self.rows("SELECT balance FROM credit_accounts"), [{"balance": credits.TRIAL_CREDITS}])

    def test_existing_active_accounts_are_not_backfilled(self):
        user = self.seed(status="active")
        tables = ("users", "credit_accounts", "credit_transactions", "sessions", "user_reviews", "job_owners")
        before = {table: self.rows(f"SELECT * FROM {table}") for table in tables}
        self.assertEqual(self.activate(user).status, "active")
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in tables}, before)

    def test_activation_preserves_assets_and_adds_only_ungranted_trial(self):
        user = self.seed()
        credits.ensure_account(user.id)
        with auth._connect() as connection:
            connection.execute("UPDATE credit_accounts SET balance=91,frozen=7 WHERE user_id=?", (user.id,))
            connection.execute("INSERT INTO credit_transactions(user_id,type,amount,balance_after,frozen_after,note) VALUES (?,'recharge',98,91,7,'historic')", (user.id,))
            connection.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES ('historic-session',?,2000003600)", (user.id,))
            connection.execute("INSERT INTO job_owners(job_id,user_id) VALUES ('historic-job',?)", (user.id,))
            connection.execute("INSERT INTO job_charges(job_id,user_id,amount,status) VALUES ('historic-job',?,7,'frozen')", (user.id,))
            connection.execute("CREATE TABLE payment_orders(out_trade_no TEXT PRIMARY KEY,user_id INTEGER,status TEXT,credits INTEGER)")
            connection.execute("INSERT INTO payment_orders VALUES ('historic-payment',?,'PAID',59)", (user.id,))
        immutable = ("sessions", "job_owners", "job_charges", "payment_orders", "user_reviews")
        assets = {table: self.rows(f"SELECT * FROM {table}") for table in immutable}
        old_user = self.rows("SELECT * FROM users")[0]
        old_ledger = self.rows("SELECT * FROM credit_transactions")
        self.activate(user)
        self.assertEqual({table: self.rows(f"SELECT * FROM {table}") for table in immutable}, assets)
        self.assertEqual(self.rows("SELECT * FROM users"), [{**old_user, "status": "active"}])
        self.assertEqual(self.rows("SELECT balance,frozen FROM credit_accounts"), [{"balance": 91 + credits.TRIAL_CREDITS, "frozen": 7}])
        self.assertEqual(self.rows("SELECT * FROM credit_transactions ORDER BY id")[:-1], old_ledger)
        self.assertEqual(auth.get_current_user("historic-session").id, user.id)

    def test_previously_granted_pending_account_has_no_second_grant(self):
        user = self.seed()
        credits.ensure_account(user.id)
        with auth._connect() as connection:
            connection.execute("UPDATE credit_accounts SET balance=79,frozen=3,trial_granted_at='historic' WHERE user_id=?", (user.id,))
        before = self.rows("SELECT * FROM credit_accounts")
        self.assertEqual(self.activate(user).status, "active")
        self.assertEqual(self.rows("SELECT * FROM credit_accounts"), before)
        self.assertEqual(self.rows("SELECT * FROM credit_transactions"), [])

    def test_ledger_failure_rolls_back_activation_and_first_grant(self):
        user = self.seed()
        code = self.issued_code(user)
        with auth._connect() as connection:
            connection.execute("CREATE TRIGGER fail_trial BEFORE INSERT ON credit_transactions BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            phone_auth.verify_login(user.phone, code, local_test=True)
        self.assertEqual(self.rows("SELECT status FROM users"), [{"status": "pending"}])
        self.assertEqual(self.rows("SELECT * FROM credit_accounts"), [])
        self.assertEqual(self.rows("SELECT * FROM credit_transactions"), [])

    def test_uses_existing_trial_configuration(self):
        user = self.seed()
        with patch.object(credits, "TRIAL_CREDITS", 47):
            self.activate(user)
        self.assertEqual(self.rows("SELECT balance FROM credit_accounts"), [{"balance": 47}])
        self.assertEqual(self.rows("SELECT amount FROM credit_transactions"), [{"amount": 47}])


if __name__ == "__main__":
    unittest.main()
