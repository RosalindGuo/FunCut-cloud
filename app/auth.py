"""Phone-only authentication with server-owned account roles and sessions."""
import secrets
import sqlite3
from contextlib import contextmanager
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Cookie, HTTPException, Response

from .config import settings

DB_PATH = settings.storage_root / "clipflow.db"
SESSION_COOKIE = "clipflow_session"
SESSION_TTL = 60 * 60 * 24 * 30
PHONE_EMAIL_DOMAIN = "phone.clipflow.invalid"


@dataclass
class CurrentUser:
    id: int
    email: str
    role: str = "user"
    status: str = "active"
    phone: str | None = None


@contextmanager
def _connect():
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Additive migration: preserve account IDs and every existing foreign key.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "phone" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone) "
            "WHERE phone IS NOT NULL AND phone != ''"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_owners (
                job_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                reviewer_id INTEGER NOT NULL,
                reviewer_email TEXT NOT NULL,
                decision TEXT NOT NULL,
                previous_status TEXT NOT NULL,
                new_status TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id),
                FOREIGN KEY(reviewer_id) REFERENCES users(id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_user_reviews_user ON user_reviews(user_id, id)")


def user_payload(user: CurrentUser) -> dict:
    phone = user.phone or ""
    return {
        "id": user.id, "email": "", "role": user.role, "status": user.status,
        "phone": phone, "display_name": phone or f"用户#{user.id}",
    }


def _is_phone_email(email: str) -> bool:
    return (email or "").strip().lower().endswith("@" + PHONE_EMAIL_DOMAIN)


def _user_from_row(row) -> CurrentUser:
    # Email is a retained storage field, never an authentication or role source.
    email = str(row["email"])
    return CurrentUser(
        id=int(row["id"]), email="" if _is_phone_email(email) else email,
        role="admin" if row["role"] == "admin" else "user",
        status=str(row["status"]), phone=row["phone"] or None,
    )


def _require_active_status(status: str) -> None:
    if status == "pending":
        raise HTTPException(403, "账号正在等待管理员审核，审核通过后即可登录。")
    if status == "rejected":
        raise HTTPException(403, "账号审核未通过，请联系管理员。")
    if status != "active":
        raise HTTPException(401, "账号已停用或登录已失效，请联系管理员。")


def create_session(response: Response, user: CurrentUser, *, secure: bool = True) -> None:
    token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + SESSION_TTL
    with _connect() as conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user.id, expires_at),
        )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL,
        path="/",
        secure=secure is not False,
        httponly=True,
        samesite="lax",
    )


def clear_session(response: Response, token: str | None = None, *, secure: bool = True) -> None:
    if token:
        with _connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=secure is not False, httponly=True, samesite="lax",
    )


def get_current_user(clipflow_session: str | None = Cookie(None)) -> CurrentUser:
    if not clipflow_session:
        raise HTTPException(401, "请先登录")
    now = int(time.time())
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.email, u.role, u.status, u.phone, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (clipflow_session,),
        ).fetchone()
        if row and int(row["expires_at"]) <= now:
            conn.execute("DELETE FROM sessions WHERE token = ?", (clipflow_session,))
            row = None
    if not row:
        raise HTTPException(401, "登录已失效")
    _require_active_status(row["status"])
    return _user_from_row(row)


def require_admin(user: CurrentUser) -> CurrentUser:
    if user.role != "admin":
        raise HTTPException(403, "无管理员权限")
    return user


def admin_list_users() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                u.id,
                u.email,
                u.phone,
                u.role,
                u.status,
                u.created_at,
                ur.created_at AS reviewed_at,
                ur.reviewer_email AS reviewed_by,
                ur.note AS review_note,
                ur.decision AS review_decision,
                COUNT(DISTINCT jo.job_id) AS job_count,
                MAX(jo.created_at) AS last_job_at
            FROM users u
            LEFT JOIN job_owners jo ON jo.user_id = u.id
            LEFT JOIN user_reviews ur ON ur.id = (
                SELECT MAX(latest.id) FROM user_reviews latest WHERE latest.user_id = u.id
            )
            GROUP BY u.id
            ORDER BY CASE u.status WHEN 'pending' THEN 0 WHEN 'rejected' THEN 1 ELSE 2 END, u.id DESC
            """
        ).fetchall()
    users = []
    for row in rows:
        item = dict(row)
        item.update(user_payload(_user_from_row(row)))
        item["created_at"] = _utc_text_to_beijing(item.get("created_at"))
        item["last_job_at"] = _utc_text_to_beijing(item.get("last_job_at"))
        item["reviewed_at"] = _utc_text_to_beijing(item.get("reviewed_at"))
        users.append(item)
    return users


def admin_set_user_status(user_id: int, status: str, admin: CurrentUser) -> dict:
    require_admin(admin)
    status = (status or "").strip().lower()
    if status not in {"active", "disabled", "deleted"}:
        raise HTTPException(400, "不支持的账号状态")
    if int(user_id) == int(admin.id):
        raise HTTPException(400, "不能操作当前登录的管理员账号")
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, email, role, status, phone FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        role = _user_from_row(row).role
        if role == "admin":
            raise HTTPException(400, "不能停用或删除管理员账号")
        if row["status"] in {"pending", "rejected"}:
            raise HTTPException(409, "该账号尚未审核通过，请使用账号审核操作。")
        conn.execute(
            "UPDATE users SET status = ?, role = ? WHERE id = ?",
            (status, role, user_id),
        )
        if status != "active":
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return {**user_payload(_user_from_row(row)), "status": status}


def admin_review_user(user_id: int, decision: str, admin: CurrentUser, note: str = "") -> dict:
    """Review and first trial grant commit together; never reuse this for old active accounts."""
    from . import credits

    require_admin(admin)
    decision = (decision or "").strip().lower()
    note = (note or "").strip()
    if decision not in {"approve", "reject"}:
        raise HTTPException(400, "请选择通过或拒绝审核")
    if len(note) > 1000:
        raise HTTPException(400, "审核备注不能超过 1000 个字符")
    if int(user_id) == int(admin.id):
        raise HTTPException(400, "不能审核当前登录的管理员账号")
    with _connect() as conn:
        # Serialize read / state transition / first grant across concurrent requests.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, email, role, status, phone FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        role = _user_from_row(row).role
        if role == "admin":
            raise HTTPException(400, "不能审核管理员账号")
        previous = str(row["status"])
        last_review = conn.execute(
            "SELECT * FROM user_reviews WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)
        ).fetchone()
        if previous == "active" and decision == "approve" and last_review and last_review["decision"] == "approve":
            return {
                **user_payload(_user_from_row(row)), "status": "active",
                "user": user_payload(_user_from_row(row)),
                "decision": "approve", "trial_granted": False, "already_reviewed": True,
                "reviewed_at": _utc_text_to_beijing(last_review["created_at"]),
                "reviewed_by": last_review["reviewer_email"], "review_note": last_review["note"],
            }
        if previous not in {"pending", "rejected"}:
            raise HTTPException(409, "仅待审核或审核未通过的账号可进行审核。")
        status = "active" if decision == "approve" else "rejected"
        conn.execute("UPDATE users SET status = ?, role = ? WHERE id = ?", (status, role, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        trial_granted = False
        if decision == "approve":
            conn.execute("INSERT OR IGNORE INTO credit_accounts (user_id) VALUES (?)", (user_id,))
            account = conn.execute(
                "SELECT balance, frozen, trial_granted_at FROM credit_accounts WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not account["trial_granted_at"]:
                now = credits._now()
                balance = int(account["balance"]) + credits.TRIAL_CREDITS
                conn.execute(
                    "UPDATE credit_accounts SET balance = ?, trial_granted_at = ?, updated_at = ? WHERE user_id = ?",
                    (balance, now, now, user_id),
                )
                conn.execute(
                    """INSERT INTO credit_transactions
                    (user_id, type, amount, balance_after, frozen_after, note)
                    VALUES (?, 'trial_grant', ?, ?, ?, ?)""",
                    (user_id, credits.TRIAL_CREDITS, balance, int(account["frozen"]), "新账号审核通过赠送"),
                )
                trial_granted = True
        review_id = conn.execute(
            """INSERT INTO user_reviews
            (user_id, reviewer_id, reviewer_email, decision, previous_status, new_status, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, admin.id, f"admin#{admin.id}", decision, previous, status, note),
        ).lastrowid
        review = conn.execute("SELECT created_at FROM user_reviews WHERE id = ?", (review_id,)).fetchone()
        return {
            **user_payload(_user_from_row(row)), "status": status,
            "user": {**user_payload(_user_from_row(row)), "status": status},
            "decision": decision, "trial_granted": trial_granted,
            "reviewed_at": _utc_text_to_beijing(review["created_at"]),
            "reviewed_by": f"admin#{admin.id}", "review_note": note,
        }


def _utc_text_to_beijing(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(value)
    return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def admin_job_owners() -> dict[str, dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT jo.job_id, u.id AS user_id, u.id, u.email, u.phone, u.role, u.status
            FROM job_owners jo
            JOIN users u ON u.id = jo.user_id
            """
        ).fetchall()
    return {
        str(row["job_id"]): {
            "user_id": row["user_id"],
            **{key: value for key, value in user_payload(_user_from_row(row)).items()
               if key in {"email", "phone", "display_name"}},
        }
        for row in rows
    }


def bind_job(job_id: str, user_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO job_owners (job_id, user_id) VALUES (?, ?)",
            (job_id, user_id),
        )


def unbind_job(job_id: str, user_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM job_owners WHERE job_id = ? AND user_id = ?", (job_id, user_id))


def can_access_job(job_id: str, user: CurrentUser, *, owner_only: bool = False) -> bool:
    if user.role == "admin" and not owner_only:
        return True
    with _connect() as conn:
        row = conn.execute("SELECT user_id FROM job_owners WHERE job_id = ?", (job_id,)).fetchone()
    return bool(row and int(row["user_id"]) == user.id)


def require_job_access(job_id: str, user: CurrentUser, *, owner_only: bool = False) -> None:
    if not can_access_job(job_id, user, owner_only=owner_only):
        raise HTTPException(404, "任务不存在")


def list_owned_job_ids(user: CurrentUser) -> set[str] | None:
    with _connect() as conn:
        rows = conn.execute("SELECT job_id FROM job_owners WHERE user_id = ?", (user.id,)).fetchall()
    return {str(row["job_id"]) for row in rows}
