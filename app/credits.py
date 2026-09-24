"""Credit accounts, pricing, and ledger records for the cloud build."""
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

from fastapi import HTTPException

from .auth import CurrentUser
from .config import settings

DB_PATH = settings.storage_root / "clipflow.db"
TRIAL_CREDITS = 30

RECHARGE_PLANS = [
    {"id": "topup_59", "name": "体验直充", "price_yuan": 5.9, "credits": 59, "kind": "topup", "tag": "低门槛试用"},
    {"id": "topup_299", "name": "标准直充", "price_yuan": 29.9, "credits": 299, "kind": "topup", "tag": "日常使用"},
    {"id": "topup_599", "name": "进阶直充", "price_yuan": 59.9, "credits": 599, "kind": "topup", "tag": "高频使用"},
    {"id": "topup_999", "name": "团队直充", "price_yuan": 99.9, "credits": 999, "kind": "topup", "tag": "团队测试"},
]

MEMBERSHIP_PLANS = [
    {"id": "week", "name": "周卡", "price_yuan": 9.9, "credits": 110, "kind": "membership", "discount": "9.0折", "tag": "短期试用"},
    {"id": "month", "name": "月卡", "price_yuan": 19.9, "credits": 230, "kind": "membership", "discount": "约8.7折", "tag": "高频创作者常用", "featured": True},
    {"id": "season", "name": "季卡", "price_yuan": 49.9, "credits": 600, "kind": "membership", "discount": "约8.3折", "tag": "高频用户"},
]


@contextmanager
def _connect():
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_accounts (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0,
                frozen INTEGER NOT NULL DEFAULT 0,
                trial_granted_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                job_id TEXT,
                type TEXT NOT NULL,
                amount INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                frozen_after INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_charges (
                job_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _utc_text_to_beijing(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(value)
    return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def pricing_preview(options: dict) -> dict:
    mode = str(options.get("mode") or "beat")
    target_duration = float(options.get("target_duration") or 0)
    if mode == "narration":
        minutes = max(1, math.ceil(max(target_duration, 1) / 60))
        return {
            "amount": minutes * 10,
            "label": "短剧解说",
            "rule": "10积分/分钟，按目标成片时长向上取整",
            "units": minutes,
        }
    if mode == "plot":
        extra_minutes = max(0, math.ceil(max(target_duration - 120, 0) / 60))
        return {
            "amount": 5 + extra_minutes * 3,
            "label": "高光剧情混剪",
            "rule": "2分钟内5积分，超出部分3积分/分钟",
            "units": 1 + extra_minutes,
        }
    if mode == "concat":
        return {
            "amount": 5,
            "label": "剧集智能拼接",
            "rule": "内测阶段 5 积分/条",
            "units": 1,
        }
    return {
        "amount": 3,
        "label": "卡点混剪",
        "rule": "3积分/条",
        "units": 1,
    }


def ensure_account(user_id: int, grant_trial: bool = False) -> dict:
    with _connect() as conn:
        row = conn.execute(
            "SELECT user_id, balance, frozen, trial_granted_at FROM credit_accounts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            conn.execute("INSERT INTO credit_accounts (user_id) VALUES (?)", (user_id,))
            row = conn.execute(
                "SELECT user_id, balance, frozen, trial_granted_at FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        account = dict(row)
        if grant_trial and not account.get("trial_granted_at"):
            balance = int(account["balance"]) + TRIAL_CREDITS
            now = _now()
            conn.execute(
                """
                UPDATE credit_accounts
                SET balance = ?, trial_granted_at = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (balance, now, now, user_id),
            )
            conn.execute(
                """
                INSERT INTO credit_transactions
                (user_id, type, amount, balance_after, frozen_after, note)
                VALUES (?, 'trial_grant', ?, ?, ?, ?)
                """,
                (user_id, TRIAL_CREDITS, balance, int(account["frozen"]), "新用户注册赠送"),
            )
            account["balance"] = balance
            account["trial_granted_at"] = now
        account["trial_granted_at_beijing"] = _utc_text_to_beijing(account.get("trial_granted_at"))
        return account


def account_payload(user: CurrentUser) -> dict:
    account = ensure_account(user.id)
    return {
        "user_id": user.id,
        "balance": int(account["balance"]),
        "frozen": int(account["frozen"]),
        "trial_granted": bool(account.get("trial_granted_at")),
        "trial_granted_at": account.get("trial_granted_at_beijing", ""),
    }


def reserve_for_job(user_id: int, job_id: str, preview: dict) -> None:
    amount = int(preview["amount"])
    if amount <= 0:
        return
    with _connect() as conn:
        row = conn.execute(
            "SELECT balance, frozen FROM credit_accounts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            conn.execute("INSERT INTO credit_accounts (user_id) VALUES (?)", (user_id,))
            row = conn.execute(
                "SELECT balance, frozen FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        balance = int(row["balance"])
        frozen = int(row["frozen"])
        if balance < amount:
            raise HTTPException(402, f"积分不足，本次预计消耗 {amount} 积分，当前可用 {balance} 积分")
        next_balance = balance - amount
        next_frozen = frozen + amount
        now = _now()
        conn.execute(
            "UPDATE credit_accounts SET balance = ?, frozen = ?, updated_at = ? WHERE user_id = ?",
            (next_balance, next_frozen, now, user_id),
        )
        conn.execute(
            """
            INSERT INTO job_charges (job_id, user_id, amount, status, updated_at)
            VALUES (?, ?, ?, 'reserved', ?)
            """,
            (job_id, user_id, amount, now),
        )
        conn.execute(
            """
            INSERT INTO credit_transactions
            (user_id, job_id, type, amount, balance_after, frozen_after, note)
            VALUES (?, ?, 'job_reserve', ?, ?, ?, ?)
            """,
            (user_id, job_id, -amount, next_balance, next_frozen, preview.get("rule", "")),
        )


def settle_job(job_id: str, success: bool, note: str = "") -> None:
    with _connect() as conn:
        charge = conn.execute(
            "SELECT job_id, user_id, amount, status FROM job_charges WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if not charge or charge["status"] != "reserved":
            return
        account = conn.execute(
            "SELECT balance, frozen FROM credit_accounts WHERE user_id = ?",
            (int(charge["user_id"]),),
        ).fetchone()
        if not account:
            return
        amount = int(charge["amount"])
        balance = int(account["balance"])
        frozen = max(0, int(account["frozen"]) - amount)
        now = _now()
        if success:
            status = "charged"
            tx_type = "job_charge_confirm"
            tx_amount = 0
            tx_note = note or "任务完成，确认扣费"
        else:
            status = "refunded"
            balance += amount
            tx_type = "job_refund"
            tx_amount = amount
            tx_note = note or "任务失败，积分退回"
        conn.execute(
            "UPDATE credit_accounts SET balance = ?, frozen = ?, updated_at = ? WHERE user_id = ?",
            (balance, frozen, now, int(charge["user_id"])),
        )
        conn.execute(
            "UPDATE job_charges SET status = ?, updated_at = ? WHERE job_id = ?",
            (status, now, job_id),
        )
        conn.execute(
            """
            INSERT INTO credit_transactions
            (user_id, job_id, type, amount, balance_after, frozen_after, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (int(charge["user_id"]), job_id, tx_type, tx_amount, balance, frozen, tx_note),
        )


def refund_failed_reserved_jobs(failed_job_ids: set[str]) -> int:
    count = 0
    for job_id in failed_job_ids:
        with _connect() as conn:
            row = conn.execute(
                "SELECT status FROM job_charges WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row and row["status"] == "reserved":
            settle_job(job_id, success=False, note="服务重启导致任务中断，积分自动退回")
            count += 1
    return count


def admin_adjust(user_id: int, amount: int, note: str, admin: CurrentUser) -> dict:
    if amount == 0:
        raise HTTPException(400, "调整积分不能为 0")
    with _connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, "用户不存在")
    ensure_account(user_id)
    with _connect() as conn:
        account = conn.execute(
            "SELECT balance, frozen FROM credit_accounts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        old_balance = int(account["balance"])
        balance = max(0, old_balance + int(amount))
        actual_amount = balance - old_balance
        frozen = int(account["frozen"])
        now = _now()
        conn.execute(
            "UPDATE credit_accounts SET balance = ?, updated_at = ? WHERE user_id = ?",
            (balance, now, user_id),
        )
        conn.execute(
            """
            INSERT INTO credit_transactions
            (user_id, type, amount, balance_after, frozen_after, note)
            VALUES (?, 'admin_adjust', ?, ?, ?, ?)
            """,
            (user_id, actual_amount, balance, frozen, f"{note or '管理员调整'} / {admin.email}"),
        )
    return {"user_id": user_id, "balance": balance, "frozen": frozen}


def list_transactions(user_id: int | None = None, limit: int = 80) -> list[dict]:
    params: list[object] = []
    where = ""
    if user_id is not None:
        where = "WHERE ct.user_id = ?"
        params.append(user_id)
    params.append(limit)
    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT ct.*, u.email
            FROM credit_transactions ct
            LEFT JOIN users u ON u.id = ct.user_id
            {where}
            ORDER BY ct.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _utc_text_to_beijing(item.get("created_at"))
        items.append(item)
    return items


def plans_payload() -> dict:
    return {"topups": RECHARGE_PLANS, "memberships": MEMBERSHIP_PLANS}
