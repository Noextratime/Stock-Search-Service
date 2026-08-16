#!/usr/bin/env python3
"""재무분석 백그라운드 워커.

webui.service(샌드박스, 홈 읽기전용) 밖에서 독립 실행되며 finance_jobs 큐를 폴링해
기존 Hermes 재무분석 스킬을 헤드리스로 돌리고, 산출 xlsx를 파싱해 결과를 DB에 기록한다.

흐름: queued → running → (hermes 스킬 실행 → xlsx 산출 → recalc → parse) → done/error
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import psutil
import psycopg2
import psycopg2.extras

# 앱 모듈(finance_*, paths)이 설치된 위치. 이 한 줄만은 paths.py를 쓸 수 없다 —
# paths.py 자체가 여기 얹은 경로에 있기 때문(닭과 달걀). 그래서 paths.app_dir()과
# 동일한 환경변수·기본값을 여기서 직접 읽는다.
sys.path.insert(0, os.environ.get("FINLENS_APP_DIR", "").strip() or "/opt/webui/app")
import paths  # noqa: E402
import finance_parse  # noqa: E402
import finance_dart  # noqa: E402
import finance_edgar  # noqa: E402

DSN = "dbname=webui user=ubuntu"
# 아래 경로는 전부 환경변수로 오버라이드 가능(paths.py). 미설정 시 기본값은
# 기존 배포와 동일하게 해석되므로 동작은 달라지지 않는다.
HERMES = str(paths.agent_bin())
HERMES_PY = str(paths.agent_python())
SKILL_KR = "korea-stock-financial-analysis"
SKILL_US = "global-stock-financial-analysis"
RECALC_KR = str(paths.skills_dir() / SKILL_KR / "scripts" / "recalc.py")
SONNET = "global.anthropic.claude-sonnet-4-5-20250929-v1:0"
BASE = paths.data_dir()
WORK = BASE / "work"
OUT = BASE / "out"
POLL_SEC = 5
JOB_TIMEOUT = 900  # 15분
CANCEL_CHECK_SEC = 3  # 해외(Sonnet) 실행 중 취소 여부를 확인하는 주기
HOUSEKEEPING_INTERVAL_SEC = 86400  # housekeeping은 최대 24시간에 1회만(폴루프는 5초마다 돔)
HOUSEKEEPING_FILE_AGE_SEC = 7 * 86400  # OUT/WORK 정리 기준 — 7일 지난 것만 삭제
_last_housekeeping = 0.0  # 모듈 전역 — 마지막 housekeeping 실행 시각(epoch), 폴루프에서 값싸게 비교


def log(msg):
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def conn():
    c = psycopg2.connect(DSN)
    c.autocommit = True
    return c


class JobCancelled(Exception):
    """같은 사용자의 새 요청이 들어와 진행 중이던(메모리 무거운) 분석을 중단했을 때."""


def _newer_job_pending(job_id, requested_by):
    """같은 사용자가 이 작업 이후에 새로 요청(대기 중)한 게 있는지 확인.
    검색 중 새 입력이 들어오면 이전 작업을 종료하고 최신 요청을 우선 처리하기 위함
    — 특히 해외(Sonnet+브라우저) 경로는 실사고로 크롬 프로세스 20~29개·수백MB까지
    치솟은 적이 있어(amazon 조회), 더 이상 필요 없어진 작업을 계속 붙들고 있으면
    안 된다."""
    if not requested_by:
        return False
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM finance_jobs WHERE requested_by=%s AND status='queued' "
                "AND id > %s LIMIT 1",
                (requested_by, job_id),
            )
            found = cur.fetchone() is not None
        c.close()
        return found
    except Exception as e:
        log(f"_newer_job_pending 확인 실패(무시): {e}")
        return False


def _kill_process_tree(pid, reason=""):
    """자식 프로세스까지 전부 종료 — Sonnet 스킬이 헤드리스 브라우저를 띄우면
    렌더러 프로세스가 다수 딸려있어 부모만 죽이면 전부 고아로 남아 메모리가
    회수되지 않는다. SIGTERM으로 먼저 시도하고, 남으면 SIGKILL."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = parent.children(recursive=True) + [parent]
    log(f"프로세스 트리 종료({len(procs)}개, {reason}): pid={pid}")
    for p in procs:
        try:
            p.send_signal(signal.SIGTERM)
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(procs, timeout=5)
    for p in alive:
        try:
            p.send_signal(signal.SIGKILL)
        except psutil.NoSuchProcess:
            pass


GLOBAL_TEMPLATE = str(paths.skills_dir() / SKILL_US / "assets")


def _template_placeholder(tpl_path):
    """템플릿의 Dashboard!C5/C6/C7 예시 데이터(글로벌 템플릿은 Tesla)를 읽어온다.
    Sonnet이 Dashboard 헤더를 안 건드리고 저장하면 이 예시값이 그대로 결과에
    남는데, 그 흔적을 잡아내려면 값을 미리 알아야 한다."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(tpl_path, data_only=False)
        ws = wb["Dashboard"]
        return (ws["C5"].value, ws["C6"].value, ws["C7"].value)
    except Exception as e:
        log(f"템플릿 placeholder 확인 실패(무시): {e}")
        return (None, None, None)


def run_hermes_us(query, workdir, job_id=None, requested_by=None):
    """해외: Sonnet 모델로 스킬 실행. 템플릿을 작업폴더에 미리 복사하고 그 파일을
    채워 같은 폴더에 저장하도록 강제한다.

    subprocess.run()의 단순 blocking 대기 대신 Popen+폴링을 써서, 실행 도중
    같은 사용자의 새 요청이 큐에 들어오면(검색 중 새 입력) 즉시 프로세스 트리를
    죽이고 JobCancelled를 던진다 — 메모리 무거운 브라우저 세션을 무의미하게
    끝까지 돌리지 않고, 워커가 바로 최신 요청으로 넘어가게 하기 위함.

    반환값에 템플릿의 Dashboard placeholder(예: Tesla 예시 데이터)를 함께 넘겨,
    호출부가 결과에 그 값이 그대로 남아있는지(=Sonnet이 헤더를 안 채우고 저장한
    사고, 실사고 #84 AMZON 조회가 Tesla 데이터로 캐시된 원인) 검증할 수 있게 한다."""
    tpl = None
    for p in Path(GLOBAL_TEMPLATE).glob("*.xlsx"):
        tpl = p
        break
    target = Path(workdir) / "analysis.xlsx"
    placeholder = (None, None, None)
    if tpl:
        shutil.copy(tpl, target)
        placeholder = _template_placeholder(tpl)
    prompt = (
        f"{query}의 재무분석을 진행해줘. 확인 질문은 생략한다.\n"
        f"반드시 이미 이 작업 폴더에 복사되어 있는 템플릿 파일 '{target}' 를 열어 "
        f"파란색 입력 셀만 실제 수집 데이터로 교체하고, 새 워크북을 만들지 말고 "
        f"그 파일을 같은 경로에 그대로 저장해줘(파일명·시트구조 변경 금지). "
        f"특히 Dashboard 시트의 C5(종목명)·C6(코드/티커)·C7(현재가)는 예시 기업(Tesla) "
        f"데이터가 채워진 채로 제공되니, 이 세 칸을 반드시 이번에 조회한 실제 회사 "
        f"정보로 교체해라 — 파란색이 아니어도 예시값이 남아있으면 안 된다. "
        f"수치는 반드시 SEC EDGAR·stockanalysis.com 등 실제 출처에서 취득하고 "
        f"절대 임의로 지어내지 마라. 확실하지 않은 값은 비워둔다. "
        f"저장 후 recalc로 total_errors:0을 확인하고, 마지막에 핵심 요약을 산문으로 제시해줘."
    )
    cmd = [HERMES, "-z", prompt, "--skills", SKILL_US, "--yolo",
           "-m", SONNET, "--provider", "bedrock"]
    env = dict(os.environ)
    # 에이전트가 자기 설정 디렉터리(~/.hermes)를 찾으려면 HOME이 필요하다.
    # systemd가 이미 HOME을 넘겨주지만, cron·수동 실행처럼 HOME이 비어 있거나
    # 다른 값인 경로에서도 같은 홈을 보도록 여기서 명시적으로 고정한다.
    env["HOME"] = str(paths.home())
    log(f"run US (Sonnet): {query} (cwd={workdir})")

    proc = subprocess.Popen(cmd, cwd=str(workdir), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    start = time.time()
    last_check = 0.0
    try:
        while True:
            ret = proc.poll()
            if ret is not None:
                out, err = proc.communicate()
                return ret, out, err, placeholder
            elapsed = time.time() - start
            if elapsed > JOB_TIMEOUT:
                _kill_process_tree(proc.pid, reason="시간초과")
                raise JobCancelled(f"{query} 분석이 {JOB_TIMEOUT}초를 초과해 중단했습니다.")
            if job_id and elapsed - last_check >= CANCEL_CHECK_SEC:
                last_check = elapsed
                if _newer_job_pending(job_id, requested_by):
                    _kill_process_tree(proc.pid, reason="새 요청으로 대체")
                    raise JobCancelled(
                        f"'{query}' 분석 중 새 조회 요청이 들어와 메모리 절약을 위해 "
                        f"중단했습니다. 최신 요청을 바로 이어서 처리합니다."
                    )
            time.sleep(0.5)
    except JobCancelled:
        raise
    except Exception:
        _kill_process_tree(proc.pid, reason="예외 발생")
        raise


def find_xlsx(workdir):
    candidates = sorted(Path(workdir).glob("**/*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in candidates:
        if not p.name.startswith("~$"):
            return p
    return None


def recalc(xlsx_path):
    try:
        subprocess.run([HERMES_PY, RECALC_KR, str(xlsx_path), "60"],
                       capture_output=True, text=True, timeout=180)
    except Exception as e:
        log(f"recalc skipped: {e}")


def extract_summary(stdout):
    # 마지막 산문 블록을 요약으로 사용 (MEDIA: 줄 제외)
    lines = [l for l in stdout.splitlines() if not l.strip().startswith("MEDIA:")]
    text = "\n".join(lines).strip()
    return text[-2000:] if text else None


def write_kr_xlsx(result, dest):
    """조회 결과를 다운로드용 xlsx로 저장(국내·해외 공용 — 동일 스키마).
    시트: 핵심요약·연간재무(현금흐름 포함)·분기재무·분기현금흐름·주주환원·밸류에이션.
    금액 단위는 result의 money_unit(국내 '억원', 해외 '백만 USD')을 따른다."""
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    c = result["company"]
    a = result["annual"]
    cf = result["cashflow"]
    v = result["valuation"]
    sc = result.get("score", {})
    munit = result.get("money_unit") or "억원"
    psunit = "원" if (c.get("currency") in (None, "KRW")) else c.get("currency")

    def last(lst):
        return lst[-1] if lst else None

    # 핵심요약
    ws0 = wb.active
    ws0.title = "핵심요약"
    ws0["A1"] = f"{c.get('name')} ({c.get('ticker')}) — {c.get('as_of')} 기준"
    ws0["A1"].font = bold
    ws0["A2"] = f"현재가 {c.get('price')} / 시가총액 {c.get('market_cap')}"
    ws0.append([])
    year_label = result["years"][-1] if result.get("years") else ""
    summary_rows = [
        (f"매출액({year_label}, {munit})", last(a.get("revenue"))),
        (f"영업이익({year_label}, {munit})", last(a.get("operating_income"))),
        (f"순이익({year_label}, {munit})", last(a.get("net_income"))),
        ("ROE(%)", last(a.get("roe"))),
        ("부채비율(%)", last(a.get("debt_ratio"))),
        ("PER(배)", v.get("per")),
        ("업종평균 PER(입력)", v.get("sector_per")),
        ("PBR(배)", v.get("pbr")),
        ("PSR(배)", v.get("psr")),
        ("EV/EBITDA(배)", v.get("ev_ebitda")),
        ("FCF Yield(%)", v.get("fcf_yield")),
        ("총주주환원율(%)", next((x for x in reversed(result.get("treasury", {}).get("total_return_pct", [])) if x is not None), None)),
        ("상승여력(%, 컨센서스)", v.get("upside")),
        ("투자스코어(/10)", sc.get("total")),
        ("종합신호", sc.get("signal")),
    ]
    for label, val in summary_rows:
        ws0.append([label, val])
    ws0.column_dimensions["A"].width = 24
    ws0.column_dimensions["B"].width = 16

    # 연간재무 (현금흐름 포함)
    ws = wb.create_sheet("연간재무")
    ws["A1"] = f"연간 재무 — 단위: {munit}"
    ws["A1"].font = bold
    ws.append([])
    ws.append(["항목"] + result["years"])
    for cell in ws[3]:
        cell.font = bold
    rows = [
        ("매출액", a.get("revenue", [])),
        ("영업이익", a.get("operating_income", [])),
        ("순이익", a.get("net_income", [])),
        ("자본총계", a.get("equity", [])),
        ("부채총계", a.get("debt", [])),
        ("영업이익률(%)", a.get("op_margin", [])),
        ("순이익률(%)", a.get("net_margin", [])),
        ("ROE(%)", a.get("roe", [])),
        ("부채비율(%)", a.get("debt_ratio", [])),
        ("매출증가율(%)", a.get("revenue_growth", [])),
        ("── 현금흐름 ──", []),
        ("영업활동현금흐름(OCF)", cf.get("ocf", [])),
        ("CapEx(설비투자)", cf.get("capex", [])),
        ("FCF(=OCF-CapEx)", cf.get("fcf", [])),
        ("ICF(투자활동현금흐름)", cf.get("icf", [])),
        ("CFF(재무활동현금흐름)", cf.get("fin_cf", [])),
        ("감가상각비(D&A)", cf.get("da", [])),
        ("기말현금", cf.get("cash_end", [])),
    ]
    for label, vals in rows:
        ws.append([label] + list(vals))
    ws.column_dimensions["A"].width = 20

    # 분기재무
    wsq = wb.create_sheet("분기재무")
    wsq.append(["항목"] + list(result.get("quarters", [])))
    for cell in wsq[1]:
        cell.font = bold
    q = result.get("quarterly", {})
    wsq.append(["매출액"] + list(q.get("revenue", [])))
    wsq.append(["영업이익"] + list(q.get("operating_income", [])))
    wsq.append(["영업이익률(%)"] + list(q.get("op_margin", [])))
    wsq.column_dimensions["A"].width = 14

    # 분기현금흐름
    wsqc = wb.create_sheet("분기현금흐름")
    wsqc.append(["항목"] + list(result.get("quarters", [])))
    for cell in wsqc[1]:
        cell.font = bold
    qc = result.get("quarterly_cashflow", {})
    wsqc.append(["OCF"] + list(qc.get("ocf", [])))
    wsqc.append(["CapEx"] + list(qc.get("capex", [])))
    wsqc.append(["FCF(잉여)"] + list(qc.get("fcf", [])))
    wsqc.append(["기말현금"] + list(qc.get("cash_end", [])))
    wsqc.append(["ICF(투자활동현금흐름)"] + list(qc.get("icf", [])))
    wsqc.append(["CFF(재무활동현금흐름)"] + list(qc.get("fin_cf", [])))
    wsqc.column_dimensions["A"].width = 14

    # 주주환원 (배당 + 자사주)
    wsd = wb.create_sheet("주주환원")
    wsd.append(["항목"] + result["years"])
    for cell in wsd[1]:
        cell.font = bold
    dv = result.get("dividends", {})
    tr = result.get("treasury", {})
    wsd.append(["유통주식수(주)"] + list(tr.get("total_shares", [])))
    wsd.append([f"자사주매입액({munit})"] + list(tr.get("buyback_amt", [])))
    wsd.append(["자사주매입(주)"] + list(tr.get("acquired_qty", [])))
    wsd.append(["자사주매각(주)"] + list(tr.get("disposed_qty", [])))
    wsd.append(["자사주소각(주)"] + list(tr.get("retired_qty", [])))
    wsd.append(["자사주 보유(주, 기말)"] + list(tr.get("treasury_shares", [])))
    wsd.append([f"주당현금배당금({psunit})"] + list(dv.get("dps", [])))
    wsd.append(["현금배당성향(%)"] + list(dv.get("payout", [])))
    wsd.append(["총주주환원율(%)"] + list(tr.get("total_return_pct", [])))
    wsd.column_dimensions["A"].width = 22

    # 밸류에이션 + 투자스코어카드
    ws2 = wb.create_sheet("밸류에이션")
    ws2.append(["지표", "값"])
    for cell in ws2[1]:
        cell.font = bold
    for label, key in [("PER(배)", "per"), ("PBR(배)", "pbr"), ("PSR(배)", "psr"),
                       ("EV/EBITDA(배)", "ev_ebitda"), ("FCF Yield(%)", "fcf_yield"),
                       ("배당수익률(%)", "dividend_yield"), ("상승여력(%, 컨센서스)", "upside"),
                       ("업종평균 PER(입력)", "sector_per")]:
        ws2.append([label, v.get(key)])
    ws2.append([])
    ws2.append(["■ 투자 스코어카드 (5축, 각 0~2점 / 총 10점)"])
    ws2.append(["평가축", "값", "점수", "기준"])
    for cell in ws2[ws2.max_row]:
        cell.font = bold
    for axis in sc.get("axes", []):
        ws2.append([axis["label"], axis["value"], axis["score"], axis["criteria"]])
    ws2.append(["총점(/10)", "", sc.get("total"), ""])
    ws2.append(["종합신호", "", sc.get("signal"), ""])
    ws2.append([])
    ws2.append(["출처", "; ".join(result.get("sources", []))])
    ws2.column_dimensions["A"].width = 20
    ws2.column_dimensions["B"].width = 14
    ws2.column_dimensions["C"].width = 10
    ws2.column_dimensions["D"].width = 40

    wb.save(dest)


def _reuse_cached_xlsx(cached, job_id):
    """캐시에 저장된 xlsx가 있으면 이번 job의 다운로드 경로로 복사."""
    OUT.mkdir(parents=True, exist_ok=True)
    dest = OUT / f"{job_id}.xlsx"
    src = cached.get("xlsx_path")
    if src and Path(src).is_file():
        shutil.copy(src, dest)
        return str(dest)
    return None


def process(job):
    job_id = job["id"]
    query = job["query"]
    market = job["market"]
    requested_by = job.get("requested_by")
    period_key = finance_dart.current_period_key()

    # --- 국내: DART API 직접 취득 (LLM 미사용, 분기 단위 캐시) ---
    if finance_dart.is_korea(query, market):
        key = finance_dart._load_key()
        # 상장사 인덱스(listed_corps.json)는 webui.service가 read-only 샌드박스라
        # 절대 스스로 갱신 못 하고, finance_dart._load_listed_index()는 나이를
        # 따지지 않는 고속경로라 방치하면 무기한 예전 상태로 남는다(실사고: 15일
        # 방치). 쓰기 가능한 이 워커가 KR job 시작 시 매번 나이만 값싸게 확인해
        # 24시간 지났을 때만 재구성한다 — 실패해도(DART 장애 등) 절대 이 job
        # 자체를 막아서는 안 되므로 반드시 감싼다.
        try:
            if finance_dart.refresh_listed_index_if_stale(key):
                log(f"job {job_id} KR 상장사 인덱스 갱신 완료(24시간 경과)")
        except Exception as e:
            log(f"job {job_id} KR 상장사 인덱스 갱신 실패(무시하고 기존 인덱스로 진행): {e}")
        corp_code, corp_name, stock_code = finance_dart.resolve_corp(query, key)
        if not corp_code:
            raise RuntimeError(f"'{query}' 종목을 DART에서 찾지 못했습니다.")

        cached = finance_dart.get_cached("kr", stock_code)
        if finance_dart.is_cache_fresh(cached, period_key):
            log(f"job {job_id} KR cache HIT ({stock_code}, period={period_key}, "
                f"fetched_at={cached['fetched_at']})")
            result = cached["payload"]
            xlsx_path = _reuse_cached_xlsx(cached, job_id)
            return result, cached.get("summary"), xlsx_path

        # 캐시가 있고 계산 로직 버전(calc_version)이 지금 배포된 코드와 같으면
        # (=기간만 지난 흔한 경우) 증분 재조회로 DART 호출을 크게 줄인다(실측:
        # 전체재조회 약 47회 → 약 10회). 계산 로직이 바뀐 경우(CALC_VERSION 상승)는
        # 절대 증분을 쓰지 않고 반드시 전체 재조회한다 — 과거 데이터가 옛(고쳐지기
        # 전) 로직으로 계산된 채 남아있으면 안 되기 때문이다. 증분 재조회가 어떤
        # 이유로든 실패하면(구조 이상, _fs_div 없는 구버전 캐시 등) 조용히 잘못된
        # 값을 캐싱하지 않도록 예외를 잡아 전체 재조회로 폴백한다.
        same_version = bool(cached) and (cached.get("calc_version") or 0) == finance_dart.CALC_VERSION
        if same_version:
            log(f"job {job_id} KR cache STALE(기간만 경과, 로직버전 동일) — 증분 재조회 시도 ({stock_code})")
            try:
                result = finance_dart.build_for_incremental(
                    corp_code, corp_name, stock_code, key, cached["payload"])
                log(f"job {job_id} KR 증분 재조회 성공")
            except Exception as e:
                log(f"job {job_id} KR 증분 재조회 실패({e!r}) — 전체 재조회로 폴백")
                result = finance_dart.build_for(corp_code, corp_name, stock_code, key)
        else:
            log(f"job {job_id} KR cache MISS 또는 계산로직 변경 — 전체 재조회 ({stock_code})")
            result = finance_dart.build_for(corp_code, corp_name, stock_code, key)
        OUT.mkdir(parents=True, exist_ok=True)
        dest = OUT / f"{job_id}.xlsx"
        try:
            write_kr_xlsx(result, str(dest))
            xlsx_path = str(dest)
        except Exception as e:
            log(f"job {job_id} KR xlsx generation failed (non-fatal): {e}")
            xlsx_path = None
        finance_dart.save_cache("kr", stock_code, result, None, xlsx_path)
        return result, None, xlsx_path

    # --- 해외: EDGAR 우선(무료·수초) → 캐시. EDGAR 미등록 종목만 Sonnet 폴백 ---
    # 캐시 키는 사용자 입력 원문이 아니라 EDGAR가 확정한 정식 티커를 써야 한다 —
    # 웹 레이어(main.py `_resolve_market_ticker`)는 이미 이렇게 확정된 티커로
    # job을 만드는데, 여기서 원문("amazon")을 그대로 캐시 키로 쓰면 캐시가
    # "AMAZON"으로 저장돼 job의 티커("AMZN")와 어긋나 GET /finance/us/AMZN
    # 조회 시 캐시를 못 찾아 완전히 빈 화면이 뜨는 실사고가 있었음 — 그래서
    # resolve를 먼저 하고, 그 결과로 캐시 조회/저장 키를 통일한다.
    try:
        cik, tk, title = finance_edgar.resolve_ticker(query)
    except Exception as e:
        log(f"job {job_id} EDGAR resolve error: {e}")
        cik = None
    ticker_key = tk if cik else re.sub(r"\s+", "", query.strip().upper())

    cached = finance_dart.get_cached("us", ticker_key)
    if finance_dart.is_cache_fresh(cached, period_key):
        log(f"job {job_id} US cache HIT ({ticker_key}, period={period_key}, "
            f"fetched_at={cached['fetched_at']})")
        result = cached["payload"]
        xlsx_path = _reuse_cached_xlsx(cached, job_id)
        return result, cached.get("summary"), xlsx_path

    if cik:
        log(f"job {job_id} US EDGAR path ({tk}, CIK {cik}) — API 직접 취득")
        result = finance_edgar.build(query, "us")
        OUT.mkdir(parents=True, exist_ok=True)
        dest = OUT / f"{job_id}.xlsx"
        try:
            write_kr_xlsx(result, str(dest))  # 동일 스키마라 국내 xlsx 생성기 재사용
            xlsx_path = str(dest)
        except Exception as e:
            log(f"job {job_id} US xlsx generation failed (non-fatal): {e}")
            xlsx_path = None
        finance_dart.save_cache("us", ticker_key, result, None, xlsx_path)
        return result, None, xlsx_path

    # EDGAR 미등록(비미국·비상장 등) → 기존 Sonnet 스킬 폴백.
    # 이 경로만 유일하게 토큰을 소비한다(1건당 약 177만 토큰·.1·5~8분). 웹 레이어가
    # 이미 사용자 동의(deep)를 받아 job에 기록하지만, 워커에서도 한 번 더 막는다 —
    # 큐에 직접 넣은 job이나 예전 방식으로 만들어진 job이 조용히 과금되는 걸 방지.
    if not job.get("deep"):
        raise RuntimeError(
            f"'{query}'은(는) DART·EDGAR 무료 데이터 소스에 없습니다. "
            f"심층 분석(AI 웹 조사, 수 분 소요·비용 발생)에 동의하면 실행됩니다."
        )
    log(f"job {job_id} US cache MISS + EDGAR 미등록 ({ticker_key}) — Sonnet 스킬 폴백(deep 동의됨)")
    workdir = WORK / str(job_id)
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    rc, out, err, placeholder = run_hermes_us(query, workdir, job_id=job_id, requested_by=requested_by)
    log(f"job {job_id} hermes(US/Sonnet) rc={rc}")

    xlsx = find_xlsx(workdir)
    if xlsx is None:
        raise RuntimeError(f"xlsx 산출물을 찾지 못했습니다 (rc={rc}). stderr tail: {err[-400:]}")

    recalc(xlsx)
    OUT.mkdir(parents=True, exist_ok=True)
    dest = OUT / f"{job_id}.xlsx"
    shutil.copy(xlsx, dest)

    result = finance_parse.parse_xlsx(str(dest))
    result["company"]["market"] = "US"

    # 실사고 #84: "AMZON" 조회가 Sonnet 스킬이 Dashboard!C5/C6/C7(종목명·티커·현재가)를
    # 안 건드리고 저장한 탓에 템플릿 예시 기업(Tesla) 데이터를 그대로 캐시해 서빙한 사고.
    # 그 데이터를 파싱한 결과가 템플릿 예시값과 정확히 일치하면(=미채움), 조용히 캐시하는
    # 대신 실패로 처리해 재시도를 유도한다 — 다른 회사 데이터가 잘못된 티커로 서빙되는
    # 것보다 에러를 보여주는 편이 낫다.
    name, ticker, price = placeholder
    c = result["company"]
    if name is not None and c.get("name") == name and c.get("ticker") == str(ticker):
        raise RuntimeError(
            f"'{query}' 분석 결과에 템플릿 예시 기업 데이터({name}/{ticker})가 그대로 "
            f"남아있습니다 — Sonnet 스킬이 Dashboard 헤더를 채우지 않고 저장한 것으로 "
            f"보입니다. 잘못된 데이터를 캐시하지 않고 실패 처리합니다."
        )

    summary = extract_summary(out)
    finance_dart.save_cache("us", ticker_key, result, summary, str(dest))
    return result, summary, str(dest)


def _housekeeping():
    """out/·work/ 산출물, 만료 세션, 오래된 finance_jobs 이력을 정리.

    각 단계를 독립된 try/except로 감싼다 — 예를 들어 DB 연결이 잠깐 끊겨도
    OUT/WORK 파일 정리는 계속 진행되어야 하고, 반대로 디스크 문제가 있어도
    DB 정리(세션·job 이력)는 막히면 안 된다. 실패해도 job 폴링 자체를 절대
    멈추게 하지 않는다(호출부에서도 다시 한 번 감싼다)."""
    now = time.time()

    # 1) OUT: finance_cache.xlsx_path로 참조되지 않으면서 7일 지난 xlsx만 삭제.
    #    사용자 다운로드(/finance/download/{market}/{ticker})는 finance_cache.xlsx_path만
    #    보고 서빙하므로, 캐시가 갱신될 때마다 예전 job이 만든 xlsx는 참조를 잃고
    #    영원히 out/에 쌓인다 — 하지만 방금 만든 파일이 아직 캐시에 반영 전일 수
    #    있으니 7일 유예를 둬 처리 중인 job의 산출물을 실수로 지우지 않는다.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute("SELECT xlsx_path FROM finance_cache WHERE xlsx_path IS NOT NULL")
            referenced = {r[0] for r in cur.fetchall()}
        c.close()
        removed = 0
        if OUT.exists():
            for p in OUT.iterdir():
                if not p.is_file():
                    continue
                if str(p) in referenced:
                    continue
                try:
                    if now - p.stat().st_mtime < HOUSEKEEPING_FILE_AGE_SEC:
                        continue
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        log(f"housekeeping: out/ 고아 xlsx {removed}건 삭제(7일 경과 & 캐시 미참조, 캐시 참조 {len(referenced)}건)")
    except Exception as e:
        log(f"housekeeping: out/ 정리 실패(무시): {e}")

    # 2) WORK: 7일 지난 per-job 작업 디렉터리 삭제(Sonnet 폴백 실행 잔여물 등).
    try:
        removed = 0
        if WORK.exists():
            for p in WORK.iterdir():
                if not p.is_dir():
                    continue
                try:
                    if now - p.stat().st_mtime < HOUSEKEEPING_FILE_AGE_SEC:
                        continue
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
                except OSError:
                    pass
        log(f"housekeeping: work/ 디렉터리 {removed}건 삭제(7일 경과)")
    except Exception as e:
        log(f"housekeeping: work/ 정리 실패(무시): {e}")

    # 3) 만료 세션 삭제.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE expires_at < now()")
            deleted = cur.rowcount
        c.close()
        log(f"housekeeping: 만료 세션 {deleted}건 삭제")
    except Exception as e:
        log(f"housekeeping: 세션 정리 실패(무시): {e}")

    # 4) 90일 지난 finance_jobs 이력 삭제 — 최근 디버깅용 이력은 남기고 무한 증가만 막는다.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute("DELETE FROM finance_jobs WHERE created_at < now() - interval '90 days'")
            deleted = cur.rowcount
        c.close()
        log(f"housekeeping: 90일 경과 finance_jobs {deleted}건 삭제")
    except Exception as e:
        log(f"housekeeping: finance_jobs 정리 실패(무시): {e}")

    # 5) 180일 지난 audit_log 삭제 — 감사 목적상 어느 정도 이력은 남겨야 하지만
    #    (보안사고 조사·남용 패턴 확인) 테이블이 무한히 커지면 안 되므로 상한을 둔다.
    #    다른 단계와 마찬가지로 독립 try/except: 이 정리가 실패해도 job 폴링이나
    #    다른 housekeeping 단계를 절대 막지 않는다.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute("DELETE FROM audit_log WHERE created_at < now() - interval '180 days'")
            deleted = cur.rowcount
        c.close()
        log(f"housekeeping: 180일 경과 audit_log {deleted}건 삭제")
    except Exception as e:
        log(f"housekeeping: audit_log 정리 실패(무시): {e}")

    # 6) 90일 지난 deep_usage 삭제 — 쿼터 계산은 최근 24시간만 보므로 90일이나
    #    지난 사용 기록은 더 이상 어떤 계산에도 쓰이지 않는다(비용 리포팅용
    #    장기 집계가 필요해지면 그때 별도 집계 테이블로 옮기고 이 보존기간을
    #    조정하면 된다).
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute("DELETE FROM deep_usage WHERE used_at < now() - interval '90 days'")
            deleted = cur.rowcount
        c.close()
        log(f"housekeeping: 90일 경과 deep_usage {deleted}건 삭제")
    except Exception as e:
        log(f"housekeeping: deep_usage 정리 실패(무시): {e}")

    # 7) 만료 후 1일 지난 password_reset_tokens 삭제 — 만료 즉시(0일 유예 없이)
    #    지우지 않는 이유: 사용자가 만료 직후 /reset-password를 다시 열어
    #    "링크가 만료되었습니다" 안내를 볼 때, 그 판단(find_valid_reset_token의
    #    expires_at > now() 조건)과 이 정리 사이에 근소한 시차가 있어도 문제없게
    #    하루 정도는 행을 남겨둔다(디버깅 시 "이 사용자가 재설정을 시도한 적이
    #    있는지" 확인할 여지도 겸함). used_at이 찍힌(정상 소모된) 토큰도 이
    #    조건에 걸리면 함께 정리된다 — 소모된 토큰은 재사용 불가라 영구 보관할
    #    이유가 없다.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute(
                "DELETE FROM password_reset_tokens WHERE expires_at < now() - interval '1 day'"
            )
            deleted = cur.rowcount
        c.close()
        log(f"housekeeping: 만료 후 1일 경과 password_reset_tokens {deleted}건 삭제")
    except Exception as e:
        log(f"housekeeping: password_reset_tokens 정리 실패(무시): {e}")


def main():
    global _last_housekeeping
    BASE.mkdir(parents=True, exist_ok=True)
    log("finance worker started")
    # 워커가 job 처리 도중 재시작되면 그 job은 'running'인 채 영원히 방치된다
    # (실사고: JYP job 13이 20분+ running으로 남아 후속 요청까지 밀림).
    # 워커는 단일 인스턴스이므로 기동 시점의 running은 전부 고아 — error로 정리해
    # 사용자가 실패를 인지하고 재시도할 수 있게 한다.
    try:
        c = conn()
        with c.cursor() as cur:
            cur.execute(
                "UPDATE finance_jobs SET status='error', "
                "error='워커 재시작으로 처리가 중단되었습니다. 다시 시도해주세요.', "
                "updated_at=now() WHERE status='running' RETURNING id"
            )
            orphans = [r[0] for r in cur.fetchall()]
        c.close()
        if orphans:
            log(f"고아 running job {len(orphans)}건 정리: {orphans}")
    except Exception as e:
        log(f"고아 job 정리 실패(무시하고 계속): {e}")

    # 기동 시 상장사 인덱스가 오래됐으면 즉시 한 번 갱신(정상 동작이면 다음 KR job
    # 시작 시에도 refresh_listed_index_if_stale가 다시 체크하지만, 워커가 한동안
    # 재시작되지 않고 KR job도 안 들어오면 기동 시점 갱신이 유일한 기회일 수 있다).
    try:
        key = finance_dart._load_key()
        if key and finance_dart.refresh_listed_index_if_stale(key):
            log("startup: KR 상장사 인덱스 갱신 완료(24시간 경과)")
    except Exception as e:
        log(f"startup: KR 상장사 인덱스 갱신 실패(무시): {e}")

    try:
        _housekeeping()
    except Exception as e:
        log(f"startup: housekeeping 실패(무시): {e}")
    _last_housekeeping = time.time()

    while True:
        if time.time() - _last_housekeeping > HOUSEKEEPING_INTERVAL_SEC:
            try:
                _housekeeping()
            except Exception as e:
                log(f"housekeeping 실패(무시): {e}")
            _last_housekeeping = time.time()
        try:
            c = conn()
            with c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "UPDATE finance_jobs SET status='running', updated_at=now() "
                    "WHERE id = (SELECT id FROM finance_jobs WHERE status='queued' "
                    "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *"
                )
                job = cur.fetchone()
            if not job:
                c.close()
                time.sleep(POLL_SEC)
                continue

            log(f"picked job {job['id']}: {job['query']} ({job['market']})")
            try:
                result, summary, path = process(job)
                with c.cursor() as cur:
                    cur.execute(
                        "UPDATE finance_jobs SET status='done', result=%s, summary=%s, "
                        "xlsx_path=%s, updated_at=now() WHERE id=%s",
                        (json.dumps(result), summary, path, job["id"]),
                    )
                log(f"job {job['id']} done")
            except JobCancelled as e:
                # 새 요청으로 인한 정상적인 중단 — 스택트레이스 없이 조용히 기록
                log(f"job {job['id']} cancelled: {e}")
                with c.cursor() as cur:
                    cur.execute(
                        "UPDATE finance_jobs SET status='error', error=%s, updated_at=now() WHERE id=%s",
                        (str(e)[:1000], job["id"]),
                    )
            except Exception as e:
                log(f"job {job['id']} error: {e}\n{traceback.format_exc()}")
                with c.cursor() as cur:
                    cur.execute(
                        "UPDATE finance_jobs SET status='error', error=%s, updated_at=now() WHERE id=%s",
                        (str(e)[:1000], job["id"]),
                    )
            c.close()
        except Exception as e:
            log(f"worker loop error: {e}")
            time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
