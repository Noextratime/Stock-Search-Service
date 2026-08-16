"""배포 경로 — 전부 환경변수로 오버라이드 가능. base_url.py와 같은 이유, 같은 패턴.

왜 필요한가: 원래 이 저장소에는 운영자 서버의 실제 절대경로가 여러 모듈에
흩어져 하드코딩돼 있었다(데이터 디렉터리, 자격증명 .env 파일, 백업 디렉터리,
외부 에이전트 툴체인 위치). 두 가지 문제가 있다.

1. **이식성** — 배포판을 받는 사람의 홈 디렉터리·설치 위치는 당연히 다르다.
   경로가 코드에 박혀 있으면 소스를 고쳐야만 돌릴 수 있다.
2. **불필요한 정보 노출** — 공개 저장소의 코드가 "이 서버 어디에 어떤 자격증명
   파일이 있는지"를 그대로 알려준다. 비밀값 자체는 코드에 없지만, 위치 정보는
   굳이 공개할 이유가 없다(파일 읽기 취약점 하나가 생겼을 때 공격자가 어디를
   봐야 하는지 알려주는 지도가 된다).

**기본값은 전부 HOME 기준 상대경로다.** 즉 환경변수를 하나도 설정하지 않아도
기존 배포와 **완전히 동일한 경로**로 해석된다(원래 하드코딩돼 있던 절대경로가
전부 그 계정의 홈 아래였기 때문) — 이 모듈은 동작을 바꾸지 않고 경로만
바깥으로 빼낸 것이다. systemd 유닛은
User=로 실행하면 HOME을 그 계정 값으로 채워주므로(webui.service) 별도 설정이
필요 없고, worker는 이미 Environment=HOME=... 을 명시하고 있다.

이 프로젝트는 의도적으로 별도 설정 프레임워크를 두지 않으므로(base_url.py
docstring 참고), 여기서도 새 의존성 없이 작은 헬퍼 함수 모음으로만 둔다.
값을 모듈 상수로 미리 계산해두지 않고 함수로 노출하는 이유도 같다 — 호출부가
import 시점에 한 번 부르면 기존의 모듈 상수와 정확히 같게 동작하고, 테스트에서
환경변수를 바꿔가며 부를 여지도 남는다.
"""
import os
from pathlib import Path


def _env_path(name: str, default: Path) -> Path:
    """환경변수가 비어있지 않으면 그 값(~ 확장), 아니면 default.

    빈 문자열을 '미설정'으로 취급하는 이유: EnvironmentFile에 `FINLENS_DATA_DIR=`
    처럼 값 없이 키만 남겨두는 실수가 흔한데, 이를 그대로 Path("")로 받으면
    현재 작업 디렉터리를 가리키게 되어 캐시 파일이 엉뚱한 곳에 생긴다.
    """
    val = os.environ.get(name, "").strip()
    return Path(val).expanduser() if val else default


def _env_str(name: str, default: str) -> str:
    val = os.environ.get(name, "").strip()
    return val or default


def home() -> Path:
    """모든 기본값의 기준점 — 서비스를 실행하는 계정의 홈 디렉터리."""
    return _env_path("FINLENS_HOME", Path.home())


# --- 앱 자신의 경로 ---------------------------------------------------------

def app_dir() -> Path:
    """webapp/ 소스가 설치된 위치. worker 프로세스가 finance_dart 등 앱 모듈을
    sys.path에 얹을 때 쓴다(README의 설치 위치가 기본값)."""
    return _env_path("FINLENS_APP_DIR", Path("/opt/webui/app"))


def data_dir() -> Path:
    """런타임 데이터 디렉터리 — DART/SEC 캐시, 작업/산출 폴더, .env, 로그."""
    return _env_path("FINLENS_DATA_DIR", home() / "webui_finance")


def env_file() -> Path:
    """DART_API_KEY·GOOGLE_CLIENT_* 등 앱 자체 설정을 담은 .env.
    (환경변수로 직접 넘겼다면 이 파일은 없어도 된다 — 각 호출부가 환경변수를
    먼저 보고 없을 때만 이 파일을 읽는다.)"""
    return _env_path("FINLENS_ENV_FILE", data_dir() / ".env")


def backup_dir() -> Path:
    """worker/backup_db.sh가 pg_dump 결과를 쌓는 곳. manage.py preflight가
    같은 위치를 보고 '최근 백업이 있는가'를 판정한다 — 두 곳이 갈라지면
    백업이 정상인데도 preflight가 실패로 뜨므로 반드시 같은 값이어야 한다."""
    return _env_path("FINLENS_BACKUP_DIR", home() / "backups")


def python_bin() -> str:
    """서브프로세스로 스크립트를 돌릴 때 쓸 파이썬. venv가 아니라 시스템
    파이썬이 기본인 이유는 mailer.py docstring 참고(boto3를 앱 프로세스에
    상주시키지 않기 위해 분리 실행한다)."""
    return _env_str("FINLENS_PYTHON_BIN", "/usr/bin/python3")


# --- 메일 발송(AWS SES) 경로 -------------------------------------------------
#
# 이 세 값은 원래 이 저장소 밖의 기존 파이프라인(운영자가 다른 프로젝트에서
# 쓰던 SES 발신 스크립트와 자격증명 파일)을 그대로 재사용하도록 박혀 있었다.
# 새로 배포하는 사람은 이 저장소가 함께 제공하는 mailer/ses_send.py를 쓰면
# 되므로, FINLENS_SES_SCRIPT를 <repo>/mailer/ses_send.py로 지정하고
# FINLENS_MAIL_ENV_FILE/FINLENS_AWS_ENV_FILE은 자신의 자격증명 파일을 가리키게
# 하면 된다(세 값 모두 설정하지 않고 AWS_*·SES_FROM_EMAIL 환경변수를 직접
# 넘겨도 동작한다 — mailer.py는 프로세스 환경을 그대로 물려주기 때문).

def aws_env_file() -> Path:
    """AWS_ACCESS_KEY_ID/SECRET/REGION만 골라 읽어갈 자격증명 파일.
    이 파일에 다른 서비스 비밀이 섞여 있어도 mailer.py가 AWS 3개 키만
    화이트리스트로 추려 자식 프로세스에 넘긴다.

    기본값이 메일 도구 디렉터리가 아니라 에이전트 툴체인 디렉터리(agent_dir())
    아래인 것은 원래 배포가 그랬기 때문이다 — 두 파일의 역할이 다르므로
    (한쪽은 AWS 자격증명, 한쪽은 발신 주소 설정) 각각 따로 지정할 수 있게 둔다."""
    return _env_path("FINLENS_AWS_ENV_FILE", agent_dir() / ".env")


def mail_tools_dir() -> Path:
    """ses_send.py와 그 발신 설정(.env)이 있는 디렉터리."""
    return _env_path("FINLENS_MAIL_TOOLS_DIR", home() / "pipelines")


def mail_env_file() -> Path:
    """SES_FROM_EMAIL·EMAIL_RECIPIENTS 등 발신 설정."""
    return _env_path("FINLENS_MAIL_ENV_FILE", mail_tools_dir() / ".env")


def ses_script() -> Path:
    return _env_path("FINLENS_SES_SCRIPT", mail_tools_dir() / "ses_send.py")


# --- 외부 에이전트/스킬 툴체인 ------------------------------------------------
#
# README의 'Scope and limitations'에 적힌 대로, 이 툴체인은 이 저장소의 일부가
# 아니다. DART/EDGAR 직접 취득 경로(대부분의 조회)는 이것 없이 완결되며,
# 두 곳 모두에 없는 기업에 대한 선택적 'deep analysis' 폴백만 여기에 의존한다.
# 없으면 그 폴백만 실패한다.

def agent_dir() -> Path:
    return _env_path("FINLENS_AGENT_DIR", home() / ".hermes")


def agent_bin() -> Path:
    return _env_path("FINLENS_AGENT_BIN", agent_dir() / "hermes-agent" / "venv" / "bin" / "hermes")


def agent_python() -> Path:
    return _env_path("FINLENS_AGENT_PYTHON", agent_dir() / "hermes-agent" / "venv" / "bin" / "python")


def skills_dir() -> Path:
    """스킬 하나당 하위 디렉터리 1개. 국내 스킬의 recalc.py, 해외 스킬의
    xlsx 템플릿을 여기서 찾는다."""
    return _env_path("FINLENS_SKILLS_DIR", agent_dir() / "skills" / "custom")
