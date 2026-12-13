#!/usr/bin/env python3
"""Two analysts rate every stock Aman holds, then settle on one of five verdicts.

Fundamentals analyst: valuation (P/E against the industry P/E, PEG), quality (ROE/ROCE), growth
(3-year sales and profit growth) and balance sheet (debt to equity). Figures come from
raw/fundamentals.json, which the daily run fills from Screener.

Technicals analyst: trend (price against its 50- and 200-day averages), momentum (RSI 14, MACD),
strength against the Nifty 50 over 3 months, distance from the 52-week high and low, and the
market backdrop (Nifty against its own 200-day average, plus raw/macro.json notes). Prices come
from the Kite daily candles saved in raw/hist/<SYMBOL>.json.

Each analyst scores a stock from -2 (very weak) to +2 (very strong) using only figures that were
actually fetched. The consensus starts from the average of the two scores; when the analysts point
in opposite directions the consensus is pulled toward the middle. The daily run then writes the
debate (raw/debate.json): one line per analyst, a reply, and the agreed verdict, which may move at
most one step away from the computed one, with a stated reason.

Usage:
  analysts.py draft --raw DIR [--today YYYY-MM-DD]
      Computes both analysts' numbers and scores, writes DIR/ratings_draft.json and prints a short
      table for the weekly run to argue over before it writes DIR/debate.json. If DIR/prior_ratings.json
      exists (written by build.py prior), last week's verdict is shown beside each stock.
Plaintext stays on the machine that runs it; build.py puts the result inside the encrypted page.
"""
import argparse, datetime as dt, json, math, os, sys

CATS = [("super_bullish", "Super bullish"), ("bullish", "Bullish"), ("okayish", "Okayish"),
        ("bearish", "Bearish"), ("super_bearish", "Super bearish")]
CAT_KEYS = [k for k, _ in CATS]
CAT_NAME = dict(CATS)
SKIP = {"NIFTYBEES", "GOLDCASE", "GOLDBEES", "LIQUIDBEES", "BANKBEES", "SILVERBEES"}
BANKISH = ("bank", "finance", "nbfc", "financial", "insurance")


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def num(v):
    try:
        if v is None or v == "":
            return None
        f = float(str(v).replace(",", "").replace("%", ""))
        return f if math.isfinite(f) else None
    except Exception:
        return None


# ---------- price maths ----------

def candles(obj):
    rows = obj.get("data") if isinstance(obj, dict) else obj
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        c = num(r.get("close"))
        if c is None or c <= 0:
            continue
        out.append({"date": str(r.get("date") or "")[:10], "close": c,
                    "high": num(r.get("high")) or c, "low": num(r.get("low")) or c, "volume": num(r.get("volume")) or 0})
    out.sort(key=lambda r: r["date"])
    # one row per day: intraday candles (e.g. 60-minute, used for recent listings) are merged into a daily one
    ded = {}
    for r in out:
        d = ded.get(r["date"])
        if d is None:
            ded[r["date"]] = dict(r)
        else:
            d.update(close=r["close"], high=max(d["high"], r["high"]), low=min(d["low"], r["low"]), volume=d["volume"] + r["volume"])
    return [ded[k] for k in sorted(ded)]


def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def ema_series(xs, n):
    if len(xs) < n:
        return []
    k = 2 / (n + 1)
    e = sum(xs[:n]) / n
    out = [e]
    for x in xs[n:]:
        e = x * k + e * (1 - k)
        out.append(e)
    return out  # aligned to xs[n-1:]


def rsi(xs, n=14):
    if len(xs) < n + 1:
        return None
    gains = [max(0, xs[i] - xs[i - 1]) for i in range(1, len(xs))]
    losses = [max(0, xs[i - 1] - xs[i]) for i in range(1, len(xs))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def macd(xs):
    e12, e26 = ema_series(xs, 12), ema_series(xs, 26)
    if not e26 or len(xs) < 35:
        return None
    e12 = e12[len(e12) - len(e26):]
    line = [a - b for a, b in zip(e12, e26)]
    sig = ema_series(line, 9)
    if not sig:
        return None
    return {"macd": line[-1], "signal": sig[-1], "hist": line[-1] - sig[-1]}


def ret(xs, n):
    return xs[-1] / xs[-1 - n] - 1 if len(xs) > n and xs[-1 - n] else None


def tech_numbers(rows):
    xs = [r["close"] for r in rows]
    if len(xs) < 30:
        return None
    last = rows[-252:]
    hi, lo = max(r["high"] for r in last), min(r["low"] for r in last)
    vols = [r["volume"] for r in rows]
    m = macd(xs)
    return {
        "as_of": rows[-1]["date"], "days": len(xs), "price": xs[-1],
        "sma20": sma(xs, 20), "sma50": sma(xs, 50), "sma200": sma(xs, 200),
        "rsi14": rsi(xs), "macd": m,
        "ret_1m": ret(xs, 21), "ret_3m": ret(xs, 63), "ret_1y": ret(xs, 250),
        "high_52w": hi, "low_52w": lo,
        "from_high": xs[-1] / hi - 1 if hi else None, "from_low": xs[-1] / lo - 1 if lo else None,
        "vol_ratio": (sum(vols[-20:]) / 20) / (sum(vols[-100:]) / 100) if len(vols) >= 100 and sum(vols[-100:]) else None,
    }


# ---------- the two analysts ----------

def pct(v, d=0):
    return "n/a" if v is None else f"{v * 100:+.{d}f}%"


def score_fund(f):
    """Returns (score or None, parts) where parts is a list of {name, value, points, why}."""
    if not isinstance(f, dict):
        return None, [], ["No fundamentals were fetched for this stock today."]
    parts, gaps = [], []
    bank = bool(f.get("is_bank")) or any(w in str(f.get("sector") or "").lower() for w in BANKISH)
    pe, ipe = num(f.get("pe")), num(f.get("industry_pe"))
    if pe is not None and pe <= 0:
        parts.append({"name": "Valuation", "value": "loss-making (no P/E)", "points": -2, "why": "The company made a loss over the last year, so there are no earnings to value."})
    elif pe is not None and ipe:
        r = pe / ipe
        p = 2 if r < 0.7 else 1 if r < 0.9 else 0 if r <= 1.1 else -1 if r <= 1.4 else -2
        parts.append({"name": "Valuation", "value": f"P/E {pe:.1f} vs industry {ipe:.1f} ({(r - 1) * 100:+.0f}%)", "points": p,
                      "why": "cheaper than its industry" if p > 0 else "priced in line with its industry" if p == 0 else "dearer than its industry"})
    elif pe is not None:
        gaps.append("industry P/E")
        parts.append({"name": "Valuation", "value": f"P/E {pe:.1f} (industry P/E not found)", "points": None, "why": "no industry figure to compare with"})
    else:
        gaps.append("P/E")
    pg = num(f.get("profit_growth_3y"))
    sg = num(f.get("sales_growth_3y"))
    if pe and pe > 0 and pg and pg > 0:
        peg = pe / pg
        p = 1 if peg < 1 else 0 if peg <= 2.5 else -1
        parts.append({"name": "PEG", "value": f"{peg:.2f} (P/E ÷ 3-yr profit growth)", "points": p,
                      "why": "price looks low for its growth" if p > 0 else "price looks high for its growth" if p < 0 else "price is fair for its growth"})
    g = [x for x in (pg, sg) if x is not None]
    if g:
        def gp(x):
            return 2 if x > 20 else 1 if x > 10 else 0 if x >= 0 else -1 if x >= -10 else -2
        p = round(sum(gp(x) for x in g) / len(g))
        parts.append({"name": "Growth", "value": f"3-yr sales {sg if sg is not None else 'n/a'}%, profit {pg if pg is not None else 'n/a'}% a year", "points": p,
                      "why": "growing fast" if p >= 2 else "growing steadily" if p == 1 else "barely growing" if p == 0 else "shrinking"})
    else:
        gaps.append("growth")
    q_name = "ROE" if bank else "ROCE"
    q = num(f.get("roe")) if bank else (num(f.get("roce")) if num(f.get("roce")) is not None else num(f.get("roe")))
    if q is not None:
        p = 2 if q > 20 else 1 if q > 15 else 0 if q > 10 else -1 if q > 5 else -2
        parts.append({"name": "Quality", "value": f"{q_name} {q:.1f}%", "points": p,
                      "why": "earns very well on its capital" if p >= 2 else "earns well on its capital" if p == 1 else "average returns on capital" if p == 0 else "weak returns on capital"})
    else:
        gaps.append(q_name)
    de = num(f.get("debt_to_equity"))
    if not bank and de is not None:
        p = 1 if de < 0.3 else 0 if de < 1 else -1 if de < 2 else -2
        parts.append({"name": "Debt", "value": f"debt/equity {de:.2f}", "points": p,
                      "why": "little debt" if p > 0 else "manageable debt" if p == 0 else "heavy debt"})
    elif bank:
        pb, ipb = num(f.get("pb")), num(f.get("industry_pb"))
        if pb is not None:
            parts.append({"name": "Book value", "value": f"price/book {pb:.2f}" + (f" vs peers {ipb:.2f}" if ipb else ""), "points": None, "why": "shown for context (banks are judged on book value)"})
    scored = [x["points"] for x in parts if x["points"] is not None]
    if len(scored) < 2:
        return None, parts, gaps + ["too few figures to score"]
    return max(-2.0, min(2.0, sum(scored) / len(scored))), parts, gaps


def score_tech(t, nifty, nifty_t):
    if not t:
        return None, [], ["No price history was saved for this stock today."]
    parts, gaps = [], []
    p, s50, s200 = t["price"], t["sma50"], t["sma200"]
    if s200 and s50:
        if p > s200 and s50 > s200 and p > s50:
            pt, w = 2, "above both its 50- and 200-day averages, and the 50 is above the 200 (uptrend)"
        elif p > s200:
            pt, w = 1, "above its 200-day average (long-term uptrend intact)"
        elif p > s50:
            pt, w = 0, "below its 200-day average but back above its 50-day (trying to recover)"
        elif s50 < s200:
            pt, w = -2, "below both averages, and the 50 is under the 200 (downtrend)"
        else:
            pt, w = -1, "below both averages"
        parts.append({"name": "Trend", "value": f"price {p:,.2f} · 50-day {s50:,.2f} · 200-day {s200:,.2f}", "points": pt, "why": w})
    elif s50:
        pt = 1 if p > s50 else -1
        parts.append({"name": "Trend", "value": f"price {p:,.2f} · 50-day {s50:,.2f} (under 200 days of history)", "points": pt,
                      "why": "above its 50-day average" if pt > 0 else "below its 50-day average"})
        gaps.append("200-day average (listed recently)")
    else:
        gaps.append("moving averages (too little history)")
    r = t["rsi14"]
    if r is not None:
        pt = 0 if r > 70 else 1 if r >= 55 else 0 if r >= 45 else -1
        w = ("overbought: strong, but a pullback is common from here" if r > 70 else "healthy buying momentum" if r >= 55 else
             "neutral momentum" if r >= 45 else "weak momentum" if r >= 30 else "oversold: heavy selling, a bounce is possible but not a signal on its own")
        parts.append({"name": "RSI 14", "value": f"{r:.0f}", "points": pt, "why": w})
    m = t["macd"]
    if m:
        pt = 1 if m["macd"] > m["signal"] and m["macd"] > 0 else -1 if m["macd"] < m["signal"] and m["macd"] < 0 else 0
        parts.append({"name": "MACD", "value": f"{m['macd']:.2f} vs signal {m['signal']:.2f}", "points": pt,
                      "why": "momentum turning up" if pt > 0 else "momentum turning down" if pt < 0 else "mixed momentum"})
    if t["ret_3m"] is not None and nifty_t and nifty_t.get("ret_3m") is not None:
        rel = t["ret_3m"] - nifty_t["ret_3m"]
        pt = 1 if rel > 0.10 else -1 if rel < -0.10 else 0
        parts.append({"name": "vs Nifty, 3 months", "value": f"stock {pct(t['ret_3m'])} vs Nifty {pct(nifty_t['ret_3m'])}", "points": pt,
                      "why": "beating the market" if pt > 0 else "lagging the market" if pt < 0 else "moving with the market"})
    fh = t["from_high"]
    if fh is not None:
        pt = 1 if fh > -0.10 else -1 if fh < -0.40 else 0
        parts.append({"name": "52-week range", "value": f"{pct(fh)} from high {t['high_52w']:,.2f} · {pct(t['from_low'])} above low {t['low_52w']:,.2f}", "points": pt,
                      "why": "near its 52-week high" if pt > 0 else "far below its 52-week high" if pt < 0 else "mid-range"})
    scored = [x["points"] for x in parts if x["points"] is not None]
    if len(scored) < 2:
        return None, parts, gaps + ["too few signals to score"]
    sc = sum(scored) / len(scored)
    if nifty is not None:
        sc += 0.25 if nifty == "up" else -0.25
    return max(-2.0, min(2.0, sc)), parts, gaps


def band(s):
    return "super_bullish" if s >= 1.2 else "bullish" if s >= 0.4 else "okayish" if s > -0.4 else "bearish" if s > -1.2 else "super_bearish"


def lean(s):
    return None if s is None else "bullish" if s >= 0.4 else "bearish" if s <= -0.4 else "neutral"


def consensus(fs, ts):
    if fs is None and ts is None:
        return None, None, "Neither analyst had enough data, so no verdict today."
    if fs is None or ts is None:
        s = (fs if ts is None else ts) * 0.75
        who = "technicals" if fs is None else "fundamentals"
        return s, band(s), f"Only the {who} analyst had enough data, so the verdict leans on that view and is toned down."
    s = (fs + ts) / 2
    lf, lt = lean(fs), lean(ts)
    if {lf, lt} == {"bullish", "bearish"}:
        s *= 0.5
        return s, band(s), "The analysts disagree (one bullish, one bearish), so the verdict is pulled toward the middle."
    if lf == lt and lf != "neutral":
        return s, band(s), f"Both analysts lean {lf}."
    return s, band(s), "One analyst is neutral, so the other's view decides the direction."


def nifty_regime(raw):
    rows = candles(load(os.path.join(raw, "hist", "NIFTY50.json")))
    t = tech_numbers(rows) if rows else None
    if not t:
        return None, None, None
    reg = None
    if t["sma200"]:
        reg = "up" if t["price"] > t["sma200"] else "down"
    return reg, t, rows


def compute(raw, holdings, today=None):
    today = today or dt.date.today().isoformat()
    fund = load(os.path.join(raw, "fundamentals.json")) or {}
    fitems = fund.get("items") if isinstance(fund, dict) else None
    fitems = fitems if isinstance(fitems, dict) else {}
    macro = load(os.path.join(raw, "macro.json")) or {}
    reg, nt, _ = nifty_regime(raw)
    market = None
    if nt:
        if reg:
            text = (f"Nifty 50 at {nt['price']:,.0f} is {'above' if reg == 'up' else 'below'} its 200-day average ({nt['sma200']:,.0f}), "
                    f"so the broad market is in {'an uptrend' if reg == 'up' else 'a downtrend'}.")
        else:
            text = f"Nifty 50 at {nt['price']:,.0f}."
        text += f" 3-month change {pct(nt['ret_3m'], 1)}."
        market = {"price": nt["price"], "sma200": nt["sma200"], "sma50": nt["sma50"], "ret_3m": nt["ret_3m"], "rsi14": nt["rsi14"],
                  "regime": reg, "as_of": nt["as_of"], "text": text}
    stocks, skipped = [], []
    for h in holdings or []:
        sym = h.get("tradingsymbol")
        if not sym:
            continue
        if sym in SKIP:
            skipped.append({"symbol": sym, "why": "ETF: tracks an index or gold, so there are no company results to analyse."})
            continue
        rows = candles(load(os.path.join(raw, "hist", f"{sym}.json")))
        t = tech_numbers(rows) if rows else None
        f = fitems.get(sym)
        fs, fparts, fgaps = score_fund(f)
        ts, tparts, tgaps = score_tech(t, reg, nt)
        cs, cat, why = consensus(fs, ts)
        qty, avg, lp = num(h.get("quantity")) or 0, num(h.get("average_price")) or 0, num(h.get("last_price")) or 0
        stocks.append({
            "symbol": sym, "company": (f or {}).get("company") or "", "sector": (f or {}).get("sector") or "",
            "value": qty * lp, "return": (lp / avg - 1) if avg else None,
            "fund": {"score": fs, "lean": lean(fs), "parts": fparts, "gaps": fgaps,
                     "source": (f or {}).get("source"), "url": (f or {}).get("url"), "basis": (f or {}).get("basis"), "fetched": (f or {}).get("fetched") or fund.get("fetched")},
            "tech": {"score": ts, "lean": lean(ts), "parts": tparts, "gaps": tgaps, "as_of": t["as_of"] if t else None, "days": t["days"] if t else 0},
            "score": cs, "computed": cat, "category": cat, "rule": why,
        })
    return {"date": today, "market": market, "macro": [m for m in (macro.get("notes") or []) if isinstance(m, dict) and m.get("text")],
            "stocks": stocks, "skipped": skipped}


def apply_debate(block, debate):
    """Merge the daily run's debate. A verdict may move at most one step from the computed one."""
    items = (debate or {}).get("items") if isinstance(debate, dict) else None
    items = items if isinstance(items, dict) else {}
    if isinstance(debate, dict) and debate.get("date") and str(debate.get("date")) != str(block.get("date")):
        items = {}  # a debate from another day is ignored; the computed verdicts stand
    block["debated"] = bool(items)
    block["debate_date"] = (debate or {}).get("date") if isinstance(debate, dict) else None
    for s in block["stocks"]:
        d = items.get(s["symbol"])
        if not isinstance(d, dict):
            continue
        for k in ("fund_case", "tech_case", "fund_reply", "tech_reply", "consensus", "week_change"):
            if isinstance(d.get(k), str) and d[k].strip():
                s[k] = d[k].strip()[:600]
        want = str(d.get("category") or "").strip().lower().replace(" ", "_")
        if s["computed"] and want in CAT_KEYS:
            i, j = CAT_KEYS.index(s["computed"]), CAT_KEYS.index(want)
            if abs(i - j) <= 1:
                s["category"] = want
                if i != j and isinstance(d.get("moved_because"), str):
                    s["moved_because"] = d["moved_because"].strip()[:300]
            else:
                s["category"] = CAT_KEYS[i + (1 if j > i else -1)]
                s["moved_because"] = (str(d.get("moved_because") or "").strip()[:300] + " (capped at one step from the computed verdict)").strip()
    return block


def build_block(raw, holdings, today):
    if not os.path.isdir(raw):
        return None
    has_any = os.path.exists(os.path.join(raw, "fundamentals.json")) or os.path.isdir(os.path.join(raw, "hist"))
    if not has_any:
        return None
    b = compute(raw, holdings, today)
    apply_debate(b, load(os.path.join(raw, "debate.json")))
    b["cats"] = [{"key": k, "name": n} for k, n in CATS]
    return b


def holdings_from(raw):
    h = load(os.path.join(raw, "kite_holdings.json"))
    h = h.get("data") if isinstance(h, dict) else h
    return [x for x in (h or []) if isinstance(x, dict)]


def fmt_s(v):
    return " n/a" if v is None else f"{v:+.2f}"


def cmd_draft(a):
    today = a.today or dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat()
    b = compute(a.raw, holdings_from(a.raw), today)
    with open(os.path.join(a.raw, "ratings_draft.json"), "w") as f:
        json.dump(b, f, ensure_ascii=False, indent=1)
    if b["market"]:
        print("MARKET:", b["market"]["text"])
    for m in b["macro"]:
        print("MACRO:", m.get("text"))
    prior = load(os.path.join(a.raw, "prior_ratings.json")) or {}
    pv = prior.get("verdicts") or {}
    print("LAST WEEKLY RATING:", prior.get("date") or "none yet (first run, nothing to compare)")
    print(f"{'SYMBOL':12} {'FUND':>6} {'TECH':>6} {'VERDICT':14} {'LAST WEEK':14} RULE")
    for s in b["stocks"]:
        lw = CAT_NAME.get((pv.get(s["symbol"]) or {}).get("category"), "-")
        print(f"{s['symbol']:12} {fmt_s(s['fund']['score']):>6} {fmt_s(s['tech']['score']):>6} {CAT_NAME.get(s['computed'], 'none'):14} {lw:14} {s['rule']}")
        for side in ("fund", "tech"):
            for p in s[side]["parts"]:
                print(f"    {side} · {p['name']}: {p['value']} -> {p['points'] if p['points'] is not None else '-'} ({p['why']})")
            for g in s[side]["gaps"]:
                print(f"    {side} · missing: {g}")
    for s in b["skipped"]:
        print(f"{s['symbol']:12} skipped: {s['why']}")
    print(f"\nWrote {os.path.join(a.raw, 'ratings_draft.json')} ({len(b['stocks'])} stocks rated, {len(b['skipped'])} skipped)")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="cmd", required=True)
    d = s.add_parser("draft"); d.add_argument("--raw", required=True); d.add_argument("--today")
    a = p.parse_args()
    cmd_draft(a)
