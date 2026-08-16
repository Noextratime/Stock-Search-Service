"""사용자 대상 이메일 발송 — 서브프로세스로 ses_send.py 위임.

## 왜 boto3를 이 프로세스에 직접 import하지 않는가
webui.service는 systemd MemoryMax=512M으로 샌드박스되어 있고(평소 사용량
60~130MB), 이 프로젝트에는 무거운 작업을 요청 처리 도중(in-request) 이 프로세스
안에서 직접 실행해 OOM을 낸 실사고가 있다. boto3+botocore는 그 자체로 가볍지
않은 SDK이며, 한 번 import되면 프로세스가 살아있는 내내 상주 메모리를 차지한다.
회원가입/비밀번호 재설정처럼 트래픽이 몰릴 수 있는 요청 경로에서 그 위험을
감수할 이유가 없다 — 이미 검증된(healthcheck.sh가 방금 실제로 발송에 성공한)
별도 스크립트(ses_send.py)를 서브프로세스로 한 번 실행하고 끝내는 편이, 무거운
의존성을 상주시키는 것보다 훨씬 안전하다.

## 왜 healthcheck.sh의 send_alert()를 그대로 베낀 방식인가
AWS 자격증명(paths.aws_env_file())과 발신자/기본 수신자 설정(paths.mail_env_file())
을 로드해 서브프로세스 환경에 병합하고, 본문은 stdin으로 넘기는 방식은 이미
실제 운영에서 검증된 경로다. 여기서 새로운 로드 방식(예: python-dotenv 같은
새 의존성)을 발명하면 그 자체가 새로운 실패 지점이 된다 — 기존 bash 함수가
하는 것과 동일한 최소 파싱만 한다.

## send_user_email()은 절대 예외를 올리지 않는다
회원가입/비밀번호 재설정 등 실제 기능은 이메일 발송 성패와 무관하게 항상
완료되어야 한다(이메일은 best-effort). 그래서 이 함수는 설정 누락·서브프로세스
오류·타임아웃 등 어떤 실패든 삼키고 False만 반환한다 — finance.log_audit()과
동일한 "절대 요청을 막지 않는다" 원칙.
"""
import logging
import os
import subprocess
from pathlib import Path

import paths

logger = logging.getLogger(__name__)

# 경로는 전부 환경변수로 오버라이드 가능하다(paths.py 참고). 미설정 시 기본값은
# 기존 배포와 동일한 위치로 해석되므로 이 모듈의 동작은 달라지지 않는다.
AWS_ENV = paths.aws_env_file()
MAIL_ENV = paths.mail_env_file()
SES_SCRIPT = str(paths.ses_script())
PYTHON_BIN = paths.python_bin()

# healthcheck.sh의 `grep -E '^AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|DEFAULT_REGION)='`
# 와 동일한 화이트리스트 — AWS_ENV로 지정하는 파일에는 다른 서비스의 자격증명이
# 함께 들어있을 수 있으므로(운영 배포에서는 실제로 그랬다), 이 중 AWS 관련 3개만
# 골라 서브프로세스에 넘긴다(불필요한 비밀을 자식 프로세스 환경에 노출시키지 않기 위함).
_AWS_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION")

_TIMEOUT_SEC = 15


def _parse_env_file(path: Path) -> dict:
    """KEY=VALUE 형식의 .env 파일을 줄 단위로 최소 파싱한다.

    healthcheck.sh는 같은 파일을 `. "$MAIL_ENV"`로 통째로 source하지만,
    여기서는 bash가 아니라 파이썬이므로 동등한 결과를 내는 최소 파서를 직접 둔다
    (새 의존성인 python-dotenv를 추가하지 않기 위함 — 이 정도 포맷은 직접 파싱해도
    충분히 안전하다: 이 파일들은 운영자 본인이 손으로 관리하는 신뢰된 로컬 파일이다).
    """
    env = {}
    if not path.is_file():
        return env
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                env[key] = val
    except OSError as e:
        logger.warning("mailer: env 파일 읽기 실패(%s): %s", path, e)
    return env


def send_user_email(to_email: str, subject: str, body: str) -> bool:
    """개별 사용자(to_email)에게 이메일 1통 발송. 성공 시 True, 그 외 모든
    경우(설정 누락, 서브프로세스 비정상 종료, 타임아웃, 예외) False.

    ses_send.py의 --to 옵션으로 EMAIL_RECIPIENTS(고정 운영 알림용 수신자)를
    덮어써 이번 호출 한정으로만 to_email에게 보낸다 — healthcheck.sh는 --to를
    전혀 넘기지 않으므로 그쪽 동작은 이 변경으로 전혀 영향받지 않는다.
    """
    try:
        if not to_email or not subject:
            logger.warning("mailer: to_email/subject 누락 — 발송 생략")
            return False
        if not Path(SES_SCRIPT).is_file():
            logger.warning("mailer: ses_send.py를 찾을 수 없음(%s) — 발송 생략", SES_SCRIPT)
            return False

        env = dict(os.environ)
        aws_env = _parse_env_file(AWS_ENV)
        for k in _AWS_KEYS:
            if k in aws_env:
                env[k] = aws_env[k]
        mail_env = _parse_env_file(MAIL_ENV)
        env.update(mail_env)  # SES_FROM_EMAIL 등 발신 설정

        result = subprocess.run(
            [PYTHON_BIN, SES_SCRIPT, "--subject", subject, "--to", to_email],
            input=body,
            capture_output=True,
            text=True,
            env=env,
            timeout=_TIMEOUT_SEC,
        )
        if result.returncode != 0:
            logger.warning(
                "mailer: ses_send.py 실패(rc=%s) to=%s: %s",
                result.returncode, to_email, (result.stderr or "").strip()[:500],
            )
            return False
        return True
    except subprocess.TimeoutExpired:
        logger.warning("mailer: ses_send.py 타임아웃(%ss) to=%s", _TIMEOUT_SEC, to_email)
        return False
    except Exception as e:
        logger.warning("mailer: 예상치 못한 예외로 발송 실패 to=%s: %s", to_email, e)
        return False
