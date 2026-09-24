"""Simple SQLite-backed authentication for the cloud build."""
import hashlib
import hmac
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
ADMIN_EMAILS = {"rosalind010423@gmail.com"}


@dataclass
class CurrentUser:
    id: int
    email: str
    role: str = "user"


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


def _normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if "@" not in value or len(value) > 254:
        raise HTTPException(400, "请输入有效邮箱")
    return value


def _hash_password(password: str, salt: str | None = None) -> str:
    if len(password or "") < 6:
        raise HTTPException(400, "密码至少 6 位")
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${salt}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt, expected = stored.split("$", 2)
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    actual = _hash_password(password, salt).split("$", 2)[2]
    return hmac.compare_digest(actual, expected)


def user_payload(user: CurrentUser) -> dict:
    return {"id": user.id, "email": user.email, "role": user.role}


def _role_for_email(email: str) -> str:
    return "admin" if email in ADMIN_EMAILS else "user"


def create_user(email: str, password: str) -> CurrentUser:
    email = _normalize_email(email)
    password_hash = _hash_password(password)
    role = _role_for_email(email)
    try:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, role) VALUES (?, ?, ?)",
                (email, password_hash, role),
            )
            return CurrentUser(id=int(cur.lastrowid), email=email, role=role)
    except sqlite3.IntegrityError:
        raise HTTPException(400, "该邮箱已注册")


def authenticate(email: str, password: str) -> CurrentUser:
    email = _normalize_email(email)
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, email, password_hash, role, status FROM users WHERE email = ?",
            (email,),
        ).fetchone()
    if not row or row["status"] != "active" or not _verify_password(password, row["password_hash"]):
        raise HTTPException(401, "邮箱或密码错误")
    role = _role_for_email(row["email"])
    if role != row["role"]:
        with _connect() as conn:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, int(row["id"])))
    return CurrentUser(id=int(row["id"]), email=row["email"], role=role)


def reset_password(email: str, password: str) -> None:
    email = _normalize_email(email)
    password_hash = _hash_password(password)
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE users SET password_hash = ? WHERE email = ? AND status = 'active'",
            (password_hash, email),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "账号不存在")
        conn.execute(
            "DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email = ?)",
            (email,),
        )


def create_session(response: Response, user: CurrentUser) -> None:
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
        httponly=True,
        samesite="lax",
    )


def clear_session(response: Response, token: str | None = None) -> None:
    if token:
        with _connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    response.delete_cookie(SESSION_COOKIE)


def get_current_user(clipflow_session: str | None = Cookie(None)) -> CurrentUser:
    if not clipflow_session:
        raise HTTPException(401, "请先登录")
    now = int(time.time())
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.email, u.role, u.status, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (clipflow_session,),
        ).fetchone()
        if row and int(row["expires_at"]) < now:
            conn.execute("DELETE FROM sessions WHERE token = ?", (clipflow_session,))
            row = None
    if not row or row["status"] != "active":
        raise HTTPException(401, "登录已失效")
    role = _role_for_email(row["email"])
    if role != row["role"]:
        with _connect() as conn:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, int(row["id"])))
    return CurrentUser(id=int(row["id"]), email=row["email"], role=role)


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
                u.role,
                u.status,
                u.created_at,
                COUNT(DISTINCT jo.job_id) AS job_count,
                MAX(jo.created_at) AS last_job_at
            FROM users u
            LEFT JOIN job_owners jo ON jo.user_id = u.id
            GROUP BY u.id
            ORDER BY u.id DESC
            """
        ).fetchall()
    users = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _utc_text_to_beijing(item.get("created_at"))
        item["last_job_at"] = _utc_text_to_beijing(item.get("last_job_at"))
        users.append(item)
    return users


def admin_set_user_status(user_id: int, status: str, admin: CurrentUser) -> dict:
    status = (status or "").strip().lower()
    if status not in {"active", "disabled", "deleted"}:
        raise HTTPException(400, "不支持的账号状态")
    if int(user_id) == int(admin.id):
        raise HTTPException(400, "不能操作当前登录的管理员账号")
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, email, role, status FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        role = _role_for_email(str(row["email"]))
        if role == "admin":
            raise HTTPException(400, "不能停用或删除管理员账号")
        conn.execute(
            "UPDATE users SET status = ?, role = ? WHERE id = ?",
            (status, role, user_id),
        )
        if status != "active":
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return {"id": user_id, "email": row["email"], "status": status}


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
            SELECT jo.job_id, u.id AS user_id, u.email
            FROM job_owners jo
            JOIN users u ON u.id = jo.user_id
            """
        ).fetchall()
    return {str(row["job_id"]): {"user_id": row["user_id"], "email": row["email"]} for row in rows}


def bind_job(job_id: str, user_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO job_owners (job_id, user_id) VALUES (?, ?)",
            (job_id, user_id),
        )


def can_access_job(job_id: str, user: CurrentUser) -> bool:
    if user.role == "admin":
        return True
    with _connect() as conn:
        row = conn.execute("SELECT user_id FROM job_owners WHERE job_id = ?", (job_id,)).fetchone()
    return bool(row and int(row["user_id"]) == user.id)


def require_job_access(job_id: str, user: CurrentUser) -> None:
    if not can_access_job(job_id, user):
        raise HTTPException(404, "任务不存在")


def list_owned_job_ids(user: CurrentUser) -> set[str] | None:
    with _connect() as conn:
        rows = conn.execute("SELECT job_id FROM job_owners WHERE user_id = ?", (user.id,)).fetchall()
    return {str(row["job_id"]) for row in rows}
