"""보유 탭 '다른 종목과 비교': after-tax total-return indexes of US ETFs, and the dollars the user put into each.

The page does the comparing (what the same buys would be worth in another ETF, or a lump sum over 1-5 years); this
module only gathers its inputs, once a day:

- Prices: KIS 해외주식 기간별시세 (HHDFS76240000), 100 days a call ending at BYMD, both raw closes (MODP=0) and
  수정주가 (MODP=1). 수정주가 is back-adjusted for distributions and splits (checked live 2026-11-30: adj/raw steps
  on each ex-date by 1 - dividend/previous close, QQQ 2026-09-21, JEPQ every month), so the step between two
  consecutive days is the day's event factor f. f in [MIN_DIV, 1) is a distribution, taxed at TAX before it is
  reinvested; anything else is a split and kept whole. The index is the raw close's daily change over that factor.
- The user's buys and sells of US symbols: KIS 해외주식 기간손익 trades (CTOS4001R, history from the account's first
  trade) and Toss's closed orders, each as dollars (quantity x price) on the US trade date.

The cache (data/compare-cache.json) keeps raw closes and event factors per symbol, never the adjusted closes: those
are rescaled at every new distribution. It is rebuilt once per DAY_START-to-DAY_START day (US closes are final by
then), or when the list of extra symbols changes.
"""
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from . import cloud
from .brokers import kis, toss

TAX = 0.15           # US withholding on a Korean resident's distributions (the FIRE tab's assumption too)
MIN_DIV = 0.75       # a step below this is a split, not a 25%+ distribution
CHECK = 0.9          # a step in [MIN_DIV, CHECK) counts as a distribution only if KIS lists cash rights then
NOISE = 2e-4         # adj/raw ratio jitter from 4-decimal closes; QQQ's smallest quarterly step is ~1e-3
YEARS = 5            # price history kept: the page's longest lump-sum period
DAY_START = 7        # KST hour the cache day turns over
EXCHANGES = ("NAS", "AMS", "NYS")
DAILY = ("/uapi/overseas-price/v1/quotations/dailyprice", "HHDFS76240000")
SYMBOL = re.compile(r"^[A-Z][A-Z.]{0,9}$")
EXTRA, CACHE = "compare.json", "compare-cache.json"
KST = timezone(timedelta(hours=9))


def extra():
    """The symbols the user added for comparing (QQQ until they choose)."""
    return cloud._read(EXTRA, {}).get("extra") or ["QQQ"]


def save_extra(symbols):
    clean = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    bad = [s for s in clean if not SYMBOL.match(s)]
    if bad or not 1 <= len(clean) <= 10:
        raise ValueError(f"미국 종목 코드를 1~10개 넣어 주세요{': ' + ', '.join(bad) if bad else ''}")
    cloud._write(EXTRA, {"extra": clean})
    return clean


def final_day(now=None):
    """The last US trading day whose close is final: KIS also answers for today's session (the overnight one at
    00:00 ET, 2026-11-30) with a price that still moves."""
    return ((now or datetime.now(toss.ET)).astimezone(toss.ET) - timedelta(hours=16, minutes=30)).date().isoformat()


def _page(cfg, symbol, excd, bymd, modp):
    last = final_day()
    rows = [r for page in kis._get(cfg, *DAILY, {"AUTH": "", "EXCD": excd, "SYMB": symbol, "GUBN": "0",
                                                  "BYMD": bymd, "MODP": modp}, limit=1)
            for r in (page.get("output2") or []) if r.get("xymd") and float(r.get("clos") or 0) > 0]
    days = {f"{r['xymd'][:4]}-{r['xymd'][4:6]}-{r['xymd'][6:]}": float(r["clos"]) for r in rows}
    return {d: c for d, c in days.items() if d <= last}


def factors(raw, adj):
    """{day: f} for the days whose adj/raw ratio stepped from the day before (both pages from one fetch)."""
    days = sorted(set(raw) & set(adj))
    out = {}
    for a, b in zip(days, days[1:]):
        f = (adj[a] / raw[a]) / (adj[b] / raw[b])
        if abs(f - 1) > NOISE:
            out[b] = round(f, 6)
    return out


def _fetch(cfg, symbol, excd, since):
    """(raw closes, factors) back from today to since, a page pair at a time. Each older page ends on the newer
    page's first day, whose own factor needs the day before it: an ex-date or split there is not lost."""
    raw, fs, bymd = {}, {}, ""
    while True:
        r, a = _page(cfg, symbol, excd, bymd, "0"), _page(cfg, symbol, excd, bymd, "1")
        new = set(r) - set(raw)
        raw.update(r)
        fs.update(factors(r, a))  # a ratio of ratios: the same from any fetch, whatever the adjustment base
        if not new or min(r) <= since:
            return raw, fs
        bymd = min(r).replace("-", "")


def _splits(cfg, symbol, excd, fs):
    """The days of fs whose step is too big to take for a distribution without KIS's cash rights around it: a 5:4
    split or a spin-off moves the adjusted price like a 20% distribution would. One rights call, and only then."""
    big = sorted(d for d, f in fs.items() if MIN_DIV <= f < CHECK)
    if not big:
        return []
    days = [date.fromisoformat(d) for d in big]
    paid = [date(int(x["bass_dt"][:4]), int(x["bass_dt"][4:6]), int(x["bass_dt"][6:8]))
            for x in kis.rights_of(cfg, symbol, excd, days[0] - timedelta(days=7), days[-1] + timedelta(days=10))]
    # the record date is the ex-date (T+1, since 2024-05) or a business day after it
    return [d for d, x in zip(big, days) if not any(-3 <= (p - x).days <= 7 for p in paid)]


def _update(cfg, symbol, kept, since):
    """kept ({excd, close, f, split} from the cache, or None) brought up to today."""
    if kept:  # back until the pages overlap the cache: corrections and the newest factors land on top, no gap
        raw, fs = _fetch(cfg, symbol, kept["excd"], max(kept["close"]))
        if not raw:
            raise LookupError("최근 시세가 없어요 (상장폐지되었거나 거래소가 바뀌었을 수 있어요)")
        first = min(raw)  # its own factor came from the older pages: the cache keeps it
        f = {d: v for d, v in kept["f"].items() if d <= first}
        f.update(fs)
        split = sorted({d for d in kept.get("split", []) if d <= first} | set(_splits(cfg, symbol, kept["excd"], fs)))
        return {"excd": kept["excd"], "close": {**kept["close"], **raw}, "f": f, "split": split}
    # the exchange whose page is fullest: a wrong one can answer too (GM on NAS: 9 days, 2026-11-30)
    rows, excd = max((len(_page(cfg, symbol, x, "", "0")), x) for x in EXCHANGES)
    if not rows:
        raise LookupError("시세를 찾지 못했어요 (미국 상장 종목 코드인지 확인하세요)")
    raw, fs = _fetch(cfg, symbol, excd, since)
    return {"excd": excd, "close": raw, "f": fs, "split": _splits(cfg, symbol, excd, fs)}


def index(close, fs, split=()):
    """{day: after-tax total-return index}, 1 on the first day. split: days whose step is not a distribution."""
    out, prev, level = {}, None, 1.0
    for d in sorted(close):
        if prev is not None:
            f = fs.get(d, 1.0)
            g = 1 - (1 - TAX) * (1 - f) if MIN_DIV <= f < 1 and d not in split else f  # reinvested after tax
            level *= close[d] / close[prev] / g
        out[d], prev = level, d
    return out


def flows(kis_rows, toss_fills):
    """{(US trade date, symbol): dollars in (+ buy, - sell)} from KIS CTOS4001R rows and toss._fills() tuples.
    KIS: tr_frcr_amt2, the trade's dollars before fees (미니스탁 too, whose ccld_qty can be 0); USD rows only."""
    out = defaultdict(float)
    for x in kis_rows:
        if x.get("crcy_cd", "USD") != "USD":
            continue
        d, usd = x["trad_dt"], float(x["tr_frcr_amt2"])
        out[(f"{d[:4]}-{d[4:6]}-{d[6:]}", x["pdno"])] += -usd if x["sll_buy_dvsn_cd"] == "01" else usd
    for symbol, currency, _, cash, at in toss_fills:
        if currency == "USD":  # fees included here, not for KIS: either way the same dollars go into every line
            out[(toss._trade_day(at), symbol)] -= float(cash)
    return dict(out)


def _trades(cfg, since, today, errors):
    """flows() of every broker with keys; a broker that fails is named in errors and left out."""
    out = {}
    if all(cfg.get(k) for k in kis.REQUIRED):
        try:  # parsing too: a row of a shape not seen before must not fail the whole card
            out.update(flows(kis._rows(cfg, kis.TRADES, {
                **kis._account(cfg), "ERLM_STRT_DT": f"{since:%Y%m%d}", "ERLM_END_DT": f"{today:%Y%m%d}",
                "OVRS_EXCG_CD": "", "PDNO": "", "SLL_BUY_DVSN_CD": "00", "LOAN_DVSN_CD": "", "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": ""}, "output1"), []))
        except Exception as e:
            errors["kis"] = f"매매 내역: {type(e).__name__}: {e}"[:300]
    if all(cfg.get(k) for k in toss.REQUIRED):
        try:
            fills = []
            for a in toss._get(cfg, "/api/v1/accounts")["result"]:
                if a["accountType"] == "BROKERAGE":
                    fills += toss._fills(toss._orders(cfg, a["accountSeq"], since, today))
            for k, usd in flows([], fills).items():
                out[k] = out.get(k, 0.0) + usd
        except Exception as e:
            errors["toss"] = f"매매 내역: {type(e).__name__}: {e}"[:300]
    return out


def day(now=None):
    """The cache day: it turns over at DAY_START KST, after the US close."""
    return ((now or datetime.now(KST)) - timedelta(hours=DAY_START)).date().isoformat()


def build(cfg, now=None):
    """The page's input, from the cache when it is today's and for the same extra symbols."""
    want, today = extra(), day(now)
    cache = cloud._read(CACHE, {"prices": {}})
    if cache.get("day") == today and cache.get("extra") == want:
        return cache["out"]
    if not all(cfg.get(k) for k in kis.REQUIRED):
        raise RuntimeError("한국투자증권 API 키가 있어야 시세를 받을 수 있어요")
    since = date.fromisoformat(today) - timedelta(days=365 * YEARS + 7)
    errors, retry = {}, False
    trades = _trades(cfg, since, (now or datetime.now(KST)).date(), errors)
    bought = defaultdict(float)
    for (_, symbol), usd in trades.items():
        bought[symbol] += usd
    symbols = list(dict.fromkeys(want + sorted(s for s in bought if SYMBOL.match(s))))
    prices, series = cache["prices"], {}
    for symbol in symbols:
        try:
            prices[symbol] = _update(cfg, symbol, prices.get(symbol), since.isoformat())
        except LookupError as e:  # a typo stays one: asking again every run won't fix it
            errors[symbol] = str(e)
        except Exception as e:
            errors[symbol], retry = f"{type(e).__name__}: {e}"[:300], True
        if symbol in prices:
            close = {d: c for d, c in prices[symbol]["close"].items() if since.isoformat() <= d <= final_day(now)}
            series[symbol] = index(close, prices[symbol]["f"], prices[symbol].get("split", ()))
    dates = sorted({d for s in series.values() for d in s})
    out = {"day": today, "dates": dates, "tax": TAX, "extra": want, "errors": errors,
           # 6 significant digits keep a 5-year index to well under 0.01%p and the body small
           "tr": {s: [float(f"{v[d]:.6g}") if d in v else None for d in dates] for s, v in series.items()},
           "flows": sorted([d, s, round(usd, 2)] for (d, s), usd in trades.items() if s in series and abs(usd) >= 0.01)}
    retry = retry or "kis" in errors or "toss" in errors
    cloud._write(CACHE, {"day": None if retry else today, "extra": want, "prices": prices, "out": out})  # failed: next call tries again
    return out
