"""고객/PII 데이터 헬퍼 — customer.profiles 전용.

왜 auth.py/finance.py와 분리된 모듈인가: customer.profiles는 이메일·구글 계정
식별자·동의 시각처럼 PIPA(개인정보보호법) 적용 대상인 PII를 담는다. 이 데이터의
CRUD를 별도 모듈에 모아두면, 나중에 열람권(제35조) 대응이나 파기 의무(제21조)
이행을 위한 코드 경로를 감사할 때 이 파일 하나만 보면 되고, 인증 로직(auth.py)이나
재무 캐시 로직(finance.py)을 뒤질 필요가 없다.
"""
import re
from datetime import datetime, timezone

from db import get_cursor
from security import new_token

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def get_profile(user_id: int):
    """user_id의 customer.profiles 행을 반환(없으면 None)."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM customer.profiles WHERE user_id = %s",
            (user_id,),
        )
        return cur.fetchone()


def upsert_profile(user_id: int, **fields):
    """user_id 행을 없으면 만들고 있으면 갱신. updated_at은 항상 now()로 찍는다.

    fields로 임의 컬럼을 받되, 화이트리스트에 없는 키는 무시한다 — 호출부의
    실수(오타 키)로 컬럼명이 문자열 조합되는 지점에 엉뚱한 값이 들어가는 것을
    막기 위함(값 자체는 파라미터 바인딩되지만 컬럼명은 화이트리스트가 필요).
    """
    allowed = {
        "email", "email_verified", "google_sub", "display_name",
        "picture_url", "consent_tos_at", "consent_privacy_at",
        "marketing_opt_in",
    }
    cols = [k for k in fields if k in allowed]
    if not cols:
        with get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO customer.profiles (user_id)
                VALUES (%s)
                ON CONFLICT (user_id) DO NOTHING
                """,
                (user_id,),
            )
        return

    insert_cols = ", ".join(["user_id"] + cols)
    insert_vals = ", ".join(["%s"] * (len(cols) + 1))
    update_set = ", ".join([f"{c} = EXCLUDED.{c}" for c in cols] + ["updated_at = now()"])
    params = [user_id] + [fields[c] for c in cols]

    with get_cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO customer.profiles ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (user_id) DO UPDATE SET {update_set}
            """,
            params,
        )


def find_user_by_google_sub(sub: str):
    """google_sub로 (users 조인 결과: user_id/username/role/display_name) 찾는다."""
    if not sub:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT u.id AS user_id, u.username, u.role, u.display_name
            FROM customer.profiles p
            JOIN public.users u ON u.id = p.user_id
            WHERE p.google_sub = %s
            """,
            (sub,),
        )
        return cur.fetchone()


def username_exists(username: str) -> bool:
    """대소문자 무시 아이디 중복 확인 — 회원가입 폼에서 친절한 에러 메시지를
    보여주기 위한 사전 조회. 이 체크와 실제 INSERT 사이에는 경합(TOCTOU) 여지가
    남아있으므로(동시에 같은 아이디로 두 요청이 들어오는 경우), 최종 방어선은
    users_username_key UNIQUE 제약 위반을 호출부(main.py signup_submit)에서
    psycopg2.errors.UniqueViolation으로 잡는 것이다 — 이 함수는 그 전에 흔한
    경우(단순 중복)를 500 없이 안내하기 위한 UX 개선용일 뿐이다."""
    if not username:
        return False
    with get_cursor() as cur:
        cur.execute("SELECT 1 FROM public.users WHERE lower(username) = lower(%s)", (username,))
        return cur.fetchone() is not None


def get_username(user_id: int):
    """user_id -> username. 비밀번호 재설정 완료 확인메일처럼 customer.profiles가
    아니라 public.users 쪽 값(username)만 필요한 짧은 조회를 위한 헬퍼 — get_profile은
    customer.profiles 컬럼만 반환하므로 별도로 둔다."""
    with get_cursor() as cur:
        cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return row["username"] if row else None


def find_user_by_username(username: str):
    """대소문자 무시 아이디 조회 — 비밀번호 찾기(아이디+이메일 조합 확인)용.
    find_user_by_email과 달리 customer.profiles를 거치지 않고 public.users만
    조회한다(아직 프로필이 없는 계정도 아이디 찾기 대상이어야 하므로)."""
    if not username:
        return None
    with get_cursor() as cur:
        cur.execute(
            "SELECT id AS user_id, username, role, display_name "
            "FROM public.users WHERE lower(username) = lower(%s)",
            (username,),
        )
        return cur.fetchone()


def create_user_password(username: str, password_hash: str):
    """비밀번호 로그인 회원가입 — role은 항상 'user'로 고정한다(관리자 승격은
    이 경로로 절대 할 수 없어야 함). UNIQUE(username) 위반은 여기서 잡지 않고
    그대로 올린다 — 호출부가 psycopg2.errors.UniqueViolation을 안전망으로
    처리하도록(위 username_exists 사전 체크와 이 함수 사이의 경합 대비)."""
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO public.users (username, password_hash, role) "
            "VALUES (%s, %s, 'user') RETURNING id, username, role, display_name",
            (username, password_hash),
        )
        row = cur.fetchone()
    return {"user_id": row["id"], "username": row["username"],
            "role": row["role"], "display_name": row["display_name"]}


def find_user_by_email(email: str):
    """검증된 이메일로 기존 계정을 찾는다(신규 구글 로그인을 기존 계정에 연결할 때).

    비밀번호 회원가입(main.py signup_submit)의 이메일 중복 체크에도 재사용한다 —
    단, 그 흐름은 이메일이 "이미 가입됨"을 사용자에게 그대로 알려주는 게 UX상
    맞다(로그인/비밀번호 찾기로 안내). 반대로 비밀번호 찾기(forgot-password)와
    아이디 찾기(find-username)는 계정 존재 여부 자체가 열거 공격 표면이 되므로
    이 함수의 결과를 응답 문구에 절대 드러내지 않고 항상 동일한 안내만 보여준다
    — 같은 조회 함수라도 호출부의 노출 정책이 다르다는 점에 유의."""
    if not email:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT u.id AS user_id, u.username, u.role, u.display_name
            FROM customer.profiles p
            JOIN public.users u ON u.id = p.user_id
            WHERE p.email = %s
            """,
            (email,),
        )
        return cur.fetchone()


def record_consent(user_id: int, tos: bool = True, privacy: bool = True):
    """이용약관/개인정보처리방침 동의 시각을 기록. Phase 5 설계상 구글 로그인 =
    두 문서 동의로 간주하므로, 콜백 성공 시 이 함수를 호출해 근거자료를 남긴다."""
    now = datetime.now(timezone.utc)
    fields = {}
    if tos:
        fields["consent_tos_at"] = now
    if privacy:
        fields["consent_privacy_at"] = now
    if fields:
        upsert_profile(user_id, **fields)


def delete_customer_data(user_id: int):
    """PIPA 파기 의무 대응 — customer.profiles 행을 삭제한다.

    public.users 행은 남긴다: 세션·감사로그(audit_log)·조회이력(user_views) 등이
    users.id를 참조하므로, users 행까지 지우면 audit_log의 ON DELETE SET NULL
    정책 때문에 '누가' 했는지 추적이 끊긴다. 파기 대상은 PII(customer.profiles)
    이지 보안 감사 기록이 아니다.
    """
    with get_cursor() as cur:
        cur.execute("DELETE FROM customer.profiles WHERE user_id = %s", (user_id,))


def _slugify(local_part: str) -> str:
    """이메일 로컬파트 → 아이디 후보. 영숫자 외 문자는 밑줄로 뭉개고, 빈 결과는
    'user'로 대체해 항상 유효한 후보 문자열을 보장한다."""
    s = _SLUG_RE.sub("_", (local_part or "").lower()).strip("_")
    return s or "user"


def _unique_username(cur, base: str) -> str:
    """base, base2, base3 ... 순으로 시도해 users.username UNIQUE 제약을 피한다."""
    candidate = base
    n = 1
    while True:
        cur.execute("SELECT 1 FROM public.users WHERE username = %s", (candidate,))
        if not cur.fetchone():
            return candidate
        n += 1
        candidate = f"{base}{n}"


def create_user_from_google(email: str, name: str, sub: str, email_verified: bool, picture: str):
    """신규 계정 생성(google_sub도 검증된 이메일도 기존 계정과 안 맞을 때의 경로).

    password_hash에는 argon2 해시 형식이 아닌 임의 토큰을 넣는다 —
    security.verify_password()가 형식 불일치를 InvalidHashError로 잡아 항상
    False를 반환하므로, 이 계정은 비밀번호 로그인 경로로는 영원히 들어올 수
    없다(구글 로그인 전용 계정이 된다).
    """
    base_slug = _slugify((email.split("@")[0] if email else sub))
    with get_cursor() as cur:
        username = _unique_username(cur, base_slug)
        cur.execute(
            "INSERT INTO public.users (username, password_hash, role, display_name) "
            "VALUES (%s, %s, 'user', %s) RETURNING id, username, role, display_name",
            (username, new_token(32), name),
        )
        row = cur.fetchone()
    user_id = row["id"]
    upsert_profile(
        user_id, email=email, email_verified=email_verified,
        google_sub=sub, display_name=name, picture_url=picture,
    )
    record_consent(user_id)
    return {"user_id": user_id, "username": row["username"],
            "role": row["role"], "display_name": row["display_name"]}
