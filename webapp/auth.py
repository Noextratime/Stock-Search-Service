import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import Request, HTTPException, status
from fastapi.responses import RedirectResponse

from db import get_cursor
from security import verify_password, new_token, session_expiry

RESET_TOKEN_TTL = timedelta(minutes=30)

SESSION_COOKIE = "session_id"
CSRF_COOKIE = "csrf_token"


def get_client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def load_session(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT s.id AS session_id, s.expires_at, s.csrf_token,
                   u.id AS user_id, u.username, u.role, u.display_name
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.id = %s
            """,
            (token,),
        )
        row = cur.fetchone()
    if not row:
        return None
    if row["expires_at"] < datetime.now(timezone.utc):
        with get_cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE id = %s", (token,))
        return None
    return row


def require_login(request: Request):
    user = load_session(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"},
        )
    return user


def require_admin(request: Request):
    user = require_login(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user


def authenticate(username: str, password: str):
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, username, password_hash, role, display_name FROM users WHERE username = %s",
            (username,),
        )
        row = cur.fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        return None
    return row


def create_session(user_id: int, request: Request):
    session_id = new_token(32)
    csrf_token = new_token(24)
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")[:255]
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO sessions (id, user_id, expires_at, user_agent, ip, csrf_token)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (session_id, user_id, session_expiry(), ua, ip, csrf_token),
        )
        cur.execute(
            "UPDATE users SET last_login_at = now() WHERE id = %s", (user_id,)
        )
    return session_id, csrf_token


def destroy_session(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with get_cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE id = %s", (token,))


def set_auth_cookies(response, session_id: str, csrf_token: str):
    response.set_cookie(
        SESSION_COOKIE, session_id, httponly=True, secure=True,
        samesite="lax", max_age=14 * 24 * 3600, path="/",
    )
    response.set_cookie(
        CSRF_COOKIE, csrf_token, httponly=False, secure=True,
        samesite="lax", max_age=14 * 24 * 3600, path="/",
    )


def clear_auth_cookies(response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def verify_csrf(request: Request, session_row, form_token: str):
    """로그인 후 폼용 CSRF 검증 — 세션(DB)의 csrf_token이 기준.

    쿠키는 로그인 페이지 재방문 등으로 세션과 어긋날 수 있어(다른 기기에서 400 유발)
    비교 대상에서 제외한다. 폼 토큰은 세션에서 렌더되므로 DB 값과만 대조하면 충분하다.
    """
    if not form_token or not session_row:
        return False
    return form_token == session_row["csrf_token"]


def verify_csrf_double_submit(request: Request, form_token: str) -> bool:
    """Double-submit check for pre-login forms (no session/DB record yet)."""
    cookie_token = request.cookies.get(CSRF_COOKIE)
    return bool(cookie_token) and bool(form_token) and cookie_token == form_token


# ---------------------------------------------------------------------------
# 비밀번호 재설정 토큰 (password_reset_tokens)
# ---------------------------------------------------------------------------
# 세션 토큰(session_id)을 DB에 평문으로 저장하는 것과 달리, 재설정 토큰은 반드시
# sha256 해시만 저장한다 — 비밀번호를 평문으로 저장하지 않는 이유와 정확히 같다:
# 이 테이블을 읽을 수 있는 사람(DB 백업 유출, 내부자 등)이 그 자체로 즉시 사용
# 가능한 "계정 탈취 링크"를 손에 넣게 해서는 안 된다. 원문(raw token)은 이메일
# 본문에만 실리고, POST 폼에서는 hidden 필드로 잠깐 왕복할 뿐 DB에는 절대
# 저장되지 않는다.


def create_password_reset_token(user_id: int) -> str:
    """새 재설정 토큰 발급. 반환값(raw)만 이메일 링크에 쓰고, DB에는 해시만 남긴다."""
    raw = new_token(32)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    expires_at = datetime.now(timezone.utc) + RESET_TOKEN_TTL
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO password_reset_tokens (user_id, token_hash, expires_at) "
            "VALUES (%s, %s, %s)",
            (user_id, token_hash, expires_at),
        )
    return raw


def find_valid_reset_token(raw_token: str):
    """유효한(미사용·미만료) 토큰 행을 찾는다. GET(링크 클릭 시)과 POST(제출 시)
    양쪽에서 각각 다시 호출해야 한다 — GET 시점의 유효성이 POST 시점까지
    이어진다고 가정하면 그 사이(폼을 열어두고 방치한 30분+) 만료되거나 이미
    다른 탭에서 소모된 토큰을 놓칠 수 있다."""
    if not raw_token:
        return None
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, user_id, expires_at FROM password_reset_tokens "
            "WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()",
            (token_hash,),
        )
        return cur.fetchone()


def consume_reset_token(token_id: int, user_id: int, new_password_hash: str) -> int:
    """비밀번호 교체 + 토큰 소모 + 전 기기 강제 로그아웃을 한 커넥션(get_cursor
    블록)에서 실행한다 — db.get_cursor()는 with 블록이 정상 종료될 때만 commit하고
    예외 시 rollback하므로, 세 쿼리가 원자적으로 전부 적용되거나 전부 취소된다
    (예: 세션 삭제 도중 DB 오류가 나서 비밀번호만 바뀌고 옛 세션이 살아있는
    상태가 되는 것을 막기 위함).

    비밀번호 재설정 후 전 세션을 지우는 이유: 공격자가 이미 훔친 세션 쿠키를
    들고 있었다면, 비밀번호만 바꾸고 세션은 그대로 두면 그 쿠키로 계속 로그인된
    채 남을 수 있다 — 자격증명 재설정의 표준 관행대로 모든 기기에서 강제
    로그아웃시켜야 실질적인 보안 조치가 된다."""
    with get_cursor() as cur:
        cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (new_password_hash, user_id))
        cur.execute("UPDATE password_reset_tokens SET used_at = now() WHERE id = %s", (token_id,))
        cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
        deleted = cur.rowcount
    return deleted
