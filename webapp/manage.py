#!/usr/bin/env python3
"""Hermes Web UI 사용자 관리 CLI. 비밀번호/시크릿은 화면에 표시되지 않습니다."""
import argparse
import getpass
import glob
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import paths
from db import get_cursor
from security import hash_password
import settings as site_settings
from google_oauth import ENV_FILE, REDIRECT_URI, google_enabled

# manage.py setsecret이 쓸 수 있는 키 화이트리스트. 여기 없는 키는 setsecret이
# 거부한다 — .env에 아무 이름이나 쓸 수 있게 열어두면 오타 키(예: GOOGLE_CLIENT_ID
# 대신 GOOGLE_CLIENTID)가 조용히 저장되고, 정작 코드가 읽는 키는 계속 비어있는
# 채로 남는 사고가 나기 쉽다. DATA_GO_KR_KEY는 아직 이 값을 읽는 코드가 없지만
# (향후 공공데이터포털 주가 API 연동 예정) 지금 화이트리스트에 넣어두어, 나중에
# 그 기능을 붙일 때 "시크릿을 넣는 방법"을 새로 고민하지 않고 이 명령 하나로
# 통일되게 한다.
SECRET_KEYS = ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "DATA_GO_KR_KEY"]

# site_settings의 8개 키에 대한 한국어 라벨 — setinfo/showinfo 출력용.
# site_settings.SETTINGS_KEYS와 순서를 맞춰 두면 showinfo가 보여주는 순서가
# 항상 일치한다(setinfo는 operator_type 분기 때문에 이 딕셔너리를 단순
# for-loop로 돌리지 않고 아래 cmd_setinfo에서 직접 흐름을 제어한다).
SETTINGS_LABELS = {
    "operator_type": "운영자 구분(개인/사업자)",
    "operator_legal_name": "운영자 법적 명칭",
    "operator_contact": "운영자 문의 이메일/연락처",
    "privacy_officer_name": "개인정보 보호책임자 성명",
    "privacy_officer_contact": "개인정보 보호책임자 연락처",
    "business_name": "사업자 상호",
    "business_reg_no": "사업자등록번호",
    "business_address": "사업자 주소",
}

# operator_type 저장값 -> showinfo에 보여줄 한국어 표시.
_OPERATOR_TYPE_DISPLAY = {
    "individual": "개인",
    "business": "사업자(법인/개인사업자)",
}


def cmd_adduser(args):
    username = args.username
    role = args.role
    display_name = args.display_name or username

    pw1 = getpass.getpass(f"[{username}] 비밀번호: ")
    pw2 = getpass.getpass(f"[{username}] 비밀번호 확인: ")
    if pw1 != pw2:
        print("비밀번호가 일치하지 않습니다.", file=sys.stderr)
        sys.exit(1)
    if len(pw1) < 8:
        print("비밀번호는 8자 이상이어야 합니다.", file=sys.stderr)
        sys.exit(1)

    pw_hash = hash_password(pw1)
    with get_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            print(f"이미 존재하는 계정입니다: {username}", file=sys.stderr)
            sys.exit(1)
        cur.execute(
            "INSERT INTO users (username, password_hash, role, display_name) VALUES (%s, %s, %s, %s)",
            (username, pw_hash, role, display_name),
        )
    print(f"계정 생성 완료: {username} (role={role})")


def cmd_passwd(args):
    username = args.username
    pw1 = getpass.getpass(f"[{username}] 새 비밀번호: ")
    pw2 = getpass.getpass(f"[{username}] 새 비밀번호 확인: ")
    if pw1 != pw2:
        print("비밀번호가 일치하지 않습니다.", file=sys.stderr)
        sys.exit(1)
    if len(pw1) < 8:
        print("비밀번호는 8자 이상이어야 합니다.", file=sys.stderr)
        sys.exit(1)

    pw_hash = hash_password(pw1)
    with get_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if not cur.fetchone():
            print(f"존재하지 않는 계정입니다: {username}", file=sys.stderr)
            sys.exit(1)
        cur.execute("UPDATE users SET password_hash = %s WHERE username = %s", (pw_hash, username))
        cur.execute(
            "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = %s)",
            (username,),
        )
    print(f"비밀번호 변경 완료: {username} (기존 세션은 모두 로그아웃됩니다)")


def cmd_list(args):
    with get_cursor() as cur:
        cur.execute("SELECT username, role, display_name, created_at, last_login_at FROM users ORDER BY id")
        rows = cur.fetchall()
    if not rows:
        print("등록된 계정이 없습니다.")
        return
    for r in rows:
        print(f"- {r['username']:<15} role={r['role']:<6} name={r['display_name']:<10} last_login={r['last_login_at']}")


def cmd_deluser(args):
    username = args.username
    with get_cursor() as cur:
        cur.execute("DELETE FROM users WHERE username = %s RETURNING id", (username,))
        row = cur.fetchone()
    if row:
        print(f"삭제 완료: {username}")
    else:
        print(f"존재하지 않는 계정입니다: {username}", file=sys.stderr)
        sys.exit(1)


def _read_env_key(key: str):
    """.env에서 key= 로 시작하는 줄을 찾아 값을 반환(없으면 None).
    google_oauth._load_env_var()와 같은 파싱 규칙(따옴표 벗기기)을 쓰되,
    이 함수는 환경변수(os.environ)는 보지 않는다 — manage.py는 항상 .env
    파일 자체의 실제 저장 상태를 보여줘야 하므로, 프로세스 환경변수가
    우연히 세팅되어 있어서 '있다'고 잘못 보고하면 안 되기 때문이다."""
    if not ENV_FILE.exists():
        return None
    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()
        if line.startswith(f"{key}="):
            val = line.split("=", 1)[1].strip().strip('"').strip("'")
            return val or None
    return None


def _write_env_key(key: str, value: str):
    """.env의 기존 줄(다른 키, 주석, 빈 줄)을 전부 그대로 보존하면서 key=value
    한 줄만 갱신하거나(이미 있으면) 맨 끝에 추가한다(없으면).

    임시파일 + os.replace()로 원자적 교체를 하는 이유: 이 파일은
    google_oauth.py가 매 OAuth 로그인 시도마다, finance_dart.py가 DART API
    호출마다 읽는다(webui.service·finance-worker.service가 실행 중인 채로
    setsecret을 돌리는 상황을 배제할 수 없다) — 쓰는 도중 뭔가 실패해도
    "반쯤 쓰인 .env"가 아니라 "이전 파일 그대로" 아니면 "새 파일 완성" 둘 중
    하나만 존재해야, 그 사이 타이밍에 읽은 프로세스가 깨진 내용을 보는 사고를
    막을 수 있다. tempfile.mkstemp를 ENV_FILE과 같은 디렉터리에 만드는 것도
    같은 이유 — 다른 파일시스템에 임시파일을 만들면 os.replace가 원자적이지
    않을 수 있다(크로스 디바이스 rename은 실패하거나 non-atomic copy가 된다)."""
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    new_lines = []
    found = False
    for line in lines:
        if line.strip().startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"{key}={value}")

    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(ENV_FILE.parent), prefix=".env.tmp.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(new_lines) + "\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, ENV_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def cmd_setsecret(args):
    key = args.key
    if key not in SECRET_KEYS:
        print(f"알 수 없는 키입니다: {key}", file=sys.stderr)
        print(f"사용 가능한 키: {', '.join(SECRET_KEYS)}", file=sys.stderr)
        sys.exit(1)

    # GOOGLE_CLIENT_ID는 사실 비밀값이 아니지만(구글 콘솔에서 공개돼도 그
    # 자체로는 위험하지 않음) 길고 오타 나기 쉬운 문자열이다. 그래도 여기서
    # getpass를 쓰는 이유는 "이 값은 echo 쳐도 되는 값인가"를 매번 사람이
    # 판단하게 하는 대신, 셋 다 같은 흐름(화면에 안 보임 → 확인 → 저장)으로
    # 통일해 실수(다른 시크릿과 헷갈려 화면에 그대로 노출)를 원천 차단하기
    # 위함이다.
    value = getpass.getpass(f"[{key}] 값 입력 (화면에 표시되지 않습니다): ")
    if not value:
        print("빈 값은 저장할 수 없습니다.", file=sys.stderr)
        sys.exit(1)

    # getpass는 입력한 값을 화면에 보여주지 않으므로, 확인 단계가 없으면
    # 오타를 낸 채로 그대로 저장돼버리고 "왜 Google 로그인이 계속 실패하지"를
    # 한참 뒤에야 디버깅하게 되는 실사고가 난다. 앞 6자·뒤 4자만 보여줘도
    # 오타 여부 식별에는 충분하면서 전체 값 노출(어깨너머 훔쳐보기, 터미널
    # 스크롤백)은 피할 수 있다. 값이 짧으면(예: 테스트용 짧은 키) 첫 글자만
    # 보여주고 나머지는 전부 마스킹한다.
    if len(value) <= 12:
        masked = value[0] + "*" * max(len(value) - 1, 0)
    else:
        masked = f"{value[:6]}...{value[-4:]}"
    print(f"입력값 확인: {masked}  (길이 {len(value)}자)")
    confirm = input("이 값으로 저장하시겠습니까? (y/N): ").strip().lower()
    if confirm != "y":
        print("취소되었습니다. 저장하지 않았습니다.")
        return

    _write_env_key(key, value)
    print(f"저장 완료: {key}")
    print("적용하려면 다음을 실행하세요: sudo systemctl restart webui.service finance-worker.service")
    if key.startswith("GOOGLE_"):
        print("Google Cloud Console의 OAuth 클라이언트 '승인된 리디렉션 URI'에")
        print(f"  {REDIRECT_URI}")
        print("가 정확히 등록되어 있어야 Google 로그인이 동작합니다.")


def cmd_secrets(args):
    print("시크릿 설정 상태 (값 자체는 표시하지 않습니다):")
    for key in SECRET_KEYS:
        status = "SET" if _read_env_key(key) else "MISSING"
        print(f"  {key:<22} {status}")
    # DART_API_KEY는 setsecret 화이트리스트 대상이 아니다(최초 배포 때 이미
    # 채워졌고, 재발급 빈도도 거의 없어 이 명령으로 갱신할 대상으로 삼지
    # 않았다 — 필요하면 .env를 직접 편집하거나 나중에 화이트리스트에 추가하면
    # 된다). 그래도 상태 확인 목록에서 통째로 빠지면 "이 시스템이 시크릿을
    # 총 몇 개나 쓰는지" 한눈에 파악이 안 되므로, 참고용으로 같이 보여준다.
    dart_status = "SET" if _read_env_key("DART_API_KEY") else "MISSING"
    print(f"  {'DART_API_KEY':<22} {dart_status}  (참고: setsecret 대상 아님 — 최초 배포 시 설정됨)")


def cmd_setinfo(args):
    """운영자/법적 정보 입력.

    맨 처음 operator_type(개인/사업자)을 확정한다 — 이후 사업자 3개 필드
    (business_name/business_reg_no/business_address)를 사람에게 직접 물어볼지
    자동으로 채울지가 여기서 갈린다(설계 배경은 settings.py의 SETTINGS_KEYS
    주석 참고: 개인 운영자에게 사업자등록번호·사업장 주소를 요구하는 것은
    PIPA상 강제 사항이 아니라 불필요한 진입장벽이다).

    - 개인: business_name은 operator_legal_name 값을 그대로 재사용,
      business_reg_no는 "해당없음(개인 운영)" 고정 문구, business_address는
      "비공개(개인정보 보호)" 고정 문구로 자동 저장한다 — 개인 운영자에게
      실거주지 등 사업장 주소 공개를 강요하지 않기 위함이다. 이 3개 필드는
      프롬프트에서 아예 건너뛴다.
    - 사업자: 기존과 동일하게 7개 필드를 전부 사람이 직접 입력한다.

    operator_legal_name/operator_contact/privacy_officer_name/
    privacy_officer_contact 4개는 개인/사업자 여부와 무관하게 항상 물어본다 —
    PIPA는 운영자 신원·문의처·개인정보 보호책임자 지정 자체는 개인 운영이라고
    면제해주지 않는다.
    """
    print("운영자/법적 정보 입력 — Enter만 누르면 현재 값을 유지, '-' 입력 시 미입력으로 지웁니다.")
    current = site_settings.get_settings()

    cur_type = current.get("operator_type")
    type_shown = _OPERATOR_TYPE_DISPLAY.get(cur_type, "미선택")
    operator_type = None
    while operator_type is None:
        raw = input(
            "이 서비스는 개인이 운영합니까, 사업자(법인/개인사업자)가 운영합니까? "
            f"[개인/사업자] (현재: {type_shown}, Enter=유지): "
        ).strip()
        if raw == "":
            if cur_type in site_settings.OPERATOR_TYPES:
                operator_type = cur_type
            else:
                print("아직 선택된 값이 없습니다 — 반드시 '개인' 또는 '사업자' 중 하나를 선택해야 합니다.")
            continue
        if raw in ("개인", "individual"):
            operator_type = "individual"
        elif raw in ("사업자", "business"):
            operator_type = "business"
        else:
            print("'개인' 또는 '사업자'로만 입력해주세요.")
    site_settings.set_setting("operator_type", operator_type)
    current["operator_type"] = operator_type

    # 개인/사업자 여부와 무관하게 항상 물어보는 4개 필드.
    for key in ["operator_legal_name", "operator_contact", "privacy_officer_name", "privacy_officer_contact"]:
        label = SETTINGS_LABELS[key]
        cur_val = current.get(key)
        shown = cur_val if cur_val else "미입력"
        raw = input(f"{label} [{shown}]: ").strip()
        if raw == "":
            continue  # 유지
        new_val = None if raw == "-" else raw
        site_settings.set_setting(key, new_val)
        current[key] = new_val

    if operator_type == "business":
        for key in ["business_name", "business_reg_no", "business_address"]:
            label = SETTINGS_LABELS[key]
            cur_val = current.get(key)
            shown = cur_val if cur_val else "미입력"
            raw = input(f"{label} [{shown}]: ").strip()
            if raw == "":
                continue  # 유지
            site_settings.set_setting(key, None if raw == "-" else raw)
    else:
        # 개인 운영자 — 사업자 3개 필드는 물어보지 않고 자동으로 채운다.
        # current["operator_legal_name"]은 바로 위 루프에서 이미 최신값으로
        # 갱신돼 있으므로(이번 실행에서 새로 입력했다면 그 값이 반영됨),
        # "이번에 입력한 이름"이 즉시 business_name에도 반영된다.
        site_settings.set_setting("business_name", current.get("operator_legal_name"))
        site_settings.set_setting("business_reg_no", "해당없음(개인 운영)")
        site_settings.set_setting("business_address", "비공개(개인정보 보호)")
        print("개인 운영으로 선택되어 사업자 상호/사업자등록번호/주소를 다음과 같이 자동 저장했습니다:")
        print("  사업자 상호  = 운영자 법적 명칭과 동일")
        print("  사업자등록번호 = 해당없음(개인 운영)")
        print("  주소       = 비공개(개인정보 보호)")

    print("저장 완료. /terms, /privacy에 곧(최대 60초 내) 반영됩니다.")


def cmd_showinfo(args):
    current = site_settings.get_settings()
    print("현재 운영자/법적 정보:")
    for key in site_settings.SETTINGS_KEYS:
        val = current.get(key)
        if key == "operator_type":
            shown = _OPERATOR_TYPE_DISPLAY.get(val, "(미선택)") if val else "(미선택)"
        else:
            shown = val if val else "(미입력)"
        print(f"  {SETTINGS_LABELS[key]:<28} {shown}")


# --- Phase 6: 공개 런칭 전 점검 (preflight) ---------------------------------
#
# 왜 이 명령이 필요한가: launch 체크리스트가 사람 머릿속·문서에만 있으면 빠뜨리기
# 쉽다(예: site_settings 7개 중 하나만 깜빡 미입력, 백업이 며칠째 실패 중인 걸
# 모르고 지나감). manage.py는 이미 운영자가 서버 쉘에서 직접 실행하는 도구이므로,
# "공개해도 되는가"를 묻는 명령 하나를 여기 추가하는 게 별도 스크립트를 새로
# 만드는 것보다 발견하기 쉽고 site_settings/db 접근 코드를 재사용할 수 있어 낫다.
#
# 각 점검 함수는 (ok: bool, detail: str) 튜플을 반환한다 — detail은 절대 시크릿
# "값"을 담지 않는다(과제 제약: "Never print secret values"). DATA_GO_KR_KEY 같은
# 항목도 SET/MISSING 여부만 보고하지 실제 키 문자열은 어디에도 노출하지 않는다.

# backup_db.sh와 반드시 같은 값이어야 한다 — 그쪽도 FINLENS_BACKUP_DIR을 보고
# 같은 기본값($HOME/backups)을 쓴다. 한쪽만 바꾸면 백업은 정상인데 preflight가
# "백업 파일이 하나도 없음"으로 오판한다.
BACKUP_DIR = str(paths.backup_dir())
_APP_DIR = Path(__file__).resolve().parent
_STATIC_FILES = ["tailwind.min.css", "chart.umd.min.js"]
_BACKUP_MAX_AGE_HOURS = 48


def _preflight_google():
    ok = google_enabled()
    if ok:
        return True, "GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET 모두 설정됨"
    return False, "Google OAuth 자격증명 미설정 — /auth/google/* 경로가 아직 404로 비활성 상태(manage.py setsecret GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET)"


def _preflight_site_settings():
    """operator_type이 SETTINGS_KEYS에 포함된 이후로는 이 체크가 "8개 전부
    non-null인가"만 보면 개인/사업자 두 경로 모두 정확히 처리된다 — 확인해본
    결과 별도 분기가 필요 없었다:
      - 사업자 선택: 기존과 동일하게 7개 필드를 사람이 채워야 완료.
      - 개인 선택: manage.py setinfo가 business_name/business_reg_no/
        business_address를 "해당없음(개인 운영)" 등 고정 문자열로 자동
        채우므로(cmd_setinfo 참고) 이 3개 필드도 이미 non-null이 된다.
        따라서 operator_type=individual인 상태에서 4개 필수 필드
        (operator_legal_name/operator_contact/privacy_officer_name/
        privacy_officer_contact)만 채우면 8개 전부 non-null이 되어 자동으로
        완료 처리된다 — business_reg_no(실제 사업자등록번호)를 개인에게
        요구하는 일이 없다.
    operator_type 자체가 NULL(아직 개인/사업자를 선택 안 함)이면 위 8개 카운트에
    포함되어 있으므로 그 자체로 미완료 처리된다 — 조용히 어느 한쪽으로
    추정하지 않는다는 설계 그대로다."""
    current = site_settings.get_settings()
    missing = [SETTINGS_LABELS[k] for k in site_settings.SETTINGS_KEYS if not current.get(k)]
    if not missing:
        return True, f"{len(site_settings.SETTINGS_KEYS)}개 항목(운영자 구분·개인정보책임자·사업자/개인 정보) 모두 입력됨"
    return False, f"{len(missing)}개 미입력 — {', '.join(missing)} (manage.py setinfo로 입력)"


def _preflight_data_go_kr_key():
    val = _read_env_key("DATA_GO_KR_KEY")
    if val:
        return True, "DATA_GO_KR_KEY 설정됨"
    # 실사고 배경: DATA_GO_KR_KEY(공공데이터포털 주가 API)가 아직 없으면 국내
    # 종목 시세는 finance_dart.py가 네이버 금융 페이지를 스크래핑해 대체 조달한다.
    # 이건 어디까지나 비공식 경로라, 사내 도구가 아니라 불특정 다수가 쓰는 공개
    # 서비스로 전환하는 시점에는 네이버 이용약관 위반 리스크가 실질적으로
    # 커진다 — 반드시 공개 전 운영자가 인지하고 있어야 하는 사실이므로 preflight
    # 결과에 항상 명시적으로 노출한다(숨기거나 [OK]로 뭉개지 않음).
    return False, ("DATA_GO_KR_KEY 미설정 — 국내 시세는 현재 네이버 금융 스크래핑으로 대체 조달 중. "
                   "공개 서비스로 이 상태를 유지하면 네이버 ToS 위반 리스크가 있음(명시적 경고).")


def _preflight_backup_recent():
    files = glob.glob(os.path.join(BACKUP_DIR, "webui_*.sql.gz"))
    if not files:
        return False, f"백업 파일이 하나도 없음 ({BACKUP_DIR}) — backup_db.sh cron(18:20 UTC)이 정상 동작하는지 확인"
    newest = max(files, key=os.path.getmtime)
    age_hours = (time.time() - os.path.getmtime(newest)) / 3600.0
    ok = age_hours <= _BACKUP_MAX_AGE_HOURS
    detail = f"최신 백업 {os.path.basename(newest)} ({age_hours:.1f}시간 전)"
    if not ok:
        detail += f" — {_BACKUP_MAX_AGE_HOURS}시간 초과, backup_db.sh cron 동작 여부 확인 필요"
    return ok, detail


def _preflight_health_cron():
    try:
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
    except Exception as e:
        return False, f"crontab -l 실행 실패: {e}"
    if result.returncode != 0:
        return False, "crontab -l 조회 실패(현재 사용자의 crontab이 없거나 접근 불가)"
    if "healthcheck.sh" in result.stdout:
        return True, "healthcheck.sh cron 항목 등록됨(10분 간격)"
    return False, "healthcheck.sh cron 항목이 crontab에 없음"


def _preflight_static_assets():
    problems = []
    for fname in _STATIC_FILES:
        p = _APP_DIR / "static" / fname
        if not p.is_file():
            problems.append(f"{fname}: 파일 없음")
        elif p.stat().st_size == 0:
            problems.append(f"{fname}: 크기 0바이트")
    if problems:
        return False, "; ".join(problems)
    return True, "tailwind.min.css / chart.umd.min.js 모두 존재하고 비어있지 않음"


def cmd_preflight(args):
    print("=== 공개 운영 준비 점검 (Phase 6 preflight) ===")
    checks = [
        ("Google OAuth 자격증명", _preflight_google),
        ("site_settings 운영자 정보(개인/사업자)", _preflight_site_settings),
        ("DATA_GO_KR_KEY (국내 시세 소스)", _preflight_data_go_kr_key),
        ("DB 백업 최신성(48시간 이내)", _preflight_backup_recent),
        ("헬스체크 cron 등록", _preflight_health_cron),
        ("정적 자산 파일", _preflight_static_assets),
    ]
    all_ok = True
    for label, fn in checks:
        ok, detail = fn()
        tag = "[OK]" if ok else "[미완]"
        print(f"{tag} {label}: {detail}")
        all_ok = all_ok and ok

    print()
    if all_ok:
        print("=== 결론: 모든 점검 통과 — 공개 런칭 준비 완료 ===")
    else:
        print("=== 결론: 위 [미완] 항목을 먼저 해결한 뒤 공개할 것 ===")
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Hermes Web UI 사용자 관리")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("adduser", help="계정 생성")
    p_add.add_argument("username")
    p_add.add_argument("--role", choices=["admin", "user"], default="user")
    p_add.add_argument("--display-name", default=None)
    p_add.set_defaults(func=cmd_adduser)

    p_passwd = sub.add_parser("passwd", help="비밀번호 변경")
    p_passwd.add_argument("username")
    p_passwd.set_defaults(func=cmd_passwd)

    p_list = sub.add_parser("list", help="계정 목록")
    p_list.set_defaults(func=cmd_list)

    p_del = sub.add_parser("deluser", help="계정 삭제")
    p_del.add_argument("username")
    p_del.set_defaults(func=cmd_deluser)

    p_setsecret = sub.add_parser("setsecret", help="시크릿 값 설정(.env, 화이트리스트 키만)")
    p_setsecret.add_argument("key", help=f"다음 중 하나: {', '.join(SECRET_KEYS)}")
    p_setsecret.set_defaults(func=cmd_setsecret)

    p_secrets = sub.add_parser("secrets", help="시크릿 설정 여부 확인(값은 표시 안 함)")
    p_secrets.set_defaults(func=cmd_secrets)

    p_setinfo = sub.add_parser("setinfo", help="운영자/법적 정보(terms/privacy용) 입력")
    p_setinfo.set_defaults(func=cmd_setinfo)

    p_showinfo = sub.add_parser("showinfo", help="운영자/법적 정보 현재 값 확인")
    p_showinfo.set_defaults(func=cmd_showinfo)

    p_preflight = sub.add_parser("preflight", help="공개 런칭 전 점검 체크리스트")
    p_preflight.set_defaults(func=cmd_preflight)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
