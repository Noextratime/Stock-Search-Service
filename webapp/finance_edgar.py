"""해외(미국) 상장기업 재무 데이터 — SEC EDGAR API 직접 취득 (LLM 미사용).

국내 finance_dart.py와 대칭 구조. 인증키 불필요(User-Agent 헤더만 요구).
값 지어냄 불가능 — SEC 법정 공시(XBRL) 원본을 그대로 매핑.

취득: 티커/회사명 → CIK(company_tickers.json 캐시) → companyfacts(XBRL JSON) →
      us-gaap 태그를 frame(CY2024=연간, CY2024Q4I=시점, CY2024Q1=분기)으로 추출 →
      Yahoo Finance chart API에서 현재가 → 밸류에이션·투자스코어 계산.
금액 단위: 백만 USD.
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import paths
from finance_dart import _score_card, compute_rule_of_40  # 스코어카드·Rule of 40 로직 재사용(시장 무관)
from finance_names_kr import US_NAME_KR  # 나스닥·NYSE 주요 종목 한글명 큐레이션

BASE = paths.data_dir()  # 환경변수 FINLENS_DATA_DIR로 오버라이드 가능(paths.py)
TICKERS_CACHE = BASE / "sec_tickers.json"
US_LISTED_CACHE = BASE / "us_listed.json"
# SEC의 fair-access 정책(https://www.sec.gov/os/webmaster-faq#developers)은
# User-Agent에 실제 연락 가능한 이메일을 요구한다 — 형식적인 문자열이 아니라
# 진짜 요구사항이며, 지키지 않으면 SEC가 해당 User-Agent(또는 IP)를 차단할 수
# 있다. 배포자는 반드시 SEC_USER_AGENT 환경변수를 자신의 실제 연락처로
# 설정해야 한다("이름 email@도메인" 형식 권장). 미설정 시 아래 기본값은
# placeholder이며 실제 SEC API 트래픽에 그대로 쓰면 안 된다.
HEADERS = {"User-Agent": os.environ.get("SEC_USER_AGENT", "FinLens contact@example.com")}
SEC_DATA = "https://data.sec.gov/api/xbrl"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions"
EXCHANGE_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
MONEY_UNIT = "백만 USD"

# us-gaap 태그 우선순위 (회사별 편차 흡수 — 앞에서부터 매칭)
TAG_REVENUE = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
               "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"]
TAG_OP = ["OperatingIncomeLoss"]
TAG_NI = ["NetIncomeLoss", "ProfitLoss"]
TAG_EQUITY = ["StockholdersEquity",
              "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]
TAG_LIAB = ["Liabilities"]
TAG_ASSETS = ["Assets"]
TAG_OCF = ["NetCashProvidedByUsedInOperatingActivities",
           "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]
TAG_ICF = ["NetCashProvidedByUsedInInvestingActivities",
           "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations"]
TAG_CFF = ["NetCashProvidedByUsedInFinancingActivities",
           "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations"]
# 현금에 대한 환율변동효과 — OCF+ICF+CFF+FX = ΔCash 항등식의 마지막 항.
# 애플(AAPL)은 이 태그 자체가 존재하지 않는 실제 사례가 확인됨(검증됨) — 그
# 경우 series()가 전부 None을 반환하는 게 정상이며 임의로 0을 채워넣지 않는다.
TAG_FX = ["EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
          "EffectOfExchangeRateOnCashAndCashEquivalents",
          "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations"]
TAG_CAPEX = ["PaymentsToAcquirePropertyPlantAndEquipment",
             "PaymentsToAcquireProductiveAssets",
             "PurchasesOfPropertyAndEquipmentNetOfProceedsFromSalesAndIncentives"]
TAG_CASH = ["CashAndCashEquivalentsAtCarryingValue",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
TAG_DA = ["DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet",
          "DepreciationAndAmortization"]
TAG_DPS = ["CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"]
TAG_BUYBACK = ["PaymentsForRepurchaseOfCommonStock"]
# 자사주 수량: 전통적 방식(매입 후 보유)과 애플처럼 매입 즉시 소각하는 방식이 태그가 다르다.
# 즉시소각 회사는 TreasuryStock* 태그 자체가 없고(보유잔고가 없으므로) 대신
# StockRepurchasedAndRetiredDuringPeriodShares 하나로 매입=소각 수량을 함께 공시한다.
TAG_TREASURY_ACQUIRED = ["TreasuryStockSharesAcquired", "StockRepurchasedAndRetiredDuringPeriodShares"]
TAG_TREASURY_RETIRED = ["TreasuryStockSharesRetired", "StockRepurchasedAndRetiredDuringPeriodShares"]
TAG_TREASURY_HELD = ["TreasuryStockCommonShares", "TreasuryStockShares"]


def _ensure_tickers():
    """SEC 티커→CIK 매핑을 하루 1회 캐시. 쓰기 실패(webui 샌드박스) 시 기존 캐시 사용."""
    if TICKERS_CACHE.exists() and (time.time() - TICKERS_CACHE.stat().st_mtime) < 86400:
        return
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json",
                         headers=HEADERS, timeout=20)
        r.raise_for_status()
        TICKERS_CACHE.write_bytes(r.content)
    except (OSError, PermissionError):
        if not TICKERS_CACHE.exists():
            raise


def resolve_ticker(query):
    """티커 또는 회사명 → (cik10, ticker, title). 티커 정확일치 우선, 그다음 회사명."""
    _ensure_tickers()
    data = json.loads(TICKERS_CACHE.read_text())
    rows = list(data.values()) if isinstance(data, dict) else data
    q = query.strip()
    qu = q.upper()
    best = None
    for row in rows:
        tk = (row.get("ticker") or "").upper()
        title = row.get("title") or ""
        cik = str(row.get("cik_str") or row.get("cik") or "").zfill(10)
        if tk == qu:
            return cik, tk, title
        if best is None and (qu in title.upper() or title.upper().startswith(qu)):
            best = (cik, tk, title)
    return best if best else (None, None, None)


# 우선주(-P 시리즈)·신주인수권(워런트) 등은 같은 회사명·CIK로 검색결과에
# 함께 뜨면서 "같은 회사를 다시 골랐는데 다른 종목이 됐다"는 혼란을 유발한다
# (실사고: "알파벳"/"구글" 검색이 보통주 GOOGL·GOOG 외에 비활성 티커로 보이는
# GOOGM·GOOGN까지 4개를 동시에 보여줘, 재선택 시 다른 티커가 골라져 '최근 조회'
# 목록에 별개 항목처럼 중복 추가됨). 우선주는 "-P" 뒤에 시리즈문자가 붙는 게
# 거래소 공통 표기 관례라 정규식으로 안전하게 걸러지고, 워런트는 "-WT"/"-WS"
# 접미사 관례를 따른다. 회사별 개별 확인이 필요한 잔여 사례(GOOGM/GOOGN처럼
# 어느 패턴에도 안 걸리는 비활성/예약 티커)는 발견되는 대로 직접 제외 등록.
_TICKER_NOISE_RE = re.compile(r"-(P[A-Z]{0,2}|WT|WS|RT|UN)$")
_TICKER_EXCLUDE = {"GOOGM", "GOOGN"}


def _ensure_us_listed():
    """나스닥·뉴욕증권거래소 상장기업 목록(티커+영문명+한글명)을 하루 1회 캐시.

    SEC `company_tickers_exchange.json`(무인증, 거래소 정보 포함 — resolve_ticker가
    쓰는 `company_tickers.json`과 달리 각 종목의 상장 거래소가 있어 Nasdaq/NYSE만
    걸러낼 수 있다)을 받아 필터링하고, 큐레이션된 한글명(`finance_names_kr.US_NAME_KR`)을
    매칭해 자동완성 검색용 경량 인덱스로 저장한다. 쓰기 실패(webui.service 샌드박스)는
    조용히 넘겨 기존 캐시를 계속 쓴다(실제 갱신은 finance-worker.service가 담당)."""
    if US_LISTED_CACHE.exists() and (time.time() - US_LISTED_CACHE.stat().st_mtime) < 86400:
        return
    try:
        r = requests.get(EXCHANGE_TICKERS_URL, headers=HEADERS, timeout=20)
        r.raise_for_status()
        j = r.json()
    except Exception:
        if not US_LISTED_CACHE.exists():
            raise
        return
    items = []
    for row in j.get("data", []):
        if len(row) < 4:
            continue
        cik, name, ticker, exchange = row[0], row[1], row[2], row[3]
        if exchange not in ("Nasdaq", "NYSE") or not ticker:
            continue
        tu = ticker.upper()
        if tu in _TICKER_EXCLUDE or _TICKER_NOISE_RE.search(tu):
            continue
        items.append({
            "cik": str(cik).zfill(10), "name": name, "ticker": ticker,
            "exchange": exchange, "name_kr": US_NAME_KR.get(tu),
        })
    try:
        US_LISTED_CACHE.write_text(json.dumps(items, ensure_ascii=False))
    except (OSError, PermissionError):
        pass


_US_LISTED_INDEX = {"mtime": None, "items": []}


def _load_us_listed_index():
    """경량 인덱스 로드 — 캐시 파일 mtime 기준 메모리 캐시(국내 인덱스와 동일 패턴)."""
    try:
        _ensure_us_listed()
        if US_LISTED_CACHE.exists():
            mtime = US_LISTED_CACHE.stat().st_mtime
            if _US_LISTED_INDEX["mtime"] != mtime:
                _US_LISTED_INDEX["items"] = json.loads(US_LISTED_CACHE.read_text())
                _US_LISTED_INDEX["mtime"] = mtime
            return _US_LISTED_INDEX["items"]
    except Exception:
        pass
    return []


def fuzzy_us_corps(query, limit=5):
    """오타 교정용 유사도 검색 — 접두·부분일치가 모두 실패했을 때만 쓴다.
    실사고: "AMZON"(오타) 조회가 무료 소스에서 안 잡히자 곧장 유료 LLM 경로로
    넘어가 .1를 태우고 엉뚱한 데이터까지 캐싱했다. 사용자가 오타를 바로잡을 수
    있게 후보를 보여주는 것이 그 비용을 원천 차단하는 가장 싼 방법이다."""
    import difflib
    q = query.strip().upper()
    if not q:
        return []
    try:
        items = _load_us_listed_index()
    except Exception:
        return []
    # 티커 오타(AMZON→AMZN)와 회사명 오타(APPL→Apple)는 서로 다른 축이라 둘 다 본다 —
    # 티커만 비교하면 APPL 같은 흔한 오타에서 AAPL이 후순위로 밀려 안 보인다.
    by_ticker = {it["ticker"]: it for it in items if it.get("ticker")}
    scored = {}
    for tk, it in by_ticker.items():
        best = difflib.SequenceMatcher(None, q, tk).ratio()
        for nm in (it.get("name"), it.get("name_kr")):
            if nm:
                r = difflib.SequenceMatcher(None, q, nm.upper()).ratio()
                if r > best:
                    best = r
        if best >= 0.6:
            scored[tk] = best
    out = []
    for tk in sorted(scored, key=lambda t: -scored[t])[:limit]:
        it = by_ticker.get(tk) or {}
        out.append({"code": tk, "name": it.get("name") or tk,
                    "eng_name": it.get("name"), "name_kr": it.get("name_kr")})
    return out


def search_us_corps(query, limit=10):
    """나스닥·NYSE 상장사 자동완성 검색 — 티커/영문명/한글명(큐레이션분) 매칭.
    정확일치 → 접두일치 → 부분일치 순 정렬(국내 search_corps와 동일 원칙)."""
    q = query.strip()
    if not q:
        return []
    try:
        items = _load_us_listed_index()
    except Exception:
        return []

    ql = q.lower()
    qu = q.upper()
    exact, starts, contains = [], [], []
    for it in items:
        ticker_u = it["ticker"].upper()
        name_l = it["name"].lower()
        name_kr = it.get("name_kr")

        if ticker_u == qu or name_kr == q:
            exact.append(it)
        elif ticker_u.startswith(qu) or name_l.startswith(ql) or (name_kr and name_kr.startswith(q)):
            starts.append(it)
        elif qu in ticker_u or ql in name_l or (name_kr and q in name_kr):
            contains.append(it)

    seen, out = set(), []
    for it in exact + starts + contains:
        if it["ticker"] in seen:
            continue
        seen.add(it["ticker"])
        out.append({"name": it["name"], "eng_name": "", "name_kr": it.get("name_kr"),
                     "code": it["ticker"]})
        if len(out) >= limit:
            break
    return out


def fetch_companyfacts(cik):
    r = requests.get(f"{SEC_DATA}/companyfacts/CIK{cik}.json", headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def _is_financial_sector_us(cik):
    """SIC 6000~6799(Finance, Insurance, and Real Estate division) 여부 판정.

    Rule of 40이 금융업에서 무의미해지는 이유는 국내(finance_dart.
    is_financial_sector_kr)와 동일 — 예금·대출·보험부채 변동이 영업활동
    현금흐름으로 잡혀 FCF 부호가 요동친다.

    SEC submissions 엔드포인트(https://data.sec.gov/submissions/CIK{cik10}.json)의
    최상위 sic 필드(문자열, 예: JPM="6021", BRK-B="6331")로 판정한다. 라이브
    확인(BRK-B/KO/JPM/JNJ/V/PLTR) 결과 이 필드는 안정적으로 채워져 있어(국내
    DART의 induty_code처럼 자주 비지 않음) 이름 키워드 폴백이 필요 없다.
    6000~6799는 예탁기관(60)·신용기관(61)·브로커/증권거래소(62)·보험사·보험
    대리점(63~64)·부동산(65)·지주회사/투자회사(67)를 모두 포괄하는 SEC SIC
    분류상 금융/보험/부동산 대분류(division H)다.

    cik는 이 파일의 resolve_ticker()가 이미 10자리로 zero-pad해 반환하지만,
    다른 호출 경로에서 padding 안 된 int/짧은 문자열이 들어올 수도 있으므로
    여기서도 방어적으로 zfill(10)한다.

    API 호출 실패 시 False를 반환한다 — finance_dart.is_financial_sector_kr과
    동일한 이유(무관한 네트워크 장애로 원래 보여줄 수 있었던 Rule of 40을
    숨기지 않는다: 데이터를 보여주는 쪽 우선)."""
    cik10 = str(cik).zfill(10)
    try:
        r = requests.get(f"{SEC_SUBMISSIONS}/CIK{cik10}.json", headers=HEADERS, timeout=15)
        r.raise_for_status()
        j = r.json()
    except Exception:
        return False
    try:
        sic_num = int(str(j.get("sic")).strip())
    except (TypeError, ValueError):
        return False
    return 6000 <= sic_num <= 6799


def _pick_tag(gaap, tags):
    for t in tags:
        if t in gaap:
            return gaap[t]
    return None


def _frame_val(fact, frame, unit="USD"):
    """특정 frame(예: CY2024, CY2024Q4I)의 값. 없으면 None. (백만 단위 변환 없음 — 원값)"""
    if not fact:
        return None
    for u in fact.get("units", {}).get(unit, []):
        if u.get("frame") == frame:
            return u["val"]
    return None


def _frame_val_multi(gaap, tags, frame, unit="USD"):
    """후보 태그를 순서대로 시도해 해당 frame에 값이 있는 첫 태그의 값을 반환.
    회사마다 같은 항목을 다른 태그로 공시하므로(예: Amazon capex=PaymentsToAcquireProductiveAssets),
    '존재하는 첫 태그'가 아니라 '그 frame에 값이 있는 첫 태그'를 골라야 한다."""
    for t in tags:
        fact = gaap.get(t)
        v = _frame_val(fact, frame, unit)
        if v is not None:
            return v
    return None


def _to_musd(v):
    return round(v / 1e6, 1) if v is not None else None


def _decompose_cumulative(gaap, tags, unit="USD"):
    """분기별 duration 값(OCF·CapEx 등)을 원본 companyfacts에서 직접 복원.

    SEC frames API(`CY{y}Q{n}`)는 discrete 3개월 값이 있을 때만 채워지는데,
    회계연도가 12월이 아닌 회사(애플 9월결산 등)는 중간보고서(10-Q) 현금흐름을
    분기 단독이 아니라 **그 회계연도 시작일부터의 누적**(6개월/9개월 등)으로만
    공시해 frame 자체가 비어있다(국내 K-IFRS 중간보고서와 동일한 관행).

    raw fact의 (start,end,val)을 start(=누적 시작일)별로 묶고 end 순으로 정렬해
    연속 구간의 차이를 구하면 분기 단독 값을 복원할 수 있다 — 그룹의 첫 항목이
    실제로 약 1개분기(80~100일) 길이일 때만 '이미 단독값'으로 인정하고, 그보다
    길면(6개월 이상 첫 항목만 있는 경우) 잘못 귀속시키지 않도록 건너뛴다.
    같은 기간을 여러 번 공시한 경우(정정 등)는 가장 최근 filed 값을 채택한다.
    후보 태그는 (첫 값이 있는 것 하나만 쓰지 않고) 전부 합쳐서 모은다 — 회사가
    연혁 중간에 태그를 바꾼 경우(예: Amazon capex는 오래된 데이터만 있는
    `PaymentsToAcquirePropertyPlantAndEquipment`와 최근 데이터가 있는
    `PaymentsToAcquireProductiveAssets`가 둘 다 '존재'하는데, 최근 실사용
    태그가 뒤쪽 후보라 첫 태그만 쓰면 최근 분기가 통째로 비게 된다)."""
    raw = []
    for tag in tags:
        fact = gaap.get(tag)
        if fact:
            raw.extend(fact.get("units", {}).get(unit, []))
    if not raw:
        return {}

    by_period = {}
    for u in raw:
        if u.get("form") not in ("10-Q", "10-K"):
            continue
        start, end, val = u.get("start"), u.get("end"), u.get("val")
        if not (start and end and val is not None):
            continue
        key = (start, end)
        filed = u.get("filed") or ""
        prev = by_period.get(key)
        if prev is None or filed >= prev[1]:
            by_period[key] = (val, filed)

    groups = {}
    for (start, end), (val, _filed) in by_period.items():
        groups.setdefault(start, []).append((end, val))

    def days_between(start, end):
        try:
            y1, m1, d1 = (int(x) for x in start.split("-"))
            y2, m2, d2 = (int(x) for x in end.split("-"))
            return (datetime(y2, m2, d2) - datetime(y1, m1, d1)).days
        except Exception:
            return None

    out = {}
    for start, entries in groups.items():
        entries.sort(key=lambda x: x[0])
        prev_val = None
        for end, cum_val in entries:
            if prev_val is None:
                days = days_between(start, end)
                if days is not None and 80 <= days <= 100:
                    q_val = cum_val
                else:
                    prev_val = cum_val
                    continue
            else:
                q_val = cum_val - prev_val
            y, m = int(end[:4]), int(end[5:7])
            q = (m - 1) // 3 + 1
            out[f"{str(y)[2:]}Q{q}"] = round(q_val, 0)
            prev_val = cum_val
    return out


def build(query, market="us"):
    cik, ticker, title = resolve_ticker(query)
    if not cik:
        raise RuntimeError(f"'{query}' 종목을 SEC EDGAR에서 찾지 못했습니다.")
    facts = fetch_companyfacts(cik)
    gaap = facts.get("facts", {}).get("us-gaap", {})
    dei = facts.get("facts", {}).get("dei", {})

    this_year = datetime.now().year
    year_candidates = list(range(this_year - 6, this_year))

    revenue_raw = [_frame_val_multi(gaap, TAG_REVENUE, f"CY{y}") for y in year_candidates]
    valid_idx = [i for i, v in enumerate(revenue_raw) if v is not None]
    if not valid_idx:
        raise RuntimeError(f"'{title}'({ticker})의 연간 매출 데이터를 EDGAR에서 찾지 못했습니다.")
    years = [year_candidates[i] for i in valid_idx][-5:]

    def series(tags, instant=False, unit="USD", musd=True):
        out = []
        for y in years:
            frame = f"CY{y}Q4I" if instant else f"CY{y}"
            v = _frame_val_multi(gaap, tags, frame, unit)
            out.append(_to_musd(v) if (musd and unit == "USD") else v)
        return out

    revenue = series(TAG_REVENUE)
    op = series(TAG_OP)
    ni = series(TAG_NI)
    equity = series(TAG_EQUITY, instant=True)
    liab = series(TAG_LIAB, instant=True)
    assets = series(TAG_ASSETS, instant=True)
    # Liabilities 태그 없으면 자산-자본으로 역산
    debt = []
    for i in range(len(years)):
        if liab[i] is not None:
            debt.append(liab[i])
        elif assets[i] is not None and equity[i] is not None:
            debt.append(round(assets[i] - equity[i], 1))
        else:
            debt.append(None)

    ocf = series(TAG_OCF)
    # ICF·CFF — 분기 확장 때 추가된 TAG_ICF/TAG_CFF 재사용. 투자활동은 정상적으로
    # 음수(설비·지분 취득)인 경우가 많으므로 abs() 하지 않는다 — 부호 자체가
    # 순유입/유출을 나타내는 의미 정보이기 때문.
    icf = series(TAG_ICF)
    fin_cf = series(TAG_CFF)
    fx_effect = series(TAG_FX)  # 부호 그대로 — abs() 금지(환산 손익 방향 정보)
    capex_raw = series(TAG_CAPEX)
    capex = [abs(x) if x is not None else None for x in capex_raw]
    fcf = [round(o - c, 1) if (o is not None and c is not None) else None
           for o, c in zip(ocf, capex)]
    da = series(TAG_DA)
    cash_end = series(TAG_CASH, instant=True)
    dps = series(TAG_DPS, unit="USD/shares", musd=False)
    buyback = [abs(x) if x is not None else None for x in series(TAG_BUYBACK)]
    # 자사주 수량: 전통방식(TreasuryStockShares*)이 없으면 매입즉시소각 방식
    # (StockRepurchasedAndRetiredDuringPeriodShares)으로 자동 폴백(태그 우선순위는
    # TAG_TREASURY_* 정의 참고) — 후자인 회사는 보유잔고가 원래 없는 게 정상이라
    # treasury_shares는 계속 None으로 남는다(지어내지 않음).
    acquired_qty = [abs(x) if x is not None else None
                    for x in series(TAG_TREASURY_ACQUIRED, unit="shares", musd=False)]
    retired_qty = [abs(x) if x is not None else None
                   for x in series(TAG_TREASURY_RETIRED, unit="shares", musd=False)]
    treasury_shares = series(TAG_TREASURY_HELD, instant=True, unit="shares", musd=False)

    def ratio(a, b, mul=100):
        return [round(x / y * mul, 1) if (x is not None and y not in (None, 0)) else None
                for x, y in zip(a, b)]

    def yoy(vals):
        out = [None]
        for i in range(1, len(vals)):
            a, b = vals[i], vals[i - 1]
            out.append(round((a - b) / b * 100, 1) if (a is not None and b) else None)
        return out

    # 분기 (CY{y}Q{n} = 3개월; Q4는 직접 frame 우선, 없으면 연간-Q1~3 역산)
    q_labels, q_rev, q_op, q_ni, q_ocf, q_capex, q_fcf, q_cash, q_icf, q_fincf = _quarterly(gaap, this_year)

    # 주식수(dei) — 최신 시점값
    shares = _latest_shares(dei, gaap)
    price = _fetch_price(ticker)
    market_cap = round(price * shares) if (price and shares) else None  # USD
    market_cap_musd = _to_musd(market_cap)

    # 밸류에이션
    per = pbr = psr = None
    if market_cap and ni and ni[-1]:
        per = round(market_cap / (ni[-1] * 1e6), 2)
    if market_cap and equity and equity[-1]:
        pbr = round(market_cap / (equity[-1] * 1e6), 2)
    if market_cap and revenue and revenue[-1]:
        psr = round(market_cap / (revenue[-1] * 1e6), 2)
    fcf_yield = None
    if market_cap and fcf and fcf[-1] is not None:
        fcf_yield = round(fcf[-1] * 1e6 / market_cap * 100, 2)
    div_yield = None
    if price and dps and dps[-1]:
        div_yield = round(dps[-1] / price * 100, 2)

    revenue_growth = yoy(revenue)
    total_return_pct = [None] * len(years)
    latest_return = None
    if market_cap and (dps and dps[-1] and shares or (buyback and buyback[-1])):
        div_amt = (dps[-1] * shares) if (dps and dps[-1] and shares) else 0
        buy_amt = (buyback[-1] * 1e6) if (buyback and buyback[-1]) else 0
        if div_amt or buy_amt:
            latest_return = round((div_amt + buy_amt) / market_cap * 100, 2)
            total_return_pct[-1] = latest_return

    # Rule of 40은 연간(FY) 기준이 아니라 "최근 발표 분기"의 전년동기대비(YoY)
    # 매출성장률 + 최근 분기 FCF마진으로 계산한다 — 국내 finance_dart.py의 동일
    # 수정과 같은 이유(실사고: 팔란티어 실적발표 직후 연간기준 값은 방금 나온
    # 분기가 반영 안 돼 실제 모멘텀을 놓침, 분기 YoY로 바꾸니 사용자 제시값
    # 155와 정확히 일치).
    # 기준 분기를 [-1](최신)에 고정하지 않고 compute_rule_of_40(finance_dart.py,
    # 국내와 공용)이 뒤에서부터 "매출·FCF·1년전매출이 모두 있는" 가장 최근
    # 분기로 슬라이딩한다 — 실사고(코카콜라 KO 26Q1: 매출은 공시됐지만 FCF가
    # 아직 현금흐름표 미공시로 None)는 그 함수 docstring 참고.
    rule_of_40 = compute_rule_of_40(q_rev, q_fcf)

    # 은행·보험·지주 등 금융업 제외 — 국내 finance_dart._assemble_kr의 동일 조치와
    # 같은 이유(자세한 배경은 _is_financial_sector_us docstring 참고). BRK-B(SIC
    # 6331, 보험지주)처럼 값이 이미 다른 이유로 None인 경우에도, "왜 없는지"를
    # 명확히 하기 위해 금융업이면 note는 항상 채운다.
    is_financial = _is_financial_sector_us(cik)
    rule_of_40_note = None
    if is_financial:
        rule_of_40 = None
        rule_of_40_note = ("은행·보험·지주 등 금융업은 예금·대출·보험부채 변동이 "
                            "영업활동현금흐름으로 분류되는 업종 특성상 Rule of 40 "
                            "산정이 부적합해 제공하지 않습니다.")

    score = _score_card(
        roe=ratio(ni, equity)[-1] if ni and equity else None,
        rev_growth=revenue_growth[-1] if revenue_growth else None,
        debt_ratio=ratio(debt, equity)[-1] if debt and equity else None,
        fcf_yield=fcf_yield, total_return=latest_return,
        rule_of_40=rule_of_40,
        rule_of_40_note=rule_of_40_note,
    )

    # 연도별 발행주식수 — treasury.total_shares와 배당총액 계산에서 공유(중복 호출 방지).
    shares_by_year = _shares_by_year(gaap, years)
    total_issued = _issued_shares_by_year(gaap, years)
    # 배당총액(cash_total)·배당성향(payout)은 예전엔 '연도별 DPS × 현재(최신) 발행주식수'
    # 단일 스칼라를 전 연도에 곱해 과거 주식수 변동(자사주 매입 누적 등)을 반영하지
    # 못했다(위 _shares_by_year의 KO 63.6% 과대표시와 같은 '한 값을 전 연도에 브로드캐스트'
    # 오류 계열). 이제 연도별 실제 주식수(shares_by_year)를 우선 쓰고, 그 해 값이
    # 없을 때만(예: Issued/자사주 태그 모두 부재) 기존처럼 현재 주식수로 폴백해
    # 기존에 표시되던 값을 잃지 않는다.
    div_cash_total_raw = [
        (d * sy / 1e6 if (d and sy) else (d * shares / 1e6 if (d and shares) else None))
        for d, sy in zip(dps, shares_by_year)
    ]

    return {
        "filled": True,
        "money_unit": MONEY_UNIT,
        "company": {
            "name": title, "ticker": ticker, "market": "US",
            "price": price, "market_cap": f"{market_cap_musd:,.0f} 백만 USD" if market_cap_musd else None,
            "currency": "USD", "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        },
        "years": [str(y) for y in years],
        "quarters": q_labels,
        "annual": {
            "revenue": revenue, "operating_income": op, "net_income": ni,
            "equity": equity, "debt": debt,
            "op_margin": ratio(op, revenue), "net_margin": ratio(ni, revenue),
            "roe": ratio(ni, equity), "debt_ratio": ratio(debt, equity),
            "revenue_growth": revenue_growth,
        },
        "cashflow": {"ocf": ocf, "capex": capex, "fcf": fcf, "icf": icf, "fin_cf": fin_cf,
                     "fx_effect": fx_effect,
                     "da": da, "cash_end": cash_end},
        "quarterly": {"revenue": q_rev, "operating_income": q_op, "net_income": q_ni,
                      "op_margin": ratio(q_op, q_rev)},
        "quarterly_cashflow": {"ocf": q_ocf, "capex": q_capex, "fcf": q_fcf, "cash_end": q_cash,
                              "icf": q_icf, "fin_cf": q_fincf},
        "dividends": {"dps": dps, "payout": ratio(div_cash_total_raw, ni),
                      "cash_total": [(round(v, 1) if v is not None else None) for v in div_cash_total_raw]},
        "treasury": {"total_issued": total_issued, "total_shares": shares_by_year,
                     "treasury_shares": treasury_shares, "buyback_amt": buyback,
                     "retired_qty": retired_qty, "acquired_qty": acquired_qty,
                     "disposed_qty": [None] * len(years), "total_return_pct": total_return_pct},
        "valuation": {"per": per, "pbr": pbr, "psr": psr, "ev_ebitda": None,
                      "dividend_yield": div_yield, "fcf_yield": fcf_yield,
                      "upside": None, "sector_per": None, "target_price": None},
        "score": score,
        "price_series": {"labels": [], "values": []},
        "sources": [
            f"SEC EDGAR companyfacts (CIK {cik}, {ticker}) — XBRL 법정공시",
            "현재가: Yahoo Finance. 시가총액=현재가×발행주식수(dei)",
            "배당총액·배당성향은 연도별 DPS×해당 연도 발행주식수(연도별 값 없으면 현재 발행주식수로 폴백)",
            "감가상각비(D&A) 등 일부 항목은 공시 태그 유무에 따라 공란일 수 있음",
            "자사주 매입/소각 수량은 회사에 따라 '매입 후 보유' 또는 '매입 즉시 소각' 방식 태그로 자동 폴백해 취득 — 즉시소각 방식(예: 애플)은 보유잔고(treasury_shares)가 구조적으로 없어 정직하게 공란",
            "총주주환원율은 과거 연도 시가총액 데이터 없어 최근연도만 계산",
        ],
        "note": None,
    }


def _quarterly(gaap, this_year, n=12):
    """최근 n분기(기본 12, 국내 DART 경로와 동일) 매출·영업이익·현금흐름.

    국내와 동일하게 실데이터가 있는 최신 분기를 기준(anchor)으로 캘린더상 연속
    n개 칸을 확정하고, 공시 자체가 없는 분기는 정직하게 None으로 남긴다 —
    실데이터 개수만큼만 칸을 만들지 않는다(그렇게 하면 국내 12칸 고정 템플릿과
    분기 수가 달라져 표·차트가 어긋난다).

    SEC frames는 매출·영업이익·OCF·CapEx 대부분 4개 분기 중 3개는 discrete
    duration frame(CY{y}Q{n})을 직접 제공하는데, **어느 분기가 비는지는 회사의
    회계연도 마감월에 따라 다르다** — 예를 들어 9월 결산인 애플은 회계상 4분기
    (7~9월, 달력 기준 3분기)가 연간보고서(10-K)에만 포함되고 별도의 '3개월
    실적'으로 공시되지 않아 SEC에 discrete frame 자체가 없다(달력 4분기가
    비는 12월 결산 회사와는 정반대 위치). 그래서 '4분기 중 특정 위치'로
    고정하지 않고, 4개 중 정확히 하나만 비어 있고 연간 합계를 알 때 나머지
    3개에서 역산하도록 일반화한다."""
    def q_direct(tags, y, q):
        return _frame_val_multi(gaap, tags, f"CY{y}Q{q}")

    def annual_of(tags, y):
        return _frame_val_multi(gaap, tags, f"CY{y}")

    def instant_of(tags, y, q):
        return _frame_val_multi(gaap, tags, f"CY{y}Q{q}I")

    def complete_quarters(tags, y):
        vals = [q_direct(tags, y, q) for q in (1, 2, 3, 4)]
        missing = [i for i, v in enumerate(vals) if v is None]
        if len(missing) == 1:
            ann = annual_of(tags, y)
            known = [v for v in vals if v is not None]
            if ann is not None:
                vals[missing[0]] = round(ann - sum(known), 0)
        return vals

    # OCF·CapEx는 frame이 성기므로(회계연도가 12월이 아닌 회사는 대부분 비어있음)
    # 원본 누적치 분해(raw fact 기반)로 우선 채운다 — 매출·영업이익은 frame
    # 커버리지가 넓어 기존 방식(단일공백 역산)으로 충분하므로 그대로 둔다.
    ocf_by_label = _decompose_cumulative(gaap, TAG_OCF)
    capex_by_label = _decompose_cumulative(gaap, TAG_CAPEX)
    icf_by_label = _decompose_cumulative(gaap, TAG_ICF)
    fincf_by_label = _decompose_cumulative(gaap, TAG_CFF)

    combined = {}
    for y in range(this_year - 4, this_year + 1):
        rev4 = complete_quarters(TAG_REVENUE, y)
        op4 = complete_quarters(TAG_OP, y)
        ni4 = complete_quarters(TAG_NI, y)

        for i, q in enumerate((1, 2, 3, 4)):
            lbl = f"{str(y)[2:]}Q{q}"
            capex_raw = capex_by_label.get(lbl)
            capex_v = abs(capex_raw) if capex_raw is not None else None
            ocf_v = ocf_by_label.get(lbl)
            icf_v = icf_by_label.get(lbl)
            fincf_v = fincf_by_label.get(lbl)
            fcf_v = round(ocf_v - capex_v, 1) if (ocf_v is not None and capex_v is not None) else None
            cash_v = instant_of(TAG_CASH, y, q)
            combined[lbl] = {
                "revenue": _to_musd(rev4[i]), "op": _to_musd(op4[i]),
                "ni": _to_musd(ni4[i]),
                "ocf": _to_musd(ocf_v), "capex": _to_musd(capex_v),
                "icf": _to_musd(icf_v), "fin_cf": _to_musd(fincf_v),
                "fcf": _to_musd(fcf_v), "cash_end": _to_musd(cash_v),
            }

    def sort_key(lbl):
        return (int("20" + lbl[:2]), int(lbl[3]))

    available = sorted(
        [l for l in combined
         if combined[l].get("revenue") is not None or combined[l].get("op") is not None],
        key=sort_key,
    )

    labels = []
    if available:
        ay, aq = int("20" + available[-1][:2]), int(available[-1][3])
        y, q = ay, aq
        for _ in range(n):
            labels.append(f"{str(y)[2:]}Q{q}")
            q -= 1
            if q == 0:
                q, y = 4, y - 1
        labels.reverse()

    return (
        labels,
        [combined.get(l, {}).get("revenue") for l in labels],
        [combined.get(l, {}).get("op") for l in labels],
        [combined.get(l, {}).get("ni") for l in labels],
        [combined.get(l, {}).get("ocf") for l in labels],
        [combined.get(l, {}).get("capex") for l in labels],
        [combined.get(l, {}).get("fcf") for l in labels],
        [combined.get(l, {}).get("cash_end") for l in labels],
        [combined.get(l, {}).get("icf") for l in labels],
        [combined.get(l, {}).get("fin_cf") for l in labels],
    )


_SHARES_STALE_DAYS = 730  # 이 일수보다 오래된 주식수 보고는 시총 계산에 쓰지 않는다(아래 사유)


def _newest_shares_entry(fact):
    """해당 fact(units.shares)에서 end일자가 가장 최근인 (end, val) 하나만 뽑는다."""
    latest = None
    for u in fact.get("units", {}).get("shares", []):
        end = u.get("end", "")
        if latest is None or end > latest[0]:
            latest = (end, u.get("val"))
    return latest


def _is_stale(end_str):
    """end일자가 오늘로부터 _SHARES_STALE_DAYS(730일)보다 오래됐으면 True."""
    try:
        y, m, d = (int(x) for x in end_str.split("-"))
    except Exception:
        return True  # 날짜 파싱 자체가 안 되면 신뢰할 수 없으므로 stale 취급
    return (datetime.now() - datetime(y, m, d)).days > _SHARES_STALE_DAYS


def _latest_shares(dei, gaap=None):
    """현재 발행주식수(시가총액 계산용) — dei:EntityCommonStockSharesOutstanding이
    1순위. 실사고(팔란티어, 2026-08-05): 이 회사는 dei 태그 자체에
    EntityCommonStockSharesOutstanding이 아예 없고(EntityPublicFloat만 존재)
    us-gaap 쪽에는 정상적으로 있었다 — dei 태그 부재 시 shares가 통째로 None이
    되면서 market_cap이 None이 되고, 그 여파로 PER·PBR·PSR·FCF Yield 등
    밸류에이션 항목 전체가 표시 안 되는 사고로 이어짐. us-gaap:
    CommonStockSharesOutstanding(연간표에서 이미 쓰는 태그, 없으면 Issued)의
    가장 최근 보고분으로 폴백한다.

    실사고 2(버크셔 해서웨이 BRK-B, 2026-08-06): dei 태그가 있긴 한데 그
    안의 최신값 자체가 2011-04-29에 멈춰 있었다(941,481주 — 이건 15년 전
    Class A 주식수다). 게다가 이 회사는 us-gaap 폴백 태그
    (CommonStockSharesOutstanding·CommonStockSharesIssued)가 아예 존재하지
    않아 다음 폴백으로도 못 넘어갔다. 그 결과
    market_cap = 518.85(현재 Class B 주가) × 941,481(2011년 Class A
    주식수) = 약 4.9억 달러로 계산됐는데, 버크셔의 실제 시가총액은 약 1조
    달러다 — PER 0.01, PBR 0.0 같은 눈에 띄게 말이 안 되는 숫자가 마치
    정상 수치처럼 화면에 표시됐다. "가장 최신 end 날짜"만 보고 그 값의
    신선도(며칠 전 데이터인지)는 전혀 검증하지 않은 게 원인이다.

    그래서 각 소스(dei → us-gaap CommonStockSharesOutstanding → ...Issued)
    마다 최신 항목을 하나 뽑은 뒤 end일자가 오늘로부터 730일(약 2년)보다
    오래됐으면 그 소스를 버리고 다음 소스로 넘어간다. 모든 소스가 없거나
    전부 stale이면 None을 반환한다 — 이러면 market_cap도 None이 되어
    밸류에이션 타일이 "—"로 빈 채 표시된다. 이 프로젝트의 원칙은 "지어내지
    않는다"이고, 정직한 공란이 자신있게 틀린 숫자보다 항상 낫다 —
    Class A 주식수×Class A 주가 + Class B 주식수×Class B 주가 같은 정교한
    복원도 시도하지 않는다(그 데이터도 신뢰할 수 없으므로 추측이 될 뿐,
    같은 원칙 위반)."""
    fact = dei.get("EntityCommonStockSharesOutstanding")
    if fact:
        latest = _newest_shares_entry(fact)
        if latest and latest[1] is not None and not _is_stale(latest[0]):
            return latest[1]
    if gaap:
        for tag in ("CommonStockSharesOutstanding", "CommonStockSharesIssued"):
            gfact = gaap.get(tag)
            if not gfact:
                continue
            latest = _newest_shares_entry(gfact)
            if latest and latest[1] is not None and not _is_stale(latest[0]):
                return latest[1]
    return None


def _year_own_10k_value(gaap, tag, year):
    """해당 연도 자신의 10-K(FY)가 보고한 원본값만 채택 — 이후 주식분할 등으로
    비교연도 컬럼이 재작성된 값(예: 3-for-1 분할 후 과거 연도가 소급 조정된
    수치)은 쓰지 않는다. 국내 fetch_annual의 '당기값(thstrm) 직접취득, 비교연도
    재작성 회피' 원칙과 동일."""
    fact = gaap.get(tag)
    if not fact:
        return None
    best = None
    for u in fact.get("units", {}).get("shares", []):
        # fy/fp는 '그 값이 속한 기간'이 아니라 '어느 10-K 제출건에서 나왔는지'만
        # 표시한다 — 10-K는 당해년도와 비교연도(직전년도) 재무상태표를 나란히
        # 싣는데, 그 비교연도 컬럼도 같은 fy/fp/form 메타데이터를 갖는다(실사고:
        # 테슬라 FY2021 10-K에 2021-12-30분과 비교용 2020-12-31분이 함께 있고
        # 둘 다 fy=2021·filed일자도 동일해 이 조건만으로는 구분이 안 됨).
        # end 날짜가 실제로 해당 연도에 속하는지까지 반드시 함께 확인해야 한다.
        end = u.get("end", "")
        if (u.get("fy") == year and u.get("fp") == "FY"
                and str(u.get("form", "")).startswith("10-K") and end.startswith(str(year))):
            filed = u.get("filed") or ""
            if best is None or filed > best[0]:
                best = (filed, u.get("val"))
    return best[1] if best else None


def _shares_by_year(gaap, years):
    """연도별 발행주식수 — 예전엔 dei의 '최신 1개 값'을 5개년 전부에 그대로
    반복해(실사고: 테슬라가 2021~2025 전부 동일값으로 표시) 실제 증가 추이가
    안 보였다. CommonStockSharesOutstanding(없으면 Issued로 폴백)을 연도별로
    그 해 10-K 원본에서 각각 취득한다.

    Issued 폴백 시에는 자사주(treasury)를 반드시 빼야 한다 — 실사고(검증됨):
    코카콜라(KO)는 CommonStockSharesOutstanding 태그가 없어 Issued
    7,040,000,000주를 그대로 '유통주식수'로 표시했는데, 실제 유통주식수는
    Issued에서 자사주 2,738,000,000주를 뺀 4,302,000,000주다(dei
    EntityCommonStockSharesOutstanding=4,302,482,418과 일치). Issued는
    자사주(매입 후 보유 중인 주식)를 포함하므로 유통주식수가 아니다 —
    63.6% 과대표시로 이어졌다. 회사가 연혁 중간에 자사주 태그를 바꾸는
    사례가 있어(코카콜라는 2021~2022년 TreasuryStockShares, 이후
    TreasuryStockCommonShares) 태그를 연도마다 각각 시도해야 하며, 전체
    기간에 대해 태그 하나를 고정 선택하면 안 된다."""
    out = []
    for y in years:
        v = _year_own_10k_value(gaap, "CommonStockSharesOutstanding", y)
        if v is None:
            issued = _year_own_10k_value(gaap, "CommonStockSharesIssued", y)
            if issued is not None:
                treasury = _year_own_10k_value(gaap, "TreasuryStockCommonShares", y)
                if treasury is None:
                    treasury = _year_own_10k_value(gaap, "TreasuryStockShares", y)
                if treasury is not None:
                    v = issued - treasury
                else:
                    # 자사주 태그 자체가 없는 회사는 일반적으로 자사주를 보유하지
                    # 않는 경우이므로(즉시소각 방식 등) Issued == Outstanding으로
                    # 간주해 그대로 사용한다 — 지어내지 않되, 없는 값을 억지로
                    # None 처리해 데이터를 잃지도 않는다.
                    v = issued
        out.append(v)
    return out


def _issued_shares_by_year(gaap, years):
    """연도별 총주식수(발행주식총수, 자기주식 포함) — 국내 istc_totqy와 대칭되는
    개념. CommonStockSharesIssued를 그 해 10-K 원본에서 직접 취득하고, 태그
    자체가 없는 회사는 Outstanding으로 대체한다(그런 회사는 보통 자사주가 없어
    발행=유통이 사실상 같음)."""
    out = []
    for y in years:
        v = _year_own_10k_value(gaap, "CommonStockSharesIssued", y)
        if v is None:
            v = _year_own_10k_value(gaap, "CommonStockSharesOutstanding", y)
        out.append(v)
    return out


def _fetch_price(ticker):
    """Yahoo Finance chart API에서 미국 종목 현재가. 키 불필요."""
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1d",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        j = r.json()
        meta = j["chart"]["result"][0]["meta"]
        return meta.get("regularMarketPrice") or meta.get("previousClose")
    except Exception:
        return None


if __name__ == "__main__":
    import sys
    print(json.dumps(build(sys.argv[1]), ensure_ascii=False, indent=2))
