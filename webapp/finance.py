"""재무분석 모듈 — 데이터 모델 및 작업 큐.

설계 원칙 (비용/속도 최적화):
  1) 원시 재무수치는 LLM 스크래핑이 아니라 무료 구조화 API에서 직접 취득한다.
     - 국내: DART OpenAPI(finance_dart.py) — 무료 키, LLM 미사용
     - 해외: hermes 스킬(Sonnet)로 SEC EDGAR 등에서 취득 후 xlsx 파싱
  2) 차트는 클라이언트(Chart.js)에서 JSON으로 렌더 → 서버 이미지 생성 없음.
  3) LLM은 해외 경로에서만, 정성 요약이 필요할 때 사용한다.
"""
from datetime import timedelta

import psycopg2.extras

from db import get_cursor
# auth.get_client_ip 재사용 — 감사로그의 ip 컬럼을 요청 헤더(X-Forwarded-For 우선)
# 에서 뽑아내는 로직이 이미 auth.py에 있으므로 중복 구현하지 않는다.
from auth import get_client_ip


# 연간재무 표
ANNUAL_ROWS = [
    {"key": "revenue", "label": "매출액", "unit": "억원", "money": True},
    {"key": "operating_income", "label": "영업이익", "unit": "억원", "money": True},
    {"key": "net_income", "label": "순이익", "unit": "억원", "money": True},
    {"key": "equity", "label": "자본총계", "unit": "억원", "money": True},
    {"key": "debt", "label": "부채총계", "unit": "억원", "money": True},
    {"key": "op_margin", "label": "영업이익률", "unit": "%", "derived": True},
    {"key": "net_margin", "label": "순이익률", "unit": "%", "derived": True},
    {"key": "roe", "label": "ROE", "unit": "%", "derived": True},
    {"key": "debt_ratio", "label": "부채비율", "unit": "%", "derived": True},
    {"key": "revenue_growth", "label": "매출증가율", "unit": "%", "derived": True},
]

CASHFLOW_ROWS = [
    {"key": "ocf", "label": "영업활동현금흐름(OCF)", "unit": "억원", "money": True},
    {"key": "capex", "label": "CapEx(설비투자)", "unit": "억원", "money": True},
    {"key": "fcf", "label": "FCF(=OCF-CapEx)", "unit": "억원", "money": True},
    {"key": "icf", "label": "ICF(투자)", "unit": "억원", "money": True},
    {"key": "fin_cf", "label": "CFF(재무)", "unit": "억원", "money": True},
    {"key": "da", "label": "감가상각비(D&A)", "unit": "억원", "money": True},
    {"key": "cash_end", "label": "기말현금", "unit": "억원", "money": True},
]

QUARTERLY_ROWS = [
    {"key": "revenue", "label": "매출액", "unit": "억원", "money": True},
    {"key": "operating_income", "label": "영업이익", "unit": "억원", "money": True},
    {"key": "net_income", "label": "순이익", "unit": "억원", "money": True},
    {"key": "op_margin", "label": "영업이익률", "unit": "%", "derived": True},
]

QUARTERLY_CF_ROWS = [
    {"key": "ocf", "label": "OCF(영업)", "unit": "억원", "money": True},
    {"key": "capex", "label": "CapEx", "unit": "억원", "money": True},
    {"key": "fcf", "label": "FCF(잉여)", "unit": "억원", "money": True},
    {"key": "icf", "label": "ICF(투자)", "unit": "억원", "money": True},
    {"key": "fin_cf", "label": "CFF(재무)", "unit": "억원", "money": True},
    {"key": "cash_end", "label": "기말현금", "unit": "억원", "money": True},
]

SHAREHOLDER_ROWS = [
    {"key": "total_issued", "label": "총주식수(주)", "unit": ""},
    {"key": "total_shares", "label": "유통주식수(주)", "unit": ""},
    {"key": "buyback_amt", "label": "자사주매입액", "unit": "억원", "money": True},
    {"key": "acquired_qty", "label": "자사주매입(주)", "unit": ""},
    {"key": "disposed_qty", "label": "자사주매각(주)", "unit": ""},
    {"key": "retired_qty", "label": "자사주소각(주)", "unit": ""},
    {"key": "dps", "label": "주당배당금(DPS)", "unit": "원", "per_share": True},
    {"key": "total_return_pct", "label": "총주주환원율", "unit": "%"},
]

VALUATION_ROWS = [
    {"key": "per", "label": "PER", "unit": "배"},
    {"key": "pbr", "label": "PBR", "unit": "배"},
    {"key": "psr", "label": "PSR", "unit": "배"},
    {"key": "ev_ebitda", "label": "EV/EBITDA", "unit": "배"},
    {"key": "fcf_yield", "label": "FCF Yield", "unit": "%"},
    {"key": "dividend_yield", "label": "배당수익률", "unit": "%"},
    {"key": "upside", "label": "상승여력(컨센서스)", "unit": "%"},
    {"key": "sector_per", "label": "업종평균 PER(입력)", "unit": "배"},
]

# 핵심요약 타일 — 회사 헤더 바로 아래, 최근연도 값 한눈에
SUMMARY_ROWS = [
    {"key": "revenue", "label": "매출액", "unit": "억원", "money": True},
    {"key": "operating_income", "label": "영업이익", "unit": "억원", "money": True},
    {"key": "net_income", "label": "순이익", "unit": "억원", "money": True},
    {"key": "roe", "label": "ROE", "unit": "%"},
    {"key": "debt_ratio", "label": "부채비율", "unit": "%"},
    {"key": "per", "label": "PER", "unit": "배"},
    {"key": "pbr", "label": "PBR", "unit": "배"},
    {"key": "psr", "label": "PSR", "unit": "배"},
    {"key": "ev_ebitda", "label": "EV/EBITDA", "unit": "배"},
    {"key": "fcf_yield", "label": "FCF Yield", "unit": "%"},
    {"key": "total_return", "label": "총주주환원율", "unit": "%"},
    {"key": "upside", "label": "상승여력", "unit": "%"},
    {"key": "rule_of_40", "label": "Rule of 40", "unit": "%"},
    {"key": "score_total", "label": "투자스코어", "unit": "/10"},
    {"key": "score_signal", "label": "종합신호", "unit": ""},
]


def empty_template():
    """데이터가 채워지기 전 기본 표시용 빈 템플릿 구조."""
    return {
        "filled": False,
        "money_unit": "억원",
        "company": {"name": None, "ticker": None, "market": None,
                    "price": None, "market_cap": None, "currency": None,
                    "as_of": None},
        "years": [],
        "quarters": [],
        "annual": {r["key"]: [] for r in ANNUAL_ROWS},
        "cashflow": {r["key"]: [] for r in CASHFLOW_ROWS},
        "quarterly": {r["key"]: [] for r in QUARTERLY_ROWS},
        "quarterly_cashflow": {r["key"]: [] for r in QUARTERLY_CF_ROWS},
        "dividends": {"dps": [], "payout": [], "cash_total": []},
        "treasury": {"total_issued": [], "total_shares": [], "treasury_shares": [], "buyback_amt": [],
                    "retired_qty": [], "acquired_qty": [], "disposed_qty": [],
                    "total_return_pct": []},
        "valuation": {r["key"]: None for r in VALUATION_ROWS},
        "score": {"axes": [], "total": None, "signal": None, "rule_of_40": None,
                  "rule_of_40_note": None},
        "price_series": {"labels": [], "values": []},
        "sources": [],
        "note": None,
    }


def summary_values(data):
    """핵심요약 타일에 표시할 (최근연도 기준) 값 딕셔너리."""
    a = data.get("annual", {})
    v = data.get("valuation", {})
    tr = data.get("treasury", {})
    sc = data.get("score", {})

    def last(lst):
        return lst[-1] if lst else None

    total_return = None
    trp = tr.get("total_return_pct") or []
    for x in reversed(trp):
        if x is not None:
            total_return = x
            break

    return {
        "revenue": last(a.get("revenue")), "operating_income": last(a.get("operating_income")),
        "net_income": last(a.get("net_income")), "roe": last(a.get("roe")),
        "debt_ratio": last(a.get("debt_ratio")),
        "per": v.get("per"), "sector_per": v.get("sector_per"), "pbr": v.get("pbr"),
        "psr": v.get("psr"), "ev_ebitda": v.get("ev_ebitda"), "fcf_yield": v.get("fcf_yield"),
        "total_return": total_return, "upside": v.get("upside"),
        "rule_of_40": sc.get("rule_of_40"), "rule_of_40_note": sc.get("rule_of_40_note"),
        "score_total": sc.get("total"), "score_signal": sc.get("signal"),
    }


# --- 작업 큐 (finance_jobs) ---

def create_job(query: str, market: str, requested_by: str, ticker: str = None,
               deep: bool = False) -> int:
    """deep=True는 무료 소스(DART/EDGAR)에 없는 종목을 LLM(Sonnet)으로 조사하는
    비싼 경로를 허용한다는 사용자의 명시적 동의다 — 1건당 약 177만 토큰·.1·5~8분이
    들고, 과거 "AMZON" 같은 단순 오타가 이 경로를 자동으로 태워 잘못된 데이터를
    캐싱한 실사고가 있어 기본값은 False(자동 실행 금지)로 둔다."""
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO finance_jobs (query, market, requested_by, ticker, deep) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (query, market, requested_by, ticker, deep),
        )
        return cur.fetchone()["id"]


def get_job(job_id: int):
    with get_cursor() as cur:
        cur.execute("SELECT * FROM finance_jobs WHERE id = %s", (job_id,))
        return cur.fetchone()


def get_latest_job(market: str, ticker: str):
    """이 (시장, 티커) 조합으로 요청된 가장 최근 작업 — 안정적인 URL에서 진행
    상태/에러를 표시하기 위해 job id 없이도 조회할 수 있어야 한다."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM finance_jobs WHERE market = %s AND ticker = %s "
            "ORDER BY created_at DESC LIMIT 1",
            (market, ticker),
        )
        return cur.fetchone()


def list_recent(user_id, limit: int = 20):
    """좌측 '최근 조회' 목록 — Phase 1 데이터 격리: finance_cache는 이제 전(全)
    사용자가 공유하는 순수 데이터 캐시일 뿐이고(종목 데이터는 공개정보이므로
    공유가 맞다), '누가 무엇을 조회했는지'는 별도 user_views 테이블에서 이
    로그인 사용자(user_id) 몫만 골라온다 — 그래야 공개 서비스로 전환된 뒤에도
    다른 사용자의 검색 이력이 내 사이드바에 섞이지 않는다(실사고: 이전에는
    finance_cache를 그대로 훑어 전원이 전원의 이력을 봤음).
    정렬은 user_views.viewed_at(그 사용자가 실제로 분석 버튼을 눌러 조회를
    요청한 시각) 기준 — 캐시 히트였어도 그 사용자의 명시적 요청이면 갱신되고,
    목록에서 단순 클릭만 한 경우는 건드리지 않는다(finance_analyze/POST에서만
    upsert). INNER JOIN이라 캐시가 evict되어 사라진 종목은 이 목록에서도 자동
    으로 함께 빠진다(끊긴 링크·빈칸 렌더링 방지)."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT fc.market, fc.ticker, fc.payload->'company'->>'name' AS name, "
            "fc.fetched_at "
            "FROM user_views uv "
            "JOIN finance_cache fc ON fc.market = uv.market AND fc.ticker = uv.ticker "
            "WHERE uv.user_id = %s "
            "ORDER BY uv.viewed_at DESC LIMIT %s",
            (user_id, limit),
        )
        return cur.fetchall()


def record_view(user_id, market, ticker, history_limit: int = 20):
    """분석 버튼(POST /finance/analyze)이 눌렸을 때만 호출 — '단순 열람'(사이드바
    클릭, 직접 URL 접근)은 이 함수를 타지 않아 목록 순서가 그대로 유지된다(기존
    2인 가족 앱 시절부터의 명시적 요구사항, 다중 사용자로 확장해도 유지).
    캐시가 이미 신선해 재취득이 없었던 경우(cache hit)에도 반드시 upsert한다 —
    다중 사용자 환경에서는 다른 사용자가 먼저 캐싱해둔 종목을 내가 조회할 수도
    있는데, 그때 기록을 안 남기면 내가 분명히 조회 요청을 했는데도 내 '최근
    조회'에 영원히 뜨지 않는 버그가 된다. viewed_at은 사용자별 조회 시각이므로
    upsert 시 항상 now()로 갱신한다. 사용자별 이력은 최대 history_limit개로
    캡(전역이 아니라 user_id 단위)."""
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO user_views (user_id, market, ticker, viewed_at) "
            "VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (user_id, market, ticker) DO UPDATE SET viewed_at = now()",
            (user_id, market, ticker),
        )
        cur.execute(
            "DELETE FROM user_views WHERE user_id = %s AND id NOT IN "
            "(SELECT id FROM user_views WHERE user_id = %s "
            "ORDER BY viewed_at DESC LIMIT %s)",
            (user_id, user_id, history_limit),
        )


# --- Phase 4: 비용/남용 통제 (일일 심층분석 쿼터) ---
#
# 배경(실사고 위험): POST /finance/analyze는 @limiter.limit("30/hour")만 걸려있어
# 사용자 1명이 시간당 최대 30건까지 "심층 분석"(EDGAR 미등록 종목 → Sonnet + 헤드리스
# 브라우저, 건당 약 $1.1·5~8분)을 트리거할 수 있었다 — 최악의 경우 시간당 약 $33.
# 이 아래 함수들은 그 위에 사용자별 일일 한도를 추가로 씌운다. deep 게이팅 자체
# (finance_worker.process()가 job["deep"]이 아니면 raise하는 것)는 건드리지 않고,
# "몇 번까지 허용할지"만 통제한다.
#
# 왜 달력일(자정 리셋)이 아니라 24시간 rolling window인가: 자정 리셋 방식은
# 23:59에 한도를 다 쓰고 00:01에 다시 꽉 채워 받는 악용이 가능하다(사실상 몇 분
# 간격으로 한도를 두 배로 씀). rolling window는 "최근 24시간 동안 N건"이라는
# 상한을 항상 유지해 이 허점이 없다.

def deep_used_today(user_id) -> int:
    """최근 24시간 동안 이 사용자가 실제로 소비한 심층분석(Sonnet) 건수.
    deep_usage는 finance_worker가 아니라 요청을 받는 이 웹 레이어(main.py)가
    '유료 경로로 확정된 시점'에만 기록하므로(EDGAR로 해결되는 종목은 deep=1이어도
    기록 안 함), 이 카운트 자체가 곧 실제 비용 발생 건수와 일치한다."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT count(*) AS c FROM deep_usage "
            "WHERE user_id = %s AND used_at > now() - interval '24 hours'",
            (user_id,),
        )
        return cur.fetchone()["c"]


def deep_quota_for(user_id) -> int:
    """사용자별 일일 심층분석 한도. 기본값 3(users.deep_quota_daily DEFAULT)이며,
    관리자가 특정 사용자에 한해 DB에서 직접 상향 조정할 수 있게 사용자별 컬럼으로
    둔다(전역 상수로 하드코딩하면 예외 상황마다 코드 배포가 필요해짐)."""
    with get_cursor() as cur:
        cur.execute("SELECT deep_quota_daily FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        return row["deep_quota_daily"] if row else 0


def record_deep_use(user_id):
    """심층분석(Sonnet, 건당 약 $1.1) 실행 1건을 기록 — deep_used_today의 근거이자
    향후 비용 리포팅(누가 얼마나 유료 경로를 썼는지)의 원장 역할."""
    with get_cursor() as cur:
        cur.execute("INSERT INTO deep_usage (user_id) VALUES (%s)", (user_id,))


def deep_reset_at(user_id):
    """현재 24시간 rolling window에서 가장 오래된 사용 기록이 window 밖으로
    빠져나가 한도가 한 칸 회복되는 시각. 쿼터 초과 안내 화면에서 '언제 다시
    가능한지'를 사용자에게 보여주기 위한 값 — window 안에 기록이 전혀 없으면
    (예: 관리자가 한도를 낮춰 이미 초과 상태가 된 경우) None을 돌려주고, 화면
    쪽에서 이를 '조금 후 다시 시도' 정도의 일반적인 안내로 대체한다."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT min(used_at) AS oldest FROM deep_usage "
            "WHERE user_id = %s AND used_at > now() - interval '24 hours'",
            (user_id,),
        )
        row = cur.fetchone()
        oldest = row["oldest"] if row else None
        if oldest is None:
            return None
        return oldest + timedelta(hours=24)


# --- 감사로그(audit_log) ---

def log_audit(event: str, user=None, detail: dict = None, request=None):
    """보안·비용 관련 이벤트를 audit_log에 기록. user는 두 가지 모양이 섞여
    들어온다 — auth.load_session()이 반환하는 세션 조인 결과는 'user_id' 키를
    쓰고(Phase 1부터의 관례, JOIN 별칭), auth.authenticate()가 로그인 성공 시
    반환하는 raw users 행은 'id' 키를 쓴다(users 테이블 원본 컬럼명) — 로그인
    성공 이벤트는 세션이 만들어지기 '전' 시점에 후자를 넘겨받으므로 두 키를
    모두 허용해야 한다.

    절대 사용자 요청을 막아선 안 되는 로깅이므로 어떤 예외든 삼킨다 — 감사로그
    기록 실패(DB 순간 장애 등)가 로그인/분석 같은 실제 기능 실패로 번지면 안
    된다는 원칙은 finance_worker._housekeeping()의 단계별 try/except와 동일하다."""
    try:
        ip = get_client_ip(request) if request is not None else None
        user_id = None
        username = None
        if user:
            user_id = user.get("user_id", user.get("id"))
            username = user.get("username")
        with get_cursor() as cur:
            cur.execute(
                "INSERT INTO audit_log (user_id, username, event, detail, ip) "
                "VALUES (%s, %s, %s, %s, %s)",
                (user_id, username, event,
                 psycopg2.extras.Json(detail) if detail is not None else None, ip),
            )
    except Exception:
        pass

