"""Phone authentication with isolated local mock and remote SMS challenges.

The HTTP layer alone decides whether a request is a trusted local test. The
remote SMS client is called only after a short committed reservation. No SQLite
write lock is held during delivery or verification; uncertain proofs fail closed.
"""
import hashlib
import hmac
import os
import re
import secrets
import time

from fastapi import HTTPException

from . import auth, sms_client

CODE_TTL = 300
SEND_COOLDOWN = 60
MAX_ATTEMPTS = 5
PHONE_HOURLY_LIMIT = 10
ACCOUNT_HOURLY_LIMIT = 10
REQUESTER_HOURLY_LIMIT = 30
SMS_PHONE_DAILY_LIMIT = 10
PENDING_MESSAGE = "账号正在等待管理员审核，审核通过后即可登录。"
UNAVAILABLE_MESSAGE = "短信验证码服务暂未配置，请联系管理员。"


def init_db() -> None:
    auth.init_db()
    with auth._connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS phone_otp_codes (
                phone TEXT NOT NULL,
                purpose TEXT NOT NULL CHECK (purpose IN ('login', 'bind')),
                user_id INTEGER NOT NULL DEFAULT 0,
                code_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                sent_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                consumed_at INTEGER,
                mode TEXT NOT NULL DEFAULT 'local_mock' CHECK (mode = 'local_mock'),
                PRIMARY KEY (phone, purpose, user_id)
            );
            CREATE TABLE IF NOT EXISTS phone_otp_sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                user_id INTEGER NOT NULL DEFAULT 0,
                requester_hash TEXT NOT NULL DEFAULT '',
                sent_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_phone_otp_sends_phone
                ON phone_otp_sends(phone, sent_at);
            CREATE INDEX IF NOT EXISTS idx_phone_otp_sends_requester
                ON phone_otp_sends(requester_hash, sent_at);
            CREATE INDEX IF NOT EXISTS idx_phone_otp_sends_user
                ON phone_otp_sends(user_id, sent_at);
            CREATE TABLE IF NOT EXISTS phone_sms_challenges (
                phone TEXT PRIMARY KEY,
                purpose TEXT NOT NULL CHECK (purpose IN ('login', 'bind')),
                user_id INTEGER NOT NULL,
                sent_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL CHECK (state IN
                    ('remote_call_inflight','ready','consumed','uncertain','expired','locked')),
                operation TEXT NOT NULL DEFAULT '',
                operation_id TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS phone_sms_sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                requester_hash TEXT NOT NULL,
                sent_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_phone_sms_sends_phone
                ON phone_sms_sends(phone, sent_at);
            CREATE INDEX IF NOT EXISTS idx_phone_sms_sends_requester
                ON phone_sms_sends(requester_hash, sent_at);
            CREATE INDEX IF NOT EXISTS idx_phone_sms_sends_user
                ON phone_sms_sends(user_id, sent_at);
        """)


def normalize_phone(phone: str) -> str:
    if not isinstance(phone, str) or len(phone) > 40:
        raise HTTPException(400, "请输入有效的中国大陆手机号")
    value = re.sub(r"[\s-]", "", phone)
    if value.startswith("+86"):
        value = value[3:]
    elif value.startswith("0086"):
        value = value[4:]
    if not re.fullmatch(r"1[3-9][0-9]{9}", value):
        raise HTTPException(400, "请输入有效的中国大陆手机号")
    return "+86" + value


def _require_local(local_test: bool) -> None:
    if local_test is not True:
        raise HTTPException(503, UNAVAILABLE_MESSAGE)


def _scope(purpose: str, user_id: int | None) -> int:
    if purpose == "login" and user_id is None:
        return 0
    if purpose == "bind" and type(user_id) is int and user_id > 0:
        return user_id
    raise HTTPException(400, "验证码用途或账号无效")


def _code_hash(phone: str, purpose: str, user_id: int, code: str, salt: str) -> str:
    value = f"{phone}\0{purpose}\0{user_id}\0{code}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", value, bytes.fromhex(salt), 100_000).hex()


def _rate_error(retry_after: int) -> HTTPException:
    return HTTPException(429, "验证码请求过于频繁，请稍后重试", headers={"Retry-After": str(max(1, retry_after))})


def _check_send_limits(conn, phone: str, user_id: int, requester_hash: str, now: int) -> None:
    last = conn.execute("SELECT MAX(sent_at) FROM phone_otp_sends WHERE phone=?", (phone,)).fetchone()[0]
    if last is not None and now - int(last) < SEND_COOLDOWN:
        raise _rate_error(SEND_COOLDOWN - (now - int(last)))
    checks = [("phone", phone, PHONE_HOURLY_LIMIT)]
    if user_id:
        checks.append(("user_id", user_id, ACCOUNT_HOURLY_LIMIT))
    if requester_hash:
        checks.append(("requester_hash", requester_hash, REQUESTER_HOURLY_LIMIT))
    for column, value, limit in checks:
        # Column names come exclusively from the fixed list above.
        row = conn.execute(
            f"SELECT COUNT(*), MIN(sent_at) FROM phone_otp_sends WHERE {column}=? AND sent_at>?",
            (value, now - 3600),
        ).fetchone()
        if int(row[0]) >= limit:
            raise _rate_error(int(row[1]) + 3600 - now)


def _binding_user(conn, user_id: int, phone: str):
    row = conn.execute("SELECT id,email,role,status,phone FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(401, "登录已失效")
    auth._require_active_status(row["status"])
    if row["phone"] and row["phone"] != phone:
        raise HTTPException(409, "账号已绑定手机号，请联系管理员修改")
    return row


def _require_remote(local_test: bool) -> None:
    if local_test is not False or not sms_client.configured():
        raise HTTPException(503, UNAVAILABLE_MESSAGE)


def _phone_owner(conn, phone: str):
    return conn.execute("SELECT id,email,role,status,phone FROM users WHERE phone=?", (phone,)).fetchone()


def _check_remote_account(conn, phone: str, purpose: str, user_id: int) -> None:
    if purpose == "bind":
        _binding_user(conn, user_id, phone)
        owner = conn.execute("SELECT id FROM users WHERE phone=? AND id!=?", (phone, user_id)).fetchone()
        if owner:
            raise HTTPException(409, "该手机号已绑定其他账号，请使用原账号登录或联系管理员")
    else:
        owner = _phone_owner(conn, phone)
        if owner and owner["status"] != "pending":
            auth._require_active_status(owner["status"])


def _sms_day_start(now: int) -> int:
    # The shared mainland-China SMS service counts calendar days in UTC+08:00.
    return ((now + 8 * 3600) // 86400) * 86400 - 8 * 3600


def _check_sms_send_limits(conn, phone: str, user_id: int, requester_hash: str, now: int) -> None:
    last = conn.execute("SELECT MAX(sent_at) FROM phone_sms_sends WHERE phone=?", (phone,)).fetchone()[0]
    if last is not None and now - int(last) < SEND_COOLDOWN:
        raise _rate_error(SEND_COOLDOWN - (now - int(last)))
    day_start = _sms_day_start(now)
    count = conn.execute("SELECT COUNT(*) FROM phone_sms_sends WHERE phone=? AND sent_at>=?", (phone, day_start)).fetchone()[0]
    if int(count) >= SMS_PHONE_DAILY_LIMIT:
        raise _rate_error(day_start + 86400 - now)
    checks = [("requester_hash", requester_hash, REQUESTER_HOURLY_LIMIT)]
    if user_id:
        checks.append(("user_id", user_id, ACCOUNT_HOURLY_LIMIT))
    for column, value, limit in checks:
        row = conn.execute(
            f"SELECT COUNT(*),MIN(sent_at) FROM phone_sms_sends WHERE {column}=? AND sent_at>?",
            (value, now - 3600),
        ).fetchone()
        if int(row[0]) >= limit:
            raise _rate_error(int(row[1]) + 3600 - now)


def _finish_sms_operation(phone: str, operation_id: str, operation: str, state: str) -> bool:
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            """UPDATE phone_sms_challenges SET state=?,operation='',updated_at=?
               WHERE phone=? AND operation_id=? AND operation=? AND state='remote_call_inflight'""",
            (state, int(time.time()), phone, operation_id, operation),
        ).rowcount
    return changed == 1


def _request_remote_code(phone: str, purpose: str, user_id: int, requester_key: str | None) -> dict:
    if requester_key is not None and not isinstance(requester_key, str):
        raise HTTPException(400, "验证码请求来源无效")
    requester_hash = hashlib.sha256((requester_key or "unknown-requester").encode("utf-8")).hexdigest()
    now = int(time.time())
    operation_id = secrets.token_hex(24)
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_remote_account(conn, phone, purpose, user_id)
        previous = conn.execute("SELECT state,expires_at FROM phone_sms_challenges WHERE phone=?", (phone,)).fetchone()
        if previous and previous["state"] == "remote_call_inflight" and int(previous["expires_at"]) > now:
            raise HTTPException(409, "验证码请求正在处理中，请稍后再试")
        _check_sms_send_limits(conn, phone, user_id, requester_hash, now)
        conn.execute(
            """INSERT INTO phone_sms_challenges
               (phone,purpose,user_id,sent_at,expires_at,attempts,state,operation,operation_id,updated_at)
               VALUES (?,?,?,?,?,0,'remote_call_inflight','send',?,?)
               ON CONFLICT(phone) DO UPDATE SET purpose=excluded.purpose,user_id=excluded.user_id,
               sent_at=excluded.sent_at,expires_at=excluded.expires_at,attempts=0,
               state='remote_call_inflight',operation='send',operation_id=excluded.operation_id,
               updated_at=excluded.updated_at""",
            (phone, purpose, user_id, now, now + CODE_TTL, operation_id, now),
        )
        conn.execute("DELETE FROM phone_sms_sends WHERE sent_at<?", (now - 172800,))
        conn.execute("INSERT INTO phone_sms_sends(phone,user_id,requester_hash,sent_at) VALUES (?,?,?,?)",
                     (phone, user_id, requester_hash, now))
    # The send reservation and quotas are already committed before any I/O.
    try:
        sms_client.send_code(phone)
    except Exception as exc:
        _finish_sms_operation(phone, operation_id, "send", "uncertain")
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(503, "短信服务暂时不可用，请稍后重新获取验证码") from None
    state = "ready" if int(time.time()) < now + CODE_TTL else "expired"
    if not _finish_sms_operation(phone, operation_id, "send", state):
        raise HTTPException(409, "验证码状态已更新，请重新获取")
    if state == "expired":
        raise HTTPException(400, "验证码已过期，请重新获取")
    return {"sent": True, "retry_after": SEND_COOLDOWN, "expires_in": CODE_TTL}


def _claim_sms_verification(phone: str, code: str, purpose: str, user_id: int) -> tuple[str, str]:
    now = int(time.time())
    operation_id = secrets.token_hex(24)
    value = code.strip() if isinstance(code, str) else ""
    error = None
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM phone_sms_challenges WHERE phone=?", (phone,)).fetchone()
        if not row or row["purpose"] != purpose or int(row["user_id"]) != user_id:
            error = HTTPException(400, "请先为本次操作获取验证码")
        elif row["state"] == "remote_call_inflight":
            error = HTTPException(409, "验证码请求正在处理中，请稍后再试")
        elif row["state"] == "locked" or int(row["attempts"]) >= MAX_ATTEMPTS:
            error = HTTPException(429, "验证码尝试次数过多，请重新获取")
        elif row["state"] != "ready":
            error = HTTPException(400, "验证码已失效，请重新获取")
        elif int(row["expires_at"]) <= now:
            conn.execute("UPDATE phone_sms_challenges SET state='expired',attempts=attempts+1,updated_at=? WHERE phone=? AND operation_id=?",
                         (now, phone, row["operation_id"]))
            error = HTTPException(400, "验证码已过期，请重新获取")
        else:
            _check_remote_account(conn, phone, purpose, user_id)
            attempts = int(row["attempts"]) + 1
            if not re.fullmatch(r"[0-9]{6}", value):
                conn.execute("UPDATE phone_sms_challenges SET attempts=?,state=?,updated_at=? WHERE phone=? AND operation_id=?",
                             (attempts, "locked" if attempts >= MAX_ATTEMPTS else "ready", now, phone, row["operation_id"]))
                error = HTTPException(429 if attempts >= MAX_ATTEMPTS else 400, "请输入6位数字验证码")
            else:
                conn.execute(
                    """UPDATE phone_sms_challenges SET attempts=?,state='remote_call_inflight',
                       operation='verify',operation_id=?,updated_at=? WHERE phone=? AND operation_id=? AND state='ready'""",
                    (attempts, operation_id, now, phone, row["operation_id"]),
                )
    if error is not None:
        raise error
    return operation_id, value


def _verify_remote_code(phone: str, code: str, purpose: str, user_id: int) -> str:
    operation_id, value = _claim_sms_verification(phone, code, purpose, user_id)
    try:
        sms_client.verify_code(phone, value)
    except Exception as exc:
        if isinstance(exc, sms_client.SMSCodeRejected):
            with auth._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT attempts FROM phone_sms_challenges WHERE phone=? AND operation_id=? AND operation='verify' AND state='remote_call_inflight'",
                                   (phone, operation_id)).fetchone()
                if row:
                    expired = bool(getattr(exc, "code_expired", False))
                    state = "expired" if expired else ("locked" if int(row["attempts"]) >= MAX_ATTEMPTS else "ready")
                    conn.execute("UPDATE phone_sms_challenges SET state=?,operation='',updated_at=? WHERE phone=? AND operation_id=? AND operation='verify' AND state='remote_call_inflight'",
                                 (state, int(time.time()), phone, operation_id))
            if row and not expired and int(row["attempts"]) >= MAX_ATTEMPTS:
                raise HTTPException(429, "验证码尝试次数过多，请重新获取") from None
        else:
            _finish_sms_operation(phone, operation_id, "verify", "uncertain")
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(503, "短信核验结果不确定，请重新获取验证码后再试") from None
    return operation_id


def registration_review_required() -> bool:
    """Only an explicit server-side setting can disable phone registration review."""
    return os.environ.get("FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED", "1") != "0"


def _activate_verified_phone(conn, row) -> auth.CurrentUser:
    """Called inside the verified-login transaction; never accepts a client user id."""
    from . import credits

    assert row["status"] == "pending" and row["phone"]
    user_id = int(row["id"])
    conn.execute("UPDATE users SET status='active' WHERE id=? AND status='pending'", (user_id,))
    conn.execute("INSERT OR IGNORE INTO credit_accounts (user_id) VALUES (?)", (user_id,))
    account = conn.execute(
        "SELECT balance,frozen,trial_granted_at FROM credit_accounts WHERE user_id=?", (user_id,)
    ).fetchone()
    if not account["trial_granted_at"]:
        balance = int(account["balance"]) + credits.TRIAL_CREDITS
        now = credits._now()
        conn.execute(
            "UPDATE credit_accounts SET balance=?,trial_granted_at=?,updated_at=? WHERE user_id=?",
            (balance, now, now, user_id),
        )
        conn.execute(
            "INSERT INTO credit_transactions (user_id,type,amount,balance_after,frozen_after,note) "
            "VALUES (?, 'trial_grant', ?, ?, ?, ?)",
            (user_id, credits.TRIAL_CREDITS, balance, int(account["frozen"]), "手机号验证注册赠送"),
        )
    return auth._user_from_row({**dict(row), "status": "active"})


def _login_after_verification(conn, phone: str) -> auth.CurrentUser | dict:
    row = _phone_owner(conn, phone)
    created = row is None
    if created:
        email = f"phone-{secrets.token_hex(16)}@{auth.PHONE_EMAIL_DOMAIN}"
        user_id = conn.execute(
            "INSERT INTO users(email,password_hash,role,status,phone) VALUES (?,'phone_only$disabled','user','pending',?)",
            (email, phone),
        ).lastrowid
        row = conn.execute("SELECT id,email,role,status,phone FROM users WHERE id=?", (user_id,)).fetchone()
    user = auth._user_from_row(row)
    if user.status == "pending":
        if registration_review_required():
            return {"pending": True, "user": auth.user_payload(user), "message": PENDING_MESSAGE, "created": created}
        user = _activate_verified_phone(conn, row)
    auth._require_active_status(user.status)
    if row["role"] != user.role:
        conn.execute("UPDATE users SET role=? WHERE id=?", (user.role, user.id))
    return user


def _finish_remote_verification(phone: str, operation_id: str, purpose: str, user_id: int):
    result = None
    error = None
    try:
        with auth._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM phone_sms_challenges WHERE phone=? AND operation_id=? AND operation='verify' AND state='remote_call_inflight'",
                               (phone, operation_id)).fetchone()
            if not row or row["purpose"] != purpose or int(row["user_id"]) != user_id:
                error = HTTPException(409, "验证码状态已更新，请重新获取")
            else:
                conn.execute("UPDATE phone_sms_challenges SET state='consumed',operation='',updated_at=? WHERE phone=? AND operation_id=? AND operation='verify' AND state='remote_call_inflight'",
                             (int(time.time()), phone, operation_id))
                try:
                    if int(row["expires_at"]) <= int(time.time()):
                        raise HTTPException(400, "验证码已过期，请重新获取")
                    _check_remote_account(conn, phone, purpose, user_id)
                    if purpose == "login":
                        result = _login_after_verification(conn, phone)
                    else:
                        user = _binding_user(conn, user_id, phone)
                        conn.execute("UPDATE users SET phone=? WHERE id=?", (phone, user_id))
                        result = auth._user_from_row({**dict(user), "phone": phone})
                except HTTPException as exc:
                    error = exc
    except Exception:
        # Provider success cannot become a reusable proof after a local failure.
        _finish_sms_operation(phone, operation_id, "verify", "uncertain")
        raise
    if error is not None:
        raise error
    return result


def request_code(phone: str, purpose: str = "login", user_id: int | None = None,
                 *, local_test: bool = False, requester_key: str | None = None) -> dict:
    if local_test is not True:
        _require_remote(local_test)
        phone = normalize_phone(phone)
        scoped_user = _scope(purpose, user_id)
        init_db()
        return _request_remote_code(phone, purpose, scoped_user, requester_key)
    phone = normalize_phone(phone)
    scoped_user = _scope(purpose, user_id)
    now = int(time.time())
    requester_hash = hashlib.sha256(requester_key.encode("utf-8")).hexdigest() if requester_key else ""
    init_db()
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if purpose == "bind":
            _binding_user(conn, scoped_user, phone)
        _check_send_limits(conn, phone, scoped_user, requester_hash, now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        conn.execute(
            """INSERT INTO phone_otp_codes
               (phone,purpose,user_id,code_hash,salt,sent_at,expires_at,attempts,consumed_at,mode)
               VALUES (?,?,?,?,?,?,?,0,NULL,'local_mock')
               ON CONFLICT(phone,purpose,user_id) DO UPDATE SET
               code_hash=excluded.code_hash,salt=excluded.salt,sent_at=excluded.sent_at,
               expires_at=excluded.expires_at,attempts=0,consumed_at=NULL,mode='local_mock'""",
            (phone, purpose, scoped_user, _code_hash(phone, purpose, scoped_user, code, salt), salt, now, now + CODE_TTL),
        )
        conn.execute("DELETE FROM phone_otp_sends WHERE sent_at < ?", (now - 86400,))
        conn.execute("INSERT INTO phone_otp_sends(phone,user_id,requester_hash,sent_at) VALUES (?,?,?,?)",
                     (phone, scoped_user, requester_hash, now))
        conn.execute("DELETE FROM phone_otp_codes WHERE expires_at < ?", (now - 86400,))
    return {"sent": True, "retry_after": SEND_COOLDOWN, "expires_in": CODE_TTL, "test_code": code}


def _consume_code(conn, phone: str, code: str, purpose: str, user_id: int, now: int):
    """Return errors so attempt increments and consumption commit before raising."""
    invalid = HTTPException(400, "验证码无效或已过期，请重新获取")
    row = conn.execute(
        "SELECT * FROM phone_otp_codes WHERE phone=? AND purpose=? AND user_id=? AND mode='local_mock'",
        (phone, purpose, user_id),
    ).fetchone()
    if not row or row["consumed_at"] is not None:
        return invalid
    if int(row["expires_at"]) <= now:
        conn.execute("UPDATE phone_otp_codes SET consumed_at=? WHERE phone=? AND purpose=? AND user_id=?",
                     (now, phone, purpose, user_id))
        return invalid
    if int(row["attempts"]) >= MAX_ATTEMPTS:
        return HTTPException(429, "验证码尝试次数过多，请重新获取")
    attempts = int(row["attempts"]) + 1
    conn.execute("UPDATE phone_otp_codes SET attempts=? WHERE phone=? AND purpose=? AND user_id=?",
                 (attempts, phone, purpose, user_id))
    value = code.strip() if isinstance(code, str) else ""
    if not re.fullmatch(r"[0-9]{6}", value) or not hmac.compare_digest(
            _code_hash(phone, purpose, user_id, value, row["salt"]), row["code_hash"]):
        return HTTPException(429, "验证码尝试次数过多，请重新获取") if attempts >= MAX_ATTEMPTS else invalid
    conn.execute("UPDATE phone_otp_codes SET consumed_at=? WHERE phone=? AND purpose=? AND user_id=?",
                 (now, phone, purpose, user_id))
    return None


def verify_login(phone: str, code: str, *, local_test: bool = False) -> auth.CurrentUser | dict:
    if local_test is not True:
        _require_remote(local_test)
        phone = normalize_phone(phone)
        init_db()
        operation_id = _verify_remote_code(phone, code, "login", 0)
        return _finish_remote_verification(phone, operation_id, "login", 0)
    phone = normalize_phone(phone)
    init_db()
    result = None
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        error = _consume_code(conn, phone, code, "login", 0, int(time.time()))
        if error is None:
            try:
                result = _login_after_verification(conn, phone)
            except HTTPException as exc:
                error = exc
    if error is not None:
        raise error
    return result


def bind_phone(user: auth.CurrentUser, phone: str, code: str, *, local_test: bool = False) -> auth.CurrentUser:
    if local_test is not True:
        _require_remote(local_test)
        phone = normalize_phone(phone)
        init_db()
        operation_id = _verify_remote_code(phone, code, "bind", user.id)
        return _finish_remote_verification(phone, operation_id, "bind", user.id)
    phone = normalize_phone(phone)
    init_db()
    result = None
    with auth._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _binding_user(conn, user.id, phone)
        error = _consume_code(conn, phone, code, "bind", user.id, int(time.time()))
        if error is None:
            owner = conn.execute("SELECT id FROM users WHERE phone=? AND id!=?", (phone, user.id)).fetchone()
            if owner:
                error = HTTPException(409, "该手机号已绑定其他账号，请使用原账号登录或联系管理员")
            else:
                # One UPDATE of the existing row preserves all historical assets.
                conn.execute("UPDATE users SET phone=? WHERE id=?", (phone, user.id))
                result = auth._user_from_row({**dict(row), "phone": phone})
    if error is not None:
        raise error
    return result
