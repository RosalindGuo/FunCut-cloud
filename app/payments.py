"""Native payment orders and exactly-once credit delivery in one SQLite ledger."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import secrets
import sqlite3
import time

from . import credits
from .config import settings
from .wechatpay import (WeChatPayClient, WeChatPayConfigurationError, WeChatPayError,
                        WeChatPayGatewayError, WeChatPayVerificationError)


class PaymentError(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


@contextmanager
def _connect(immediate=False):
    # Resolve on every call so isolated tests and the credit ledger share one DB.
    credits.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(credits.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    credits.init_db()
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS payment_orders (
                out_trade_no TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                plan_id TEXT NOT NULL,
                plan_name TEXT NOT NULL,
                amount_fen INTEGER NOT NULL CHECK (amount_fen > 0),
                credits INTEGER NOT NULL CHECK (credits > 0),
                currency TEXT NOT NULL DEFAULT 'CNY',
                appid TEXT NOT NULL,
                mchid TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'CREATING',
                code_url TEXT NOT NULL DEFAULT '',
                transaction_id TEXT UNIQUE,
                credit_transaction_id INTEGER UNIQUE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                paid_at TEXT,
                updated_at TEXT NOT NULL,
                lease_until INTEGER NOT NULL DEFAULT 0,
                refresh_after INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_one_active_plan
                ON payment_orders(user_id, plan_id)
                WHERE status IN ('CREATING', 'PENDING', 'UNKNOWN');
            CREATE INDEX IF NOT EXISTS idx_payment_user_orders ON payment_orders(user_id, created_at);
        """)


def _now():
    return datetime.now(timezone.utc)


def _iso(value=None):
    return (value or _now()).isoformat(timespec="seconds")


def _expired(row):
    return datetime.fromisoformat(row["expires_at"]) <= _now()


def _require_user(conn, user_id):
    row = conn.execute("SELECT status FROM users WHERE id=?", (user_id,)).fetchone()
    if not row or row["status"] != "active":
        raise PaymentError(403, "请使用已审核通过的账号购买积分")


def _client(*, existing=False):
    config = getattr(settings, "wechatpay", None)
    if not config or (not config.enabled and not existing):
        raise PaymentError(503, "暂未开放支付")
    try:
        return WeChatPayClient(config, allow_disabled=existing)
    except WeChatPayConfigurationError:
        raise PaymentError(503, "暂未开放支付") from None


def payment_capabilities(user_id=None):
    try:
        _client()
    except PaymentError:
        return {"enabled": False, "reason": "暂未开放支付"}
    purchased = []
    if user_id is not None:
        with _connect() as conn:
            try:
                _require_user(conn, user_id)
            except PaymentError:
                return {"enabled": False, "reason": "账号审核通过后可购买积分"}
            purchased = [row[0] for row in conn.execute(
                "SELECT DISTINCT plan_id FROM payment_orders WHERE user_id=? AND status='PAID'", (user_id,))]
    return {"enabled": True, "reason": "", "purchased_plan_ids": purchased}


def _plan(plan_id):
    for plan in credits.RECHARGE_PLANS + credits.MEMBERSHIP_PLANS:
        if plan["id"] == plan_id:
            amount = Decimal(str(plan["price_yuan"])) * 100
            if amount != amount.to_integral_value() or amount <= 0 or type(plan["credits"]) is not int or plan["credits"] <= 0:
                raise PaymentError(503, "积分套餐暂不可用")
            return plan, int(amount)
    raise PaymentError(400, "积分套餐不存在")


def _public(row):
    paid = row["status"] == "PAID"
    status = "SUCCESS" if paid else ("NOTPAY" if row["status"] == "PENDING" else row["status"])
    if row["status"] in {"PENDING", "CREATING", "UNKNOWN"} and _expired(row):
        status = "EXPIRED"
    return {
        "order_no": row["out_trade_no"], "out_trade_no": row["out_trade_no"],
        "plan_id": row["plan_id"], "plan_name": row["plan_name"],
        "amount_fen": row["amount_fen"], "price_yuan": row["amount_fen"] / 100,
        "credits": row["credits"], "currency": row["currency"],
        "status": status, "trade_state": "SUCCESS" if paid else status,
        "code_url": row["code_url"] if status == "NOTPAY" else "",
        "created_at": row["created_at"], "expires_at": row["expires_at"],
        "paid_at": row["paid_at"], "paid": paid,
        "credited": paid and row["credit_transaction_id"] is not None,
    }


def _fetch(out_trade_no):
    with _connect() as conn:
        return conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=?", (out_trade_no,)).fetchone()


def _set_status(out_trade_no, status):
    with _connect(immediate=True) as conn:
        conn.execute("UPDATE payment_orders SET status=?, lease_until=0, updated_at=? WHERE out_trade_no=? AND status IN ('CREATING','PENDING','UNKNOWN')",
                     (status, _iso(), out_trade_no))


def _apply_transaction(transaction, expected_order_no=None):
    """Only called with an RSA-verified provider response or decrypted callback."""
    if not isinstance(transaction, dict):
        raise PaymentError(400, "支付订单内容无效")
    order_no = transaction.get("out_trade_no")
    if not isinstance(order_no, str) or (expected_order_no is not None and expected_order_no != order_no):
        raise PaymentError(400, "支付订单不匹配")
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=?", (order_no,)).fetchone()
        if not row:
            raise PaymentError(404, "支付订单不存在")
        if (transaction.get("appid") != row["appid"] or transaction.get("mchid") != row["mchid"]
                or transaction.get("trade_type") != "NATIVE"):
            raise PaymentError(400, "支付订单身份不匹配")
        amount = transaction.get("amount")
        if (not isinstance(amount, dict) or type(amount.get("total")) is not int
                or amount["total"] != row["amount_fen"] or amount.get("currency") != row["currency"]):
            raise PaymentError(400, "支付订单金额不匹配")
        state = transaction.get("trade_state")
        if state == "SUCCESS":
            transaction_id = transaction.get("transaction_id")
            paid_at = transaction.get("success_time")
            if not isinstance(transaction_id, str) or not transaction_id or len(transaction_id) > 64:
                raise PaymentError(400, "微信支付订单号无效")
            try:
                paid_time = datetime.fromisoformat(paid_at.replace("Z", "+00:00"))
                if paid_time.tzinfo is None:
                    raise ValueError("timezone required")
            except (AttributeError, TypeError, ValueError):
                raise PaymentError(400, "支付完成时间无效") from None
            if row["status"] == "PAID":
                if row["transaction_id"] != transaction_id:
                    raise PaymentError(409, "支付订单号不匹配")
                return _public(row)
            duplicate = conn.execute("SELECT out_trade_no FROM payment_orders WHERE transaction_id=?", (transaction_id,)).fetchone()
            if duplicate:
                raise PaymentError(409, "微信支付订单号已使用")
            # Do not recheck account status here: real money already paid must be
            # delivered even if the owner was disabled after creating the order.
            conn.execute("INSERT OR IGNORE INTO credit_accounts(user_id) VALUES (?)", (row["user_id"],))
            account = conn.execute("SELECT balance,frozen FROM credit_accounts WHERE user_id=?", (row["user_id"],)).fetchone()
            balance = account["balance"] + row["credits"]
            conn.execute("UPDATE credit_accounts SET balance=?,updated_at=? WHERE user_id=?",
                         (balance, credits._now(), row["user_id"]))
            ledger = conn.execute("""INSERT INTO credit_transactions
                (user_id,type,amount,balance_after,frozen_after,note) VALUES (?,'payment_topup',?,?,?,?)""",
                (row["user_id"], row["credits"], balance, account["frozen"], f"微信支付 · {row['plan_name']} · {order_no}"))
            conn.execute("""UPDATE payment_orders SET status='PAID',transaction_id=?,credit_transaction_id=?,
                paid_at=?,updated_at=?,lease_until=0 WHERE out_trade_no=?""",
                (transaction_id, ledger.lastrowid, paid_at, _iso(), order_no))
        elif row["status"] in {"CREATING", "PENDING", "UNKNOWN"}:
            mapping = {"NOTPAY": "PENDING", "USERPAYING": "PENDING", "CLOSED": "CLOSED",
                       "REVOKED": "CLOSED", "PAYERROR": "FAILED"}
            if state not in mapping:
                raise PaymentError(400, "支付订单状态无效")
            conn.execute("UPDATE payment_orders SET status=?,updated_at=?,lease_until=0 WHERE out_trade_no=?",
                         (mapping[state], _iso(), order_no))
        updated = conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=?", (order_no,)).fetchone()
        return _public(updated)


def _query(client, order_no):
    try:
        transaction = client.query_order(order_no)
        return _apply_transaction(transaction, expected_order_no=order_no)
    except WeChatPayGatewayError as exc:
        if exc.code == "ORDER_NOT_EXIST":
            return None
        raise PaymentError(502, "暂时无法确认支付状态，请稍后刷新") from None
    except WeChatPayError:
        raise PaymentError(502, "暂时无法确认支付状态，请稍后刷新") from None


def create_native_order(user_id, plan_id):
    client = _client()  # Disabled or incomplete config cannot create an order.
    plan, amount_fen = _plan(plan_id)
    now = _now()
    epoch = int(time.time())
    fresh = False
    with _connect(immediate=True) as conn:
        _require_user(conn, user_id)
        limit = plan.get("purchase_limit")
        if limit and conn.execute("SELECT COUNT(*) FROM payment_orders WHERE user_id=? AND plan_id=? AND status='PAID'",
                                  (user_id, plan_id)).fetchone()[0] >= limit:
            raise PaymentError(409, "该套餐每位用户限购一次，您已购买")
        row = conn.execute("SELECT * FROM payment_orders WHERE user_id=? AND plan_id=? AND status IN ('CREATING','PENDING','UNKNOWN')",
                           (user_id, plan_id)).fetchone()
        if row and row["code_url"] and not _expired(row):
            return _public(row)
        if row and row["lease_until"] > epoch:
            raise PaymentError(409, "订单正在处理，请稍后重试")
        if row:
            conn.execute("UPDATE payment_orders SET lease_until=? WHERE out_trade_no=?", (epoch + 45, row["out_trade_no"]))
        else:
            minutes = max(1, min(int(client.config.payment_window_minutes), 120))
            order_no = "FC" + now.strftime("%Y%m%d%H%M%S") + secrets.token_hex(8)
            conn.execute("""INSERT INTO payment_orders
                (out_trade_no,user_id,plan_id,plan_name,amount_fen,credits,appid,mchid,created_at,expires_at,updated_at,lease_until)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (order_no,user_id,plan_id,plan["name"],amount_fen,plan["credits"],client.config.appid,client.config.mchid,
                 _iso(now),_iso(now + timedelta(minutes=minutes)),_iso(now),epoch + 45))
            row = conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=?", (order_no,)).fetchone()
            fresh = True
    order_no = row["out_trade_no"]
    if not fresh:
        try:
            result = _query(client, order_no)
            if result and result["paid"]:
                return result
            if result and result["status"] in {"CLOSED", "FAILED"}:
                return create_native_order(user_id, plan_id)
            if _expired(row):
                if result is not None:
                    client.close_order(order_no)
                _set_status(order_no, "CLOSED")
                return create_native_order(user_id, plan_id)
        except (PaymentError, WeChatPayError):
            _set_status(order_no, "UNKNOWN")
            raise PaymentError(502, "暂时无法确认旧订单状态，请稍后重试") from None
    try:
        response = client.create_native_order(order_no, "剧赚赚 · " + row["plan_name"], row["amount_fen"], row["expires_at"])
        with _connect(immediate=True) as conn:
            conn.execute("""UPDATE payment_orders SET status='PENDING',code_url=?,updated_at=?,lease_until=0
                WHERE out_trade_no=? AND status IN ('CREATING','PENDING','UNKNOWN')""", (response["code_url"], _iso(), order_no))
    except WeChatPayError:
        _set_status(order_no, "UNKNOWN")
        raise PaymentError(502, "支付订单暂未确认，请稍后重试，不会重复创建收费订单") from None
    return _public(_fetch(order_no))


def get_order(user_id, out_trade_no, refresh=False):
    with _connect() as conn:
        _require_user(conn, user_id)
        row = conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=? AND user_id=?", (out_trade_no,user_id)).fetchone()
    if not row:
        raise PaymentError(404, "支付订单不存在")
    if not refresh or row["status"] == "PAID":
        return _public(row)
    client = _client(existing=True)
    epoch = int(time.time())
    with _connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM payment_orders WHERE out_trade_no=?", (out_trade_no,)).fetchone()
        if row["refresh_after"] > epoch or row["lease_until"] > epoch:
            return _public(row)
        conn.execute("UPDATE payment_orders SET refresh_after=? WHERE out_trade_no=?", (epoch + 5,out_trade_no))
    result = _query(client, out_trade_no)
    return result if result is not None else _public(_fetch(out_trade_no))


def handle_notification(raw_body, headers):
    client = _client(existing=True)
    if len(raw_body) > 1024 * 1024:
        raise PaymentError(400, "支付通知过大")
    try:
        transaction = client.parse_notification(raw_body, headers)
    except WeChatPayVerificationError:
        raise PaymentError(400, "支付通知验证失败") from None
    return _apply_transaction(transaction)
