"""스킬이 산출한 재무분석 xlsx를 웹 표·그래프용 JSON으로 변환.

셀 레이아웃(기업분석_템플릿_국내/글로벌 공통 구조 기준):
  Dashboard: C5=종목명, C6=코드/티커, C7=현재주가, C8=시가총액(수식)
  연간재무: 4행=연도라벨(B..G), 5=매출 6=영업이익 7=순이익 8=자본 9=부채
            10=영업이익률 12=ROE 13=부채비율, 16=OCF 17=CapEx 18=FCF 19=D&A? 20=기말현금
  분기재무: 4행=분기라벨(B..M), 5=매출 6=영업이익, 10=OCF 11=CapEx 12=FCF 13=기말현금
  밸류·주주환원: B5=EPS B7=PER B8=PBR B9=PSR B11=EV/EBITDA B13=FCF Yield
data_only=True로 읽어 LibreOffice recalc가 채운 계산값을 가져온다.
"""
import openpyxl


def _num(v):
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    return None


def _row_values(ws, row, cols):
    return [_num(ws[f"{c}{row}"].value) for c in cols]


def _labels(ws, row, cols):
    out = []
    for c in cols:
        v = ws[f"{c}{row}"].value
        out.append(str(v) if v is not None else None)
    return out


ANNUAL_COLS = ["B", "C", "D", "E", "F", "G"]
Q_COLS = ["B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M"]


def parse_xlsx(path):
    wb = openpyxl.load_workbook(path, data_only=True)

    def sheet(name):
        return wb[name] if name in wb.sheetnames else None

    dash = sheet("Dashboard")
    ann = sheet("연간재무")
    q = sheet("분기재무")
    val = None
    for nm in wb.sheetnames:
        if "밸류" in nm:
            val = wb[nm]
            break

    data = {
        "filled": True,
        "money_unit": "백만 USD",
        "company": {
            "name": (dash["C5"].value if dash else None),
            "ticker": (str(dash["C6"].value) if dash and dash["C6"].value is not None else None),
            "market": None,
            "price": _num(dash["C7"].value) if dash else None,
            "market_cap": _num(dash["C8"].value) if dash else None,
            "currency": None,
            "as_of": None,
        },
        "years": [],
        "quarters": [],
        "annual": {},
        "cashflow": {},
        "quarterly": {"revenue": [], "operating_income": [], "op_margin": []},
        "quarterly_cashflow": {"ocf": [], "capex": [], "fcf": [], "cash_end": []},
        "dividends": {"dps": [], "payout": [], "cash_total": []},
        "treasury": {"total_shares": [], "treasury_shares": [], "buyback_amt": [],
                    "retired_qty": [], "acquired_qty": [], "disposed_qty": [],
                    "total_return_pct": []},
        "valuation": {},
        "score": {"axes": [], "total": None, "signal": None},
        "price_series": {"labels": [], "values": []},
        "sources": ["hermes 스킬(Sonnet) 기반 취득 — 배당/자사주/투자스코어는 해외 경로 미구현"],
        "note": None,
    }

    if ann:
        years = _labels(ann, 4, ANNUAL_COLS)
        data["years"] = [y for y in years if y]
        n = len(data["years"])
        revenue = _row_values(ann, 5, ANNUAL_COLS)[:n]
        net_income = _row_values(ann, 7, ANNUAL_COLS)[:n]

        def yoy(vals):
            out = [None]
            for i in range(1, len(vals)):
                a, b = vals[i], vals[i - 1]
                out.append(round((a - b) / b * 100, 1) if (a is not None and b) else None)
            return out

        data["annual"] = {
            "revenue": revenue,
            "operating_income": _row_values(ann, 6, ANNUAL_COLS)[:n],
            "net_income": net_income,
            "equity": _row_values(ann, 8, ANNUAL_COLS)[:n],
            "debt": _row_values(ann, 9, ANNUAL_COLS)[:n],
            "op_margin": _row_values(ann, 10, ANNUAL_COLS)[:n],
            "net_margin": [round(ni / r * 100, 1) if (r and ni is not None) else None
                          for r, ni in zip(revenue, net_income)],
            "roe": _row_values(ann, 12, ANNUAL_COLS)[:n],
            "debt_ratio": _row_values(ann, 13, ANNUAL_COLS)[:n],
            "revenue_growth": yoy(revenue),
        }
        data["cashflow"] = {
            "ocf": _row_values(ann, 16, ANNUAL_COLS)[:n],
            "capex": _row_values(ann, 17, ANNUAL_COLS)[:n],
            "fcf": _row_values(ann, 18, ANNUAL_COLS)[:n],
            "da": _row_values(ann, 19, ANNUAL_COLS)[:n],
            "cash_end": _row_values(ann, 20, ANNUAL_COLS)[:n],
        }

    if q:
        qlabels = _labels(q, 4, Q_COLS)
        data["quarters"] = [x for x in qlabels if x]
        m = len(data["quarters"])
        q_rev = _row_values(q, 5, Q_COLS)[:m]
        q_op = _row_values(q, 6, Q_COLS)[:m]
        data["quarterly"] = {
            "revenue": q_rev,
            "operating_income": q_op,
            "op_margin": [round(o / r * 100, 1) if (r and o is not None) else None
                         for r, o in zip(q_rev, q_op)],
        }
        data["quarterly_cashflow"] = {
            "ocf": _row_values(q, 10, Q_COLS)[:m],
            "capex": _row_values(q, 11, Q_COLS)[:m],
            "fcf": _row_values(q, 12, Q_COLS)[:m],
            "cash_end": _row_values(q, 13, Q_COLS)[:m],
        }

    if val:
        data["valuation"] = {
            "per": _num(val["B7"].value),
            "pbr": _num(val["B8"].value),
            "psr": _num(val["B9"].value),
            "ev_ebitda": _num(val["B11"].value),
            "dividend_yield": None,
            "fcf_yield": _num(val["B13"].value),
        }

    return data


if __name__ == "__main__":
    import sys, json
    print(json.dumps(parse_xlsx(sys.argv[1]), ensure_ascii=False, indent=2))
