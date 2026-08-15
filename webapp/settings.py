"""사이트 전역 설정(site_settings 테이블) — 운영자가 HTML을 직접 건드리지 않고
채워야 하는 법적 고지 정보(운영자 법적 명칭, 문의처, 개인정보 보호책임자,
사업자 정보 등)를 DB에 저장·조회하는 작은 모듈.

왜 customer.py에 넣지 않고 별도 모듈로 분리했는가: customer.py의 모듈
docstring은 스스로 "customer.profiles 전용"이라고 범위를 못박아 두었다 —
PIPA 열람권(제35조)/파기 의무(제21조) 대응 코드 경로를 감사할 때 "이 파일
하나만 보면 된다"는 것이 그 모듈이 존재하는 이유다. site_settings은 반대로
이용자의 PII가 아니라 운영자 자신이 공개하는 정보(상호, 사업자등록번호 등)라
customer.py에 섞으면 그 감사 경계가 흐려진다. auth.py/finance.py에서
customer.py를 분리했던 것과 같은 이유로, 여기서도 새 작은 모듈을 만든다.

60초 인프로세스 캐시를 쓰는 이유: /terms, /privacy는 로그인 없이도 열리는
공개 페이지다(main.py의 라우트 참고 — user 없이도 렌더). 로그인 없이 열리는
페이지는 크롤러·반복 새로고침에 그대로 노출되므로, 매 요청마다 DB 왕복을
시키면 이 두 페이지가 사실상 비용 없는 DB 부하 유발 경로가 된다. 설정값이
바뀌는 빈도(운영자가 launch 전후로 가끔 수정)에 비해 압도적으로 잦은
페이지뷰가 예상되므로, 값 변경 후 최대 60초 지연으로 반영되는 정도는
감수할 만한 트레이드오프다. manage.py처럼 짧게 실행되고 끝나는 프로세스는
이 모듈을 새로 임포트할 때마다 캐시가 비어 있으므로 캐시 문제와 무관하게
항상 최신 값을 본다 — 캐시 staleness는 오직 계속 떠 있는 webui.service
프로세스 안에서만 의미가 있다.
"""
import time

from db import get_cursor

# site_settings에 반드시 존재해야 하는 8개 키 — terms.html/privacy.html의
# "[[운영자 정보 입력 필요: ...]]" 플레이스홀더 7곳 + operator_type(운영자 구분)
# 1개. operator_type이 맨 앞에 있는 이유: manage.py setinfo가 이 값을 항상
# 가장 먼저 물어보고, 그 답("individual"/"business")에 따라 아래 사업자 3개
# 필드(business_name/business_reg_no/business_address)를 사람에게 물어볼지
# 자동으로 채울지를 분기하기 때문이다 — 목록 순서가 곧 입력 흐름 순서와
# 일치해야 코드를 읽을 때 헷갈리지 않는다.
#
# 왜 operator_type을 "business_reg_no가 채워져 있는지"로 추론하지 않고 별도
# 키로 두는가: 개인 운영자도 business_reg_no에 "해당없음(개인 운영)" 같은
# 문자열이 들어간다(이 모듈이 아니라 manage.py setinfo가 채운다). 문자열
# 존재 여부만 보면 "개인이라 사업자등록번호가 없다"는 사실과 "아직 입력
# 안 했다"는 사실을 구별할 수 없다 — operator_type이라는 명시적 신호가
# 있어야 preflight/템플릿이 그 두 상태를 헷갈리지 않는다. 기본값(NULL)은
# "아직 운영자가 개인/사업자 여부를 선택하지 않음"으로 취급해 미완료
# 상태로 남긴다 — 조용히 어느 한쪽으로 추정하지 않는다.
SETTINGS_KEYS = [
    "operator_type",
    "operator_legal_name",
    "operator_contact",
    "privacy_officer_name",
    "privacy_officer_contact",
    "business_name",
    "business_reg_no",
    "business_address",
]

# operator_type에 저장 가능한 값. None(미선택)은 화이트리스트 검사와 별개로
# set_setting()이 항상 허용한다(관리자가 setinfo에서 '-'로 되돌리는 경로).
OPERATOR_TYPES = ("individual", "business")

_CACHE_TTL_SECONDS = 60.0
_cache: dict | None = None
_cache_loaded_at = 0.0


def get_settings() -> dict:
    """key -> value(문자열 또는 None) 딕셔너리. 60초 이내 재호출은 DB를
    다시 치지 않고 캐시를 반환한다. 값이 없는 키도 항상 None으로 채워
    반환하므로, 호출부(템플릿)는 매번 8개 키가 다 있다고 가정해도 안전하다."""
    global _cache, _cache_loaded_at
    now = time.monotonic()
    if _cache is not None and (now - _cache_loaded_at) < _CACHE_TTL_SECONDS:
        return _cache

    with get_cursor() as cur:
        cur.execute("SELECT key, value FROM site_settings")
        rows = cur.fetchall()

    result = {k: None for k in SETTINGS_KEYS}
    for r in rows:
        if r["key"] in result:
            result[r["key"]] = r["value"]

    _cache = result
    _cache_loaded_at = now
    return result


def set_setting(key: str, value):
    """value에 None을 넘기면 명시적으로 '미입력' 상태로 되돌린다(manage.py
    setinfo의 '-' 입력 경로). 화이트리스트에 없는 키는 컬럼명 오타로 인한
    사고를 막기 위해 즉시 예외를 던진다(customer.upsert_profile의 화이트리스트
    패턴과 동일한 이유)."""
    if key not in SETTINGS_KEYS:
        raise ValueError(f"알 수 없는 설정 키: {key!r} (허용: {', '.join(SETTINGS_KEYS)})")
    # operator_type은 자유 문자열이 아니라 분기 신호로 쓰이므로(templates/
    # preflight가 정확히 이 두 문자열만 비교한다), 오타가 들어가면 조용히
    # "둘 다 아님" 취급되어 개인/사업자 분기 자체가 깨진다 — 다른 화이트리스트
    # 검사와 같은 이유로 여기서도 즉시 예외를 던진다. None은 "미선택으로
    # 되돌리기"이므로 항상 허용한다.
    if key == "operator_type" and value is not None and value not in OPERATOR_TYPES:
        raise ValueError(f"operator_type은 {OPERATOR_TYPES} 중 하나여야 합니다 (받은 값: {value!r})")

    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO site_settings (key, value, updated_at)
            VALUES (%s, %s, now())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
            """,
            (key, value),
        )

    # 이 프로세스(대개 manage.py, 단발성 CLI) 안에서 바로 이어서 get_settings()를
    # 부를 수도 있으니 캐시를 무효화해둔다. webui.service의 캐시는 별도
    # 프로세스이므로 이 호출과 무관하게 자체 TTL(최대 60초)에 따라 갱신된다.
    global _cache
    _cache = None
