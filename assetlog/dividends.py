"""배당 탭: every DIVIDEND row of the ledger as (month, asset) with its after-tax and pre-tax money, in KRW and USD.

How each source keeps a dividend (checked against the real ledger 2026-12-03):
- kis_api, toss_api (kis.us_dividends): memo "해외배당 <symbol>", raw {usd (net), gross, withheld, rate}; amount = usd x rate.
- toss_pdf (거래내역서): memo "<거래구분> <종목명>". The cash credited is 정산금액 (= 거래대금); 제세금 is the US tax
  taken before it, so pre-tax = 정산금액 + 제세금 (15% of that, every row). raw line ends in importers.USD_TAIL in KRW;
  raw usd is the USD change, or the "($ ...)" line itself in imports before 2026-10.
- A row whose memo names a tax (외화세금환급, 외국납부세액출금, 현지세금 정산, 배당소득세): tax moving, no dividend of
  its own: pre-tax 0, so it only moves the tax figure. Toss names the asset; anything else is "세금 정산".
- Anything else (screen captures, csv, manual, the DC model): pre-tax = after-tax ("flat"): a pension pays its
  dividends untaxed, and no other source says what was withheld.
A Toss 종목명 stays the name: Toss's API names holdings by ticker, so nothing ties the two (2026-12-03).
USD: the row's own when it has one, else KRW at the fx of its date (the first fx row before fx starts).
"""
import json
import math
import re
from bisect import bisect_right

from . import importers

KIS_SYMBOL = re.compile(r"^해외배당 ([A-Z][A-Z.]{0,9})$")
TAX = re.compile(r"세금|세액|소득세|현지세")


def _num(v):
    return v if isinstance(v, (int, float)) else importers._num(v)


def _toss(amount, raw):
    """(net usd, tax krw) of a toss_pdf row."""
    nums = [importers._num(x) for x in re.findall(importers.NUM, raw["line"])]
    if len(nums) < len(importers.USD_TAIL):  # not the row the importer checked: as booked
        raise ValueError("toss line without its columns")
    tail = dict(zip(importers.USD_TAIL, nums[-len(importers.USD_TAIL):]))
    usd = raw.get("usd")
    if isinstance(usd, str):  # the ($ ...) line: its 정산금액, signed like the row
        usd = dict(zip(importers.USD_LINE, map(importers._num, importers.USD_VALUES.findall(usd))))["정산금액"] * (1 if amount >= 0 else -1)
    return usd, tail["제세금"]


def _one(amount, memo, source, raw, account):
    """(name, usd, gross krw, gross usd or None, flat) of one DIVIDEND row; usd None when the row has none."""
    kind, _, product = memo.partition(" ")
    tax_row = bool(TAX.search(kind if source == "toss_pdf" else memo))  # a Toss 종목명 may hold the word too
    if source == "toss_pdf":
        usd, tax = _toss(amount, raw)  # 제세금 unsigned: a reversed dividend takes its tax back too
        name = product or ("세금 정산" if tax_row else memo)
        return name, usd, 0.0 if tax_row else amount + math.copysign(tax, amount), None, False
    m = KIS_SYMBOL.match(memo)
    name = m[1] if m else "세금 정산" if tax_row else account
    if tax_row:
        return name, _num(raw["usd"]) if "usd" in raw else None, 0.0, None, False
    if {"gross", "usd", "rate"} <= set(raw):
        return name, float(raw["usd"]), float(raw["gross"]) * float(raw["rate"]), float(raw["gross"]), False
    return name, None, amount, None, True


def rows(conn):
    """[{month, name, krw, usd, gross_krw, gross_usd, flat}] by month and asset, months ascending. flat: some of it
    has no tax record (pre-tax taken as after-tax)."""
    fx = [(d, r) for d, r in conn.execute("SELECT date, krw FROM fx WHERE currency = 'USD' ORDER BY date")]
    out = {}
    for d, amount, memo, source, raw, account in conn.execute(
            "SELECT t.date, t.amount, t.memo, t.source, t.raw, a.name FROM transactions t JOIN accounts a ON a.id = t.account_id "
            "WHERE t.kind = 'DIVIDEND' ORDER BY t.date, t.id"):
        memo = (memo or "").strip()
        try:
            raw = json.loads(raw) if raw else {}
            name, usd, gross_krw, gross_usd, flat = _one(amount, memo, source, raw if isinstance(raw, dict) else {}, account)
            if not all(math.isfinite(v) for v in (usd, gross_krw, gross_usd) if v is not None):  # NaN, inf: round() raises
                raise ValueError("not a finite amount")
        except (KeyError, ValueError, TypeError, IndexError):  # a row of a shape not seen before: as booked, not a 500
            name, usd, gross_krw, gross_usd, flat = memo or account, None, amount, None, True
        if usd is None and fx:  # ponytail: before the first fx row, that row's rate
            usd = amount / fx[max(bisect_right(fx, (d, float("inf"))) - 1, 0)][1]
        if gross_usd is None and usd is not None:  # the KRW figures' pre-tax ratio
            gross_usd = usd * gross_krw / amount if amount else 0.0
        o = out.setdefault((d[:7], name), {"month": d[:7], "name": name, "krw": 0.0, "usd": 0.0, "gross_krw": 0.0,
                                           "gross_usd": 0.0, "flat": False})
        o["krw"] += amount
        o["gross_krw"] += gross_krw
        o["flat"] |= flat
        for k, v in (("usd", usd), ("gross_usd", gross_usd)):
            o[k] = None if v is None or o[k] is None else o[k] + v
    return [{**o, "krw": round(o["krw"]), "gross_krw": round(o["gross_krw"]),
             "usd": o["usd"] if o["usd"] is None else round(o["usd"], 2),
             "gross_usd": o["gross_usd"] if o["gross_usd"] is None else round(o["gross_usd"], 2)}
            for _, o in sorted(out.items())]
