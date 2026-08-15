"""Google OAuth 2.0 로그인 — Phase 2.

왜 서버-사이드 authorization code flow인가: id_token의 JWT 서명을 우리가 직접
검증하려면 새 크립토 의존성(예: PyJWT + cryptography, JWKS 캐싱)이 필요한데
과제 제약상 새 의존성을 추가할 수 없다. 대신 access_token으로 Google의
userinfo 엔드포인트를 직접 호출해 프로필을 받는다 — access_token 자체가
Google이 TLS로만 전달하는 비밀이므로 위조가 불가능하고, code→token 교환도
서버-서버(client_secret 포함, TLS)라 브라우저에 비밀이 노출되지 않는다.
이것이 새 서명 검증 코드 없이 안전하게 구현 가능한 표준 패턴이다.

이 모듈은 GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET이 .env에 없으면
google_enabled() == False를 반환한다 — 자격증명이 아직 없는 launch 상태에서
사이트가 지금과 완전히 동일하게 동작해야 한다는 요구사항 때문(main.py의 라우트가
이 값을 보고 404를 반환하도록 되어 있음).
"""
import os
import secrets
from pathlib import Path
from urllib.parse import urlencode

import requests

from base_url import get_base_url

# finance_dart.ENV_FILE과 동일 경로 — webui.service는 ProtectHome=read-only라
# 이 파일에 쓸 수는 없지만 읽기는 가능하다(finance_dart._load_key()와 같은 패턴).
ENV_FILE = Path("/home/ubuntu/webui_finance/.env")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

# 배포 도메인은 APP_BASE_URL 환경변수로 설정한다(미설정 시 로컬 개발 기본값
# http://localhost:8000 — base_url.py 참고). 이 값은 반드시 Google Cloud
# Console의 OAuth 클라이언트 설정에 "승인된 리디렉션 URI"로 정확히 일치하게
# 등록되어야 한다.
REDIRECT_URI = f"{get_base_url()}/auth/google/callback"


def _load_env_var(name: str):
    """finance_dart._load_key()와 동일한 파싱 패턴: 프로세스 환경변수 우선,
    없으면 .env 파일을 직접 파싱한다."""
    val = os.environ.get(name)
    if val:
        return val.strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith(name):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _client_id():
    return _load_env_var("GOOGLE_CLIENT_ID")


def _client_secret():
    return _load_env_var("GOOGLE_CLIENT_SECRET")


def google_enabled() -> bool:
    """둘 다 있어야 True — 하나만 있으면 설정 실수이므로 비활성 취급해
    /login에 반쪽짜리 기능이 노출되는 것을 막는다."""
    return bool(_client_id()) and bool(_client_secret())


def new_state() -> str:
    """OAuth CSRF 방어용 state — 콜백에서 쿠키에 저장해둔 값과 대조한다."""
    return secrets.token_urlsafe(24)


def verify_state(cookie_state, query_state) -> bool:
    """상수 시간 비교로 state 일치 여부 확인. 어느 한쪽이 없거나 빈 문자열이면
    무조건 실패(둘 다 채워져 있어야 의미있는 비교)."""
    if not cookie_state or not query_state:
        return False
    return secrets.compare_digest(cookie_state, query_state)


def build_auth_url(state: str) -> str:
    params = {
        "client_id": _client_id(),
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def exchange_code(code: str) -> dict:
    """authorization code를 access_token으로 교환 — 서버-서버, client_secret 포함.
    실패(4xx/5xx)는 raise_for_status()로 예외를 던져 호출부(main.py)가
    login_failure 감사로그를 남기고 사용자에게 안내 메시지를 보이게 한다."""
    resp = requests.post(
        TOKEN_URL,
        data={
            "code": code,
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def fetch_userinfo(access_token: str) -> dict:
    resp = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()
