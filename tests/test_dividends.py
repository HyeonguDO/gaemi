"""dividends.py: the 배당 tab's months x assets, after and before tax, in KRW and USD, from every way a dividend is booked."""
import json

import pytest

from assetlog import db, dividends

USD_LINE = "($ {}) ($ {}) ($ 0.00) ($ 0.00) ($ {}) ($ 0.00) ($ 500.00)"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    c = db.connect()
    for aid, inst, name in (("kis:1", "kis", "한투"), ("toss:1", "toss", "토스"), ("hana:1", "hana", "퇴직연금")):
        db.upsert_account(c, aid, inst, name)
    db.upsert_fx(c, "2026-02-01", "USD", 1300.0, "kis_api")
    db.upsert_fx(c, "2026-04-01", "USD", 1400.0, "kis_api")
    tx = lambda aid, d, amt, memo, src, key, raw: db.upsert_transaction(c, aid, d, amt, memo, src, key, "DIVIDEND", json.dumps(raw))
    # KIS API: net 8.5 of a 10.0 gross, at 1,400
    tx("kis:1", "2026-03-02", 11900, "해외배당 JEPQ", "kis_api", "div:JEPQ:1",
       {"usd": 8.5, "gross": 10.0, "withheld": 1.5, "rate": 1400.0})
    # Toss 거래내역서: 정산금액 credited, 제세금 taken before it (pre-tax = 14,500 + 2,560); usd a number (since 2026-10)
    tx("toss:1", "2026-03-05", 14500, "외화증권배당금입금 아이셰어즈 배당성장주 ETF", "toss_pdf", "t1",
       {"line": "2026.03.05 외화증권배당금입금 아이셰어즈 배당성장주 ETF 1,450.20 33 14,500 14,500 0 0 2,560 0 33 1,000,000",
        "usd": 10.0, "usd_line": USD_LINE.format("10.00", "10.00", "1.76")})
    # ...and the ($ ...) line itself in usd (imports before 2026-10); a digit in the name must not shift the columns
    tx("toss:1", "2026-03-20", 2900, "외화증권배당금입금 프로셰어즈 QQQ 3배 ETF", "toss_pdf", "t2",
       {"line": "2026.03.20 외화증권배당금입금 프로셰어즈 QQQ 3배 ETF 1,450.00 5 2,900 2,900 0 0 512 0 5 1,002,900",
        "usd": USD_LINE.format("2.00", "2.00", "0.35")})
    tx("toss:1", "2026-04-10", 290, "외화세금환급 프로셰어즈 QQQ 3배 ETF", "toss_pdf", "t3",  # tax back: no dividend of its own
       {"line": "2026.04.10 외화세금환급 프로셰어즈 QQQ 3배 ETF 1,450.00 0 290 290 0 0 0 0 5 1,003,190", "usd": 0.2})
    tx("kis:1", "2026-04-22", -2800, "해외배당 현지세금 정산 (환급 $1.00 − 재징수 $3.00)", "kis_capture", "c1",
       {"usd": -2.0, "rate": 1400.0})
    tx("hana:1", "2026-04-25", 50000, "배당", "hana_capture", "h1", {"shown": "50,000"})  # no tax record, no USD
    tx("hana:1", "2026-01-10", 26000, "배당", "hana_capture", "h0", {"shown": "26,000"})  # before the first fx row
    tx("toss:1", "2026-04-28", 700, "외화증권배당금입금 이상한 행", "toss_pdf", "t4", {"usd": 0.5})  # no line: as booked
    tx("toss:1", "2026-05-04", 1450, "외화증권배당금입금 세금절약 ETF", "toss_pdf", "t5",  # a tax word in the 종목명 only
       {"line": "2026.05.04 외화증권배당금입금 세금절약 ETF 1,450.00 1 1,450 1,450 0 0 256 0 1 1,004,640", "usd": 1.0})
    tx("toss:1", "2026-05-06", -1450, "외화증권배당금입금취소 세금절약 ETF", "toss_pdf", "t6",  # reversed: its tax back too
       {"line": "2026.05.06 외화증권배당금입금취소 세금절약 ETF 1,450.00 1 1,450 1,450 0 0 256 0 1 1,003,190", "usd": -1.0})
    tx("kis:1", "2026-05-08", 1400, "해외배당 BAD", "kis_api", "div:BAD:1", {"usd": 1.0, "gross": "nan", "rate": 1400.0})
    return c


def test_every_source_by_month_and_asset(conn):
    got = {(x["month"], x["name"]): x for x in dividends.rows(conn)}
    assert list(got) == sorted(got)
    j = got[("2026-03", "JEPQ")]
    assert (j["krw"], j["usd"], j["gross_krw"], j["gross_usd"], j["flat"]) == (11900, 8.5, 14000, 10.0, False)
    d = got[("2026-03", "아이셰어즈 배당성장주 ETF")]
    assert (d["krw"], d["usd"], d["gross_krw"], d["gross_usd"]) == (14500, 10.0, 17060, pytest.approx(11.77))
    t = got[("2026-03", "프로셰어즈 QQQ 3배 ETF")]
    assert (t["krw"], t["usd"], t["gross_krw"], t["gross_usd"]) == (2900, 2.0, 3412, pytest.approx(2.35))
    r = got[("2026-04", "프로셰어즈 QQQ 3배 ETF")]  # the refund: money in, no pre-tax dividend, so it lowers the tax
    assert (r["krw"], r["usd"], r["gross_krw"], r["gross_usd"]) == (290, 0.2, 0, 0.0)
    s = got[("2026-04", "세금 정산")]
    assert (s["krw"], s["usd"], s["gross_krw"]) == (-2800, -2.0, 0)
    h = got[("2026-04", "퇴직연금")]  # the account's name; pre-tax = after-tax, flagged; USD at the fx of its date
    assert (h["krw"], h["gross_krw"], h["usd"], h["gross_usd"], h["flat"]) == (50000, 50000, pytest.approx(35.71), pytest.approx(35.71), True)
    assert got[("2026-01", "퇴직연금")]["usd"] == 20.0  # before fx starts: its first rate (1,300)
    odd = got[("2026-04", "외화증권배당금입금 이상한 행")]
    assert (odd["krw"], odd["gross_krw"], odd["flat"]) == (700, 700, True)
    e = got[("2026-05", "세금절약 ETF")]  # a dividend and its reversal: nothing left, before tax or after
    assert (e["krw"], e["gross_krw"], e["usd"]) == (0, 0, 0.0)
    bad = got[("2026-05", "해외배당 BAD")]  # NaN in raw: as booked, not a 500 for the whole summary
    assert (bad["krw"], bad["gross_krw"], bad["flat"]) == (1400, 1400, True)
    assert sum(x["krw"] for x in got.values()) == conn.execute("SELECT SUM(amount) FROM transactions").fetchone()[0]


def test_summary_carries_the_rows(conn):
    from fastapi.testclient import TestClient
    from assetlog import web
    conn.commit()
    rows = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 50000)).get("/api/summary").json()["dividend_rows"]
    assert rows == dividends.rows(conn)
