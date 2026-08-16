"""국내 상장기업 재무 데이터 — DART OpenAPI 직접 취득 (LLM 미사용).

무료 키(opendart.fss.or.kr)를 DART_API_KEY 환경변수에서 읽고, 없으면
설정 파일(paths.env_file())의 같은 키에서 읽는다. 값 지어냄 불가능 —
법정 공시 수치를 그대로 매핑.

취득: 회사명/6자리코드 → corp_code(CORPCODE.xml 캐시) →
      fnlttSinglAcntAll(연결/별도, 사업보고서=11011) 5개년 → 손익/재무상태/현금흐름 →
      alotMatter(배당) → tesstkAcqsDspsSttus(자사주) → stockTotqySttus(총주식수) →
      분기: Naver(신뢰) + DART 분기보고서(관례 자동판별로 보완, 최대 12분기) →
      Naver에서 현재가·PER·PBR·컨센서스목표가 → 밸류에이션·투자스코어 계산.
"""
import io
import json
import os
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import paths

# 경로는 환경변수(FINLENS_DATA_DIR 등)로 오버라이드 가능 — paths.py 참고.
BASE = paths.data_dir()
CORP_CACHE = BASE / "corpcode.xml"
LISTED_INDEX_CACHE = BASE / "listed_corps.json"
KIND_CACHE = BASE / "kind_listed.json"
ENV_FILE = paths.env_file()
DART = "https://opendart.fss.or.kr/api"
KIND_URL = "http://kind.krx.co.kr/corpgeneral/corpList.do"

# 매출/영업이익/현금흐름 등 계산·추출 로직을 고치면 반드시 이 값을 올릴 것.
# finance_cache는 (period_key, calc_version)이 둘 다 같아야 재사용되므로,
# 버전을 올리면 기존 캐시가 자동으로 stale 처리되어 다음 분석 요청 시
# 새 로직이 실제로 실행된다(수동 캐시삭제 없이도 픽스가 확실히 반영됨).
CALC_VERSION = 18  # v18: is_financial_sector_kr의 induty_code="64992" 오탐 수정.
# 64992("기타 금융업")는 DART가 지주회사 전반에 뭉뚱그려 붙이는 코드라 금융지주
# (신한/메리츠/KB/하나/우리)와 일반 산업지주(롯데지주/SK/CJ/HD현대)를 코드만으론
# 구분 못해, v17 배포 직후 롯데지주 등 비금융 지주사까지 Rule of 40이 부당하게
# 숨겨졌다(실사고). 64992일 때만 등록명칭에 "금융" 포함 여부로 재판정하도록 보완 —
# 과거 캐시(v17)에 잘못 None 처리된 값이 남아있으면 안 되므로 버전업 필요.
# v17: 은행·보험·지주 등 금융업은 예금/대출/보험부채 변동이 영업활동
# 현금흐름으로 잡혀 분기 FCF 부호가 요동치므로(실사고: 신한지주 분기 FCF가
# -50,338 → +134,084 로 롤러코스터) Rule of 40(매출성장률+FCF마진)이 그 노이즈를
# 그대로 반영해 의미 없는 숫자가 된다(신한지주 127.51 등). is_financial_sector_kr/
# _is_financial_sector_us로 금융업을 판정해 해당 업종은 rule_of_40=None +
# rule_of_40_note로 이유를 명시하도록 바꿨다 — 과거 계산값이 캐시에 남아있으면
# 안 되므로 버전업 필요.
# v16: BRK-B 주식수 stale(2011년 dei, us-gaap 폴백태그 부재)로 PER 0.01 표시된 실사고 →
# 730일 초과 stale 주식수는 폐기(공란이 정답) + Rule of 40 앵커를 [-1] 고정에서
# "매출·FCF·1년전매출이 모두 있는 최신 분기"로 슬라이딩(코카콜라 26Q1 FCF 미공시로
# rule_of_40이 통째로 None 됐던 실사고 수정, compute_rule_of_40 국내외 공용화)
# (DART가 "보통주"/"보통주식"을 회사·연도별로 뒤섞어 반환해 NAVER 2022~2025,
# 삼성전자 2021~2023 자사주 데이터가 누락됐던 실사고 수정) + fetch_dividends/
# fetch_treasury/fetch_shares 연도 탐색 시도 예산 확대(years+2 → years+5) — 캐시 무효화 필요
# v12: 공공데이터포털(금융위원회_주식시세정보) 경로 추가 — DATA_GO_KR_KEY가 있으면
# 현재가·시가총액을 Naver 대신 이 공식 API로 받고 PER·PBR은 시가총액/DART 순이익·
# 자본총계로 자체계산한다(값이 달라질 수 있으므로 캐시 무효화 필요). 키가 없으면
# 기존 Naver 경로 그대로라 이 버전업의 실질 영향은 없지만, calc_version 규칙상
# 로직이 바뀌면 반드시 올려야 한다.


def _load_key():
    key = os.environ.get("DART_API_KEY")
    if key:
        return key.strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("DART_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _load_data_go_kr_key():
    """DATA_GO_KR_KEY(공공데이터포털 발급키) — _load_key()와 완전히 같은 패턴
    (프로세스 환경변수 우선 → 없으면 .env 파일 직접 파싱)이고, google_oauth.py의
    _load_env_var()도 동일한 패턴을 쓴다: webui.service는 ProtectHome=read-only라
    이 파일에 쓸 수는 없지만 읽기는 가능하기 때문. 환경변수를 파일보다 먼저 보는
    이유는 테스트/시뮬레이션 시 .env를 건드리지 않고도 키를 주입해 검증할 수
    있게 하기 위함(이번 작업의 검증 절차 3번이 바로 이 경로를 쓴다)."""
    key = os.environ.get("DATA_GO_KR_KEY")
    if key:
        return key.strip()
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("DATA_GO_KR_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def official_price_enabled() -> bool:
    """DATA_GO_KR_KEY가 .env(또는 환경변수)에 있을 때만 공공데이터포털
    (금융위원회_주식시세정보) 경로를 켠다. 키가 아직 없는 launch 시점에는
    반드시 지금과 완전히 동일하게(Naver 경로) 동작해야 한다 — Naver 시세를
    공개 서비스에서 재배포하는 것은 ToS 위반 소지가 있어 이번 작업의 목적이지만,
    사용자가 아직 공식 키를 발급받지 않았으므로 서비스가 오늘 절대 깨지면 안
    된다는 요구사항 때문. google_oauth.google_enabled()와 동일한 게이팅 패턴."""
    return bool(_load_data_go_kr_key())


def _ensure_corpcode(key):
    """CORPCODE.xml 을 하루 1회 캐시.

    webui.service(자동완성 검색 등)는 ProtectHome=read-only 샌드박스라 이 파일에
    쓸 수 없다 — 갱신은 finance-worker.service(쓰기 가능)가 담당하고, 여기서는
    쓰기 실패를 조용히 넘겨 기존 캐시(다소 오래됐을 수 있음)를 계속 쓴다."""
    if CORP_CACHE.exists() and (time.time() - CORP_CACHE.stat().st_mtime) < 86400:
        return
    try:
        r = requests.get(f"{DART}/corpCode.xml", params={"crtfc_key": key}, timeout=30)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        with z.open(z.namelist()[0]) as f:
            CORP_CACHE.write_bytes(f.read())
    except (OSError, PermissionError):
        if not CORP_CACHE.exists():
            raise


def _ensure_kind_listed():
    """KRX KIND 상장법인목록(코스피+코스닥, 현재 거래 가능한 법인만)을 하루 1회 캐시.

    DART corpCode.xml에는 상장폐지·완전자회사 편입 등으로 실제로는 더 이상
    거래되지 않는 종목코드(예: 신한은행 000010)나, 선박투자회사·부동산투자회사·
    기업인수목적회사(스팩) 등 펀드성 법인이 옛 등록 상태로 계속 남아 검색을
    오염시킨다. KIND는 '현재' 코스피/코스닥 상장 법인만 반환하므로(ETF·ETN 등은
    법인이 아니라 애초에 이 목록에 없음) 이 목록과 교집합을 취해 실제 조회
    가능한 회사만 남긴다. 실패해도 조용히 넘겨 상위 호출부가 무필터로 폴백하게 한다."""
    if KIND_CACHE.exists() and (time.time() - KIND_CACHE.stat().st_mtime) < 86400:
        return
    r = requests.get(KIND_URL, params={"method": "download", "searchType": "13"},
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    html = r.content.decode("euc-kr", errors="replace")
    codes = {}
    for row in re.finditer(r"<tr>(.*?)</tr>", html, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row.group(1), re.S)
        if len(cells) < 3:
            continue
        market = re.sub(r"<[^>]*>", "", cells[1]).strip()
        code = re.sub(r"<[^>]*>", "", cells[2]).strip()
        if market in ("유가", "코스닥") and re.fullmatch(r"\d{6}", code):
            codes[code] = market
    if not codes:
        return  # 파싱 실패로 빈 결과면 캐시 갱신하지 않고 기존 유지
    try:
        KIND_CACHE.write_text(json.dumps(codes, ensure_ascii=False))
    except (OSError, PermissionError):
        pass


_KIND_LISTED = {"mtime": None, "codes": {}}


def _load_kind_listed_codes():
    try:
        _ensure_kind_listed()
        if KIND_CACHE.exists():
            mtime = KIND_CACHE.stat().st_mtime
            if _KIND_LISTED["mtime"] != mtime:
                _KIND_LISTED["codes"] = json.loads(KIND_CACHE.read_text())
                _KIND_LISTED["mtime"] = mtime
            return _KIND_LISTED["codes"]
    except Exception:
        pass
    return {}


def _rebuild_listed_index(key):
    """corpCode.xml(전체 DART 등록 ~10만+건, 30MB+)에서 상장사만 추출해 경량 JSON으로 저장.

    ET.parse()는 전체 XML을 DOM으로 메모리에 올려 30MB 파일이 300MB+까지 부풀고,
    그 메모리가 이후에도 OS로 반환되지 않는다(webui.service의 512MB 캡을 첫 검색
    한 번으로 소진시켜 서비스가 멈추는 실사고 발생). iterparse로 스트리밍 처리하고
    처리한 요소를 즉시 clear()해 메모리를 O(1)로 유지한다.

    KIND 상장법인목록과 교차검증해 상장폐지·펀드성 종목코드는 제외한다(KIND 조회
    실패 시에는 필터 없이 진행 — 검색 기능 자체가 죽는 것보다 안전)."""
    _ensure_corpcode(key)
    kind_codes = _load_kind_listed_codes()
    items = []
    for _, el in ET.iterparse(str(CORP_CACHE), events=("end",)):
        if el.tag != "list":
            continue
        stock_code = (el.findtext("stock_code") or "").strip()
        if stock_code and (not kind_codes or stock_code in kind_codes):
            items.append({
                "corp_code": (el.findtext("corp_code") or "").strip(),
                "name": (el.findtext("corp_name") or "").strip(),
                "eng_name": (el.findtext("corp_eng_name") or "").strip(),
                "code": stock_code,
            })
        el.clear()
    try:
        LISTED_INDEX_CACHE.write_text(json.dumps(items, ensure_ascii=False))
    except (OSError, PermissionError):
        pass  # webui.service(read-only)에서는 저장 생략 — 이번 요청 결과만 반환
    return items


_LISTED_INDEX = {"mtime": None, "items": []}


def _load_listed_index(key):
    """상장사 경량 인덱스(corp_code/name/eng_name/code)를 로드.
    JSON 캐시 파일이 있으면 그것만 읽고(수백 KB, 순식간), 없거나 못 읽으면
    그때만 iterparse로 재구성한다. 원본 30MB XML은 정상 경로에서 아예 건드리지 않는다."""
    try:
        if LISTED_INDEX_CACHE.exists():
            mtime = LISTED_INDEX_CACHE.stat().st_mtime
            if _LISTED_INDEX["mtime"] != mtime:
                _LISTED_INDEX["items"] = json.loads(LISTED_INDEX_CACHE.read_text())
                _LISTED_INDEX["mtime"] = mtime
            return _LISTED_INDEX["items"]
    except Exception:
        pass
    return _rebuild_listed_index(key)


def refresh_listed_index_if_stale(key):
    """상장사 인덱스가 24시간 넘게 지났으면 강제 재구성한다(호출부: finance-worker).

    _load_listed_index()는 파일이 있으면 나이를 따지지 않고 그대로 쓰는 '읽기 전용
    고속 경로'라 신규 상장/상장폐지가 최대 무기한 반영되지 않는 문제가 있었다
    (실사고: 2026-07-12에 만들어진 인덱스가 07-27까지 15일간 그대로 방치됨).
    그렇다고 _load_listed_index 안에 나이 체크를 넣으면 webui.service(read-only
    샌드박스)가 매 요청마다 재구성을 시도했다가 저장 실패 → 재시도를 반복해
    30MB XML 다운로드+iterparse를 계속 돌리는 실사고(OOM류)가 재발한다.

    그래서 나이 체크와 재구성은 쓰기 가능한 finance-worker.service에서만,
    KR 작업 처리 시작 시 한 번 수행한다. 여기서 갱신해 두면 webui.service는
    이미 최신 mtime을 가진 JSON을 기존 _load_listed_index 캐시 로직으로
    자연스럽게 집어 든다(별도 IPC 불필요). DART가 일시적으로 안 되더라도
    예외를 삼키고 False를 반환해 — 인덱스 최신화 실패가 정작 진행 가능한
    분석 자체를 막지 않도록 한다(호출부에서 이미 try/except로 감싸지만
    이중 방어)."""
    try:
        if (LISTED_INDEX_CACHE.exists()
                and (time.time() - LISTED_INDEX_CACHE.stat().st_mtime) < 86400):
            return False
        _rebuild_listed_index(key)
        return True
    except Exception:
        return False


# 흔히 쓰는 구어체 약칭이 DART 정식 등록명과 달라 실제로는 ①전혀 다른 회사가
# 부분일치로 잘못 걸리거나(실사고: "현대차"→정식명 "현대자동차"엔 없는 부분문자열
# 이라 매칭 안 되고, 대신 "현대차증권"이 "현대차"로 시작해 잘못 채택됨. "한전"도
# 동일하게 "한전기술"이 잘못 채택됨) ②아예 매칭 실패(실사고: "네이버"의 DART
# 정식 등록명은 영문 "NAVER"라 한글 검색이 전혀 안 됨, "기아차"는 현재 정식명이
# "기아"로 더 짧아져 부분일치 방향이 반대라 매칭 불가)하는 사례를 직접 확인해
# 등록. 정식명 매칭보다 항상 먼저 적용(정확한 정식명으로 치환 후 이어서 처리).
KR_NAME_ALIASES = {
    "현대차": "현대자동차",
    "기아차": "기아",
    "포스코": "POSCO홀딩스",  # 2022년 지주사 전환 후 '포스코'(제철)는 비상장 자회사
    "한전": "한국전력공사",
    "네이버": "NAVER",
}


def resolve_corp(query, key):
    """회사명 또는 6자리 종목코드 → (corp_code, corp_name, stock_code)."""
    items = _load_listed_index(key)
    q = KR_NAME_ALIASES.get(query.strip(), query.strip())
    is_code = bool(re.fullmatch(r"\d{6}", q))
    best = None
    for it in items:
        if is_code:
            if it["code"] == q:
                return it["corp_code"], it["name"], it["code"]
        else:
            if it["name"] == q:
                return it["corp_code"], it["name"], it["code"]
            if best is None and q in it["name"]:
                best = (it["corp_code"], it["name"], it["code"])
    return best if best else (None, None, None)


def is_financial_sector_kr(corp_code, key):
    """금융업(KSIC 대분류 K: 금융 및 보험업, 코드 64/65/66) 여부 판정.

    Rule of 40(매출성장률+FCF마진)은 은행·보험·지주 등 금융업에서 무의미한
    지표가 된다 — 예금·대출·보험부채 변동을 영업활동현금흐름으로 분류하는
    업종 특성상 분기 FCF 부호가 요동쳐(실사고: 신한지주 분기 FCF가 -50,338 →
    +134,084로 롤러코스터) Rule of 40이 그 노이즈를 그대로 반영한 의미 없는
    숫자(신한지주 127.51 등)가 되기 때문. 이 함수는 그 제외 대상을 판정한다.

    1차: DART company.json의 induty_code(표준산업분류)로 판정한다. 라이브
    확인 결과 신한지주/메리츠금융지주/KB금융은 전부 induty_code="64992"였고,
    KSIC 대분류 K(금융 및 보험업)는 64(금융업)/65(보험 및 연금업)/66(금융 및
    보험 관련 서비스업)를 포괄하므로 이 세 접두사로 시작하면 금융업으로 판정.

    2차 폴백: 같은 방식으로 하나금융지주/기업은행/한국기업평가를 조회하면
    induty_code가 아예 None/누락으로 돌아온다(라이브 확인, 실사고) — 이
    필드가 모든 회사에 채워지는 게 아니라는 뜻이라 KSIC 코드만으로는 실제
    금융회사를 놓친다(false negative). 그래서 induty_code가 없을 때만
    회사명(company.json이 반환하는 corp_name — resolve_corp가 별칭 치환한
    질의어가 아니라 DART 정식 등록명)에 은행법/보험업법/자본시장법 등
    금융 관련 인허가 업종에서만 쓸 수 있는 키워드가 있는지로 보완한다.
    이는 계정과목 구조를 추측하는 게 아니라 실제 한국 금융업 인허가 체계
    (회사명이 업종 라이선스에 종속됨)에 근거한 판정이다. induty_code가
    있는데 64/65/66이 아니면 이미 명시적으로 다른 업종으로 분류된 것이므로
    이름 폴백 없이 바로 비금융으로 확정한다.

    3차 예외(실사고, 롯데지주 오탐): induty_code="64992"("기타 금융업")는
    DART가 지주회사 전반에 뭉뚱그려 붙이는 코드라, 실제 금융지주회사
    (신한지주·메리츠금융지주·KB금융·하나금융지주·우리금융지주 — 라이브
    확인 결과 전부 64992)와 산업/유통 계열의 일반지주회사(롯데지주·SK·CJ·
    HD현대 — 이들도 전부 64992)를 코드만으로는 구분하지 못한다. 이 상태로
    두면 롯데지주처럼 예금·대출과 무관한 지주사까지 Rule of 40이 부당하게
    숨겨진다. 그래서 64992일 때만 등록명칭에 "금융"이 포함되는지로 보완
    판정한다 — 라이브 확인 결과 금융지주 5곳은 정식명칭에 전부 "금융"이
    들어가고(예: "(주)신한금융지주회사", "(주)KB금융지주") 일반지주 4곳은
    전부 없다(예: "롯데지주(주)", "SK(주)", "에이치디현대(주)"). 64992 외의
    64/65/66 코드(은행업 64121, 보험업 65xxx 등)는 이미 업종이 특정되어
    모호함이 없으므로 이 보완 없이 코드만으로 확정한다.

    API 호출 자체가 실패(네트워크·DART 장애)하면 False를 반환한다 — 무관한
    API 장애 때문에 원래 보여줄 수 있었던 Rule of 40을 함부로 숨기지 않는
    쪽(데이터를 보여주는 쪽 우선)이 안전하다는 설계 원칙을 따른다."""
    try:
        r = requests.get(f"{DART}/company.json", params={
            "crtfc_key": key, "corp_code": corp_code,
        }, timeout=15)
        j = r.json()
    except Exception:
        return False
    if j.get("status") != "000":
        return False
    induty = (j.get("induty_code") or "").strip()
    corp_name = (j.get("corp_name") or "").strip()
    if induty[:2] in ("64", "65", "66"):
        if induty == "64992":
            return "금융" in corp_name
        return True
    if induty:
        return False
    fin_keywords = ("은행", "금융지주", "증권", "보험", "캐피탈", "신용정보",
                     "신용평가", "저축은행", "종합금융", "신탁", "카드")
    return any(kw in corp_name for kw in fin_keywords)


def is_korea(query, market):
    """market이 'auto'일 때 국내/해외 판별. 한글/6자리코드가 아니어도 DART에
    등록된 국내 상장사일 수 있다(예: 'JYP' → JYP Ent./035900). 로컬 인덱스만
    조회하므로 API 호출 없이 즉시 판별 가능 — 이 확인을 생략하면 국내 종목이
    느리고 비용이 드는 해외(Sonnet) 경로로 잘못 라우팅된다."""
    if market == "kr":
        return True
    if market == "us":
        return False
    q = query.strip()
    if re.fullmatch(r"\d{6}", q) or re.search(r"[가-힣]", q):
        return True
    try:
        key = _load_key()
        if key:
            corp_code, _, _ = resolve_corp(q, key)
            if corp_code:
                return True
    except Exception:
        pass
    return False


def search_corps(query, limit=10):
    """기업명/영문명/종목코드 자동완성 검색 (국내 상장사만, 경량 인덱스 기반 —
    API 호출·대용량 XML 파싱 없이 즉시 응답). 정확일치 → 접두일치 → 부분일치 순 정렬."""
    key = _load_key()
    if not key:
        return []
    q = KR_NAME_ALIASES.get(query.strip(), query.strip())
    if not q:
        return []
    try:
        items = _load_listed_index(key)
    except Exception:
        return []

    is_code = bool(re.fullmatch(r"\d{1,6}", q))
    ql = q.lower()
    exact, starts, contains = [], [], []
    for it in items:
        if is_code:
            if it["code"].startswith(q):
                starts.append(it)
            continue
        name, eng = it["name"], it["eng_name"]
        name_l, eng_l = name.lower(), eng.lower()
        if name == q or (eng and eng_l == ql):
            exact.append(it)
        elif name_l.startswith(ql) or (eng and eng_l.startswith(ql)):
            starts.append(it)
        elif ql in name_l or (eng and ql in eng_l):
            contains.append(it)

    seen, out = set(), []
    for it in exact + starts + contains:
        if it["code"] in seen:
            continue
        seen.add(it["code"])
        out.append({"name": it["name"], "eng_name": it["eng_name"], "code": it["code"]})
        if len(out) >= limit:
            break
    return out


# 계정 매칭 키워드 (IFRS 계정명 편차 흡수)
def _pick(items, sj_div, keywords, exclude=None):
    """keywords는 우선순위 순서 — 앞 키워드가 하나라도 있으면 그것을 채택하고,
    없을 때만 다음 키워드로 넘어간다("아무 키워드나 먼저 나온 순서대로 매칭"이 아님).
    각 키워드 안에서는 **완전일치를 항상 부분일치보다 우선**한다.

    실사고1: 삼성SDI 2024/2025년 DART 응답에서 "기타영업수익"(부수적 소액 항목)이
    "매출액"보다 앞에 나열되는데, 예전 방식은 "영업수익" 키워드가 "기타영업수익"의
    부분문자열이라 그걸 먼저 집어 매출을 898억원(실제 16.6조원)으로 틀리게 채움 →
    키워드별로 전체를 따로 훑는 방식으로 1차 수정.
    실사고2: 메리츠금융지주는 "영업수익"(총계)과 "보험영업수익"·"재보험영업수익"
    (부분항목, 전부 "영업수익"을 부분문자열로 포함)이 같은 해에 함께 존재해
    부분일치만으로는 어느 게 먼저 나열되느냐에 따라 해마다 다른(때로는 부분값인)
    항목이 뽑힘(2023년엔 8.4조 대신 83,697억의 '보험영업수익'을 잘못 채택,
    2024년엔 우연히 순서가 맞아 정상 채택) — 완전일치를 부분일치보다 항상
    우선하면 "영업수익"이라는 정확한 계정명이 있는 한 순서와 무관하게 항상
    그것을 채택한다."""
    for kw in keywords:
        exact = None
        partial = None
        for it in items:
            if it.get("sj_div") != sj_div:
                continue
            nm = (it.get("account_nm") or "").replace(" ", "")
            if exclude and any(x in nm for x in exclude):
                continue
            if nm == kw:
                exact = it
                break
            if partial is None and kw in nm:
                partial = it
        if exact or partial:
            return exact or partial
    return None


def _pick_exact(items, sj_div, keyword, exclude=None):
    """완전일치만 허용(부분일치 폴백 없음) — "매출"처럼 아주 짧은 키워드는
    "매출원가"·"매출총이익"·"서비스매출"·"매출채권" 등 전혀 다른 개념과 겹치기
    쉬워, 그 안에서 부분일치까지 허용하면 위험하다.

    실사고: 한국기업평가는 그 해 계정명이 "영업수익"(총계, 정답)인데, `_pick()`의
    키워드 목록에 "매출"을 앞순위로 넣었더니 "영업수익" 차례가 오기도 전에
    "매출" 키워드가 부분일치로 "서비스매출"(세부항목 중 하나, 총계의 절반 이하
    금액)을 먼저 채택해버려 매출이 절반 이하로 축소 표시됨(케이티앤지의 "매출"
    완전일치 사례를 고치려다 발생한 회귀). "매출"은 완전일치 전용으로 분리하고,
    항상 "영업수익" 등 다른 키워드가 전부 실패한 뒤 마지막 폴백으로만 시도한다."""
    for it in items:
        if it.get("sj_div") != sj_div:
            continue
        nm = (it.get("account_nm") or "").replace(" ", "")
        if exclude and any(x in nm for x in exclude):
            continue
        if nm == keyword:
            return it
    return None


def _amt(it, field):
    if not it:
        return None
    v = (it.get(field) or "").replace(",", "").strip()
    if v in ("", "-"):
        return None
    try:
        return round(float(v) / 1e8, 1)  # 원 → 억원
    except ValueError:
        return None


# 손익 계정 공통 키워드/제외어.
# - 적자 연도에는 계정명이 "영업이익"이 아니라 "영업손익", "당기순이익"이 아니라
#   "당기순손익"으로 공시되는 회사가 있다(실사고: 삼성SDI 2025).
# - exclude "중단"/"계속영업": "세후중단영업이익"이 "영업이익" 키워드에 부분매칭돼
#   실제 영업손실 -1.72조를 +2,899억으로 표시한 실사고 차단. "계속영업당기순손익"도
#   전체 순손익과 다른 값이므로 차단.
_KW_OP = ["영업이익", "영업손익"]
_EX_OP = ["기타", "중단", "계속영업", "비용", "수익"]
_KW_NI = ["당기순이익", "당기순손익"]
_EX_NI = ["비지배", "중단", "계속영업", "주당", "세전", "법인세", "포괄"]
# 매출 계정명 변형 — 회사·연도별로 표기가 다르다(실사고: 케이티앤지가 2023년부터
# "수익(매출액)" 대신 짧은 "매출"만 씀). "매출"은 여기 목록에 넣지 않는다 —
# `_pick()`은 완전일치가 없으면 "같은 키워드 안에서" 부분일치로 폴백하는데,
# "매출"처럼 짧은 키워드는 "서비스매출"·"매출총이익"·"매출원가" 등과 겹쳐
# "영업수익"(총계) 차례가 오기도 전에 세부항목을 잘못 채택하는 회귀가 실제
# 발생했다(한국기업평가). 완전일치 전용 `_pick_exact()`로 분리해 다른 키워드가
# 전부 실패한 뒤 마지막 폴백으로만 시도한다 — 아래 rev 조합부 참고.
_KW_REVENUE = ["매출액", "수익(매출액)", "영업수익"]
_EX_REVENUE = ["기타"]
# 영업활동현금흐름 계정명 변형 — 회사마다 "~으로 인한"/"~으로부터의"/"순" 등
# 표현이 다르다(실사고: 삼성전기 "영업활동순현금흐름", KB금융 "영업활동으로부터의
# 현금흐름").
_KW_OCF = ["영업활동현금흐름", "영업활동으로인한현금흐름", "영업활동순현금흐름",
           "영업활동으로부터의현금흐름"]
_KW_ICF = ["투자활동현금흐름", "투자활동으로인한현금흐름", "투자활동순현금흐름",
           "투자활동으로부터의현금흐름"]
_KW_FINCF = ["재무활동현금흐름", "재무활동으로인한현금흐름", "재무활동순현금흐름",
             "재무활동으로부터의현금흐름"]
# 현금및현금성자산에 대한 환율변동효과 — OCF+ICF+CFF+FX = Δ현금 항등식의 마지막 항.
# 실사고: 이 계정을 누락한 채 OCF+ICF+CFF만으로 Δ현금 정합성을 검사하는 감사
# 스크립트가 외화 현금성자산을 보유한 회사마다 오탐(false alarm)을 냈다
# (현대자동차 FY2024: 이 계정 6,401.64억원 = 감사 잔차 -6401.6억원과 정확히 일치).
# 부호 자체가 의미 정보(원화 강세/약세에 따른 환산 손익)이므로 abs() 하지 않는다.
_KW_FX = ["현금및현금성자산에대한환율변동효과", "외화표시현금및현금성자산의환율변동효과",
          "환율변동효과", "외화환산으로인한현금의변동", "환율변동으로인한현금흐름",
          "외화환산으로인한변동", "현금및현금성자산의환율변둉효과"]
# 위 마지막 두 개는 실사고로 발견된 회사별 계정명 변형:
# - 삼성전자: "외화환산으로 인한 현금의 변동" (FY2024 잔차 -48210.1억원과 정확히 일치)
# - 삼성SDI: "환율변동으로 인한 현금흐름" (FY2024 잔차 -1267.7억원과 정확히 일치)
# - 케이티앤지: "외화환산으로 인한 변동" (FY2022/2024 잔차와 정확히 일치)
# - NAVER: "현금및현금성자산의 환율변둉효과" — DART 원본 자체의 오타("둉"≠"동")를
#   그대로 반영, FY2024 잔차 -1395.0억원과 정확히 일치.
# 최초 3개 키워드만으로는 위 4개사가 전부 누락되어 "FX 미확인"으로 오분류되었다
# (수정 전 커밋에서 audit_v7 1차 실행으로 발견) — 계정명 변형이 매우 다양함을 보여줌.


def _fetch_disclosed_revenue(corp_code, key, year, fs_div):
    """구조화된 재무제표(fnlttSinglAcntAll)에 총매출액 계정 자체가 없는
    경우(예: 보험사 IFRS17 순액표시 전환으로 '영업수익' 총계 라인이 사라진
    경우, 실사고: 메리츠금융지주 2025)의 최후 폴백.

    DART 수시공시 '매출액또는손익구조30%(대규모법인15%)이상/미만변경'은
    회사가 스스로 산출해 신고한 매출액 총계를 담고 있다 — 뉴스에 보도되는
    매출액과 동일 출처이며, 회사 자신의 공식 disclosure이므로 값을 지어내는
    게 아니다. 해당 공시가 없거나(변동폭이 작아 신고의무 미발생) 파싱에
    실패하면 조용히 None을 반환한다(임의 추정 금지 원칙 유지)."""
    try:
        r = requests.get(f"{DART}/list.json", params={
            "crtfc_key": key, "corp_code": corp_code,
            "bgn_de": f"{year + 1}0101", "end_de": f"{year + 1}0630",
            "page_count": 100,
        }, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    cands = [it for it in j.get("list", [])
             if "매출액" in it.get("report_nm", "")
             and ("이상변경" in it.get("report_nm", "") or "미만변경" in it.get("report_nm", ""))
             and "자회사" not in it.get("report_nm", "")]
    cands.sort(key=lambda it: it.get("rcept_dt", ""), reverse=True)
    fs_label = "연결" if fs_div == "CFS" else "별도"
    for it in cands:
        val = _parse_disclosed_revenue_doc(key, it["rcept_no"], fs_label)
        if val is not None:
            return val
    return None


def _parse_disclosed_revenue_doc(key, rcept_no, fs_label):
    """'매출액또는손익구조변경' 공시 원문(ZIP-XML)에서 '매출액' 당해사업연도
    수치(단위:천원)를 억원으로 변환해 반환. 구조가 안 맞으면 None."""
    try:
        r = requests.get(f"{DART}/document.xml", params={
            "crtfc_key": key, "rcept_no": rcept_no,
        }, timeout=20)
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        raw = zf.read(zf.namelist()[0])
    except Exception:
        return None
    text = None
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        return None
    fs_m = re.search(r"재무제표의\s*종류.*?xforms_input[^>]*>\s*([^<]+?)\s*<", text, re.S)
    if fs_m and fs_label not in fs_m.group(1):
        return None
    m = re.search(r"-\s*매출액.*?xforms_input[^>]*>\s*([\d,]+)\s*<", text, re.S)
    if not m:
        return None
    try:
        cheonwon = int(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return round(cheonwon / 100000, 1)


def _extract_year(items, field="thstrm_amount"):
    rev = (_pick(items, "IS", _KW_REVENUE, exclude=_EX_REVENUE)
           or _pick(items, "CIS", _KW_REVENUE, exclude=_EX_REVENUE)
           or _pick_exact(items, "IS", "매출", exclude=_EX_REVENUE)
           or _pick_exact(items, "CIS", "매출", exclude=_EX_REVENUE))
    op = (_pick(items, "IS", _KW_OP, exclude=_EX_OP)
          or _pick(items, "CIS", _KW_OP, exclude=_EX_OP))
    ni = (_pick(items, "IS", _KW_NI, exclude=_EX_NI)
          or _pick(items, "CIS", _KW_NI, exclude=_EX_NI))
    # 금융지주 등은 "자본총계" 대신 "기말자본"으로 공시(실사고: 신한지주). 건설업
    # 등 일부는 "자본총계" 캡션 자체가 없고 동일 개념인 "순자산"만 표기(실사고:
    # 현대건설 2023년 CFS·OFS 둘 다 "자본총계" 없이 "순자산"만 존재) — "순자산"은
    # 그 자체로 "자산" 문자열을 포함해 기존 exclude=["...,자산,..."]에 걸리므로
    # 별도 폴백 호출로 분리(자산총계류 오매칭 방지 exclude는 그대로 유지한 채).
    eq = (_pick(items, "BS", ["자본총계", "기말자본"], exclude=["부채", "자산", "지배"])
          or _pick(items, "BS", ["순자산"], exclude=["부채"]))
    debt = _pick(items, "BS", ["부채총계"], exclude=["자본", "자산"])
    ocf = _pick(items, "CF", _KW_OCF)
    # ICF·CFF — 분기(quarterly) 확장 때 추가된 _KW_ICF/_KW_FINCF를 그대로 재사용.
    # 투자활동은 정상적으로 음수(설비·지분 취득)인 경우가 많으므로 abs() 하지 않는다 —
    # OCF·CapEx와 달리 부호 자체가 의미 정보(순유입/유출)이기 때문.
    icf = _pick(items, "CF", _KW_ICF)
    fin_cf = _pick(items, "CF", _KW_FINCF)
    fx = _pick(items, "CF", _KW_FX)
    capex = _pick(items, "CF", ["유형자산의취득", "유형자산의증가", "유형자산취득"])
    cash_end = _pick(items, "CF", ["기말의현금", "기말현금및현금성자산", "기말현금"])
    buyback = _pick(items, "CF", ["자기주식의취득"])
    ocf_v = _amt(ocf, field)
    icf_v = _amt(icf, field)
    fin_cf_v = _amt(fin_cf, field)
    fx_v = _amt(fx, field)  # 부호 그대로 — abs() 금지(원화 강세/약세 방향 정보)
    capex_v = _amt(capex, field)
    if capex_v is not None:
        capex_v = abs(capex_v)
    fcf_v = round(ocf_v - capex_v, 1) if (ocf_v is not None and capex_v is not None) else None
    buyback_v = _amt(buyback, field)
    if buyback_v is not None:
        buyback_v = abs(buyback_v)
    eq_v = _amt(eq, field)
    debt_v = _amt(debt, field)
    if (debt_v is None) != (eq_v is None):  # 둘 중 하나만 없을 때 자산총계로 역산
        # "부채총계"·"자본총계" 계정 중 하나가 없는 보고서(실사고: 삼성SDI 2025는
        # 부채총계, 현대건설 2023은 자본총계 계정 자체가 없음)는 자산총계에서 역산.
        # "부채및자본총계"/"자본과부채총계"(=자산총계와 동액)도 자산 취급.
        assets = _pick(items, "BS", ["자산총계", "부채및자본총계", "자본과부채총계", "부채와자본총계"])
        assets_v = _amt(assets, field)
        if assets_v is not None:
            if debt_v is None:
                debt_v = round(assets_v - eq_v, 1)
            else:
                eq_v = round(assets_v - debt_v, 1)
    return {
        "revenue": _amt(rev, field),
        "operating_income": _amt(op, field),
        "net_income": _amt(ni, field),
        "equity": eq_v,
        "debt": debt_v,
        "ocf": ocf_v,
        "icf": icf_v,
        "fin_cf": fin_cf_v,
        "fx_effect": fx_v,
        "capex": capex_v,
        "fcf": fcf_v,
        "cash_end": _amt(cash_end, field),
        "buyback_amt": buyback_v,
    }


def _fetch_year(corp_code, key, year, fs_div):
    """단일 연도 사업보고서 조회. (row dict | None) 반환."""
    try:
        r = requests.get(f"{DART}/fnlttSinglAcntAll.json", params={
            "crtfc_key": key, "corp_code": corp_code,
            "bsns_year": str(year), "reprt_code": "11011", "fs_div": fs_div,
        }, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    row = _extract_year(j.get("list", []), "thstrm_amount")
    if any(v is not None for v in row.values()):
        if row.get("revenue") is None:
            row["revenue"] = _fetch_disclosed_revenue(corp_code, key, year, fs_div)
        return {k: v for k, v in row.items() if v is not None}
    return None


def _at(arr, i):
    """prev payload 배열에서 i번째 값을 안전하게 꺼낸다(길이초과·None 배열 방어)."""
    if not arr or i >= len(arr):
        return None
    return arr[i]


def _reconstruct_year_inputs(prev, keep_years):
    """prev payload의 배열 형태(annual.revenue=[...], cashflow.ocf=[...],
    treasury.total_shares=[...] 등)를 fetch_annual/fetch_dividends/
    fetch_treasury/fetch_shares가 각각 반환하는 {year: {...}} 형태로 복원한다
    — 증분 재조회에서 재사용할 연도(keep_years)만 골라낸다. 4개 딕셔너리를
    한 번에 반환해 호출부의 반복 코드를 줄인다."""
    a = prev.get("annual", {})
    cf = prev.get("cashflow", {})
    tr = prev.get("treasury", {})
    div = prev.get("dividends", {})
    annual, dividends, treasury, shares = {}, {}, {}, {}
    for i, y_str in enumerate(prev.get("years", [])):
        y = int(y_str)
        if y not in keep_years:
            continue
        row = {
            "revenue": _at(a.get("revenue"), i), "operating_income": _at(a.get("operating_income"), i),
            "net_income": _at(a.get("net_income"), i), "equity": _at(a.get("equity"), i),
            "debt": _at(a.get("debt"), i),
            "ocf": _at(cf.get("ocf"), i), "capex": _at(cf.get("capex"), i), "fcf": _at(cf.get("fcf"), i),
            "icf": _at(cf.get("icf"), i), "fin_cf": _at(cf.get("fin_cf"), i),
            "fx_effect": _at(cf.get("fx_effect"), i), "cash_end": _at(cf.get("cash_end"), i),
            "buyback_amt": _at(tr.get("buyback_amt"), i),
        }
        # fetch_annual()/_fetch_year()가 실제로 반환하는 형태(None 값은 키 자체를
        # 생략)와 맞춘다 — _assemble_kr의 col()이 .get(metric)으로 읽으므로 값
        # 자체는 동일하게 동작하지만, 형태를 맞춰두면 이후 다른 코드가 이 dict의
        # 키 목록(예: "값이 실제로 존재하는 항목만")을 순회해도 안전하다.
        annual[y] = {k: v for k, v in row.items() if v is not None}
        dividends[y] = {"dps": _at(div.get("dps"), i), "payout": _at(div.get("payout"), i),
                        "cash_total": _at(div.get("cash_total"), i)}
        treasury[y] = {"shares": _at(tr.get("treasury_shares"), i), "retired": _at(tr.get("retired_qty"), i),
                      "acquired": _at(tr.get("acquired_qty"), i), "disposed": _at(tr.get("disposed_qty"), i)}
        shares[y] = {"outstanding": _at(tr.get("total_shares"), i), "issued": _at(tr.get("total_issued"), i)}
    return annual, dividends, treasury, shares


def _annual_incremental(corp_code, key, fs_div, prev):
    """연간·배당·자사주·유통주식수(전부 연 1회 갱신되는 데이터) 증분 재조회.

    직전 payload의 최신 연도 바로 다음 해(latest+1) 사업보고서가 이제 막
    공시됐는지만 확인한다(1회 API 호출) — 공시됐으면 그 해만 실제로 재조회하고
    (배당·자사주·유통주식수 3회 추가), 5개년 창을 한 칸 밀어 가장 오래된
    연도를 버린다. 아직 안 나왔으면(대부분의 분기 재조회가 여기 해당) prev의
    5개년을 그대로 재사용해 API 호출이 확인용 1회뿐이다(기존 전체재조회는
    연간만으로도 최소 5회).

    실제 회사가 정정(수정)공시로 과거 연도 수치를 바꾸는 경우는 이 경로로는
    잡히지 않는다 — 매우 드문 사례이며, CALC_VERSION이 바뀌어 전체재조회가
    일어나는 시점이나 5개년 창이 자연스럽게 밀려나는 시점엔 결국 반영된다."""
    prev_years = sorted(int(y) for y in prev.get("years", []))
    if len(prev_years) != 5:
        raise ValueError(f"prev 연도 개수 이상({len(prev_years)}개) — 증분 재조회 불가, 전체 재조회로 폴백 필요")
    latest_prev = prev_years[-1]
    probe_year = latest_prev + 1

    new_row = _fetch_year(corp_code, key, probe_year, fs_div)
    if new_row:
        keep_years = set(prev_years[1:])  # 최신 4개년 유지, 최고령 1개년 제외
        annual, dividends, treasury, shares = _reconstruct_year_inputs(prev, keep_years)
        annual[probe_year] = new_row
        div_row = _fetch_one_year_dividends(corp_code, key, probe_year)
        if div_row is not None:
            dividends[probe_year] = div_row
        tr_row = _fetch_one_year_treasury(corp_code, key, probe_year)
        if tr_row is not None:
            treasury[probe_year] = tr_row
        sh_row = _fetch_one_year_shares(corp_code, key, probe_year)
        if sh_row is not None:
            shares[probe_year] = sh_row
        years_sorted = list(range(probe_year - 4, probe_year + 1))
    else:
        annual, dividends, treasury, shares = _reconstruct_year_inputs(prev, set(prev_years))
        years_sorted = list(range(latest_prev - 4, latest_prev + 1))
    return annual, dividends, treasury, shares, years_sorted


def fetch_annual(corp_code, key, years=5):
    """최근 years개년 — 각 연도를 해당 사업보고서의 당기값(thstrm)으로 직접 취득.
    비교연도(bfefrmtrm) 재작성/계정 불일치를 피하기 위함.

    연결(CFS) 우선, 없으면 별도(OFS) 폴백 — 종속회사가 없는 기업(예: 리노공업)은
    연결재무제표를 공시하지 않아 CFS 조회가 '013 데이터 없음'으로 떨어진다.
    반환: (data dict, fs_div 라벨)"""
    this_year = datetime.now().year
    data = {}
    fs_used = None  # 첫 성공한 fs_div를 기억해 이후 연도에 재사용
    y = this_year - 1
    attempts = 0
    while len(data) < years and attempts < years + 2:
        attempts += 1
        row = None
        if fs_used:
            row = _fetch_year(corp_code, key, y, fs_used)
        else:
            for fs in ("CFS", "OFS"):
                row = _fetch_year(corp_code, key, y, fs)
                if row is not None:
                    fs_used = fs
                    break
        if row is not None:
            data[y] = row
        y -= 1
    return data, ("연결" if fs_used == "CFS" else "별도" if fs_used == "OFS" else "?")


def _plain_num(v):
    """'1,446' / '29,700,000' → float(원 단위 그대로). 억원 변환 없음."""
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fetch_one_year_dividends(corp_code, key, year):
    """단일 연도의 배당(alotMatter) 조회 — fetch_dividends(다년도 루프)와
    build_for_incremental(신규 1개년만)이 공유한다."""
    try:
        r = requests.get(f"{DART}/alotMatter.json", params={
            "crtfc_key": key, "corp_code": corp_code,
            "bsns_year": str(year), "reprt_code": "11011",
        }, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    rec = {"dps": None, "payout": None, "yield": None, "cash_total": None}
    for it in j.get("list", []):
        se = (it.get("se") or "").replace(" ", "")
        # stock_knd 표기 흔들림("보통주"/"보통주식")은 자사주 조회와 동일 —
        # 접두 일치로 둘 다 수용(종류주식·기타주식은 그대로 배제).
        knd = (it.get("stock_knd") or "").replace(" ", "")
        val = _plain_num(it.get("thstrm"))
        if "주당현금배당금" in se and (knd.startswith("보통주") or knd == "-"):
            if rec["dps"] is None:
                rec["dps"] = val
        elif "현금배당성향" in se:
            rec["payout"] = val
        elif "현금배당수익률" in se and (knd == "보통주" or knd == "-"):
            if rec["yield"] is None:
                rec["yield"] = val
        elif "현금배당금총액" in se:
            # 백만원 단위 → 억원
            rec["cash_total"] = round(val / 100, 1) if val is not None else None
    return rec if any(v is not None for v in rec.values()) else None


def fetch_dividends(corp_code, key, years=5):
    """배당에 관한 사항(alotMatter) — 연도별 주당현금배당금(DPS)·배당성향·배당수익률·
    현금배당금총액(억원). 각 사업보고서의 thstrm(당기)값, 보통주 기준."""
    this_year = datetime.now().year
    out = {}
    y = this_year - 1
    attempts = 0
    while len(out) < years and attempts < years + 5:
        attempts += 1
        rec = _fetch_one_year_dividends(corp_code, key, y)
        if rec is not None:
            out[y] = rec
        y -= 1
    return out


def _fetch_one_year_treasury(corp_code, key, year):
    """단일 연도의 자기주식 취득·처분·소각(tesstkAcqsDspsSttus) 조회 —
    fetch_treasury(다년도 루프)와 build_for_incremental(신규 1개년만)이 공유한다."""
    try:
        r = requests.get(f"{DART}/tesstkAcqsDspsSttus.json", params={
            "crtfc_key": key, "corp_code": corp_code,
            "bsns_year": str(year), "reprt_code": "11011",
        }, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    for it in j.get("list", []):
        mth = (it.get("acqs_mth3") or "").replace(" ", "")
        # DART가 stock_knd를 회사·연도별로 "보통주"/"보통주식"으로 뒤섞어
        # 반환한다(완전일치 요구 시 실사고: NAVER는 2022~2025년, 삼성전자는
        # 2021~2023년, 고려신용정보는 전 연도(2021~2025)가 "보통주식"으로
        # 공시돼 knd == "보통주" 완전일치에 전부 걸러져 자사주 데이터가
        # 통째로 누락됐음 — NAVER는 5개년 중 4개년, 삼성전자는 5개년 중
        # 3개년이 빈칸으로 표시됨). "보통주" 접두일치로 완화하되 "종류주식"·
        # "종류주"·"기타주식"은 "보통주"로 시작하지 않으므로 여전히 배제된다.
        knd = (it.get("stock_knd") or "").replace(" ", "")
        if mth == "총계" and knd.startswith("보통주"):
            return {
                "shares": _plain_num(it.get("trmend_qy")),
                "retired": _plain_num(it.get("change_qy_incnr")),
                "acquired": _plain_num(it.get("change_qy_acqs")),
                "disposed": _plain_num(it.get("change_qy_dsps")),
            }
    return None


def fetch_treasury(corp_code, key, years=5):
    """자기주식 취득·처분·소각 현황(tesstkAcqsDspsSttus) — 연도별 기말 보유(trmend_qy),
    당기 취득(change_qy_acqs)·처분/매각(change_qy_dsps)·소각(change_qy_incnr) 수량,
    보통주 총계 기준. 전부 같은 단위(주)라 매입/소각/매각을 같은 축에 표시할 수 있다."""
    this_year = datetime.now().year
    out = {}  # year -> {shares, retired, acquired, disposed}
    y = this_year - 1
    attempts = 0
    while len(out) < years and attempts < years + 5:
        attempts += 1
        rec = _fetch_one_year_treasury(corp_code, key, y)
        if rec is not None:
            out[y] = rec
        y -= 1
    return out


def _fetch_one_year_shares(corp_code, key, year):
    """단일 연도의 주식총수(stockTotqySttus) 조회 — fetch_shares(다년도 루프)와
    build_for_incremental(신규 1개년만)이 공유한다."""
    try:
        r = requests.get(f"{DART}/stockTotqySttus.json", params={
            "crtfc_key": key, "corp_code": corp_code,
            "bsns_year": str(year), "reprt_code": "11011",
        }, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    for it in j.get("list", []):
        if (it.get("se") or "").replace(" ", "") == "합계":
            istc = _plain_num(it.get("istc_totqy"))  # 발행주식총수(총주식수)
            distb = _plain_num(it.get("distb_stock_co"))
            if distb is None:
                # distb_stock_co 미제공 회사 대비 발행총수-자기주식수로 직접 계산
                tesstk = _plain_num(it.get("tesstk_co"))
                distb = (istc - tesstk) if (istc is not None and tesstk is not None) else istc
            return {"outstanding": distb, "issued": istc}
    return None


def fetch_shares(corp_code, key, years=5):
    """주식의 총수 현황(stockTotqySttus) — 연도별 유통주식수(합계, distb_stock_co =
    발행주식총수 istc_totqy - 자기주식수 tesstk_co).

    발행주식총수(istc_totqy) 자체는 소각 시에만 줄고 자사주 매입/매각으로는
    바뀌지 않는다(매입/매각은 보유↔유통 사이 이동일 뿐, 발행총수는 그대로) —
    회계상 정상이지만 표에서 매입/매각/소각 옆에 놓고 보면 "매각해도 안 바뀐다"고
    오인하기 쉽다. 유통주식수는 매입↓·매각↑·소각↓(발행총수 감소를 통해) 세 활동
    전부에 반응해 자사주 활동을 더 직관적으로 반영한다(실사고: 신한지주 재확인)."""
    this_year = datetime.now().year
    out = {}
    y = this_year - 1
    attempts = 0
    while len(out) < years and attempts < years + 5:
        attempts += 1
        rec = _fetch_one_year_shares(corp_code, key, y)
        if rec is not None:
            out[y] = rec
        y -= 1
    return out


def fetch_quarterly(stock_code, quarters=8):
    """최근 분기 매출·영업이익 — Naver `finance/quarter`(사전 계산·회사무관 안정적).
    컨센서스(추정) 분기는 제외. 값 단위는 억원. 통상 최근 5~6분기만 제공."""
    try:
        r = requests.get(
            f"https://m.stock.naver.com/api/stock/{stock_code}/finance/quarter",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        j = r.json()
    except Exception:
        return []
    fi = j.get("financeInfo") or {}
    titles = fi.get("trTitleList") or []
    rows = {row.get("title"): (row.get("columns") or {}) for row in (fi.get("rowList") or [])}
    rev_row = rows.get("매출액") or rows.get("영업수익") or {}
    op_row = rows.get("영업이익") or {}

    def q_label(key):  # "202503" -> "25Q1"
        y, m = key[2:4], key[4:6]
        qmap = {"03": "1", "06": "2", "09": "3", "12": "4"}
        return f"{y}Q{qmap.get(m, m)}"

    out = []
    for t in titles:
        if t.get("isConsensus") == "Y":
            continue
        k = t.get("key")
        rv = _to_num((rev_row.get(k) or {}).get("value"))
        opv = _to_num((op_row.get(k) or {}).get("value"))
        if rv is None and opv is None:
            continue
        out.append((q_label(k), rv, opv))
    return out[-quarters:]


def _report_raw(corp_code, key, year, rc, fs_div):
    """단일 분기/사업 보고서의 매출·영업이익·OCF·CapEx·기말현금 thstrm 원자료(억원).

    매출·영업이익(손익계산서 항목)은 `thstrm_amount`(당기 3개월) 외에 DART가
    분기·반기·3분기 보고서에서 함께 제공하는 `thstrm_add_amount`(당기누적,
    연초~해당분기말)도 같이 가져온다 — 이 누적값이 분기 분해를 위한 신뢰 가능한
    기준이다(아래 `_split_flow_cum` 참고)."""
    try:
        r = requests.get(f"{DART}/fnlttSinglAcntAll.json", params={
            "crtfc_key": key, "corp_code": corp_code, "bsns_year": str(year),
            "reprt_code": rc, "fs_div": fs_div}, timeout=20)
        j = r.json()
    except Exception:
        return None
    if j.get("status") != "000":
        return None
    items = j.get("list", [])
    rev = (_pick(items, "IS", _KW_REVENUE, exclude=_EX_REVENUE)
           or _pick(items, "CIS", _KW_REVENUE, exclude=_EX_REVENUE)
           or _pick_exact(items, "IS", "매출", exclude=_EX_REVENUE)
           or _pick_exact(items, "CIS", "매출", exclude=_EX_REVENUE))
    op = (_pick(items, "IS", _KW_OP, exclude=_EX_OP)
          or _pick(items, "CIS", _KW_OP, exclude=_EX_OP))
    ni = (_pick(items, "IS", _KW_NI, exclude=_EX_NI)
          or _pick(items, "CIS", _KW_NI, exclude=_EX_NI))
    ocf = _pick(items, "CF", _KW_OCF)
    icf = _pick(items, "CF", _KW_ICF)
    fin_cf = _pick(items, "CF", _KW_FINCF)
    capex = _pick(items, "CF", ["유형자산의취득", "유형자산의증가", "유형자산취득"])
    cash_end = _pick(items, "CF", ["기말의현금", "기말현금및현금성자산", "기말현금"])
    capex_v = _amt(capex, "thstrm_amount")
    if capex_v is not None:
        capex_v = abs(capex_v)
    revenue_v = _amt(rev, "thstrm_amount")
    if revenue_v is None and rc == "11011":
        # 사업보고서(연간)에 총매출액 계정 자체가 없는 경우(IFRS17 순액표시 전환
        # 등) — 이 값이 없으면 4분기(fy - t3_cum)도 영영 계산 불가하므로, 회사가
        # 직접 신고한 공시(매출액또는손익구조변경)로 최후 폴백한다.
        revenue_v = _fetch_disclosed_revenue(corp_code, key, year, fs_div)
    return {
        "revenue": revenue_v,
        "revenue_cum": _amt(rev, "thstrm_add_amount"),
        "op": _amt(op, "thstrm_amount"),
        "op_cum": _amt(op, "thstrm_add_amount"),
        "ni": _amt(ni, "thstrm_amount"),
        "ni_cum": _amt(ni, "thstrm_add_amount"),
        "ocf": _amt(ocf, "thstrm_amount"),
        "icf": _amt(icf, "thstrm_amount"),
        "fin_cf": _amt(fin_cf, "thstrm_amount"),
        "capex": capex_v,
        "cash_end": _amt(cash_end, "thstrm_amount"),
    }


def _split_flow(q1, h, t3, fy, cumulative):
    """유량(flow) 값 4분기 분해. cumulative=True면 반기/3Q가 누적치로 보고 차감,
    False면 이미 3개월 단위로 보고 사업보고서(연간)에서 나머지를 역산.
    OCF·CapEx 전용(현금흐름표는 중간보고서에서 항상 누적으로만 공시)."""
    def sub(a, b):
        return round(a - b, 1) if (a is not None and b is not None) else None
    if cumulative:
        return [q1, sub(h, q1), sub(t3, h), sub(fy, t3)]
    parts = [v for v in (q1, h, t3) if v is not None]
    q4 = round(fy - sum(parts), 1) if (fy is not None and len(parts) == 3) else None
    return [q1, h, t3, q4]


def _split_flow_cum(q1_cum, h_cum, t3_cum, fy):
    """매출·영업이익 4분기 분해 — DART가 분기·반기·3분기 보고서에서 직접 제공하는
    `thstrm_add_amount`(당기누적)만 사용해 역산한다. 회사마다 `thstrm_amount`
    (당기 3개월)가 정말 3개월 단위인지 추측할 필요가 없다 — 당기누적 필드는
    정의상 항상 "연초~해당분기말"이므로 연속된 두 보고서의 차이가 곧 그 사이
    분기의 3개월 값이다(1Q는 누적=자기 자신이라 그대로 분기값).

    실사고: 예전엔 Naver 실측치와 비교해 회사별로 "3개월 공시"인지 "누적 공시"
    인지 추측했는데(Naver 데이터가 부실한 회사는 추측이 틀릴 수 있음), 메리츠
    금융지주에서 이 추측이 틀려 2·3분기 매출이 왜곡되고 4분기는 마이너스까지
    나오는 사고가 있었음 — DART 자체가 이미 두 필드를 다 주므로 추측 자체가
    불필요했다."""
    def sub(a, b):
        return round(a - b, 1) if (a is not None and b is not None) else None
    return [q1_cum, sub(h_cum, q1_cum), sub(t3_cum, h_cum), sub(fy, t3_cum)]


def _year_quarter_metrics(rows, codes, year):
    """단일 연도의 4분기 지표(매출·영업이익·순이익·OCF·ICF·CFF·CapEx·기말현금)를
    _report_raw로 이미 취득한 rows(코드별)에서 분해한다 — 전체재조회
    (fetch_quarterly_full)와 증분재조회(fetch_quarterly_incremental) 양쪽에서
    동일 로직을 공유해 두 경로가 서로 다른 계산식으로 어긋나지 않게 한다."""
    r1, rh, rt3, rfy = (rows[rc] for rc in codes)
    rev4 = _split_flow_cum(
        r1["revenue_cum"] if r1 else None, rh["revenue_cum"] if rh else None,
        rt3["revenue_cum"] if rt3 else None, rfy["revenue"] if rfy else None,
    )
    op4 = _split_flow_cum(
        r1["op_cum"] if r1 else None, rh["op_cum"] if rh else None,
        rt3["op_cum"] if rt3 else None, rfy["op"] if rfy else None,
    )
    ni4 = _split_flow_cum(
        r1["ni_cum"] if r1 else None, rh["ni_cum"] if rh else None,
        rt3["ni_cum"] if rt3 else None, rfy["ni"] if rfy else None,
    )
    # 현금흐름표는 K-IFRS 중간보고서에서 thstrm_amount 자체가 이미 누적
    # (연초~해당분기말)으로만 공시되므로(당기 3개월 필드가 따로 없음) 기존 방식대로.
    ocf4 = _split_flow(*[rows[rc]["ocf"] if rows[rc] else None for rc in codes], True)
    icf4 = _split_flow(*[rows[rc]["icf"] if rows[rc] else None for rc in codes], True)
    fincf4 = _split_flow(*[rows[rc]["fin_cf"] if rows[rc] else None for rc in codes], True)
    capex4 = _split_flow(*[rows[rc]["capex"] if rows[rc] else None for rc in codes], True)
    out = {}
    for i in range(4):
        lbl = f"{str(year)[2:]}Q{i + 1}"
        cash_end = rows[codes[i]]["cash_end"] if rows[codes[i]] else None
        out[lbl] = {
            "revenue": rev4[i], "op": op4[i], "ni": ni4[i], "ocf": ocf4[i],
            "icf": icf4[i], "fin_cf": fincf4[i],
            "capex": capex4[i], "cash_end": cash_end,
        }
    return out


def _apply_naver_fallback(combined, naver_map):
    """Naver 값은 DART 기반 계산이 실패한(None) 분기만 보완한다 — 예전엔 무조건
    덮어썼는데, DART가 이제 당기누적(thstrm_add_amount) 필드로 직접 역산해
    스스로 신뢰할 수 있게 된 반면 Naver 쪽 분기 매출이 오히려 틀린 사례를
    발견함(메리츠금융지주: Naver 25Q1=470.4억이 DART 1분기보고서 원본 823.0억과
    전혀 다르고, 25Q4는 음수(-463.5억)까지 나옴 — 매출이 음수일 수는 없으므로
    Naver 쪽 오류). DART 계산값이 있으면 그대로 두고, 없을 때만 Naver로 채우되
    매출이 음수인 명백히 잘못된 값은 그마저도 채택하지 않는다. combined를
    제자리(in-place)에서 수정한다."""
    for lbl, (rev, op) in naver_map.items():
        combined.setdefault(lbl, {})
        if combined[lbl].get("revenue") is None and rev is not None and rev >= 0:
            combined[lbl]["revenue"] = rev
        if combined[lbl].get("op") is None and op is not None:
            combined[lbl]["op"] = op


def _trailing_window(combined, quarters):
    """combined(라벨→지표 dict)에서 실데이터가 있는 최신 분기를 앵커로 잡아
    캘린더상 연속 `quarters`개 라벨을 만든다(전체·증분 재조회 공용). 매출액
    개념이 없는 업종(은행 등, 실사고: 신한은행)은 revenue가 전 분기 None이라
    "매출 있는 분기만" 필터링하면 op/ocf가 다 있어도 분기 전체가 통째로 빠진다
    — 연간 집계와 같은 원칙으로 revenue OR op 중 하나라도 있으면 유효 분기로
    인정한다. 템플릿은 항상 `quarters`개 칸을 유지하고, 공시 자체가 없는 과거
    분기는 정직하게 공란으로 남긴다(실데이터만 모아 칸 수를 줄이지 않는다)."""
    def sort_key(lbl):
        return (int("20" + lbl[:2]), int(lbl[3]))

    available = sorted(
        [l for l in combined
         if combined[l].get("revenue") is not None or combined[l].get("op") is not None],
        key=sort_key,
    )
    if not available:
        return available[-quarters:]

    ay, aq = int("20" + available[-1][:2]), int(available[-1][3])
    labels_sorted = []
    y, q = ay, aq
    for _ in range(quarters):
        labels_sorted.append(f"{str(y)[2:]}Q{q}")
        q -= 1
        if q == 0:
            q, y = 4, y - 1
    labels_sorted.reverse()
    return labels_sorted


def _quarterly_result(combined, labels_sorted):
    """combined + labels_sorted를 fetch_quarterly_full/incremental의 공통
    반환 shape으로 조립한다(FCF=OCF-CapEx 계산 포함)."""
    def fcf_of(l):
        d = combined.get(l, {})
        if d.get("ocf") is not None and d.get("capex") is not None:
            return round(d["ocf"] - d["capex"], 1)
        return None

    return {
        "labels": labels_sorted,
        "revenue": [combined.get(l, {}).get("revenue") for l in labels_sorted],
        "op": [combined.get(l, {}).get("op") for l in labels_sorted],
        "ni": [combined.get(l, {}).get("ni") for l in labels_sorted],
        "ocf": [combined.get(l, {}).get("ocf") for l in labels_sorted],
        "icf": [combined.get(l, {}).get("icf") for l in labels_sorted],
        "fin_cf": [combined.get(l, {}).get("fin_cf") for l in labels_sorted],
        "capex": [combined.get(l, {}).get("capex") for l in labels_sorted],
        "fcf": [fcf_of(l) for l in labels_sorted],
        "cash_end": [combined.get(l, {}).get("cash_end") for l in labels_sorted],
    }


def fetch_quarterly_full(corp_code, key, stock_code, fs_div, quarters=12):
    """최근 quarters개 분기의 매출·영업이익·순이익·OCF·ICF·CFF·CapEx·기말현금
    — 최초 조회이거나 CALC_VERSION이 바뀐 경우의 전체 재조회 경로. 매출·
    영업이익·순이익은 DART가 분기·반기·3분기 보고서에서 직접 제공하는 당기누적
    (thstrm_add_amount) 필드로 역산한다(`_split_flow_cum`) — 회사별로 "3개월
    공시"인지 "누적 공시"인지 추측이 필요 없다(예전엔 Naver 실측치와 비교해
    추측했는데, Naver 데이터가 부실한 회사에서 추측이 틀리는 사고가 있었음).
    Naver는 그래도 더 최신이거나 오차가 적을 수 있어 마지막에 신뢰 값으로
    덮어쓰는 보정 용도로만 계속 사용한다. 같은 로직으로 다음 분기만 갱신하는
    흔한 경우는 fetch_quarterly_incremental()이 최근 1~2개년만 재조회해 담당한다."""
    naver_q = fetch_quarterly(stock_code, quarters=8)
    naver_map = {lbl: (rev, op) for lbl, rev, op in naver_q}

    this_year = datetime.now().year
    codes = ["11013", "11012", "11014", "11011"]  # 1Q, 반기, 3Q, 사업보고서
    n_years = quarters // 4 + 2
    raw_by_year = {}
    for year in range(this_year, this_year - n_years, -1):
        rows = {rc: _report_raw(corp_code, key, year, rc, fs_div) for rc in codes}
        if all(v is None for v in rows.values()):
            continue
        raw_by_year[year] = rows

    combined = {}
    for year, rows in raw_by_year.items():
        combined.update(_year_quarter_metrics(rows, codes, year))

    _apply_naver_fallback(combined, naver_map)
    labels_sorted = _trailing_window(combined, quarters)
    return _quarterly_result(combined, labels_sorted)


def _to_num(v):
    """'23.04배', '0.59%', '285,000' → float."""
    if v is None:
        return None
    s = re.sub(r"[^\d.\-]", "", str(v))
    if s in ("", "-", "."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_krw(s):
    """'1,666조 1,894억' → 원(float)."""
    if not s:
        return None
    won = 0.0
    m_jo = re.search(r"([\d,]+)\s*조", s)
    m_eok = re.search(r"([\d,]+)\s*억", s)
    if m_jo:
        won += float(m_jo.group(1).replace(",", "")) * 1e12
    if m_eok:
        won += float(m_eok.group(1).replace(",", "")) * 1e8
    return won if won else None


def fetch_price_naver(stock_code):
    """Naver 모바일 API 현재가·시가총액·PER·PBR·배당수익률·컨센서스 목표가.

    DART corpCode.xml에는 지주사 완전자회사로 편입되며 별도상장이 폐지된 회사도
    옛 종목코드가 그대로 남아있는 경우가 있다(실사고: 신한은행 000010 — 2001년
    지주회사 전환 후 신한지주 100% 자회사가 되며 상장폐지, 실거래 시세 없음).
    이런 코드는 Naver가 200이 아닌 응답(예: 409 StockConflict)을 주므로 감지해
    "조회 실패"가 아니라 "애초에 시세가 없는 종목"임을 결과에 표시한다."""
    try:
        r = requests.get(
            f"https://m.stock.naver.com/api/stock/{stock_code}/integration",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code != 200:
            return {"name": None, "price": None, "market_cap_str": None,
                    "market_cap_won": None, "per": None, "pbr": None,
                    "dividend_yield": None, "target_price": None,
                    "not_listed": True}
        j = r.json()
        deal = (j.get("dealTrendInfos") or [{}])[0]
        total = {i.get("code"): i.get("value") for i in j.get("totalInfos", [])}
        cons = j.get("consensusInfo") or {}
        return {
            "name": j.get("stockName"),
            "price": _to_num(deal.get("closePrice")),
            "market_cap_str": total.get("marketValue"),
            "market_cap_won": _parse_krw(total.get("marketValue")),
            "per": _to_num(total.get("per")),
            "pbr": _to_num(total.get("pbr")),
            "dividend_yield": _to_num(total.get("dividendYieldRatio")),
            "target_price": _to_num(cons.get("priceTargetMean")),
        }
    except Exception:
        return {"name": None, "price": None, "market_cap_str": None,
                "market_cap_won": None, "per": None, "pbr": None,
                "dividend_yield": None, "target_price": None}


DATA_GO_KR_URL = "https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo"


def _format_market_cap_str(won):
    """마켓캡(원)을 Naver와 같은 '1,666조 1,894억' 형식 문자열로 되돌린다
    (_parse_krw()의 역변환). 화면·xlsx가 이미 이 문자열 형식을 그대로 표시하고
    있으므로, 시세 소스가 Naver에서 공공데이터포털로 바뀌어도 표시 형식은 그대로
    유지해 프론트엔드를 건드릴 필요가 없게 한다."""
    if not won:
        return None
    won_i = int(round(won))
    jo, rem = divmod(won_i, 10 ** 12)
    eok = rem // (10 ** 8)
    parts = []
    if jo:
        parts.append(f"{jo:,}조")
    if eok or not parts:
        parts.append(f"{eok:,}억")
    return " ".join(parts)


def fetch_price_official(stock_code):
    """공공데이터포털 금융위원회_주식시세정보(GetStockSecuritiesInfoService)로
    현재가·시가총액을 받는다. Naver와 달리 PER·PBR·배당수익률·컨센서스목표가는
    이 API가 아예 제공하지 않는다 — 억지로 다른 곳에서 긁어오지 않고 정직하게
    None으로 둔다(PER·PBR은 호출부 _assemble_kr가 시가총액/DART 순이익·자본총계로
    자체 계산해서 채운다; 배당수익률은 연간 DPS 표로 이미 노출되고 있고, 컨센서스
    목표가는 사실상 무료/라이선스 소스가 없어 상승여력도 함께 공란이 되는 게
    맞다).

    주말·공휴일에는 당일 시세가 없으므로(장 마감일에만 데이터가 생성됨) basDt를
    오늘부터 최대 9영업일 전까지 하루씩 물러나며 데이터가 나올 때까지 시도한다.
    """
    key = _load_data_go_kr_key()
    empty = {"name": None, "price": None, "market_cap_str": None,
             "market_cap_won": None, "per": None, "pbr": None,
             "dividend_yield": None, "target_price": None,
             "not_listed": True}
    if not key:
        return empty
    try:
        # 서버는 UTC로 돈다 — 한국 기준일(basDt)을 맞추려면 KST(UTC+9)로 변환.
        today_kst = datetime.now(timezone.utc) + timedelta(hours=9)
        for back in range(10):
            bas_dt = (today_kst - timedelta(days=back)).strftime("%Y%m%d")
            r = requests.get(
                DATA_GO_KR_URL,
                params={
                    "serviceKey": key,
                    "numOfRows": 1,
                    "pageNo": 1,
                    "resultType": "json",
                    "likeSrtnCd": stock_code,
                    "basDt": bas_dt,
                },
                timeout=10,
            )
            if r.status_code != 200:
                continue
            j = r.json()  # 인증 실패 시 resultType=json을 무시하고 XML을 주는
                          # 경우가 있어 여기서 ValueError가 날 수 있음 — 아래
                          # except Exception이 받아 empty로 안전하게 내려간다.
            body = ((j.get("response") or {}).get("body")) or {}
            items = body.get("items")
            item = items.get("item") if isinstance(items, dict) else None
            if isinstance(item, list):
                item = item[0] if item else None
            if not isinstance(item, dict):
                continue  # 그 날짜엔 데이터 없음(휴장일 등) — 하루 더 물러남
            mktcap = _to_num(item.get("mrktTotAmt"))
            return {
                "name": item.get("itmsNm"),
                "price": _to_num(item.get("clpr")),
                "market_cap_str": _format_market_cap_str(mktcap),
                "market_cap_won": mktcap,
                "per": None,   # 이 API는 미제공 — _assemble_kr가 자체계산
                "pbr": None,   # 이 API는 미제공 — _assemble_kr가 자체계산
                "dividend_yield": None,   # 미제공(연간 DPS 표로 별도 노출)
                "target_price": None,     # 컨센서스는 무료/라이선스 소스 없음
            }
        return empty  # 10일을 물러나도 못 찾음 — 상장폐지 등과 동일하게 표시
    except Exception:
        return empty


def fetch_price(stock_code):
    """현재가·시가총액(·PER/PBR/배당수익률/컨센서스) 조회 디스패처.

    DATA_GO_KR_KEY가 .env에 있으면 공공데이터포털(공식/라이선스 데이터)을 쓰고,
    없으면 기존 Naver 경로를 그대로 쓴다 — 공개 출시 전 Naver 재배포 ToS 문제를
    해결하되, 키가 아직 없는 지금 이 순간 서비스가 절대 깨지면 안 되기 때문에
    반드시 이 조건 분기 하나로만 갈아끼운다(호출부 build_for/build_for_incremental
    은 전혀 손대지 않아도 됨)."""
    if official_price_enabled():
        return fetch_price_official(stock_code)
    return fetch_price_naver(stock_code)


def _score_card(roe, rev_growth, debt_ratio, fcf_yield, total_return, rule_of_40=None,
                rule_of_40_note=None):
    """5축 투자 스코어카드(각 0~2점, 총 10점) + Rule of 40(참고용, 배점에는 미포함).
    기준: ROE ≥15:2/≥8:1, 매출증가율 ≥10:2/≥0:1, 부채비율 ≤100:2/≤200:1,
          FCF Yield ≥5:2/≥2:1, 주주환원율 ≥4:2/≥2:1.
    Rule of 40 = 매출증가율(%) + FCF마진(%) — 원래 SaaS/성장기업 벤치마크(합 40 이상이면
    성장과 수익성의 균형이 양호)라 절대적 채점기준(0~2점화)은 이 회사 유형 전반에
    무리이므로, 5축 배점과 분리해 참고 지표로만 함께 표시한다.
    rule_of_40_note: 금융업 등 Rule of 40이 업종 특성상 부적합해 값을 제공하지
    않을 때(rule_of_40=None과 함께) 그 이유를 담는다 — is_financial_sector_kr/
    _is_financial_sector_us 판정 결과에 따라 호출부(_assemble_kr/build)가 채운다."""
    def band(v, hi, lo, reverse=False):
        if v is None:
            return None
        if reverse:  # 낮을수록 좋음 (부채비율)
            if v <= hi:
                return 2
            if v <= lo:
                return 1
            return 0
        if v >= hi:
            return 2
        if v >= lo:
            return 1
        return 0

    axes = [
        {"label": "수익성 ROE", "value": roe, "criteria": "≥15:2 / ≥8:1",
         "score": band(roe, 15, 8)},
        {"label": "성장성 매출증가", "value": rev_growth, "criteria": "≥10:2 / ≥0:1",
         "score": band(rev_growth, 10, 0)},
        {"label": "안정성 부채비율", "value": debt_ratio, "criteria": "≤100:2 / ≤200:1",
         "score": band(debt_ratio, 100, 200, reverse=True)},
        {"label": "밸류 FCF Yield", "value": fcf_yield, "criteria": "≥5:2 / ≥2:1",
         "score": band(fcf_yield, 5, 2)},
        {"label": "주주환원율", "value": total_return, "criteria": "≥4:2 / ≥2:1",
         "score": band(total_return, 4, 2)},
    ]
    scored = [a["score"] for a in axes if a["score"] is not None]
    total = sum(scored) if scored else None
    if total is None:
        signal = None
    elif total >= 8:
        signal = "매력적"
    elif total >= 5:
        signal = "중립"
    else:
        signal = "주의"
    return {"axes": axes, "total": total, "signal": signal, "rule_of_40": rule_of_40,
            "rule_of_40_note": rule_of_40_note}


def compute_rule_of_40(q_revenue, q_fcf):
    """Rule of 40 = (분기 매출 YoY 성장률 %) + (그 분기 FCF마진 %).

    국내(finance_dart._assemble_kr)·해외(finance_edgar.build) 공용 — 계산 로직이
    갈라지면 한쪽만 고친 뒤 다른 쪽을 빠뜨리는 사고가 나므로 여기 한 곳에만 둔다.

    앵커(기준 분기)를 맨 끝[-1]에 고정하지 않고, 뒤에서부터 훑어 다음 세
    조건을 모두 만족하는 가장 최근 분기를 찾는다: 그 분기 매출·FCF가 모두
    존재하고, 1년전 같은 분기(i-4) 매출도 존재(0 아님). 실사고: 코카콜라(KO)는
    최신 분기(26Q1)의 매출은 이미 올라와 있는데 FCF는 아직 현금흐름표가
    공시되지 않아 None이다(매출이 현금흐름표보다 먼저 확정되는 공시 관행 —
    드문 일이 아니라 반복되는 패턴). 이걸 [-1]에 고정해 계산하면 그 직전
    분기(25Q4)는 매출·FCF·1년전 비교분(24Q4)까지 전부 있어 완전히 계산
    가능한데도 rule_of_40 전체가 None이 돼버린다. 최신 완전분기로 슬라이딩
    하는 이 함수를 쓰면 그 25Q4로 자동 이동해 정직하게 계산한다.

    YoY(1년전 같은 분기 대비)를 쓰는 이유는 직전분기 대비(QoQ)가 아니라
    계절성 왜곡을 피하기 위함이다 — 예를 들어 연말 성수기가 있는 업종은
    QoQ만으로는 실제 성장 모멘텀과 계절 효과를 구분할 수 없다.
    """
    if not q_revenue or not q_fcf:
        return None
    n = min(len(q_revenue), len(q_fcf))
    for i in range(n - 1, -1, -1):
        if i - 4 < 0:
            break
        rev_i, fcf_i, rev_prior = q_revenue[i], q_fcf[i], q_revenue[i - 4]
        if rev_i is None or fcf_i is None or rev_prior in (None, 0):
            continue
        q_rev_growth = (rev_i - rev_prior) / rev_prior * 100
        q_fcf_margin = fcf_i / rev_i * 100
        return round(q_rev_growth + q_fcf_margin, 2)
    return None


def build(query, market="kr"):
    """CLI/직접 호출용 — 캐시를 거치지 않고 항상 새로 조회한다.
    웹 경로(캐시 적용)는 finance_worker.py가 resolve_corp + get_cached + build_for를 사용한다."""
    key = _load_key()
    if not key:
        raise RuntimeError(f"DART_API_KEY가 설정되지 않았습니다 (환경변수 또는 {ENV_FILE}).")
    corp_code, corp_name, stock_code = resolve_corp(query, key)
    if not corp_code:
        raise RuntimeError(f"'{query}' 종목을 DART에서 찾지 못했습니다.")
    return build_for(corp_code, corp_name, stock_code, key)


def _annual_window(annual):
    """실데이터가 있는 최신 연도를 기준으로 캘린더상 연속 5개년을 확정한다
    (전체·증분 재조회 공용). DART에 아예 공시가 없는 연도(실사고: 신한지주
    2021/2022 — CFS·OFS 둘 다 '013 데이터없음')는 그 칸만 정직하게 공란으로
    남긴다 — 데이터가 있는 연도만 모아 칸 수를 줄이지 않는다."""
    # 금융지주 등은 "매출액/영업수익" 총계 계정 없이 이자수익 등 세부항목만 공시
    # (실사고: 신한지주 — revenue 기준으로만 거르면 전 연도가 탈락해 결과가 비었음).
    # 영업이익·순이익이 있으면 유효 연도로 인정하고 매출은 공란으로 정직하게 표시.
    data_years = [
        y for y in annual
        if any(annual[y].get(k) is not None
               for k in ("revenue", "operating_income", "net_income"))
    ]
    latest = max(data_years) if data_years else datetime.now().year - 1
    return list(range(latest - 4, latest + 1))


def build_for(corp_code, corp_name, stock_code, key):
    """전체 재조회 — 최초 조회이거나 CALC_VERSION이 바뀐 경우에만 쓴다(계산
    로직이 바뀌면 과거 데이터도 새 로직으로 다시 검증해야 하므로 부분재사용 금지).
    같은 로직으로 다음 분기 재조회하는 흔한 경우는 build_for_incremental()이
    담당한다."""
    annual, fs_label = fetch_annual(corp_code, key)
    fs_div = "CFS" if fs_label == "연결" else "OFS"
    years_sorted = _annual_window(annual)
    price = fetch_price(stock_code)
    dividends = fetch_dividends(corp_code, key)
    treasury = fetch_treasury(corp_code, key)
    shares = fetch_shares(corp_code, key)
    qfull = fetch_quarterly_full(corp_code, key, stock_code, fs_div)
    return _assemble_kr(corp_code, corp_name, stock_code, fs_label, fs_div,
                        years_sorted, annual, qfull, price, dividends, treasury, shares, key)


def _assemble_kr(corp_code, corp_name, stock_code, fs_label, fs_div,
                 years_sorted, annual, qfull, price, dividends, treasury, shares, key):
    """연간·분기 원자료(annual/qfull)와 배당·자사주·시세를 최종 payload로 조립한다
    — 비율·밸류에이션·스코어 계산 로직은 전체재조회(build_for)와 증분재조회
    (build_for_incremental) 양쪽에서 완전히 동일해야 하므로 이 함수 하나로
    공유한다(두 경로가 서로 다른 계산식으로 갈라지는 사고를 원천 차단)."""

    def col(metric):
        return [annual.get(y, {}).get(metric) for y in years_sorted]

    revenue = col("revenue")
    op = col("operating_income")
    ni = col("net_income")
    eq = col("equity")
    debt = col("debt")

    def ratio(a, b, mul=100):
        out = []
        for x, y in zip(a, b):
            out.append(round(x / y * mul, 1) if (x is not None and y not in (None, 0)) else None)
        return out

    def yoy(vals):
        out = [None]
        for i in range(1, len(vals)):
            a, b = vals[i], vals[i - 1]
            out.append(round((a - b) / b * 100, 1) if (a is not None and b) else None)
        return out

    net_margin = ratio(ni, revenue)
    revenue_growth = yoy(revenue)

    # 밸류에이션: PER·PBR·배당수익률은 (Naver 모드에서는) 직접값, PSR은 시총/매출로 계산
    per = price.get("per")
    pbr = price.get("pbr")
    div_yield = price.get("dividend_yield")
    psr = None
    mktcap_won = price.get("market_cap_won")

    # 공공데이터포털(공식) 모드에서는 fetch_price_official이 PER·PBR을 아예
    # None으로 채워 온다(그 API가 제공하지 않으므로) — 이 경우 여기서 우리가
    # 직접 계산한다: per = 시가총액 ÷ 순이익(연간, 억원→원 환산 1e8배),
    # pbr = 시가총액 ÷ 자본총계. 실사고 배경: 기존 Naver 값은 TTM·지배주주지분
    # 기준인데 화면에 표시되는 순이익·자본총계는 DART 연결 전체(비지배지분 포함)
    # 연간(FY) 기준이라 기준이 서로 달라 사용자가 표시된 두 숫자로 PER·PBR을
    # 재계산해도 화면 값과 일치하지 않는 혼란이 있었다. 자체계산하면 화면에 보이는
    # 시가총액·순이익·자본총계 그 숫자들로 그대로 재현 가능한 값이 되어 내적
    # 일관성이 생긴다 — 이는 임시방편이 아니라 진짜 개선이다.
    ni_latest = ni[-1] if ni else None
    eq_latest = eq[-1] if eq else None
    if per is None and mktcap_won and ni_latest not in (None, 0):
        per = round(mktcap_won / (ni_latest * 1e8), 2)
    if pbr is None and mktcap_won and eq_latest not in (None, 0):
        pbr = round(mktcap_won / (eq_latest * 1e8), 2)
    if mktcap_won and revenue and revenue[-1]:
        psr = round(mktcap_won / (revenue[-1] * 1e8), 2)
    fcf_last = col("fcf")[-1] if col("fcf") else None
    fcf_yield = None
    if mktcap_won and fcf_last is not None:
        fcf_yield = round(fcf_last * 1e8 / mktcap_won * 100, 2)
    upside = None
    if price.get("target_price") and price.get("price"):
        upside = round((price["target_price"] - price["price"]) / price["price"] * 100, 2)

    # 배당·자사주 (연간 표와 동일한 years_sorted 축)
    div_dps = [dividends.get(y, {}).get("dps") for y in years_sorted]
    div_payout = [dividends.get(y, {}).get("payout") for y in years_sorted]
    div_cash_total = [dividends.get(y, {}).get("cash_total") for y in years_sorted]
    treasury_shares = [treasury.get(y, {}).get("shares") for y in years_sorted]
    treasury_retired = [treasury.get(y, {}).get("retired") for y in years_sorted]
    treasury_acquired = [treasury.get(y, {}).get("acquired") for y in years_sorted]
    treasury_disposed = [treasury.get(y, {}).get("disposed") for y in years_sorted]
    buyback_amt = col("buyback_amt")
    total_shares = [(shares.get(y) or {}).get("outstanding") for y in years_sorted]
    total_issued = [(shares.get(y) or {}).get("issued") for y in years_sorted]

    # 총주주환원율: 과거 연도는 그 해 시가총액을 알 수 없어 계산하지 않음(추정 금지).
    # 최근연도(현재)만 현재 시가총액 기준으로 산출.
    total_return_pct = [None] * len(years_sorted)
    latest_return = None
    if years_sorted and mktcap_won:
        div_amt = div_cash_total[-1]  # 억원
        buy_amt = buyback_amt[-1]  # 억원
        parts = [v for v in (div_amt, buy_amt) if v is not None]
        if parts:
            latest_return = round(sum(parts) * 1e8 / mktcap_won * 100, 2)
            total_return_pct[-1] = latest_return

    # Rule of 40은 연간(FY) 기준이 아니라 "최근 발표 분기"의 전년동기대비(YoY)
    # 매출성장률 + 최근 분기 FCF마진으로 계산한다 — 실사고: 팔란티어가 분기실적을
    # 발표한 다음날 연간(FY2025) 기준 값(103.1)을 보여줬는데, 방금 나온 분기(예:
    # 26Q2)는 연간 집계에 아직 반영되지 않아(다음 사업보고서까지 대기) 실적발표
    # 직후의 실제 모멘텀이 전혀 안 잡혔다. 분기 YoY 성장률(같은 분기 1년전 대비,
    # 직전분기 대비 QoQ가 아님 — 계절성 왜곡 방지)로 바꾸니 사용자가 제시한 실제
    # 값(155)과 정확히 일치(92.85%+62.08%=154.9) — 실적발표 직후 시점성이 핵심인
    # 지표라 분기 기준이 맞다.
    # 기준 분기를 [-1](최신)에 고정하지 않고 compute_rule_of_40이 뒤에서부터
    # "매출·FCF·1년전매출이 모두 있는" 가장 최근 분기로 슬라이딩한다 — 이유와
    # 실사고(코카콜라 26Q1)는 그 함수 docstring 참고.
    q_rev = qfull.get("revenue") or []
    q_fcf = qfull.get("fcf") or []
    rule_of_40 = compute_rule_of_40(q_rev, q_fcf)

    # 은행·보험·지주 등 금융업은 예금·대출·보험부채 변동이 영업활동현금흐름으로
    # 잡혀 Rule of 40이 노이즈에 불과하므로(자세한 배경은 is_financial_sector_kr
    # docstring 참고) 판정 결과에 따라 값을 통째로 숨기고 이유를 note로 남긴다.
    # is_financial_sector_kr 자체가 API 실패 시 False를 반환하므로(데이터를
    # 보여주는 쪽 우선), 여기서 별도 try/except는 불필요.
    is_financial = is_financial_sector_kr(corp_code, key)
    rule_of_40_note = None
    if is_financial:
        rule_of_40 = None
        rule_of_40_note = ("은행·보험·지주 등 금융업은 예금·대출·보험부채 변동이 "
                            "영업활동현금흐름으로 분류되는 업종 특성상 Rule of 40 "
                            "산정이 부적합해 제공하지 않습니다.")

    score = _score_card(
        roe=ratio(ni, eq)[-1] if ni and eq else None,
        rev_growth=revenue_growth[-1] if revenue_growth else None,
        debt_ratio=ratio(debt, eq)[-1] if debt and eq else None,
        fcf_yield=fcf_yield,
        total_return=latest_return,
        rule_of_40=rule_of_40,
        rule_of_40_note=rule_of_40_note,
    )

    return {
        "filled": True,
        "money_unit": "억원",
        "_fs_div": fs_div,  # 증분 재조회가 CFS/OFS 재탐지 없이 그대로 재사용(내부용, UI 미노출)
        "company": {
            "name": corp_name or price.get("name"),
            "ticker": stock_code,
            "market": "KR",
            "price": price.get("price"),
            "market_cap": price.get("market_cap_str"),
            "currency": "KRW",
            "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        },
        "years": [str(y) for y in years_sorted],
        "quarters": qfull["labels"],
        "annual": {
            "revenue": revenue, "operating_income": op, "net_income": ni,
            "equity": eq, "debt": debt,
            "op_margin": ratio(op, revenue), "net_margin": net_margin,
            "roe": ratio(ni, eq), "debt_ratio": ratio(debt, eq),
            "revenue_growth": revenue_growth,
        },
        "cashflow": {"ocf": col("ocf"), "capex": col("capex"),
                     "fcf": col("fcf"), "icf": col("icf"), "fin_cf": col("fin_cf"),
                     "fx_effect": col("fx_effect"),
                     "cash_end": col("cash_end"),
                     "da": [None] * len(years_sorted)},  # DART 요약재무제표 미제공
        "quarterly": {
            "revenue": qfull["revenue"], "operating_income": qfull["op"],
            "net_income": qfull["ni"],
            "op_margin": ratio(qfull["op"], qfull["revenue"]),
        },
        "quarterly_cashflow": {
            "ocf": qfull["ocf"], "capex": qfull["capex"],
            "fcf": qfull["fcf"], "cash_end": qfull["cash_end"],
            "icf": qfull["icf"], "fin_cf": qfull["fin_cf"],
        },
        "dividends": {"dps": div_dps, "payout": div_payout, "cash_total": div_cash_total},
        "treasury": {
            "total_issued": total_issued,
            "total_shares": total_shares, "treasury_shares": treasury_shares,
            "buyback_amt": buyback_amt, "retired_qty": treasury_retired,
            "acquired_qty": treasury_acquired, "disposed_qty": treasury_disposed,
            "total_return_pct": total_return_pct,
        },
        "valuation": {"per": per, "pbr": pbr, "psr": psr,
                      "ev_ebitda": None, "dividend_yield": div_yield,
                      "fcf_yield": fcf_yield, "upside": upside,
                      "sector_per": None, "target_price": price.get("target_price")},
        "score": score,
        "price_series": {"labels": [], "values": []},
        "sources": [f"DART OpenAPI (corp_code={corp_code}, {fs_label} 사업보고서)",
                    "배당: 배당에관한사항, 자사주: 자기주식취득처분현황, 유통주식수: 주식의총수현황(발행총수-자기주식수)",
                    "분기: Naver 최근분기 + DART 분기보고서(관례 자동판별 보완)",
                    ("현재가·시가총액: 공공데이터포털 금융위원회_주식시세정보 "
                     "(GetStockSecuritiesInfoService); PER·PBR·컨센서스목표가는 이 API가 "
                     "제공하지 않아 PER·PBR은 시가총액÷DART 연결 순이익·자본총계로 자체 "
                     "계산하고, 컨센서스목표가(및 상승여력)는 무료·라이선스 소스가 없어 제공하지 "
                     "않는다"
                     if official_price_enabled() else
                     "현재가·PER·PBR·컨센서스목표가: Naver Finance"),
                    "감가상각비(D&A)는 DART 요약재무제표에 별도 항목 없어 미제공",
                    "총주주환원율은 과거 연도 시가총액 데이터 없어 최근연도만 계산",
                    ("PER·PBR은 시가총액÷DART 연결 순이익·자본총계로 자체 계산했다 "
                     "(공공데이터포털은 PER·PBR을 제공하지 않음) — 화면에 표시된 시가총액· "
                     "순이익·자본총계 숫자로 그대로 재현 가능"
                     if official_price_enabled() else
                     "PER·PBR·배당수익률은 Naver 제공값(TTM·지배주주지분 기준)이고 "
                     "순이익·자본총계는 DART 연결 전체(비지배지분 포함) 연간(FY) 기준이라 "
                     "기준이 서로 달라, 표시된 순이익·자본총계로 PER·PBR을 직접 재계산해도 "
                     "화면에 표시된 값과 정확히 일치하지 않는다")],
        "note": ("이 종목은 별도로 상장되어 있지 않아(지주회사 등의 완전자회사이거나 "
                 "상장폐지) 현재가·시가총액·PER 등 시세 기반 지표를 제공할 수 없습니다. "
                 "재무제표(매출·이익·재무상태)는 DART 공시 기준 정상 제공됩니다."
                 if price.get("not_listed") else None),
    }


def fetch_quarterly_incremental(corp_code, key, stock_code, fs_div, prev, quarters=12):
    """직전 payload(prev)의 분기 데이터를 이어받아 당해년도·직전년도(회계연도
    경계에서 직전년도 4분기가 사업보고서로 막 확정되는 시점을 커버하기 위함)만
    다시 조회해 병합한다 — 오래된 분기(연도)는 이미 확정된 값이라 재조회가
    불필요하다(실측: 전체재조회 20회 DART 호출 → 8회로 축소)."""
    naver_q = fetch_quarterly(stock_code, quarters=8)
    naver_map = {lbl: (rev, op) for lbl, rev, op in naver_q}

    prev_labels = prev.get("quarters", [])
    pq = prev.get("quarterly", {})
    pqc = prev.get("quarterly_cashflow", {})
    combined = {}
    for i, lbl in enumerate(prev_labels):
        combined[lbl] = {
            "revenue": _at(pq.get("revenue"), i), "op": _at(pq.get("operating_income"), i),
            "ni": _at(pq.get("net_income"), i),
            "ocf": _at(pqc.get("ocf"), i), "icf": _at(pqc.get("icf"), i),
            "fin_cf": _at(pqc.get("fin_cf"), i),
            "capex": _at(pqc.get("capex"), i), "cash_end": _at(pqc.get("cash_end"), i),
        }

    this_year = datetime.now().year
    codes = ["11013", "11012", "11014", "11011"]
    for year in (this_year - 1, this_year):
        rows = {rc: _report_raw(corp_code, key, year, rc, fs_div) for rc in codes}
        if all(v is None for v in rows.values()):
            continue
        combined.update(_year_quarter_metrics(rows, codes, year))

    _apply_naver_fallback(combined, naver_map)
    labels_sorted = _trailing_window(combined, quarters)
    return _quarterly_result(combined, labels_sorted)


def _validate_incremental_shape(result):
    """증분 재조회 결과의 배열 길이가 전부 일치하는지만 검사한다(값 자체의
    정합성은 보지 않는다 — 갱신으로 값이 달라지는 건 정상이다. 병합 로직
    버그로 배열 길이가 어긋나는 구조적 사고만 잡는 게 목적). 문제가 있으면
    True를 반환해 호출부(worker)가 전체 재조회로 안전하게 폴백하게 한다."""
    n_years = len(result.get("years", []))
    n_q = len(result.get("quarters", []))
    if n_years != 5 or n_q != 12:
        return True
    for sec in ("annual", "cashflow", "dividends", "treasury"):
        for k, vals in result.get(sec, {}).items():
            if isinstance(vals, list) and len(vals) != n_years:
                return True
    for sec in ("quarterly", "quarterly_cashflow"):
        for k, vals in result.get(sec, {}).items():
            if isinstance(vals, list) and len(vals) != n_q:
                return True
    return False


def build_for_incremental(corp_code, corp_name, stock_code, key, prev):
    """증분 재조회 — 직전 payload(prev, 같은 CALC_VERSION에서 만들어진 결과)를
    이어받아 새로 생겼을 수 있는 최근 데이터만 재조회한다. 계산 로직이 안
    바뀐 상태에서 분기만 넘어간 흔한 경우의 DART 호출을 크게 줄인다(실측:
    전체재조회 약 47회 → 약 10회 내외).

    계산 로직이 바뀐 경우(CALC_VERSION 상승)는 이 함수를 절대 쓰지 않고
    반드시 build_for()로 전량 재조사한다(worker에서 분기) — 과거 데이터가
    옛(고쳐지기 전) 로직으로 계산된 채 남아있으면 안 되기 때문이다. 병합
    결과가 구조적으로 이상하면(_validate_incremental_shape) 호출부가
    build_for()로 폴백할 수 있도록 예외를 던진다 — 잘못된 값을 조용히
    캐싱하지 않는다."""
    fs_div = prev.get("_fs_div")
    if fs_div not in ("CFS", "OFS"):
        raise ValueError("prev payload에 _fs_div가 없음 — 증분 재조회 불가(구버전 캐시)")
    fs_label = "연결" if fs_div == "CFS" else "별도"

    annual, dividends, treasury, shares, years_sorted = _annual_incremental(corp_code, key, fs_div, prev)
    price = fetch_price(stock_code)
    qfull = fetch_quarterly_incremental(corp_code, key, stock_code, fs_div, prev)

    result = _assemble_kr(corp_code, corp_name, stock_code, fs_label, fs_div,
                          years_sorted, annual, qfull, price, dividends, treasury, shares, key)
    if _validate_incremental_shape(result):
        raise RuntimeError("증분 재조회 결과 구조 이상 — 전체 재조회로 폴백 필요")
    return result


# --- 캐시 (finance_cache) ---
# 같은 종목을 다시 조회하면 저장된 결과를 재사용하고, 분기/연도가 바뀌어 새 공시가
# 나올 수 있는 시점에만 다시 취득한다. (market, ticker) 단위로 저장.

def current_period_key():
    """캘린더 분기 키. 새 분기로 넘어가면 캐시를 무효화해 재조회를 유도한다."""
    now = datetime.now(timezone.utc)
    q = (now.month - 1) // 3 + 1
    return f"{now.year}Q{q}"


def get_cached(market, ticker):
    from db import get_cursor
    with get_cursor() as cur:
        cur.execute(
            "SELECT payload, summary, xlsx_path, period_key, fetched_at, calc_version "
            "FROM finance_cache WHERE market = %s AND ticker = %s",
            (market, ticker),
        )
        return cur.fetchone()


def is_cache_fresh(cached, period_key):
    """같은 분기(period_key)이면서 계산 로직 버전(calc_version)도 현재와
    같아야 '신선'하다고 본다 — 로직을 고친 뒤엔 버전이 달라 자동으로
    stale 판정되어 다음 분석 요청 시 새 로직으로 재조회된다."""
    if not cached:
        return False
    return (cached["period_key"] == period_key
            and (cached.get("calc_version") or 0) == CALC_VERSION)


# Phase 1 데이터 격리 이전에는 이 테이블이 전역 캐시 겸 '최근 조회' UI 목록을
# 겸했기 때문에 20으로 좁게 잡혀 있었다(사용자끼리 서로의 조회 이력을 밀어냄).
# 이제 '최근 조회'는 user_views(사용자별, 20개 캡)가 전담하고 finance_cache는
# 순수 공유 데이터 캐시(DART/EDGAR 재호출 절약)로만 쓰이므로 훨씬 넉넉히 잡아도
# 된다 — 500행이면 xlsx 산출물(건당 약 30KB)을 합쳐도 약 15MB로 무시할 수준.
CACHE_QUEUE_SIZE = 500


def save_cache(market, ticker, payload, summary=None, xlsx_path=None):
    from db import get_cursor
    import json as _json
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO finance_cache (market, ticker, period_key, payload, summary, xlsx_path, fetched_at, calc_version)
            VALUES (%s, %s, %s, %s, %s, %s, now(), %s)
            ON CONFLICT (market, ticker) DO UPDATE
            SET period_key = EXCLUDED.period_key, payload = EXCLUDED.payload,
                summary = EXCLUDED.summary, xlsx_path = EXCLUDED.xlsx_path, fetched_at = now(),
                calc_version = EXCLUDED.calc_version
            """,
            (market, ticker, current_period_key(), _json.dumps(payload), summary, xlsx_path, CALC_VERSION),
        )
    _evict_old_cache(CACHE_QUEUE_SIZE)


def _evict_old_cache(limit):
    """'최근 조회' 큐는 최대 limit개만 유지 — 초과분은 가장 오래 전에 조회한
    (fetched_at 오름차순) 항목부터 제거한다. 재조회(save_cache)는 fetched_at을
    갱신해 큐 최상단으로 이동시키므로, 실제로 오래 방치된 종목만 밀려난다.
    관련 xlsx 산출물도 함께 삭제해 고아 파일이 쌓이지 않게 한다."""
    from db import get_cursor
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, xlsx_path FROM finance_cache "
            "WHERE id NOT IN (SELECT id FROM finance_cache ORDER BY fetched_at DESC LIMIT %s)",
            (limit,),
        )
        evicted = cur.fetchall()
        if evicted:
            cur.execute(
                "DELETE FROM finance_cache WHERE id NOT IN "
                "(SELECT id FROM finance_cache ORDER BY fetched_at DESC LIMIT %s)",
                (limit,),
            )
    for row in evicted:
        path = row["xlsx_path"]
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except Exception:
                pass


if __name__ == "__main__":
    import sys, json
    print(json.dumps(build(sys.argv[1]), ensure_ascii=False, indent=2))
