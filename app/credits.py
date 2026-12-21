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

MEMBERSHIP_PLANS = [{'id': 'starter',
  'name': '新手礼包',
  'price_yuan': 9.9,
  'credits': 150,
  'kind': 'membership',
  'tag': '每位用户限购一次',
  'purchase_limit': 1},
 {'id': 'month',
  'name': '月卡',
  'price_yuan': 29.9,
  'credits': 360,
  'kind': 'membership',
  'tag': '适合日常创作',
  'featured': True},
 {'id': 'season',
  'name': '季卡',
  'price_yuan': 69.9,
  'credits': 880,
  'kind': 'membership',
  'tag': '季度合计 880 积分'}]


@contextmanager
def _connect(immediate: bool = False):
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        # Hold the write reservation before reading a balance. This shares the
        # same SQLite lock with payment delivery and prevents lost credit updates.
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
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


def pricing_rules_payload() -> dict:
    """One versioned configuration shared by server billing and the UI quote."""
    return {
        "version": "2026-12-02",
        "short_input_seconds": 600,
        "included_input_seconds": 600,
        "input_extra_block_seconds": 600,
        "input_extra_credits": 5,
        "included_output_seconds": 60,
        "output_extra_block_seconds": 60,
        "output_extra_credits": 5,
        "plot_base_credits": 10,
        "plot_included_output_seconds": 120,
        "narration_base_credits": 10,
        "narration_included_output_seconds": 120,
        "narration_minute_credits": 5,
        "light_base_credits": 3,
        "light_short_input_seconds": 600,
        "light_included_input_seconds": 1200,
        # Retain the original tier names for existing payload consumers.
        "light_short_credits": 3,
        "light_standard_credits": 5,
        "beat_asr_block_seconds": 600,
        "beat_asr_credits": 5,
        "safety_audit_credits": 3,
        "vocals_pricing_enabled": False,
    }


def pricing_preview(options: dict) -> dict:
    rules = pricing_rules_payload()
    mode = str(options.get("mode") or "beat")
    target_duration = float(options.get("target_duration") or 0)
    input_duration = float(options.get("input_duration_seconds") or 0)
    if any(not math.isfinite(value) or value < 0 for value in (target_duration, input_duration)):
        raise ValueError("计费时长必须是有效的非负秒数")
    labels = {"plot": "高光剧情混剪", "narration": "短剧解说", "beat": "卡点混剪", "concat": "剧集智能拼接"}
    if mode not in labels:
        mode = "beat"
    breakdown = []
    units = 1

    def add(label: str, amount: int, detail: str) -> None:
        breakdown.append({"label": label, "amount": amount, "detail": detail})

    if mode == "narration":
        add("解说生成", rules["narration_base_credits"], "目标成片2分钟内10积分")
        blocks = math.ceil(max(0, target_duration - rules["narration_included_output_seconds"]) / rules["output_extra_block_seconds"])
        if blocks:
            units += blocks
            add("成片时长加收", blocks * rules["narration_minute_credits"], f"目标超出2分钟部分，按{blocks}个1分钟计费")
        rule = "目标成片2分钟内10积分；超出部分每开始1分钟加5积分"
    elif mode == "plot":
        add("基础计费", rules["plot_base_credits"], "目标成片2分钟内10积分")
        rule = "目标成片2分钟内10积分；超出部分每开始1分钟加5积分"
    else:
        short = input_duration <= rules["light_short_input_seconds"]
        amount = rules["light_short_credits"] if short else rules["light_standard_credits"]
        add("基础计费", amount, "输入素材10分钟内3积分，超过10分钟5积分")
        rule = "输入素材10分钟内3积分，超过10分钟5积分"
        if mode == "beat":
            rule += "；目标成片超出1分钟部分每开始1分钟加5积分"

    if mode in {"plot", "beat"}:
        included = rules["plot_included_output_seconds"] if mode == "plot" else rules["included_output_seconds"]
        blocks = math.ceil(max(0, target_duration - included) / rules["output_extra_block_seconds"])
        if blocks:
            units += blocks
            add("成片时长加收", blocks * rules["output_extra_credits"], f"目标超出{int(included / 60)}分钟部分，按{blocks}个1分钟计费")
    included_input = rules["light_included_input_seconds"] if mode in {"beat", "concat"} else rules["included_input_seconds"]
    input_blocks = math.ceil(max(0, input_duration - included_input) / rules["input_extra_block_seconds"])
    if input_blocks:
        units += input_blocks
        add("素材时长加收", input_blocks * rules["input_extra_credits"], f"输入超出{int(included_input / 60)}分钟部分，按{input_blocks}个10分钟计费")
    rule += f"；输入素材超出{int(included_input / 60)}分钟部分每开始10分钟加5积分"
    if mode == "beat" and options.get("enable_asr"):
        blocks = max(1, math.ceil(input_duration / rules["beat_asr_block_seconds"]))
        units += blocks
        add("字幕识别", blocks * rules["beat_asr_credits"], f"输入素材每开始10分钟5积分，本次{blocks}档")
        rule += "；开启字幕识别后，输入素材每开始10分钟另加5积分"
    if options.get("enable_safety_audit", False):
        units += 1
        add("内容安全审核", rules["safety_audit_credits"], "本次任务开启内容安全审核，加3积分")
        rule += "；开启内容安全审核加3积分/任务"
    preview = {
        "amount": sum(item["amount"] for item in breakdown),
        "label": labels[mode],
        "rule": rule,
        "units": units,
        "breakdown": breakdown,
        "pricing_version": rules["version"],
    }
    if options.get("keep_vocals") or options.get("source_audio") == "vocals":
        preview["notes"] = ["人声分离收费档位待确认，当前不单独收取积分"]
    return preview


def ensure_account(user_id: int, grant_trial: bool = False) -> dict:
    with _connect(immediate=True) as conn:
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
    with _connect(immediate=True) as conn:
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
    with _connect(immediate=True) as conn:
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


def reserved_job_ids() -> list[str]:
    with _connect() as conn:
        return [row["job_id"] for row in conn.execute("SELECT job_id FROM job_charges WHERE status = 'reserved'")]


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
    with _connect(immediate=True) as conn:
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
            (user_id, actual_amount, balance, frozen, f"{note or '管理员调整'} / 管理员#{admin.id}"),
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
        # Some isolated consumers still supply the original minimal users table.
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        phone_column = "u.phone" if "phone" in user_columns else "''"
        rows = conn.execute(
            f"""
            SELECT ct.*, u.email, {phone_column} AS phone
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
        item["email"] = ""
        item["phone"] = item.get("phone") or ""
        item["display_name"] = item["phone"] or f"用户#{item['user_id']}"
        item["created_at"] = _utc_text_to_beijing(item.get("created_at"))
        items.append(item)
    return items


def plans_payload() -> dict:
    return {"topups": RECHARGE_PLANS, "memberships": MEMBERSHIP_PLANS}
