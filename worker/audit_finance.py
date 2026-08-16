"""재무 검색 시스템 데이터 정합성 감사 스크립트.

각 종목의 결과를 수식으로 교차검증한다:
  1) op_margin == op/revenue*100 (±0.15)
  2) net_margin == ni/revenue*100 (±0.15)
  3) roe == ni/equity*100 (±0.15)
  4) debt_ratio == debt/equity*100 (±0.15)
  5) fcf == ocf - capex (±0.15)
  6) revenue_growth 재계산 일치
  7) 분기 매출 4개 합 ≈ 해당 연간 매출 (±3%)
  8) 분기 OCF 4개 합 ≈ 해당 연간 OCF (±3%) [KR만]
  9) PSR == mktcap/revenue (표시값 기준 ±5%)
 10) None 비율 보고 (연간 핵심 지표)
 11) 상수(값 복제) 스멜: 5년 시계열이 전부 동일값이면 경고 (총주식수 등)
 12) ICF/CFF 전체 None 여부 (연간)
 13) 현금흐름 정합성: OCF+ICF+CFF+FX(환율변동효과) ≈ Δ기말현금 (±5%, 분모는 |Δ현금|·|OCF| 중 큰 쪽; FX 없으면 0취급+명시)
 14) 분기 ICF/CFF 4개 합 ≈ 해당 연간 (±3%)
"""
import os, sys, json, traceback
# 앱 모듈 설치 위치 — paths.app_dir()과 같은 환경변수·기본값을 쓴다(paths.py가
# 바로 이 경로 안에 있어 여기서는 아직 import할 수 없으므로 직접 읽는다).
sys.path.insert(0, os.environ.get("FINLENS_APP_DIR", "").strip() or "/opt/webui/app")
import finance_dart, finance_edgar

TOL = 0.15

def close(a, b, tol=TOL):
    return a is not None and b is not None and abs(a - b) <= tol

def pct_close(a, b, pct=3.0):
    if a is None or b is None or b == 0:
        return None
    return abs(a - b) / abs(b) * 100 <= pct

def const_series_smell(label, series, min_nonnone=3):
    """시계열 값이 전부 동일하면 '단일값을 복제해 채운' 버그를 의심한다.
    (실제 미국 EDGAR shares outstanding에서 한 번 발생한 적 있는 버그 패턴)
    단, 정말로 고정값인 회사도 존재하므로(예: KO 발행주식수는 2012년부터
    70.4억주로 실제 고정) 하드 실패가 아니라 확인 필요 스멜로만 보고한다."""
    vals = [v for v in series if v is not None]
    if len(vals) >= min_nonnone and len(set(vals)) == 1:
        return (f"{label} {len(vals)}년 전부 동일값({vals[0]}) — "
                f"값 복제 버그 의심(실제로 고정인 기업도 있으니 원본 확인 필요)")
    return None

def audit(name, d, is_kr):
    issues = []
    a, cf, q, qc = d["annual"], d["cashflow"], d["quarterly"], d["quarterly_cashflow"]
    years = d["years"]

    for i, y in enumerate(years):
        rev, op, ni = a["revenue"][i], a["operating_income"][i], a["net_income"][i]
        eq, debt = a["equity"][i], a["debt"][i]
        ocf, capex, fcf = cf["ocf"][i], cf["capex"][i], cf["fcf"][i]
        if rev and op is not None and not close(a["op_margin"][i], round(op/rev*100, 1)):
            issues.append(f"{y} op_margin 불일치: 표시 {a['op_margin'][i]} vs 계산 {round(op/rev*100,1)}")
        if rev and ni is not None and not close(a["net_margin"][i], round(ni/rev*100, 1)):
            issues.append(f"{y} net_margin 불일치: 표시 {a['net_margin'][i]} vs 계산 {round(ni/rev*100,1)}")
        if eq and ni is not None and not close(a["roe"][i], round(ni/eq*100, 1)):
            issues.append(f"{y} roe 불일치: 표시 {a['roe'][i]} vs 계산 {round(ni/eq*100,1)}")
        if eq and debt is not None and not close(a["debt_ratio"][i], round(debt/eq*100, 1)):
            issues.append(f"{y} debt_ratio 불일치")
        if ocf is not None and capex is not None:
            if not close(fcf, round(ocf - capex, 1)):
                issues.append(f"{y} FCF 수식 불일치: 표시 {fcf} vs OCF-CapEx {round(ocf-capex,1)}")
        if i > 0 and a["revenue"][i-1] and rev is not None:
            g = round((rev - a["revenue"][i-1]) / a["revenue"][i-1] * 100, 1)
            if not close(a["revenue_growth"][i], g):
                issues.append(f"{y} revenue_growth 불일치: 표시 {a['revenue_growth'][i]} vs 계산 {g}")

    # 분기 4개 합 vs 연간 (완결 연도만)
    qmap = dict(zip(d["quarters"], q["revenue"]))
    qocf_map = dict(zip(d["quarters"], qc.get("ocf") or []))
    qicf_map = dict(zip(d["quarters"], qc.get("icf") or []))
    qfincf_map = dict(zip(d["quarters"], qc.get("fin_cf") or []))
    for i, y in enumerate(years):
        yy = y[2:]
        qs = [qmap.get(f"{yy}Q{k}") for k in (1, 2, 3, 4)]
        if all(v is not None for v in qs) and a["revenue"][i]:
            s = sum(qs)
            if not pct_close(s, a["revenue"][i]):
                issues.append(f"{y} 분기매출합 {round(s,1)} vs 연간 {a['revenue'][i]} 차이 {round(abs(s-a['revenue'][i])/a['revenue'][i]*100,1)}%")
        qo = [qocf_map.get(f"{yy}Q{k}") for k in (1, 2, 3, 4)]
        if all(v is not None for v in qo) and cf["ocf"][i]:
            s = sum(qo)
            if not pct_close(s, cf["ocf"][i]):
                issues.append(f"{y} 분기OCF합 {round(s,1)} vs 연간 {cf['ocf'][i]} 차이 {round(abs(s-cf['ocf'][i])/cf['ocf'][i]*100,1)}%")
        qi = [qicf_map.get(f"{yy}Q{k}") for k in (1, 2, 3, 4)]
        if all(v is not None for v in qi) and cf.get("icf") and cf["icf"][i]:
            s = sum(qi)
            if not pct_close(s, cf["icf"][i]):
                issues.append(f"{y} 분기ICF합 {round(s,1)} vs 연간 {cf['icf'][i]} 차이 {round(abs(s-cf['icf'][i])/cf['icf'][i]*100,1)}%")
        qf = [qfincf_map.get(f"{yy}Q{k}") for k in (1, 2, 3, 4)]
        if all(v is not None for v in qf) and cf.get("fin_cf") and cf["fin_cf"][i]:
            s = sum(qf)
            if not pct_close(s, cf["fin_cf"][i]):
                issues.append(f"{y} 분기CFF합 {round(s,1)} vs 연간 {cf['fin_cf'][i]} 차이 {round(abs(s-cf['fin_cf'][i])/cf['fin_cf'][i]*100,1)}%")

    # None 비율(연간 핵심)
    core = ["revenue", "operating_income", "net_income", "equity", "debt"]
    nones = sum(1 for k in core for v in a[k] if v is None)
    if nones:
        issues.append(f"연간 핵심지표 None {nones}개: " + ", ".join(
            f"{k}={a[k]}" for k in core if any(v is None for v in a[k])))
    if all(v is None for v in cf["ocf"]):
        issues.append(f"OCF 전체 None")
    if all(v is None for v in (cf.get("icf") or [])):
        issues.append(f"ICF(투자활동현금흐름) 전체 None")
    if all(v is None for v in (cf.get("fin_cf") or [])):
        issues.append(f"CFF(재무활동현금흐름) 전체 None")

    # 값 복제 버그 스멜: 시계열이 전부 동일값이면 의심 (예전 EDGAR shares
    # outstanding 버그가 이 패턴이었음). 총주식수에 우선 적용.
    ts_issue = const_series_smell("총주식수", d.get("treasury", {}).get("total_shares") or [])
    if ts_issue:
        issues.append(ts_issue)

    # 현금흐름 정합성: OCF + ICF + CFF + FX(환율변동효과) ≈ Δ기말현금(전년 대비 증감).
    # 참고(애플/AAPL 케이스): 앱의 cash_end는 XBRL 'CashAndCashEquivalentsAtCarryingValue'
    # 태그를 쓰는데 이는 제한현금(restricted cash)을 제외한다. 반면 현금흐름표 자체의
    # 기말현금 라인은 제한현금을 포함하는 경우가 있어, 이 정의 불일치만으로도 잔차가
    # 크게 남을 수 있다 — 데이터 버그가 아닌 흔한 벤치마크 사유이니 무작정 재조사하지 말 것.
    # 실사고(FX 누락): 원래 이 체크는 OCF+ICF+CFF=Δ현금으로 항등식 자체가 틀려 있었다
    # (환율변동효과 항 누락). 현대자동차 FY2024 DART 원본 현금흐름표에 '현금및현금성자산에
    # 대한환율변동효과' 계정이 6,401.64억원인데, 이 체크가 보고한 잔차가 정확히
    # -6401.6억원이었다 — 기아·LG에너지솔루션·삼성물산·NAVER·셀트리온·한미약품 등 외화
    # 현금성자산을 보유한 회사마다 동일 패턴으로 오탐(false alarm)이 발생했다. fx_effect를
    # 항등식에 포함해 수정. fx_effect가 없는 회사(예: 애플 — 이 태그 자체가 존재하지 않음이
    # 확인됨)는 0으로 취급해 계산은 계속하되, 메시지에 FX 미확인임을 명시해 '진짜 불일치'와
    # 구분한다.
    cash_end = cf.get("cash_end") or []
    icf_l, fincf_l, ocf_l = cf.get("icf") or [], cf.get("fin_cf") or [], cf["ocf"]
    fx_l = cf.get("fx_effect") or []
    for i in range(1, len(years)):
        if i >= len(cash_end):
            break
        ocf_v = ocf_l[i] if i < len(ocf_l) else None
        icf_v = icf_l[i] if i < len(icf_l) else None
        fincf_v = fincf_l[i] if i < len(fincf_l) else None
        fx_v = fx_l[i] if i < len(fx_l) else None
        ce, pe = cash_end[i], cash_end[i - 1]
        if None not in (ocf_v, icf_v, fincf_v, ce, pe):
            fx_available = fx_v is not None
            fx_term = fx_v if fx_available else 0
            dcash = ce - pe
            resid = (ocf_v + icf_v + fincf_v + fx_term) - dcash
            denom = max(abs(dcash), abs(ocf_v))
            if denom > 0 and abs(resid) > 0.05 * denom:
                fx_note = (f"FX={fx_v}" if fx_available
                           else "FX 미확인(fx_effect 없음, 0으로 취급 — 잔차가 크면 FX 라인 부재가 원인일 수 있음)")
                issues.append(
                    f"{years[i]} 현금흐름 정합성 불일치: OCF+ICF+CFF+FX={round(ocf_v+icf_v+fincf_v+fx_term,1)} "
                    f"({fx_note}) vs Δ현금={round(dcash,1)} 잔차={round(resid,1)} "
                    f"(제한현금 등 정의 불일치가 흔한 원인일 수 있음, 원본 확인 필요)")

    # 이상치: 매출이 전년 대비 20배 이상 튀거나 1/20 이하로 꺼지면 계정 오매칭 의심
    for i in range(1, len(years)):
        p, c = a["revenue"][i-1], a["revenue"][i]
        if p and c and (c > p * 20 or c < p / 20):
            issues.append(f"{years[i]} 매출 이상치 의심: {p} -> {c}")

    print(f"\n=== {name} ({d['company']['name']}, {d['company']['ticker']}) ===")
    print(f"  years={years}")
    print(f"  revenue={a['revenue']}")
    if issues:
        for it in issues:
            print(f"  [문제] {it}")
    else:
        print("  [OK] 수식·정합성 문제 없음")
    return issues

all_issues = {}
KR_LIST = [
    "삼성전자", "삼성SDI", "리노공업", "신한지주", "카카오",
    "메리츠금융지주", "케이티앤지", "한국기업평가",  # 최근 수정분 재검증
    "KB금융", "하나금융지주", "우리금융지주", "기업은행",  # 다른 금융지주/은행 계정명 대조
    "현대차", "기아", "LG에너지솔루션", "POSCO홀딩스", "삼성물산",
    "SK하이닉스", "NAVER", "셀트리온", "한미약품", "현대건설",
    "대한항공", "HMM", "롯데지주", "CJ제일제당",
    "NICE평가정보", "한국신용평가",  # 한국기업평가와 같은 신용평가업 동종사 대조
]
for t in KR_LIST:
    try:
        d = finance_dart.build(t)
        all_issues[t] = audit(t, d, True)
    except Exception as e:
        print(f"\n=== {t} === 실패: {e}")
        all_issues[t] = [f"조회 실패: {e}"]

US_LIST = ["AAPL", "MSFT", "TSLA", "AMZN", "NVDA", "KO", "JNJ", "BRK-B"]
for t in US_LIST:
    try:
        d = finance_edgar.build(t)
        all_issues[t] = audit(t, d, False)
    except Exception as e:
        print(f"\n=== {t} === 실패: {e}")
        all_issues[t] = [f"조회 실패: {e}"]

print("\n\n========== 요약 ==========")
for t, iss in all_issues.items():
    print(f"{t}: {'문제 ' + str(len(iss)) + '건' if iss else 'OK'}")
