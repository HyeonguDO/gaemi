"""compare.py: after-tax total-return indexes from KIS raw and 수정주가 pages, the user's flows, the daily cache."""
from datetime import datetime, timedelta, timezone

import pytest

from assetlog import compare

KST = timezone(timedelta(hours=9))


def test_a_distribution_is_reinvested_after_tax_and_a_split_is_not_a_loss():
    # day 2 goes ex a $1 distribution (adj scales day 1 by 0.99); day 3 splits 2:1 (adj halves days 1-2)
    raw = {"2026-01-02": 100.0, "2026-01-05": 101.0, "2026-01-06": 50.5}
    adj = {"2026-01-02": 100.0 * 0.99 / 2, "2026-01-05": 101.0 / 2, "2026-01-06": 50.5}
    f = compare.factors(raw, adj)
    assert f == pytest.approx({"2026-01-05": 0.99, "2026-01-06": 0.5})
    tr = compare.index(raw, f)
    assert tr["2026-01-05"] == pytest.approx(101 / (100 - 0.85))  # the dividend less 15% bought more shares
    assert tr["2026-01-06"] == pytest.approx(tr["2026-01-05"])  # half the price, twice the shares


def test_a_step_on_a_page_boundary_is_kept(monkeypatch):
    days = [f"2026-01-{d:02d}" for d in range(1, 11)]
    raw = {d: 100.0 for d in days}
    adj = {d: (99.0 if d < "2026-01-06" else 100.0) for d in days}  # ex-date 01-06, the newer page's first day
    calls = []

    def page(cfg, symbol, excd, bymd, modp):  # 5 days a page, ending on bymd (today if empty)
        calls.append((bymd, modp))
        end = days[-1] if not bymd else f"{bymd[:4]}-{bymd[4:6]}-{bymd[6:]}"
        got = [d for d in days if d <= end][-5:]
        return {d: (raw if modp == "0" else adj)[d] for d in got}

    monkeypatch.setattr(compare, "_page", page)
    close, f = compare._fetch({}, "JEPQ", "NAS", "2026-01-01")
    assert sorted(close) == days and f == pytest.approx({"2026-01-06": 0.99})
    assert calls[2][0] == "20260106"  # the older page ends on the newer page's first day


def test_flows_in_dollars_by_us_trade_day():
    kis_rows = [{"trad_dt": "20260105", "pdno": "JEPQ", "sll_buy_dvsn_cd": "02", "crcy_cd": "USD", "tr_frcr_amt2": "555"},
                {"trad_dt": "20260105", "pdno": "JEPQ", "sll_buy_dvsn_cd": "02", "crcy_cd": "USD", "tr_frcr_amt2": "110",
                 "ccld_qty": "0", "loan_dvsn_name": "미니스탁"},  # a fractional buy: no whole shares, still dollars
                {"trad_dt": "20260210", "pdno": "JEPQ", "sll_buy_dvsn_cd": "01", "crcy_cd": "USD", "tr_frcr_amt2": "240"},
                {"trad_dt": "20260210", "pdno": "FPT", "sll_buy_dvsn_cd": "02", "crcy_cd": "VND", "tr_frcr_amt2": "9000000"}]
    # 2026-03-02 22:00 ET is the overnight session: it trades for 03-03
    at = datetime(2026, 3, 3, 12, 0, tzinfo=KST)
    toss_fills = [("XQQI", "USD", 3, -150.3, at), ("005930", "KRW", 1, -70000, at)]
    assert compare.flows(kis_rows, toss_fills) == pytest.approx(
        {("2026-01-05", "JEPQ"): 665.0, ("2026-02-10", "JEPQ"): -240.0, ("2026-03-03", "XQQI"): 150.3})


def test_extra_symbols_are_checked():
    assert compare.extra() == ["QQQ"]
    assert compare.save_extra([" qqq", "QLD", "TQQQ", "QQQ"]) == ["QQQ", "QLD", "TQQQ"]
    assert compare.extra() == ["QQQ", "QLD", "TQQQ"]
    for bad in ([], ["QQQ;DROP"], ["A" + c for c in "ABCDEFGHIJK"]):  # none, not a ticker, 11
        with pytest.raises(ValueError):
            compare.save_extra(bad)


def test_build_once_a_day_and_again_after_a_failure(monkeypatch):
    cfg = {"KIS_APP_KEY": "k", "KIS_APP_SECRET": "s", "KIS_CANO": "1"}
    calls, fail = [], {"on": False}

    def update(cfg, symbol, kept, since):
        calls.append(symbol)
        if fail["on"]:
            raise RuntimeError("KIS down")
        return {"excd": "NAS", "close": {"2026-11-27": 100.0, "2026-11-28": 102.0}, "f": {}}

    monkeypatch.setattr(compare, "_update", update)
    monkeypatch.setattr(compare, "_trades", lambda cfg, since, today, errors: {("2026-11-27", "JEPQ"): 500.0})
    morning = datetime(2026, 11, 30, 8, 0, tzinfo=KST)
    out = compare.build(cfg, morning)
    assert calls == ["QQQ", "JEPQ"] and out["day"] == "2026-11-30"
    assert out["tr"]["QQQ"] == [1.0, 1.02] and out["flows"] == [["2026-11-27", "JEPQ", 500.0]]
    assert compare.build(cfg, morning + timedelta(hours=3)) == out and len(calls) == 2  # same day: the cache
    fail["on"] = True
    next_day = morning + timedelta(days=1)
    kept = compare.build(cfg, next_day)
    assert kept["tr"] == out["tr"] and "QQQ" in kept["errors"]  # yesterday's prices, the failure named
    compare.build(cfg, next_day)
    assert len(calls) == 6  # a failed day is tried again on the next call
    with pytest.raises(RuntimeError, match="한국투자증권"):
        compare.build({}, next_day)


def test_api_answers_without_keys_and_checks_the_symbols():
    from fastapi.testclient import TestClient
    from assetlog import web
    c = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 50000))
    assert "한국투자증권" in c.get("/api/compare").json()["error"]  # 200: the phone copy gets the reason too
    assert c.post("/api/compare", json={"extra": ["qld", "TQQQ"]}).json() == {"extra": ["QLD", "TQQQ"]}
    assert c.post("/api/compare", json={"extra": "QLD"}).status_code == 400
    assert c.post("/api/compare", json={"extra": ["Q;"]}).status_code == 400


def test_a_session_still_trading_is_not_a_close():
    et = timezone(timedelta(hours=-5))
    assert compare.final_day(datetime(2026, 11, 30, 0, 5, tzinfo=et)) == "2026-11-29"   # Monday's overnight session
    assert compare.final_day(datetime(2026, 11, 30, 16, 20, tzinfo=et)) == "2026-11-29"  # closing auction just ended
    assert compare.final_day(datetime(2026, 11, 30, 17, 0, tzinfo=et)) == "2026-11-30"   # 07:00 KST: final


def test_a_stale_cache_pages_back_to_meet_it_and_a_big_step_needs_cash_rights(monkeypatch):
    days = [f"2026-{m:02d}-{d:02d}" for m in range(1, 7) for d in (5, 15, 25)]  # 18 days, 5 a page
    raw = {d: (100.0 if d < "2026-03-05" else 80.0) for d in days}  # the price drops 20% on 03-05: split or payout?
    adj = {d: 80.0 for d in days}
    page = lambda cfg, symbol, excd, bymd, modp: {
        d: (raw if modp == "0" else adj)[d] for d in [x for x in days if not bymd or x <= f"{bymd[:4]}-{bymd[4:6]}-{bymd[6:]}"][-5:]}
    monkeypatch.setattr(compare, "_page", page)
    monkeypatch.setattr(compare.kis, "rights_of", lambda *a: [])  # no cash then: a split
    kept = {"excd": "NAS", "close": {d: raw[d] for d in days[:3]}, "f": {}, "split": []}  # last seen 01-25, months ago
    got = compare._update({}, "XYZ", kept, "2021-01-01")
    assert sorted(got["close"]) == days and got["f"] == pytest.approx({"2026-03-05": 0.8}) and got["split"] == ["2026-03-05"]
    assert compare.index(got["close"], got["f"], got["split"])[days[-1]] == pytest.approx(1.0)
    monkeypatch.setattr(compare.kis, "rights_of", lambda *a: [{"bass_dt": "20260305"}])  # cash on the day: a payout
    got = compare._update({}, "XYZ", kept, "2021-01-01")
    assert got["split"] == [] and compare.index(got["close"], got["f"])[days[-1]] == pytest.approx(0.8 / 0.83)  # 15% of it taxed
