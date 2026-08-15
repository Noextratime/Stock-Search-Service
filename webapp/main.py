from pathlib import Path

from fastapi import FastAPI, Request, Form, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
import psycopg2.errors

from auth import (
    authenticate, create_session, destroy_session, load_session,
    require_login, set_auth_cookies, clear_auth_cookies,
    verify_csrf_double_submit, verify_csrf, get_client_ip,
    create_password_reset_token, find_valid_reset_token, consume_reset_token,
)
from security import new_token, hash_password
import finance
import finance_dart
import finance_edgar
import customer
import google_oauth
import mailer
import settings as site_settings
from base_url import get_base_url
import json
import re
from datetime import timezone, timedelta
from urllib.parse import quote
from markupsafe import Markup, escape

BASE_DIR = Path(__file__).resolve().parent

limiter = Limiter(key_func=get_client_ip)

app = FastAPI(title="Hermes Web UI")
app.state.limiter = limiter

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _compute_asset_version() -> str:
    """정적 자산 캐시버스팅용 버전 문자열 — Phase 6: /static/*에 Caddy가
    1년(max-age=31536000, immutable) 캐시를 걸게 되므로, 파일 내용이 바뀌었을 때
    브라우저가 그걸 알아채려면 URL 자체(쿼리스트링 ?v=...)가 달라져야 한다.
    tailwind.min.css/chart.umd.min.js 두 파일의 mtime 중 더 최근 것을 정수
    타임스탬프로 써서, 둘 중 하나라도 갱신되면 버전 문자열이 바뀌게 한다.

    기동 시점 1회 계산인 이유이자 주의사항: rebuild_css.sh로 CSS를 새로 배포해도
    이미 떠 있는 uvicorn 프로세스는 이 값을 재계산하지 않는다(계속 떠 있는 한
    재계산할 계기가 없음). 그래서 rebuild_css.sh 실행 후에는 반드시
    `sudo systemctl restart webui.service`까지 해야 새 버전 문자열이 템플릿에
    반영된다 — 재시작 전까지는 파일은 이미 새 것이어도 옛 ?v= 값을 계속 내보내
    브라우저가 immutable 캐시를 이유로 옛 파일을 계속 쓰게 된다(치명적이진
    않지만 새 클래스가 안 보이는 원인이 될 수 있음. rebuild_css.sh 마지막
    안내 메시지에도 이 절차를 명시해둠)."""
    paths = [BASE_DIR / "static" / "tailwind.min.css", BASE_DIR / "static" / "chart.umd.min.js"]
    mtimes = [p.stat().st_mtime for p in paths if p.is_file()]
    if not mtimes:
        return "0"
    return str(int(max(mtimes)))


templates.env.globals["asset_v"] = _compute_asset_version()


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    """slowapi 기본 핸들러는 raw JSON을 반환해 사이트 테마와 무관한 '에러'처럼
    보인다 — 사용자에게 실제로 무슨 일인지, 언제 다시 되는지 알려주는 화면으로 대체.
    예외 핸들러는 원래 라우트의 Depends(require_login) 결과를 못 받으므로 세션을
    직접 로드해 헤더(active/user)가 평소와 동일하게 보이도록 한다."""
    user = load_session(request)
    resp = templates.TemplateResponse(
        request, "rate_limited.html",
        {"user": user, "detail": str(exc.detail)}, status_code=429,
    )
    return resp


def _num_fmt(v):
    """숫자에 천단위 구분, 정수는 소수점 제거."""
    if v is None or v == "":
        return "—"
    if isinstance(v, (int, float)):
        if float(v).is_integer():
            return f"{int(v):,}"
        return f"{v:,.1f}"
    return v


templates.env.filters["num"] = _num_fmt

KST = timezone(timedelta(hours=9))


def _kst_fmt(dt):
    """DB는 UTC(timestamptz)로 저장 — 표시는 한국 시간 기준으로 변환."""
    if dt is None:
        return "—"
    return dt.astimezone(KST).strftime("%m-%d %H:%M")


templates.env.filters["kst"] = _kst_fmt


def _setting_fmt(v):
    """site_settings 값 렌더링 필터 — terms.html/privacy.html의
    "[[운영자 정보 입력 필요: ...]]" 자리에 쓴다.

    값이 있으면 escape()로 이스케이프해서 반환한다: 이 값은 사용자가 웹 폼으로
    입력하는 게 아니라 운영자가 manage.py setinfo(서버 쉘)로 직접 넣는 값이라
    XSS 삽입 경로 자체가 없지만, 그래도 만약 운영자가 실수로 <,>,& 등을 입력해도
    이용약관/개인정보처리방침이라는 법적 문서 레이아웃이 깨지지 않도록 방어적으로
    이스케이프한다.
    값이 없으면(NULL) 조용히 빈칸을 보여주는 대신 [미입력]을 노란색으로 표시한다
    — 법적 문서에서 운영자 정보가 조용히 빈칸으로 남는 것은, 아직 안 채웠다는
    사실을 명시적으로 드러내는 것보다 훨씬 나쁘다(사용자가 '원래 이렇게 비어
    있나 보다'라고 오해할 수 있음). Markup으로 감싸 반환해야 Jinja2 autoescape가
    이 HTML 조각을 다시 이스케이프하지 않는다."""
    if v:
        return escape(v)
    return Markup('<span class="text-amber-400">[미입력]</span>')


templates.env.filters["setting"] = _setting_fmt


def _rag_cite_fmt(answer, citations):
    """RAG 답변(LLM 생성 텍스트) 렌더링 필터 — _setting_fmt과 동일한 패턴(escape
    후 마크업만 안전하게 주입)을 따르되 이유가 다르다: _setting_fmt의 입력은
    운영자가 서버 쉘로만 넣을 수 있어 XSS 삽입 경로가 사실상 없지만, 여기 answer는
    LLM(모델)이 생성한 자유 텍스트이고 그 생성 과정엔 검색된 텔레그램/PDF 원문
    (제3자 문서, 신뢰 불가)이 컨텍스트로 섞여 들어간다 — 즉 프롬프트 인젝션으로
    원문에 <script> 등이 심겨 있었다면 LLM이 그걸 그대로(혹은 변형해) 출력에
    옮길 가능성을 배제할 수 없다. 그래서 순서를 반드시 이렇게 지킨다:
      1) markupsafe.escape()로 전체를 먼저 이스케이프 (여기서 <,>,& 등은 전부
         무력화된다 — 이 시점 이후 원문에 진짜 HTML 태그가 있었어도 이미 텍스트다)
      2) 이스케이프된 "안전한" 문자열 위에서만 정규식으로 우리가 만든 인용
         마크업(<sup><a>)을 주입한다 — 이스케이프 이전에 치환하면 위 1)이
         무력화되므로 순서가 바뀌면 안 된다.
      3) Markup()으로 감싸 Jinja autoescape가 우리가 만든 안전한 결과를 다시
         이스케이프하지 않게 한다.

    citations는 rag_jobs.citations(jsonb 배열, 각 원소가 실제 chunk_id) —
    본문의 [chunk_id] 표기가 이 배열에 있는 값이면(=검증 가능한 인용) 근거
    카드로 스크롤되는 링크로 바꾸고, 링크 텍스트는 원문 chunk_id 대신 보기 쉬운
    순번(1, 2, ...)으로 바꿔 보여준다. citations에 없는 [숫자]는 (verify 단계가
    "invalid_cites"로 잡아내는 바로 그 경우이므로) 링크를 걸지 않고 이스케이프된
    원문 그대로 둔다 — 존재하지 않는 근거로 안내하는 것보다 안전하다."""
    if not answer:
        return ""
    safe = str(escape(answer))
    cite_map = {}
    for i, cid in enumerate(citations or []):
        cite_map[str(cid)] = i + 1

    def _repl(m):
        cid = m.group(1)
        ordinal = cite_map.get(cid)
        if ordinal is None:
            return m.group(0)
        return (f'<sup><a href="#src-{cid}" '
                f'class="text-indigo-400 hover:text-indigo-300">'
                f'[{ordinal}]</a></sup>')

    return Markup(re.sub(r"\[(\d+)\]", _repl, safe))


templates.env.filters["rag_cite"] = _rag_cite_fmt


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """공개 전환 점검에서 발견한 공백 — 검색엔진이 /finance/*(개인 조회결과)·
    /finance/*·/me·/auth/* 같은 로그인 전용·개인정보 경로까지 크롤링해 색인할
    수 있었다(전부 require_login이라 실제 데이터가 새진 않지만, URL 구조·
    응답코드 패턴 자체가 노출되는 건 불필요한 정찰 표면이다). 정적 파일이
    아니라 라우트로 두는 이유: 향후 경로가 늘어도 이 목록만 갱신하면 되고,
    site_settings 등 동적 값을 나중에 넣기도 쉽다."""
    lines = [
        "User-agent: *",
        "Disallow: /finance/",
        "Disallow: /me",
        "Disallow: /auth/",
        "Allow: /$",
        "Allow: /login",
        "Allow: /terms",
        "Allow: /privacy",
    ]
    return "\n".join(lines) + "\n"


@app.get("/.well-known/security.txt", response_class=PlainTextResponse)
async def security_txt():
    """RFC 9116 — 보안 연구자가 취약점을 공개 이슈트래커가 아니라 정해진
    채널로 신고할 수 있게 하는 표준 파일. operator_contact가 아직 미입력이면
    /privacy로 안내한다(연락처를 지어내지 않고, 다른 페이지처럼 미완성 상태를
    솔직히 드러내는 이 프로젝트의 원칙과 일관되게)."""
    contact = site_settings.get_settings().get("operator_contact")
    contact_line = f"Contact: mailto:{contact}" if contact else f"Contact: {get_base_url()}/privacy"
    lines = [
        contact_line,
        "Expires: 2027-12-31T00:00:00.000Z",
        "Preferred-Languages: ko, en",
    ]
    return "\n".join(lines) + "\n"


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, msg: str = None):
    if load_session(request):
        return RedirectResponse("/finance", status_code=303)
    csrf = new_token(24)
    resp = templates.TemplateResponse(
        request, "login.html",
        {"csrf_token": csrf, "google_enabled": google_oauth.google_enabled(), "info": msg},
    )
    resp.set_cookie("csrf_token", csrf, httponly=False, secure=True, samesite="lax", max_age=600, path="/")
    return resp


@app.post("/login")
@limiter.limit("5/minute")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
):
    if not verify_csrf_double_submit(request, csrf_token):
        csrf = new_token(24)
        resp = templates.TemplateResponse(
            request, "login.html",
            {"csrf_token": csrf, "error": "요청이 만료되었습니다. 다시 시도해주세요.",
             "google_enabled": google_oauth.google_enabled()},
            status_code=400,
        )
        resp.set_cookie("csrf_token", csrf, httponly=False, secure=True, samesite="lax", max_age=600, path="/")
        return resp

    user = authenticate(username, password)
    if not user:
        # 비밀번호는 절대 로그에 남기지 않는다 — 시도한 아이디만 detail에 기록해
        # 무차별 대입/계정 열거 시도를 나중에 감사로그에서 추적할 수 있게 한다.
        finance.log_audit("login_failure", detail={"attempted_username": username}, request=request)
        csrf = new_token(24)
        resp = templates.TemplateResponse(
            request, "login.html",
            {"csrf_token": csrf, "error": "아이디 또는 비밀번호가 올바르지 않습니다.",
             "google_enabled": google_oauth.google_enabled()},
            status_code=401,
        )
        resp.set_cookie("csrf_token", csrf, httponly=False, secure=True, samesite="lax", max_age=600, path="/")
        return resp

    # authenticate()는 users 원본 행을 그대로 반환하므로 키가 "id"다(세션 조인
    # 결과의 "user_id"와 다름) — finance.log_audit이 두 키 모양을 모두 허용한다.
    finance.log_audit("login_success", user=user, request=request)
    session_id, csrf = create_session(user["id"], request)
    resp = RedirectResponse("/finance", status_code=303)
    set_auth_cookies(resp, session_id, csrf)
    return resp


def _short_lived_csrf_cookie(resp, csrf: str):
    """로그인 전(세션 없는) 폼들의 CSRF 쿠키 설정 — login_form의 패턴을 그대로
    재사용한다(짧은 max_age=600초: 폼을 오래 열어두고 방치하다 제출하면 다시
    시도하라는 안내가 뜨는 정도가, 이 쿠키를 세션처럼 오래 살려두는 것보다 안전)."""
    resp.set_cookie("csrf_token", csrf, httponly=False, secure=True, samesite="lax", max_age=600, path="/")
    return resp


_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,30}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    if load_session(request):
        return RedirectResponse("/finance", status_code=303)
    csrf = new_token(24)
    resp = templates.TemplateResponse(request, "signup.html", {"csrf_token": csrf})
    return _short_lived_csrf_cookie(resp, csrf)


def _signup_rerender(request, error, status_code, username="", email=""):
    csrf = new_token(24)
    resp = templates.TemplateResponse(
        request, "signup.html",
        {"csrf_token": csrf, "error": error, "username": username, "email": email},
        status_code=status_code,
    )
    return _short_lived_csrf_cookie(resp, csrf)


@app.post("/signup")
@limiter.limit("5/hour")
def signup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    email: str = Form(...),
    agree: str = Form(""),
    csrf_token: str = Form(...),
):
    username = username.strip()
    email = email.strip()

    if not verify_csrf_double_submit(request, csrf_token):
        return _signup_rerender(request, "요청이 만료되었습니다. 다시 시도해주세요.", 400, username, email)

    if not _USERNAME_RE.match(username):
        return _signup_rerender(request, "아이디는 3~30자의 영문/숫자/밑줄(_)만 가능합니다.", 400, username, email)
    if len(password) < 8:
        return _signup_rerender(request, "비밀번호는 최소 8자 이상이어야 합니다.", 400, username, email)
    if password != password_confirm:
        return _signup_rerender(request, "비밀번호가 일치하지 않습니다.", 400, username, email)
    if not _EMAIL_RE.match(email):
        return _signup_rerender(request, "올바른 이메일 형식이 아닙니다.", 400, username, email)
    if not agree:
        return _signup_rerender(request, "약관 동의가 필요합니다.", 400, username, email)

    # 대소문자 무시 사전 체크 — 실제 UNIQUE 제약(users_username_key)은 대소문자를
    # 구분하므로, 이 체크가 없으면 "abc"와 "ABC"가 서로 다른 계정으로 허용되어
    # 로그인 화면에서 혼란을 준다(사람이 아이디를 기억할 때 대소문자를 구분해
    # 기억하지 않는다는 실사용 관찰).
    if customer.username_exists(username):
        return _signup_rerender(request, "이미 사용 중인 아이디입니다.", 400, username, email)

    # 이메일 중복은 여기서는 그대로 알려준다(회원가입 UX 우선) — 이 판단은
    # forgot-password/find-username의 "절대 알려주지 않는다" 원칙과 반대다.
    # 이유: 여기서는 이미 "이 아이디로 가입을 시도한 사람"이 폼을 채우고 있는
    # 시점이라 열거 공격의 이득이 적고(공격자가 이미 임의 이메일 목록을 총알로
    # 회원가입 폼에 넣어야 함 = 계정을 실제로 만들어야 함, rate limit 대상),
    # 반대로 알려주지 않으면 실사용자가 "왜 가입이 계속 안 되지"로 헷갈린다.
    if customer.find_user_by_email(email):
        return _signup_rerender(
            request, "이미 가입된 이메일입니다 — 로그인하거나 비밀번호 찾기를 이용하세요.", 400, username, email,
        )

    try:
        new_user = customer.create_user_password(username, hash_password(password))
    except psycopg2.errors.UniqueViolation:
        # 위 username_exists 사전 체크와 이 INSERT 사이의 경합(동시 가입) 안전망.
        return _signup_rerender(request, "이미 사용 중인 아이디입니다.", 400, username, email)

    user_id = new_user["user_id"]
    customer.upsert_profile(user_id, email=email, email_verified=False)
    customer.record_consent(user_id)

    # 단순화 기록: email_verified=False를 이번 단계에서는 로그인 게이트로 쓰지
    # 않는다(별도 인증 링크 발송/클릭 흐름은 이번 과제 범위가 아니라 가입+재설정만
    # 다룬다) — 나중에 이메일 인증을 강제하려면 이 플래그를 require_login 등에서
    # 검사하는 별도 작업이 필요하다.
    try:
        mailer.send_user_email(
            email,
            "Hermes 재무분석 — 가입을 환영합니다",
            f"{username}님, Hermes 재무분석 서비스 가입을 환영합니다.\n\n"
            "비밀번호를 잊으신 경우 로그인 페이지의 '비밀번호를 잊으셨나요?' 링크로 "
            "언제든 재설정하실 수 있습니다.",
        )
    except Exception:
        # mailer.send_user_email 자체가 이미 모든 예외를 삼키지만, 이메일 발송이
        # 회원가입 성공을 절대 막아서는 안 된다는 원칙을 이중으로 지킨다.
        pass

    finance.log_audit(
        "signup", user={"user_id": user_id, "username": username},
        detail={"method": "password"}, request=request,
    )

    session_id, session_csrf = create_session(user_id, request)
    resp = RedirectResponse("/finance", status_code=303)
    set_auth_cookies(resp, session_id, session_csrf)
    return resp


_FORGOT_PW_CONFIRM = "입력하신 정보가 등록된 계정과 일치하면 재설정 링크를 이메일로 보내드렸습니다."
_FIND_USERNAME_CONFIRM = "입력하신 이메일이 등록된 계정과 일치하면 아이디를 이메일로 보내드렸습니다."


@app.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_form(request: Request):
    if load_session(request):
        return RedirectResponse("/finance", status_code=303)
    csrf = new_token(24)
    resp = templates.TemplateResponse(request, "forgot_password.html", {"csrf_token": csrf})
    return _short_lived_csrf_cookie(resp, csrf)


@app.post("/forgot-password")
@limiter.limit("5/hour")
def forgot_password_submit(
    request: Request,
    username: str = Form(...),
    email: str = Form(...),
    csrf_token: str = Form(...),
):
    csrf = new_token(24)
    if not verify_csrf_double_submit(request, csrf_token):
        resp = templates.TemplateResponse(
            request, "forgot_password.html",
            {"csrf_token": csrf, "error": "요청이 만료되었습니다. 다시 시도해주세요."},
            status_code=400,
        )
        return _short_lived_csrf_cookie(resp, csrf)

    # 아래 블록 전체를 관통하는 단 하나의 원칙: 실제 일치든, 아이디 없음이든,
    # 이메일 불일치든, 도중 예외든 — 사용자에게 보이는 응답(상태코드·문구)은
    # 완전히 동일해야 한다(계정 존재 여부 열거 방지). 그래서 실제 조회/발송
    # 로직 전체를 try로 감싸고, 성패와 무관하게 항상 같은 confirmation 템플릿을
    # 마지막에 한 번만 반환한다.
    try:
        user_row = customer.find_user_by_username(username.strip())
        if user_row:
            profile = customer.get_profile(user_row["user_id"])
            profile_email = ((profile or {}).get("email") or "").strip()
            if profile_email and profile_email.lower() == email.strip().lower():
                raw_token = create_password_reset_token(user_row["user_id"])
                reset_url = f"{get_base_url()}/reset-password?token={raw_token}"
                try:
                    mailer.send_user_email(
                        profile_email,
                        "Hermes 재무분석 — 비밀번호 재설정",
                        f"{user_row['username']}님, 아래 링크에서 비밀번호를 재설정하세요 "
                        f"(30분간 유효):\n\n{reset_url}\n\n"
                        "본인이 요청하지 않았다면 이 메일은 무시하셔도 됩니다.",
                    )
                except Exception:
                    pass
                finance.log_audit("password_reset_requested", user=user_row, request=request)
            else:
                # 아이디는 맞지만 이메일이 틀린 경우 — 실제 요청이 아니라 추측
                # 시도이므로 이름이 다른 이벤트로 남긴다(남용 모니터링용, 실제
                # 재설정 요청 통계와 섞이지 않도록).
                finance.log_audit(
                    "password_reset_attempt_no_match", request=request,
                    detail={"attempted_username": username},
                )
        else:
            finance.log_audit(
                "password_reset_attempt_no_match", request=request,
                detail={"attempted_username": username},
            )
    except Exception:
        pass

    resp = templates.TemplateResponse(
        request, "forgot_password.html",
        {"csrf_token": csrf, "info": _FORGOT_PW_CONFIRM},
    )
    return _short_lived_csrf_cookie(resp, csrf)


@app.get("/reset-password", response_class=HTMLResponse)
def reset_password_form(request: Request, token: str = None):
    if load_session(request):
        return RedirectResponse("/finance", status_code=303)
    if not token or not find_valid_reset_token(token):
        return templates.TemplateResponse(request, "reset_password_invalid.html", {}, status_code=400)
    csrf = new_token(24)
    resp = templates.TemplateResponse(request, "reset_password.html", {"csrf_token": csrf, "token": token})
    return _short_lived_csrf_cookie(resp, csrf)


@app.post("/reset-password")
def reset_password_submit(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    csrf_token: str = Form(...),
):
    csrf = new_token(24)
    if not verify_csrf_double_submit(request, csrf_token):
        resp = templates.TemplateResponse(
            request, "reset_password.html",
            {"csrf_token": csrf, "token": token, "error": "요청이 만료되었습니다. 다시 시도해주세요."},
            status_code=400,
        )
        return _short_lived_csrf_cookie(resp, csrf)

    # GET 시점의 검증이 POST까지 이어진다고 신뢰하지 않고 반드시 다시 조회한다 —
    # 그 사이 만료되었거나(30분 경과) 다른 탭에서 이미 소모되었을 수 있다.
    token_row = find_valid_reset_token(token)
    if not token_row:
        return templates.TemplateResponse(request, "reset_password_invalid.html", {}, status_code=400)

    if len(password) < 8:
        resp = templates.TemplateResponse(
            request, "reset_password.html",
            {"csrf_token": csrf, "token": token, "error": "비밀번호는 최소 8자 이상이어야 합니다."},
            status_code=400,
        )
        return _short_lived_csrf_cookie(resp, csrf)
    if password != password_confirm:
        resp = templates.TemplateResponse(
            request, "reset_password.html",
            {"csrf_token": csrf, "token": token, "error": "비밀번호가 일치하지 않습니다."},
            status_code=400,
        )
        return _short_lived_csrf_cookie(resp, csrf)

    consume_reset_token(token_row["id"], token_row["user_id"], hash_password(password))
    finance.log_audit(
        "password_reset_completed", user={"user_id": token_row["user_id"]}, request=request,
    )

    # 재설정 "완료" 확인메일 — 지금까지는 재설정 "요청"(링크) 메일만 있었고 실제
    # 변경 완료 시점엔 아무 통지가 없었다. 본인이 아닌 제3자가 비밀번호를 바꿨을
    # 경우(예: 유출된 재설정 링크를 다른 사람이 먼저 클릭) 계정 소유자가 알아챌
    # 유일한 신호이므로 보안상 필수 — 발송 실패는 재설정 자체를 막지 않는다.
    try:
        profile = customer.get_profile(token_row["user_id"])
        to_email = (profile or {}).get("email")
        username = customer.get_username(token_row["user_id"])
        if to_email:
            mailer.send_user_email(
                to_email,
                "Hermes 재무분석 — 비밀번호가 변경되었습니다",
                f"{username or ''}님, 방금 비밀번호가 재설정되어 계정의 모든 로그인 "
                "세션이 종료되었습니다.\n\n"
                "본인이 요청한 게 아니라면 즉시 비밀번호를 다시 재설정하고, "
                "운영자에게 문의해주세요.",
            )
    except Exception:
        pass

    return RedirectResponse(
        f"/login?msg={quote('비밀번호가 재설정되었습니다. 다시 로그인해주세요.')}", status_code=303,
    )


@app.get("/find-username", response_class=HTMLResponse)
def find_username_form(request: Request):
    if load_session(request):
        return RedirectResponse("/finance", status_code=303)
    csrf = new_token(24)
    resp = templates.TemplateResponse(request, "find_username.html", {"csrf_token": csrf})
    return _short_lived_csrf_cookie(resp, csrf)


@app.post("/find-username")
@limiter.limit("5/hour")
def find_username_submit(request: Request, email: str = Form(...), csrf_token: str = Form(...)):
    csrf = new_token(24)
    if not verify_csrf_double_submit(request, csrf_token):
        resp = templates.TemplateResponse(
            request, "find_username.html",
            {"csrf_token": csrf, "error": "요청이 만료되었습니다. 다시 시도해주세요."},
            status_code=400,
        )
        return _short_lived_csrf_cookie(resp, csrf)

    # forgot-password와 동일한 열거 방지 원칙 — 조회/발송 전체를 try로 감싸고
    # 성패 무관하게 항상 같은 confirmation 문구만 보여준다.
    try:
        user_row = customer.find_user_by_email(email.strip())
        if user_row:
            try:
                mailer.send_user_email(
                    email.strip(),
                    "Hermes 재무분석 — 아이디 안내",
                    f"요청하신 계정의 아이디는 다음과 같습니다: {user_row['username']}\n\n"
                    "비밀번호가 기억나지 않으신다면 로그인 페이지의 "
                    "'비밀번호를 잊으셨나요?' 링크를 이용하세요.",
                )
            except Exception:
                pass
            finance.log_audit("find_username_requested", user=user_row, request=request)
    except Exception:
        pass

    resp = templates.TemplateResponse(
        request, "find_username.html",
        {"csrf_token": csrf, "info": _FIND_USERNAME_CONFIRM},
    )
    return _short_lived_csrf_cookie(resp, csrf)


GOOGLE_STATE_COOKIE = "oauth_state"


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request):
    """이용약관은 가입/로그인 이전에도 봐야 하므로 로그인 필수가 아니다 —
    base.html 헤더는 user가 없어도(비로그인) 정상 렌더되도록 되어 있다.
    settings는 site_settings.get_settings()(최대 60초 캐시)로 조회 — 이 페이지
    자체가 로그인 없이 열리는 만큼 매 요청 DB 왕복을 피하려는 것(settings.py
    모듈 docstring 참고)."""
    user = load_session(request)
    return templates.TemplateResponse(
        request, "terms.html",
        {"user": user, "active": "terms", "settings": site_settings.get_settings()},
    )


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request):
    user = load_session(request)
    return templates.TemplateResponse(
        request, "privacy.html",
        {"user": user, "active": "privacy", "settings": site_settings.get_settings()},
    )


@app.get("/me", response_class=HTMLResponse)
def me_page(request: Request, user=Depends(require_login)):
    """PIPA 열람권(제35조) 대응 — 가입 시 제공한 정보와 동의 시각을 스스로 확인.
    심층분석 쿼터도 같이 보여줘 실사용성을 챙긴다."""
    profile = customer.get_profile(user["user_id"])
    used = finance.deep_used_today(user["user_id"])
    quota = finance.deep_quota_for(user["user_id"])
    return templates.TemplateResponse(
        request, "me.html",
        {"user": user, "active": "me", "profile": profile, "used": used, "quota": quota},
    )


@app.get("/auth/google/login")
def google_login(request: Request):
    """구글 OAuth 인가 URL로 리다이렉트. 자격증명(.env)이 없으면 이 기능 자체가
    없는 것처럼 404를 반환한다 — 500은 '버그가 있다'는 신호지만 404는 '아직 이
    기능이 배포되지 않았다'는 정확한 신호이고, 사용자가 아직 만들지 않은 Google
    Cloud OAuth 클라이언트를 등록하기 전까지 사이트는 지금과 완전히 동일하게
    동작해야 한다는 요구사항을 그대로 지킨다."""
    if not google_oauth.google_enabled():
        raise HTTPException(status_code=404)
    state = google_oauth.new_state()
    url = google_oauth.build_auth_url(state)
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        GOOGLE_STATE_COOKIE, state, httponly=True, secure=True,
        samesite="lax", max_age=600, path="/",
    )
    return resp


@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = None, state: str = None, error: str = None):
    if not google_oauth.google_enabled():
        raise HTTPException(status_code=404)

    cookie_state = request.cookies.get(GOOGLE_STATE_COOKIE)

    if error:
        # 사용자가 구글 동의화면에서 '취소'를 누른 경우 등 — 우리 쪽 결함이 아니
        # 므로 감사로그에는 남기되 사용자에게는 담백한 안내만 보여준다.
        finance.log_audit("login_failure", detail={"method": "google", "error": error}, request=request)
        resp = RedirectResponse(f"/login?msg={quote('Google 로그인이 취소되었습니다.')}", status_code=303)
        resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
        return resp

    # state 불일치는 CSRF 공격(제3자가 자신이 시작한 OAuth 흐름의 콜백을 피해자
    # 브라우저에서 열게 하는 시나리오) 신호이므로 code 교환 전에 반드시 막는다 —
    # 교환 후에는 이미 늦다.
    if not google_oauth.verify_state(cookie_state, state):
        finance.log_audit("login_failure", detail={"method": "google", "error": "state_mismatch"}, request=request)
        resp = RedirectResponse(f"/login?msg={quote('로그인 요청이 만료되었습니다. 다시 시도해주세요.')}", status_code=303)
        resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
        return resp

    try:
        token_data = google_oauth.exchange_code(code)
        access_token = token_data["access_token"]
        profile = google_oauth.fetch_userinfo(access_token)
    except Exception as exc:
        finance.log_audit("login_failure", detail={"method": "google", "error": str(exc)[:200]}, request=request)
        resp = RedirectResponse(f"/login?msg={quote('Google 로그인 처리 중 오류가 발생했습니다.')}", status_code=303)
        resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
        return resp

    sub = profile.get("sub")
    email = profile.get("email")
    email_verified = bool(profile.get("email_verified"))
    name = profile.get("name") or (email.split("@")[0] if email else None)
    picture = profile.get("picture")

    if not sub:
        finance.log_audit("login_failure", detail={"method": "google", "error": "no_sub"}, request=request)
        resp = RedirectResponse(f"/login?msg={quote('Google 계정 정보를 가져오지 못했습니다.')}", status_code=303)
        resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
        return resp

    # 계정 해석 순서 — 1) google_sub 일치(이미 연결된 계정) 2) 검증된 이메일
    # 일치(기존 계정에 구글 연결) 3) 신규 생성. 이 순서를 지켜야 같은 사람이
    # 계정을 두 개 갖게 되는 사고를 막는다.
    #
    # 이 블록 전체를 try로 감싼다 — 코드 리뷰에서 발견한 좁지만 실재하는
    # 경합 2건을 raw 500이 아니라 깔끔한 안내로 바꾸기 위함:
    # ①동시 최초가입 시 이메일 로컬파트가 같아 _unique_username의
    #   SELECT→INSERT 사이에 경합이 생기면 UNIQUE 위반 ②이미 가입된
    #   미인증 이메일과 동일한 주소로 또 가입을 시도하면(email_verified=False라
    #   find_user_by_email을 안 타 신규생성으로 가서) email UNIQUE 위반.
    # 둘 다 실제 발생확률은 낮지만, 위 exchange_code/fetch_userinfo와 동일한
    # "예외 → login_failure 감사로그 → 안내 리다이렉트" 패턴으로 통일해야
    # 사용자가 알 수 없는 500 화면 대신 재시도 가능한 안내를 받는다.
    try:
        user_row = customer.find_user_by_google_sub(sub)
        if not user_row:
            linked = customer.find_user_by_email(email) if email_verified else None
            if linked:
                customer.upsert_profile(linked["user_id"], google_sub=sub)
                user_row = linked
            else:
                user_row = customer.create_user_from_google(email, name, sub, email_verified, picture)
    except Exception as exc:
        finance.log_audit("login_failure", detail={"method": "google", "error": str(exc)[:200]}, request=request)
        resp = RedirectResponse(f"/login?msg={quote('계정 처리 중 오류가 발생했습니다. 다시 시도해주세요.')}", status_code=303)
        resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
        return resp

    finance.log_audit("login_success", user=user_row, request=request, detail={"method": "google"})
    session_id, csrf = create_session(user_row["user_id"], request)
    resp = RedirectResponse("/finance", status_code=303)
    set_auth_cookies(resp, session_id, csrf)
    resp.delete_cookie(GOOGLE_STATE_COOKIE, path="/")
    return resp


@app.get("/logout")
def logout(request: Request):
    # destroy_session()이 세션을 지우기 전에 먼저 로드해야 "누가" 로그아웃했는지
    # 알 수 있다 — 순서를 바꾸면(destroy 먼저) 세션 정보가 이미 사라진 뒤라
    # user=None으로만 기록되어 감사로그의 의미가 없어진다.
    session = load_session(request)
    finance.log_audit("logout", user=session, request=request)
    destroy_session(request)
    resp = RedirectResponse("/login", status_code=303)
    clear_auth_cookies(resp)
    return resp


@app.get("/")
def index(user=Depends(require_login)):
    return RedirectResponse("/finance", status_code=303)


def _resolve_market_ticker(query, market):
    """(시장, 티커) 확정 — 안정적인 URL(/finance/{market}/{ticker})의 키가 된다.
    국내는 DART 상장사 인덱스, 해외는 SEC EDGAR 티커 인덱스로 즉시(로컬) 판별하고,
    둘 다 못 찾으면(EDGAR 미등록 → Sonnet 폴백 대상) 입력값을 정규화해 키로 쓴다."""
    if finance_dart.is_korea(query, market):
        key = finance_dart._load_key()
        corp_code, corp_name, stock_code = finance_dart.resolve_corp(query, key) if key else (None, None, None)
        if stock_code:
            return "kr", stock_code
        return "kr", re.sub(r"\s+", "", query.strip().upper())
    try:
        cik, tk, _title = finance_edgar.resolve_ticker(query)
    except Exception:
        cik = None
    if cik:
        return "us", tk
    return "us", re.sub(r"\s+", "", query.strip().upper())


def _render_finance(request, user, data, query, market, job=None, ticker=None):
    chart_json = json.dumps({
        "years": data.get("years", []),
        "quarters": data.get("quarters", []),
        "annual": data.get("annual", {}),
        "cashflow": data.get("cashflow", {}),
        "quarterly": data.get("quarterly", {}),
        "quarterly_cashflow": data.get("quarterly_cashflow", {}),
        "dividends": data.get("dividends", {}),
        "treasury": data.get("treasury", {}),
        "money_unit": data.get("money_unit") or "억원",
        "per_share_unit": ("원" if (data.get("company", {}).get("currency") in (None, "KRW")) else data["company"]["currency"]),
    })
    summary = finance.summary_values(data)
    # Phase 1 데이터 격리: user_views가 user_id 단위이므로 로그인한 사용자의
    # id로만 조회한다 — 세션 조인 결과 컬럼명은 user_id(auth.load_session의
    # "u.id AS user_id" 별칭)이지 id가 아니다.
    recent = finance.list_recent(user["user_id"])
    return templates.TemplateResponse(
        request, "finance.html",
        {"user": user, "active": "finance", "data": data, "query": query,
         "market": market, "ticker": ticker, "chart_json": chart_json, "job": job, "summary": summary,
         "recent": recent,
         "annual_rows": finance.ANNUAL_ROWS, "cashflow_rows": finance.CASHFLOW_ROWS,
         "quarterly_rows": finance.QUARTERLY_ROWS, "quarterly_cf_rows": finance.QUARTERLY_CF_ROWS,
         "shareholder_rows": finance.SHAREHOLDER_ROWS, "valuation_rows": finance.VALUATION_ROWS,
         "summary_rows": finance.SUMMARY_ROWS},
    )


@app.get("/finance", response_class=HTMLResponse)
def finance_view(request: Request, job: int = None, user=Depends(require_login)):
    # 과거 job 기반 URL(/finance?job=N) 호환 — 해당 job의 안정적인 종목 URL로 이동.
    if job is not None:
        job_row = finance.get_job(job)
        if job_row and job_row.get("ticker") and job_row["market"] in ("kr", "us"):
            return RedirectResponse(f"/finance/{job_row['market']}/{job_row['ticker']}", status_code=307)
    return _render_finance(request, user, finance.empty_template(), "", "auto")


@app.get("/finance/search")
@limiter.limit("60/minute")
def finance_search(request: Request, q: str = "", user=Depends(require_login)):
    kr = finance_dart.search_corps(q, limit=6)
    us = finance_edgar.search_us_corps(q, limit=6)
    for r in kr:
        r["market"] = "kr"
    for r in us:
        r["market"] = "us"
    return {"results": (kr + us)[:10]}


@app.post("/finance/analyze")
@limiter.limit("30/hour")
def finance_analyze(request: Request, q: str = Form(...), market: str = Form("auto"),
                    csrf_token: str = Form(...), deep: str = Form(""),
                    user=Depends(require_login)):
    session = load_session(request)
    if not verify_csrf(request, session, csrf_token):
        raise HTTPException(status_code=400, detail="CSRF 검증 실패")
    query = q.strip()
    if not query:
        return RedirectResponse("/finance", status_code=303)

    resolved_market, ticker = _resolve_market_ticker(query, market)

    # 이미 이번 분기에 조회해 저장된 데이터가 있고, 그 데이터를 만든 계산 로직
    # 버전(calc_version)도 지금 배포된 코드와 같으면(참조) 새 작업을 만들지 않고
    # 바로 그 종목 URL로 이동한다 — 다르거나(신규) 오래됐거나(분기변경) 계산
    # 로직이 바뀐(CALC_VERSION 상승) 경우만 새로 처리한다. 즉 매출·현금흐름 등
    # 추출 로직을 고친 뒤엔 기존 캐시가 자동으로 stale 처리되어, 분석 버튼을
    # 다시 누르면 수동 캐시삭제 없이도 새 로직이 바로 실행된다.
    # 캐시 히트(변경사항 없음)는 '최근 조회' 목록의 시각·순서를 건드리지 않는다 —
    # 목록 갱신은 실제로 새 데이터를 가져온 경우(save_cache 호출 시점)에만 일어난다.
    period_key = finance_dart.current_period_key()
    cached = finance_dart.get_cached(resolved_market, ticker)
    # 체크박스·안내페이지 버튼을 관리자 전용으로 화면에서 숨겨도, 요청 자체를
    # 직접 조작(예: curl로 deep=1 첨부)하면 UI 숨김은 우회된다 — 비용 통제가
    # 목적이므로 서버 쪽에서도 관리자가 아니면 deep 값을 무조건 무시한다.
    want_deep = bool(deep) and user["role"] == "admin"

    # 무료 소스(DART/EDGAR)로 해결되지 않는 종목은 LLM(Sonnet) 경로로 넘어가는데,
    # 1건당 약 177만 토큰·.1·5~8분이 든다. 과거 "AMZON" 같은 단순 오타가 이 경로를
    # 자동으로 태우고 엉뚱한 데이터(테슬라)까지 캐싱한 실사고가 있어, 이제는 사용자가
    # "심층 분석"에 명시적으로 동의한 경우에만 실행한다. 동의가 없으면 토큰을 한 톨도
    # 쓰지 않고 유사 종목 후보를 제시해 오타를 바로잡도록 안내한다.
    if resolved_market == "us" and not cached and not want_deep:
        cik, _tk, _title = finance_edgar.resolve_ticker(query)
        if not cik:
            kr_hits = finance_dart.search_corps(query, limit=5)
            us_hits = finance_edgar.search_us_corps(query, limit=5)
            if not us_hits:  # 접두·부분일치 실패 시에만 유사도 검색(오타 교정)
                us_hits = finance_edgar.fuzzy_us_corps(query, limit=5)
            return templates.TemplateResponse(
                request, "finance_unresolved.html",
                {"user": user, "query": query,
                 "kr_hits": kr_hits, "us_hits": us_hits},
                status_code=404,
            )

    # Phase 4 비용통제: 새 job이 생성되는 이 분기 안에서만, 그 job이 "실제로"
    # 유료(Sonnet) 경로로 이어질지를 다시 한번 판별한다. want_deep(사용자 동의)
    # 하나만으로는 부족하다 — finance_worker.process()를 보면 US 종목은 job.deep
    # 여부와 무관하게 cik가 잡히면(EDGAR 응답 성공) 무조건 무료 API 경로로 가고,
    # cik가 None일 때만 Sonnet으로 떨어진다(worker의 "if cik:" 분기, 그 아래
    # "if not job.get('deep')" raise). 즉 오타 없이 잘 알려진 종목인데 사용자가
    # 실수로(또는 안전 차원에서 매번) "심층 분석 허용"을 체크해도, 그 요청은
    # 절대 토큰을 쓰지 않는다 — 그런 요청까지 쿼터를 깎으면 무료 경로 이용자가
    # 억울하게 하루 한도를 소진하는 셈이 된다. 그래서 여기서 resolve_ticker를
    # 한 번 더 불러(로컬 인덱스 조회일 뿐이라 비용 없음) 진짜 유료 실행인지
    # 확정한 뒤에만 쿼터를 검사·소비한다.
    cache_fresh = finance_dart.is_cache_fresh(cached, period_key)
    if not cache_fresh:
        is_paid_deep_run = False
        if want_deep and resolved_market == "us":
            try:
                deep_cik, _deep_tk, _deep_title = finance_edgar.resolve_ticker(query)
            except Exception:
                deep_cik = None
            is_paid_deep_run = deep_cik is None

        if is_paid_deep_run:
            is_admin = user["role"] == "admin"
            if not is_admin:
                used = finance.deep_used_today(user["user_id"])
                quota = finance.deep_quota_for(user["user_id"])
                if used >= quota:
                    finance.log_audit(
                        "deep_quota_blocked", user=user, request=request,
                        detail={"query": query, "market": resolved_market,
                                "ticker": ticker, "used": used, "quota": quota},
                    )
                    reset_at = finance.deep_reset_at(user["user_id"])
                    return templates.TemplateResponse(
                        request, "finance_quota.html",
                        {"user": user, "query": query, "used": used,
                         "quota": quota, "reset_at": reset_at},
                        status_code=429,
                    )
            # 관리자는 한도 검사만 건너뛴다 — 비용 가시성을 위해 사용 기록은
            # 관리자 실행분도 예외 없이 남긴다(과제 명세: "여전히 사용량은 기록").
            finance.record_deep_use(user["user_id"])
            finance.log_audit(
                "deep_analysis_started", user=user, request=request,
                detail={"query": query, "market": resolved_market, "ticker": ticker},
            )

        finance.create_job(query, resolved_market, user["username"], ticker, deep=want_deep)

    # 분석(analyze) 요청 자체는 캐시 히트든 신규 job 생성이든 매번 일어나므로
    # 호출량이 많다 — detail을 작게 유지(시장·티커·캐시 히트 여부만)해 audit_log가
    # 불필요하게 비대해지지 않게 한다.
    finance.log_audit(
        "analyze", user=user, request=request,
        detail={"market": resolved_market, "ticker": ticker, "cache_hit": cache_fresh},
    )

    # '분석' 버튼을 실제로 눌러 도달한 이 지점에서만 최근 조회 이력을 남긴다
    # (사이드바 단순 클릭/직접 URL 접근인 /finance/{market}/{ticker} GET에서는
    # 절대 호출하지 않음 — 실사고 방지용 기존 정책 유지). 캐시가 이미
    # 신선해서 새 작업을 만들지 않은 경우(위 if가 False)에도 반드시 기록한다:
    # 다중 사용자 환경에서는 다른 사용자가 먼저 캐싱해둔 종목일 수 있는데,
    # 그래도 "이 사용자가 지금 분석을 요청했다"는 사실 자체는 참이기 때문이다.
    finance.record_view(user["user_id"], resolved_market, ticker)
    return RedirectResponse(f"/finance/{resolved_market}/{ticker}", status_code=303)


@app.get("/finance/status/{job_id}")
def finance_status(job_id: int, user=Depends(require_login)):
    job_row = finance.get_job(job_id)
    if not job_row:
        raise HTTPException(status_code=404)
    return {"status": job_row["status"]}


@app.get("/finance/download/{market}/{ticker}")
def finance_download(market: str, ticker: str, user=Depends(require_login)):
    cached = finance_dart.get_cached(market, ticker)
    if not cached or not cached["xlsx_path"]:
        raise HTTPException(status_code=404)
    path = Path(cached["xlsx_path"])
    if not path.is_file():
        raise HTTPException(status_code=404)
    name = (cached["payload"] or {}).get("company", {}).get("name") or ticker
    fname = f"{name}_재무분석.xlsx"
    return FileResponse(str(path), filename=fname,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# 아래 종목별 고정 URL(/finance/{market}/{ticker})은 반드시 위의 모든 구체적인
# /finance/* 경로(search/analyze/status/download) 뒤에 등록해야 한다 — Starlette는
# 라우트를 등록 순서대로 매칭하므로, 이 라우트가 먼저 있으면 예를 들어
# /finance/status/80 이 market="status", ticker="80"으로 이 라우트에 먼저 매칭되어
# 항상 404를 반환한다(실사고: 이 버그로 완료 후 자동 새로고침이 계속 실패했었음).
@app.get("/finance/{market}/{ticker}", response_class=HTMLResponse)
def finance_entity_view(request: Request, market: str, ticker: str, user=Depends(require_login)):
    """종목별 고정 URL — 재조회해도 주소가 늘어나지 않는다. 캐시가 있으면
    그대로 보여주고(참조), 없거나 아직 처리 중인 요청만 진행 상태를 표시한다."""
    if market not in ("kr", "us"):
        raise HTTPException(status_code=404)
    data = finance.empty_template()
    job_ctx = None

    cached = finance_dart.get_cached(market, ticker)
    if cached:
        data = cached["payload"]
        job_ctx = {"status": "done", "query": (data.get("company") or {}).get("name") or ticker,
                   "xlsx_path": cached["xlsx_path"], "summary": cached["summary"]}

    job_row = finance.get_latest_job(market, ticker)
    if job_row and job_row["status"] in ("queued", "running"):
        data["note"] = ("최신 데이터로 갱신 중입니다 — 완료되면 자동으로 반영됩니다."
                        if cached else "분석을 진행 중입니다. 잠시만 기다려주세요 (수 분 소요).")
        job_ctx = {"status": job_row["status"], "query": job_row["query"], "id": job_row["id"]}
    elif not cached and job_row and job_row["status"] == "error":
        data["note"] = f"분석 실패: {job_row['error']}"
        job_ctx = {"status": "error", "query": job_row["query"], "id": job_row["id"]}
    elif not cached and not job_row:
        data["note"] = "아직 조회된 적 없는 종목입니다. 위 검색창에서 분석을 요청해주세요."

    display_query = (data.get("company") or {}).get("name") or (job_row["query"] if job_row else ticker)
    return _render_finance(request, user, data, display_query, market, job_ctx, ticker)
