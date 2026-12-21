"""Isolated SQLite payment delivery, races, ownership and quote snapshots."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from app import auth, credits, payments
from app.wechatpay import WeChatPayGatewayError


class OfflineGateway:
    def __init__(self, config):
        self.config = config
        self.orders = {}
        self.creates = 0
        self.queries = 0
        self.closes = 0
        self.fail_create_once = False
        self.lock = threading.Lock()

    def create_native_order(self, order_no, description, total_fen, expires_at):
        with self.lock:
            self.creates += 1
            self.orders.setdefault(order_no, {
                "appid": self.config.appid, "mchid": self.config.mchid,
                "out_trade_no": order_no, "trade_type": "NATIVE", "trade_state": "NOTPAY",
                "amount": {"total": total_fen, "currency": "CNY"},
            })
            if self.fail_create_once:
                self.fail_create_once = False
                raise WeChatPayGatewayError("NETWORK_ERROR")
        return {"code_url": "weixin://wxpay/bizpayurl?pr=" + order_no}

    def query_order(self, order_no):
        with self.lock:
            self.queries += 1
            if order_no not in self.orders:
                raise WeChatPayGatewayError("ORDER_NOT_EXIST", 404)
            return deepcopy(self.orders[order_no])

    def close_order(self, order_no):
        with self.lock:
            self.closes += 1
            if self.orders[order_no]["trade_state"] == "SUCCESS":
                raise WeChatPayGatewayError("ORDERPAID", 400)
            self.orders[order_no]["trade_state"] = "CLOSED"

    def parse_notification(self, raw, headers):
        # Envelope cryptography is exercised with real keys in the protocol test.
        return json.loads(raw)

    def pay(self, order_no, transaction_id=None):
        with self.lock:
            row = self.orders[order_no]
            row.update(trade_state="SUCCESS", transaction_id=transaction_id or "TEST" + order_no,
                       success_time=payments._iso())
            return deepcopy(row)


class PaymentLedgerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[2] / "audit" / "wechat-pay-local" / "ledger-tests"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.db = self.folder / "isolated.db"
        self.stack.enter_context(patch.object(auth, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits, "DB_PATH", self.db))
        self.stack.enter_context(patch.object(credits.settings, "storage_dir", str(self.folder)))
        self.config = SimpleNamespace(enabled=True, appid="wx0123456789abcdef", mchid="1234567890", payment_window_minutes=120)
        self.stack.enter_context(patch.object(payments.settings, "wechatpay", self.config, create=True))
        self.gateway = OfflineGateway(self.config)
        self.client_type = self.stack.enter_context(patch.object(payments, "WeChatPayClient", return_value=self.gateway))
        auth.init_db()
        payments.init_db()
        with payments._connect() as conn:
            conn.executemany("INSERT INTO users(id,email,password_hash,status) VALUES (?,?,?,?)",
                             [(1,"owner@example.test","unused","active"), (2,"other@example.test","unused","active"),
                              (3,"pending@example.test","unused","pending")])

    def cleanup(self):
        if self.folder.resolve().parent != self.base.resolve():
            raise AssertionError("isolated cleanup path required")
        shutil.rmtree(self.folder)

    def count(self, table, where="1", args=()):
        with payments._connect() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]

    def balance(self):
        with payments._connect() as conn:
            row = conn.execute("SELECT balance,frozen FROM credit_accounts WHERE user_id=1").fetchone()
            return (row["balance"], row["frozen"]) if row else (0,0)

    def notify(self, transaction):
        return payments.handle_notification(json.dumps(transaction).encode(), {})

    def test_server_snapshot_and_same_plan_order_reuse(self):
        order = payments.create_native_order(1,"topup_59")
        self.assertEqual((order["amount_fen"],order["credits"]), (590,59))
        same = payments.create_native_order(1,"topup_59")
        self.assertEqual(order["order_no"],same["order_no"])
        self.assertEqual(self.gateway.creates,1)
        self.assertEqual(self.count("credit_transactions"),0)
        old = deepcopy(credits.RECHARGE_PLANS)
        replacement = deepcopy(old)
        replacement[0]["credits"] = 9999
        replacement[0]["price_yuan"] = 99.99
        with patch.object(credits,"RECHARGE_PLANS",replacement):
            self.notify(self.gateway.pay(order["order_no"]))
        self.assertEqual(self.balance(),(59,0))

    def test_replay_callback_and_query_race_grants_once(self):
        order = payments.create_native_order(1,"month")
        transaction = self.gateway.pay(order["order_no"])
        operations = [lambda: self.notify(transaction)] * 12 + [lambda: payments.get_order(1,order["order_no"],True)] * 4
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda fn: fn(), operations))
        self.assertTrue(all(result["paid"] and result["credited"] for result in results))
        self.assertEqual(self.balance(),(360,0))
        self.assertEqual(self.count("credit_transactions", "type='payment_topup'"),1)

    def test_price_identity_currency_and_native_checks_are_strict(self):
        order = payments.create_native_order(1,"topup_59")
        original = self.gateway.pay(order["order_no"])
        mutations = [("appid","wx9999999999999999"),("mchid","9999999999"),("trade_type","JSAPI"),
                     ("transaction_id",""),("success_time","not-a-time")]
        for key,value in mutations:
            transaction = deepcopy(original)
            transaction[key] = value
            with self.subTest(key=key):
                with self.assertRaises(payments.PaymentError):
                    self.notify(transaction)
        for amount in ({"total":591,"currency":"CNY"},{"total":590.0,"currency":"CNY"},
                       {"total":True,"currency":"CNY"},{"total":590,"currency":"USD"}, {"total":590}):
            transaction = deepcopy(original)
            transaction["amount"] = amount
            with self.subTest(amount=amount):
                with self.assertRaises(payments.PaymentError):
                    self.notify(transaction)
        self.assertEqual(self.balance(),(0,0))
        self.assertEqual(self.count("credit_transactions"),0)

    def test_transaction_id_cannot_credit_another_order_or_replace_paid_id(self):
        first = payments.create_native_order(1,"topup_59")
        self.notify(self.gateway.pay(first["order_no"],"TEST-SAME-TRANSACTION"))
        second = payments.create_native_order(1,"topup_299")
        with self.assertRaises(payments.PaymentError):
            self.notify(self.gateway.pay(second["order_no"],"TEST-SAME-TRANSACTION"))
        with self.assertRaises(payments.PaymentError):
            self.notify(self.gateway.pay(first["order_no"],"TEST-DIFFERENT-TRANSACTION"))
        self.assertEqual(self.balance(),(59,0))

    def test_starter_parallel_creation_and_successful_purchase_limit(self):
        def create():
            try:
                return payments.create_native_order(1,"starter")
            except payments.PaymentError as exc:
                self.assertEqual(exc.status_code,409)
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            orders = list(pool.map(lambda _: create(),range(16)))
        order_numbers = {order["order_no"] for order in orders if order}
        self.assertEqual(len(order_numbers),1)
        self.assertEqual(self.count("payment_orders"),1)
        order_no = order_numbers.pop()
        self.notify(self.gateway.pay(order_no))
        with self.assertRaises(payments.PaymentError) as caught:
            payments.create_native_order(1,"starter")
        self.assertEqual(caught.exception.status_code,409)
        self.assertEqual(self.balance(),(150,0))

    def test_expired_order_must_be_closed_before_replacement(self):
        first = payments.create_native_order(1,"starter")
        with payments._connect() as conn:
            conn.execute("UPDATE payment_orders SET expires_at=? WHERE out_trade_no=?",
                         (payments._iso(payments._now()-timedelta(seconds=1)),first["order_no"]))
        second = payments.create_native_order(1,"starter")
        self.assertNotEqual(first["order_no"],second["order_no"])
        self.assertEqual(self.gateway.closes,1)
        self.assertEqual(payments.get_order(1,first["order_no"])["status"],"CLOSED")

    def test_uncertain_creation_retries_same_order_number(self):
        self.gateway.fail_create_once = True
        with self.assertRaises(payments.PaymentError):
            payments.create_native_order(1,"topup_59")
        order = payments.create_native_order(1,"topup_59")
        self.assertEqual(self.count("payment_orders"),1)
        self.assertEqual(self.gateway.creates,2)
        self.assertEqual(order["status"],"NOTPAY")

    def test_local_get_does_not_query_and_refresh_compensates_once(self):
        order = payments.create_native_order(1,"season")
        self.gateway.pay(order["order_no"])
        self.assertFalse(payments.get_order(1,order["order_no"])["paid"])
        self.assertEqual(self.gateway.queries,0)
        result = payments.get_order(1,order["order_no"],True)
        self.assertTrue(result["paid"])
        self.assertEqual(self.balance(),(880,0))
        payments.get_order(1,order["order_no"],True)
        self.assertEqual(self.gateway.queries,1)

    def test_pending_disabled_users_and_foreign_owner_cannot_create_or_view(self):
        for user_id in (3,999):
            with self.assertRaises(payments.PaymentError):
                payments.create_native_order(user_id,"topup_59")
        order = payments.create_native_order(1,"topup_59")
        with self.assertRaises(payments.PaymentError) as caught:
            payments.get_order(2,order["order_no"],True)
        self.assertEqual(caught.exception.status_code,404)
        self.assertEqual(self.gateway.queries,0)
        with payments._connect() as conn:
            conn.execute("UPDATE users SET status='disabled' WHERE id=1")
        self.notify(self.gateway.pay(order["order_no"]))
        self.assertEqual(self.balance(),(59,0))

    def test_payment_switch_blocks_new_orders_but_delivers_existing_money(self):
        order = payments.create_native_order(1,"topup_59")
        self.config.enabled = False
        self.client_type.reset_mock()
        with self.assertRaises(payments.PaymentError):
            payments.create_native_order(1,"topup_299")
        self.client_type.assert_not_called()
        self.assertFalse(payments.payment_capabilities()["enabled"])
        self.notify(self.gateway.pay(order["order_no"]))
        self.assertEqual(self.balance(),(59,0))

    def test_late_success_after_local_terminal_state_is_delivered_no_downgrade(self):
        order = payments.create_native_order(1,"topup_59")
        with payments._connect() as conn:
            conn.execute("UPDATE payment_orders SET status='CLOSED' WHERE out_trade_no=?",(order["order_no"],))
        transaction = self.gateway.pay(order["order_no"])
        self.notify(transaction)
        transaction["trade_state"] = "CLOSED"
        payments._apply_transaction(transaction)
        self.assertEqual(payments.get_order(1,order["order_no"])["status"],"SUCCESS")
        self.assertEqual(self.balance(),(59,0))

    def test_credit_delivery_rolls_back_atomically_if_ledger_insert_fails(self):
        order = payments.create_native_order(1,"topup_59")
        with payments._connect() as conn:
            conn.execute("""CREATE TRIGGER isolated_reject_ledger BEFORE INSERT ON credit_transactions
                WHEN NEW.type='payment_topup' BEGIN SELECT RAISE(ABORT,'offline failure'); END""")
        transaction = self.gateway.pay(order["order_no"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.notify(transaction)
        self.assertEqual(self.balance(),(0,0))
        self.assertFalse(payments.get_order(1,order["order_no"])["paid"])
        with payments._connect() as conn:
            conn.execute("DROP TRIGGER isolated_reject_ledger")
        self.notify(transaction)
        self.assertEqual(self.balance(),(59,0))

    def test_parallel_payment_job_freeze_refund_and_admin_adjust_preserve_balance(self):
        admin = auth.CurrentUser(2,"other@example.test",role="admin")
        credits.admin_adjust(1,1000,"isolated opening balance",admin)
        for index in range(10):
            credits.reserve_for_job(1,f"old-job-{index}",{"amount":5})
        order = payments.create_native_order(1,"topup_999")
        transaction = self.gateway.pay(order["order_no"])
        operations = [lambda: self.notify(transaction) for _ in range(10)]
        operations += [lambda i=i: credits.reserve_for_job(1,f"new-job-{i}",{"amount":5}) for i in range(20)]
        operations += [lambda i=i: credits.settle_job(f"old-job-{i}",False) for i in range(10)]
        operations += [lambda: credits.admin_adjust(1,3,"isolated concurrent adjustment",admin) for _ in range(20)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda fn: fn(),operations))
        self.assertEqual(self.balance(),(1959,100))
        self.assertEqual(self.count("credit_transactions", "type='payment_topup'"),1)
        with payments._connect() as conn:
            ledger_sum = conn.execute("SELECT SUM(amount) FROM credit_transactions WHERE user_id=1").fetchone()[0]
        self.assertEqual(ledger_sum,1959)

    def test_parallel_trial_grant_and_payment_does_not_overwrite_balance(self):
        order = payments.create_native_order(1,"topup_999")
        transaction = self.gateway.pay(order["order_no"])
        operations = [lambda: self.notify(transaction)] * 8 + [lambda: credits.ensure_account(1,grant_trial=True)] * 8
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda fn: fn(),operations))
        self.assertEqual(self.balance(),(1029,0))
        self.assertEqual(self.count("credit_transactions","type='trial_grant'"),1)


if __name__ == "__main__":
    unittest.main()
