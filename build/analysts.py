#!/usr/bin/env python3
"""Two analysts rate every stock Aman holds, then settle on one of five verdicts.

Fundamentals analyst: reads up to three years of results, not one ratio. Five pillars, weighted:
  Growth 35%: sales and net profit across the last fiscal years (yearly growth rate, whether it rose
    every year, the last twelve months against the last full year) and the latest quarter against
    the same quarter a year ago.
  Profitability 20%: operating margin over the years and in the latest quarter (bad loans, NPA, for
    banks) and return on capital (ROCE, or ROE for banks).
  Valuation 20%: P/E against the industry P/E, P/E against profit growth (PEG), price to book for banks.
  Financial health 15%: operating cash flow against reported profit, and debt to equity with how fast
    borrowing grew. Not scored for banks, or for groups with a lending arm, where loans distort both.
  Ownership 10%: promoter stake change over five quarters and pledged shares; fund (FII + DII) flows
    shown for context.
Figures come from raw/fundamentals.json, which the weekly run fills from Screener.

Technicals analyst: six pillars, weighted. Trend 30% (price against its 20-, 50- and 200-day averages,
direction of the 200-day), momentum 20% (RSI 14, MACD and whether it is strengthening), strength
against the Nifty 50 over 3 and 6 months 20%, volume 10% (volume on up days against down days),
levels 10% (52-week range, 60-day support and resistance; daily swing shown for context) and sector
backdrop 10% (raw/macro.json notes tagged with a tone and the sectors they affect). The broad market
(Nifty against its 200-day average) nudges the score by a quarter point. Prices come from the Kite
daily candles saved in raw/hist/<SYMBOL>.json.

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
        f = float(str(v).replace(",", "").replace("%", "").replace("₹", "").replace("Cr", "").strip())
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
    m_prev = macd(xs[:-5]) if len(xs) > 40 else None
    prior = rows[-61:-1]  # the 60 sessions before today: recent support and resistance
    trs = [max(rows[i]["high"], rows[i - 1]["close"]) - min(rows[i]["low"], rows[i - 1]["close"]) for i in range(max(1, len(rows) - 14), len(rows))]
    up_v = sum(rows[i]["volume"] for i in range(max(1, len(rows) - 50), len(rows)) if rows[i]["close"] > rows[i - 1]["close"])
    dn_v = sum(rows[i]["volume"] for i in range(max(1, len(rows) - 50), len(rows)) if rows[i]["close"] < rows[i - 1]["close"])
    return {
        "as_of": rows[-1]["date"], "days": len(xs), "price": xs[-1],
        "sma20": sma(xs, 20), "sma50": sma(xs, 50), "sma200": sma(xs, 200),
        "sma200_prev": sma(xs[:-20], 200) if len(xs) >= 220 else None,
        "rsi14": rsi(xs), "macd": m, "macd_hist_prev": m_prev["hist"] if m_prev else None,
        "ret_1w": ret(xs, 5), "ret_1m": ret(xs, 21), "ret_3m": ret(xs, 63), "ret_6m": ret(xs, 126), "ret_1y": ret(xs, 250),
        "high_52w": hi, "low_52w": lo,
        "from_high": xs[-1] / hi - 1 if hi else None, "from_low": xs[-1] / lo - 1 if lo else None,
        "support_60d": min(r["low"] for r in prior) if len(prior) >= 20 else None,
        "resistance_60d": max(r["high"] for r in prior) if len(prior) >= 20 else None,
        "atr_pct": (sum(trs) / len(trs)) / xs[-1] if trs and xs[-1] else None,
        "updown_vol": (up_v / dn_v) if dn_v else None,
        "vol_ratio": (sum(vols[-20:]) / 20) / (sum(vols[-100:]) / 100) if len(vols) >= 100 and sum(vols[-100:]) else None,
    }


LV_KEYS = ("price", "high_52w", "low_52w", "sma20", "sma50", "sma200", "rsi14", "ret_1m", "ret_3m", "ret_6m", "ret_1y",
           "support_60d", "resistance_60d", "atr_pct")


def levels(t):
    """Compact chart levels kept with each weekly rating. The page's profit-taking calls (template.html pcall) read these
    every day against the latest Kite price, so they stay a week old at most."""
    if not t:
        return None
    out = {"as_of": t["as_of"], "days": t["days"]}
    for k in LV_KEYS:
        v = t.get(k)
        out[k] = None if v is None else round(v, 4 if k.startswith(("ret_", "atr")) else 2)
    return out


# ---------- the two analysts ----------

def pct(v, d=0):
    return "n/a" if v is None else f"{v * 100:+.{d}f}%"


def cr(v):
    return "n/a" if v is None else f"₹{v:,.0f} Cr"


def weigh(parts, weights):
    """Average the scored parts inside each group (pillar), then take the weighted average of the pillars that have data."""
    groups = {}
    for p in parts:
        if p.get("points") is not None:
            groups.setdefault(p.get("group") or "Other", []).append(p["points"])
    pillars = [{"name": g, "score": round(sum(groups[g]) / len(groups[g]), 2), "weight": w} for g, w in weights if g in groups]
    tw = sum(x["weight"] for x in pillars)
    if not tw:
        return None, pillars
    return max(-2.0, min(2.0, sum(x["score"] * x["weight"] for x in pillars) / tw)), pillars


def cagr(a, b, n):
    return (b / a) ** (1 / n) - 1 if a and b and a > 0 and b > 0 and n > 0 else None


def growth(a, b):
    return (b - a) / abs(a) if a not in (None, 0) and b is not None else None


def periods(f):
    """Fiscal-year rows (oldest first, last 4 at most) and the trailing-twelve-month row, from Screener's P&L table."""
    rows = [r for r in (f.get("annual") or []) if isinstance(r, dict)]
    fy = [r for r in rows if "ttm" not in str(r.get("period") or "").lower()][-4:]
    ttm = next((r for r in rows if "ttm" in str(r.get("period") or "").lower()), None)
    return fy, ttm


def short_p(p):
    """'Mar 2026' -> 'FY26'; anything else unchanged."""
    s = str(p or "")
    return ("FY" + s[-2:]) if s[:3].lower() == "mar" and s[-4:].isdigit() else s


def trend_part(fy, ttm, key, label, group, cuts, compounded):
    """Multi-year trend of one line of the P&L (sales or net profit): growth rate, how steady it was, and the latest twelve months."""
    pts = [(r.get("period"), num(r.get(key))) for r in fy if num(r.get(key)) is not None]
    t = num((ttm or {}).get(key))
    if len(pts) < 2:
        c = num(compounded)
        if c is None:
            return None
        c /= 100
        p = 2 if c > cuts[0] else 1 if c > cuts[1] else 0 if c >= cuts[2] else -1 if c >= cuts[3] else -2
        return {"group": group, "name": label, "value": f"{c * 100:+.0f}% a year over 3 years (yearly figures not fetched)", "points": p,
                "why": "growing fast" if p >= 2 else "growing steadily" if p == 1 else "barely growing" if p == 0 else "shrinking"}
    (p0, v0), (p1, v1) = pts[0], pts[-1]
    n = len(pts) - 1
    ups = sum(1 for i in range(1, len(pts)) if pts[i][1] > pts[i - 1][1])
    tg = growth(v1, t) if t is not None and ttm is not None else None
    tail = f"; last 12 months {cr(t)} ({pct(tg)} on {short_p(p1)})" if t is not None else ""
    if v1 <= 0:
        return {"group": group, "name": label, "value": f"{cr(v0)} in {short_p(p0)} → {cr(v1)} in {short_p(p1)}{tail}", "points": -2, "why": "loss-making in the latest year"}
    if v0 <= 0:
        return {"group": group, "name": label, "value": f"{cr(v0)} in {short_p(p0)} → {cr(v1)} in {short_p(p1)}{tail}", "points": 1, "why": "turned from a loss to a profit"}
    c = cagr(v0, v1, n)
    p = 2 if c > cuts[0] else 1 if c > cuts[1] else 0 if c >= cuts[2] else -1 if c >= cuts[3] else -2
    why = "growing fast" if p >= 2 else "growing steadily" if p == 1 else "barely growing" if p == 0 else "shrinking"
    if n >= 2 and ups < 2 and p > 0:
        p, why = 0, why + ", but it fell in some years, so the growth is uneven"
    elif n >= 2 and ups == n and p >= 0:
        why += f", and it rose every year"
    if tg is not None and tg < -0.05 and p > -2:
        p, why = p - 1, why + "; the last 12 months are below the last full year"
    elif tg is not None and tg > 0.10 and p < 2 and p >= 0 and ups == n:
        p, why = p + 1, why + "; the last 12 months are well ahead of the last full year"
    return {"group": group, "name": label, "value": f"{cr(v0)} in {short_p(p0)} → {cr(v1)} in {short_p(p1)}, {c * 100:+.0f}% a year; up in {ups} of {n} years{tail}",
            "points": p, "why": why}


def score_fund(f):
    """Returns (score or None, parts, gaps, pillars). parts: {group, name, value, points, why}."""
    if not isinstance(f, dict):
        return None, [], ["No fundamentals were fetched for this stock today."], []
    parts, gaps = [], []
    bank = bool(f.get("is_bank")) or any(w in str(f.get("sector") or "").lower() for w in ("bank",))
    lender = bool(f.get("has_lending_arm")) or "lending" in str(f.get("basis") or "").lower()
    comp = f.get("compounded") if isinstance(f.get("compounded"), dict) else {}
    fy, ttm = periods(f)
    q = [r for r in (f.get("quarterly") or []) if isinstance(r, dict)]

    # Growth: sales and profit over up to 3 years, and the latest quarter against the same quarter a year ago
    rev = "Revenue" if bank else "Sales"
    sp = trend_part(fy, ttm, "sales", f"{rev}, 3 years", "Growth", (0.20, 0.10, 0.03, -0.05), comp.get("sales_growth_3y", f.get("sales_growth_3y")))
    pp = trend_part(fy, ttm, "net_profit", "Net profit, 3 years", "Growth", (0.20, 0.08, 0.0, -0.15), comp.get("profit_growth_3y", f.get("profit_growth_3y")))
    for x, gap in ((sp, f"{rev.lower()} history"), (pp, "profit history")):
        if x:
            parts.append(x)
        else:
            gaps.append(gap)
    if len(q) >= 5:
        a, b = q[-5], q[-1]
        sg, pg = growth(num(a.get("sales")), num(b.get("sales"))), growth(num(a.get("net_profit")), num(b.get("net_profit")))
        npb = num(b.get("net_profit"))
        if npb is not None and npb <= 0:
            p, why = -2, "made a loss in the latest quarter"
        elif sg is None or pg is None:
            p, why = None, "couldn't compare"
        elif sg >= 0.15 and pg >= 0.15:
            p, why = 2, "sales and profit both up strongly on a year ago"
        elif pg < -0.25:
            p, why = -2, "profit fell sharply on a year ago"
        elif sg >= 0 and pg >= 0:
            p, why = 1, "sales and profit both up on a year ago"
        elif sg < 0 and pg < 0:
            p, why = -1, "sales and profit both down on a year ago"
        else:
            p, why = 0, "mixed: one up, one down on a year ago"
        parts.append({"group": "Growth", "name": f"Latest quarter ({b.get('period')})",
                      "value": f"{rev.lower()} {cr(num(b.get('sales')))} ({pct(sg)}), net profit {cr(npb)} ({pct(pg)}) vs {a.get('period')}", "points": p, "why": why})
    else:
        gaps.append("quarterly results")

    # Profitability: margins (or bad loans for a bank) and returns on capital
    if bank:
        nq = [(r.get("period"), num(r.get("gross_npa_pct")), num(r.get("net_npa_pct"))) for r in q if num(r.get("gross_npa_pct")) is not None]
        if len(nq) >= 2:
            (pa, ga, _), (pb_, gb, nb) = nq[0], nq[-1]
            d = gb - ga
            p = (2 if (nb is not None and nb < 1) else 1) if d <= -0.5 else 1 if d <= -0.1 else 0 if d < 0.1 else -1 if d < 0.5 else -2
            parts.append({"group": "Profitability", "name": "Bad loans (NPA)", "value": f"gross NPA {ga:.2f}% ({pa}) → {gb:.2f}% ({pb_})" + (f", net NPA {nb:.2f}%" if nb is not None else ""),
                          "points": p, "why": "bad loans falling" if d < -0.1 else "bad loans steady" if d < 0.1 else "bad loans rising"})
        else:
            gaps.append("bad-loan (NPA) figures")
    else:
        om = [(r.get("period"), num(r.get("opm_pct"))) for r in fy if num(r.get("opm_pct")) is not None]
        qm = (num(q[-5].get("opm_pct")), num(q[-1].get("opm_pct"))) if len(q) >= 5 else (None, None)
        if len(om) >= 2:
            d = om[-1][1] - om[0][1]
            p = 1 if d >= 2 else -2 if d <= -5 else -1 if d <= -2 else 0
            why = "margins widened" if d >= 2 else "margins narrowed" if d <= -2 else "margins steady"
            if None not in qm:
                dq = qm[1] - qm[0]
                if dq <= -3 and p > -2:
                    p, why = p - 1, why + ", and the latest quarter's margin slipped on a year ago"
                elif dq >= 3 and p < 1:
                    p, why = p + 1, why + ", but the latest quarter's margin improved on a year ago"
            parts.append({"group": "Profitability", "name": "Operating margin", "value": f"{om[0][1]:.0f}% in {short_p(om[0][0])} → {om[-1][1]:.0f}% in {short_p(om[-1][0])}" +
                          (f"; latest quarter {qm[1]:.0f}% vs {qm[0]:.0f}% a year ago" if None not in qm else ""), "points": p, "why": why})
        else:
            gaps.append("operating margins")
    q_name = "ROE" if bank else "ROCE"
    qv = num(f.get("roe")) if bank else (num(f.get("roce")) if num(f.get("roce")) is not None else num(f.get("roe")))
    if qv is not None:
        p = 2 if qv > 20 else 1 if qv > 15 else 0 if qv > 10 else -1 if qv > 5 else -2
        r3 = num(comp.get("roe_3y"))
        parts.append({"group": "Profitability", "name": "Return on capital", "value": f"{q_name} {qv:.1f}%" + (f" (3-year average ROE {r3:.0f}%)" if r3 is not None else ""), "points": p,
                      "why": "earns very well on its capital" if p >= 2 else "earns well on its capital" if p == 1 else "average returns on capital" if p == 0 else "weak returns on capital"})
    else:
        gaps.append(q_name)

    # Valuation: P/E against the industry, P/E against growth, and price to book for banks
    pe, ipe = num(f.get("pe")), num(f.get("industry_pe"))
    if pe is not None and pe <= 0:
        parts.append({"group": "Valuation", "name": "P/E", "value": "loss-making (no P/E)", "points": -2, "why": "no earnings to value"})
    elif pe is not None and ipe:
        r = pe / ipe
        p = 2 if r < 0.7 else 1 if r < 0.9 else 0 if r <= 1.1 else -1 if r <= 1.4 else -2
        parts.append({"group": "Valuation", "name": "P/E vs industry", "value": f"{pe:.1f} vs {ipe:.1f} ({(r - 1) * 100:+.0f}%)", "points": p,
                      "why": "cheaper than its industry" if p > 0 else "priced in line with its industry" if p == 0 else "dearer than its industry"})
    elif pe is not None:
        gaps.append("industry P/E")
    else:
        gaps.append("P/E")
    fyp = [num(r.get("net_profit")) for r in fy if num(r.get("net_profit")) is not None]
    g3 = cagr(fyp[0], fyp[-1], len(fyp) - 1) if len(fyp) >= 2 else (num(comp.get("profit_growth_3y", f.get("profit_growth_3y"))) or 0) / 100 or None
    if pe and pe > 0 and g3 and g3 > 0:
        peg = pe / (g3 * 100)
        p = 1 if peg < 1 else 0 if peg <= 2 else -1
        parts.append({"group": "Valuation", "name": "PEG", "value": f"{peg:.2f} (P/E ÷ {g3 * 100:.0f}% yearly profit growth)", "points": p,
                      "why": "price looks low for its growth" if p > 0 else "price looks high for its growth" if p < 0 else "price is fair for its growth"})
    pbv = num(f.get("pb"))
    if pbv is not None:
        if bank:
            p = 1 if pbv < 1 else 0 if pbv <= 2.5 else -1
            parts.append({"group": "Valuation", "name": "Price to book", "value": f"{pbv:.2f}", "points": p,
                          "why": "below its book value" if p > 0 else "a fair multiple of book" if p == 0 else "a rich multiple of book"})
        else:
            parts.append({"group": "Valuation", "name": "Price to book", "value": f"{pbv:.2f}", "points": None, "why": "shown for context"})

    # Financial health: cash actually collected against profit booked, and debt
    if bank:
        pass
    elif lender:
        parts.append({"group": "Financial health", "name": "Debt and cash flow", "value": "not scored", "points": None,
                      "why": "these figures include a lending arm, whose loans show up as debt and as cash going out, so they would mislead"})
    else:
        cf = [num(r.get("cfo")) for r in (f.get("cash_from_operations") or []) if isinstance(r, dict) and num(r.get("cfo")) is not None][-3:]
        npf = fyp[-3:]
        if len(cf) >= 2 and len(npf) >= 2 and sum(npf[-len(cf):]) > 0:
            ratio = sum(cf) / sum(npf[-len(cf):])
            p = 1 if ratio >= 0.8 else 0 if ratio >= 0.5 else -1 if ratio >= 0 else -2
            parts.append({"group": "Financial health", "name": "Cash conversion", "value": f"operating cash {cr(sum(cf))} vs net profit {cr(sum(npf[-len(cf):]))} over {len(cf)} years ({ratio * 100:.0f}%)",
                          "points": p, "why": "profits are backed by cash" if p > 0 else "a fair share of profit comes in as cash" if p == 0 else "profits are not turning into cash"})
        else:
            gaps.append("cash flow")
        bs = [r for r in (f.get("borrowings") or []) if isinstance(r, dict)]
        de = num(f.get("debt_to_equity"))
        if de is None and bs:
            b, eq = num(bs[-1].get("borrowings")), (num(bs[-1].get("reserves")) or 0) + (num(bs[-1].get("equity_capital")) or 0)
            de = b / eq if b is not None and eq > 0 else None
        if de is not None:
            p = 1 if de < 0.3 else 0 if de < 1 else -1 if de < 2 else -2
            why = "little debt" if p > 0 else "manageable debt" if p == 0 else "heavy debt"
            bg = growth(num(bs[0].get("borrowings")), num(bs[-1].get("borrowings"))) if len(bs) >= 2 else None
            if bg is not None and bg > 0.5 and de >= 0.5 and p > -2:
                p, why = p - 1, why + ", and borrowing has risen fast"
            parts.append({"group": "Financial health", "name": "Debt", "value": f"debt/equity {de:.2f}" + (f"; borrowings {pct(bg)} since {bs[0].get('period')}" if bg is not None else ""), "points": p, "why": why})
        else:
            gaps.append("debt")

    # Ownership: promoters adding or trimming, pledged shares, and big investors' direction
    sh = [r for r in (f.get("shareholding") or []) if isinstance(r, dict) and num(r.get("promoters_pct")) is not None]
    pl = num(f.get("pledged_pct"))
    if len(sh) >= 2 or pl is not None:
        p, why, val = 0, [], []
        if len(sh) >= 2:
            d = num(sh[-1]["promoters_pct"]) - num(sh[0]["promoters_pct"])
            val.append(f"promoters {num(sh[0]['promoters_pct']):.1f}% → {num(sh[-1]['promoters_pct']):.1f}% ({sh[0].get('period')} to {sh[-1].get('period')})")
            if d <= -2:
                p, _ = -2, why.append("promoters sold a large stake")
            elif d <= -0.5:
                p, _ = -1, why.append("promoters trimmed their stake")
            elif d >= 0.5:
                p, _ = 1, why.append("promoters added to their stake")
            else:
                why.append("promoter stake steady")
        if pl is not None and pl > 0:
            val.append(f"{pl:.1f}% of promoter shares pledged")
            if pl > 25:
                p, _ = min(p, -2) if p <= 0 else -1, why.append("a large share of promoter holding is pledged")
            elif pl > 10:
                p, _ = min(p, -1) if p <= 0 else 0, why.append("some promoter shares are pledged")
        parts.append({"group": "Ownership", "name": "Promoters", "value": "; ".join(val), "points": p, "why": ", ".join(why)})
        if len(sh) >= 2 and num(sh[-1].get("fiis_pct")) is not None and num(sh[0].get("fiis_pct")) is not None:
            i0 = num(sh[0].get("fiis_pct")) + (num(sh[0].get("diis_pct")) or 0)
            i1 = num(sh[-1].get("fiis_pct")) + (num(sh[-1].get("diis_pct")) or 0)
            parts.append({"group": "Ownership", "name": "Institutions", "value": f"FII + DII {i0:.1f}% → {i1:.1f}%", "points": None,
                          "why": "funds have been buying" if i1 - i0 >= 1 else "funds have been selling" if i1 - i0 <= -1 else "funds' holding steady"})
    else:
        gaps.append("shareholding")

    scored = [x for x in parts if x["points"] is not None]
    score, pillars = weigh(parts, (("Growth", 0.35), ("Profitability", 0.2), ("Valuation", 0.2), ("Financial health", 0.15), ("Ownership", 0.1)))
    if len(scored) < 3 or len(pillars) < 2:
        return None, parts, gaps + ["too few figures to score"], pillars
    return score, parts, gaps, pillars


def sector_notes(macro, sector, company):
    """Macro notes that name this stock's sector (macro.json notes carry tone and sector keywords)."""
    hay = f"{sector} {company}".lower()
    out = []
    for m in macro or []:
        keys = [str(k).lower().strip() for k in (m.get("sectors") or []) if str(k).strip() and str(k).lower() not in ("all", "market")]
        if any(k in hay for k in keys):
            out.append(m)
    return out


def score_tech(t, nifty, nifty_t, notes=None):
    """Returns (score or None, parts, gaps, pillars)."""
    if not t:
        return None, [], ["No price history was saved for this stock today."], []
    parts, gaps = [], []
    p, s20, s50, s200 = t["price"], t["sma20"], t["sma50"], t["sma200"]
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
        if s20 and pt >= 1 and p < s20:
            w += "; it has dipped under its 20-day average lately"
        parts.append({"group": "Trend", "name": "Moving averages", "value": f"price {p:,.2f} · 20-day {s20:,.2f} · 50-day {s50:,.2f} · 200-day {s200:,.2f}", "points": pt, "why": w})
    elif s50:
        pt = 1 if p > s50 else -1
        parts.append({"group": "Trend", "name": "Moving averages", "value": f"price {p:,.2f} · 50-day {s50:,.2f} (under 200 days of history)", "points": pt,
                      "why": "above its 50-day average" if pt > 0 else "below its 50-day average"})
        gaps.append("200-day average (listed recently)")
    else:
        gaps.append("moving averages (too little history)")
    if s200 and t.get("sma200_prev"):
        sl = s200 / t["sma200_prev"] - 1
        pt = 1 if sl > 0.01 else -1 if sl < -0.01 else 0
        parts.append({"group": "Trend", "name": "200-day direction", "value": f"{pct(sl, 1)} over the last month", "points": pt,
                      "why": "long-term average rising" if pt > 0 else "long-term average falling" if pt < 0 else "long-term average flat"})
    r = t["rsi14"]
    if r is not None:
        pt = 0 if r > 70 else 1 if r >= 55 else 0 if r >= 45 else -1
        w = ("overbought: strong, but a pullback is common from here" if r > 70 else "healthy buying momentum" if r >= 55 else
             "neutral momentum" if r >= 45 else "weak momentum" if r >= 30 else "oversold: heavy selling, a bounce is possible but not a signal on its own")
        parts.append({"group": "Momentum", "name": "RSI 14", "value": f"{r:.0f}", "points": pt, "why": w})
    m = t["macd"]
    if m:
        hp = t.get("macd_hist_prev")
        pt = 1 if m["macd"] > m["signal"] and m["macd"] > 0 else -1 if m["macd"] < m["signal"] and m["macd"] < 0 else 0
        w = "momentum turning up" if pt > 0 else "momentum turning down" if pt < 0 else "mixed momentum"
        if hp is not None:
            w += ", and getting stronger" if m["hist"] > hp and m["hist"] > 0 else ", and weakening" if m["hist"] < hp and m["hist"] < 0 else ""
        parts.append({"group": "Momentum", "name": "MACD", "value": f"{m['macd']:.2f} vs signal {m['signal']:.2f}", "points": pt, "why": w})
    if nifty_t and t["ret_3m"] is not None and nifty_t.get("ret_3m") is not None:
        rel3 = t["ret_3m"] - nifty_t["ret_3m"]
        rel6 = t["ret_6m"] - nifty_t["ret_6m"] if t.get("ret_6m") is not None and nifty_t.get("ret_6m") is not None else None
        a = 1 if rel3 > 0.08 else -1 if rel3 < -0.08 else 0
        b = (1 if rel6 > 0.12 else -1 if rel6 < -0.12 else 0) if rel6 is not None else a
        pt = 2 if a + b == 2 else -2 if a + b == -2 else (1 if a + b > 0 else -1 if a + b < 0 else 0)
        parts.append({"group": "Relative strength", "name": "vs Nifty 50", "value": f"3 months {pct(t['ret_3m'])} vs {pct(nifty_t['ret_3m'])}" +
                      (f"; 6 months {pct(t['ret_6m'])} vs {pct(nifty_t['ret_6m'])}" if rel6 is not None else ""), "points": pt,
                      "why": "beating the market" if pt > 0 else "lagging the market" if pt < 0 else "moving with the market"})
    else:
        gaps.append("comparison with the Nifty")
    ud = t.get("updown_vol")
    if ud is not None:
        pt = 1 if ud > 1.3 else -1 if ud < 0.77 else 0
        parts.append({"group": "Volume", "name": "Buying vs selling volume", "value": f"volume on up days is {ud:.2f}× volume on down days (50 sessions)" +
                      (f"; recent volume {t['vol_ratio']:.2f}× its 100-day average" if t.get("vol_ratio") else ""), "points": pt,
                      "why": "buyers in control (accumulation)" if pt > 0 else "sellers in control (distribution)" if pt < 0 else "no clear side"})
    fh = t["from_high"]
    if fh is not None:
        pt = 1 if fh > -0.10 else -1 if fh < -0.40 else 0
        parts.append({"group": "Levels", "name": "52-week range", "value": f"{pct(fh)} from high {t['high_52w']:,.2f} · {pct(t['from_low'])} above low {t['low_52w']:,.2f}", "points": pt,
                      "why": "near its 52-week high" if pt > 0 else "far below its 52-week high" if pt < 0 else "mid-range"})
    su, re_ = t.get("support_60d"), t.get("resistance_60d")
    if su and re_:
        if p >= re_ * 0.98 and (t.get("vol_ratio") or 0) > 1.1:
            pt, w = 1, "pushing through its recent high on higher volume (breakout)"
        elif p <= su * 1.02:
            pt, w = -1, "sitting on its recent low; a break below would be a warning"
        else:
            pt, w = 0, "between its recent support and resistance"
        parts.append({"group": "Levels", "name": "Support and resistance", "value": f"60-day low {su:,.2f} ({abs(p / su - 1) * 100:.0f}% {'below' if p >= su else 'above'} price), high {re_:,.2f} ({abs(re_ / p - 1) * 100:.0f}% {'above' if re_ >= p else 'below'} price)", "points": pt, "why": w})
    if t.get("atr_pct") is not None:
        parts.append({"group": "Levels", "name": "Daily swing", "value": f"{t['atr_pct'] * 100:.1f}% average daily range (ATR 14)", "points": None,
                      "why": "a volatile stock: expect big daily moves" if t["atr_pct"] > 0.04 else "normal daily moves"})
    if notes:
        tones = [1 if str(n.get("tone")).lower() == "positive" else -1 if str(n.get("tone")).lower() == "negative" else 0 for n in notes]
        avg = sum(tones) / len(tones)
        pt = 1 if avg > 0.3 else -1 if avg < -0.3 else 0
        parts.append({"group": "Backdrop", "name": "Sector backdrop", "value": " · ".join(str(n.get("text"))[:160] for n in notes[:2]), "points": pt,
                      "why": "the economy is helping this sector" if pt > 0 else "the economy is a headwind for this sector" if pt < 0 else "mixed signals for this sector"})
    scored = [x for x in parts if x["points"] is not None]
    sc, pillars = weigh(parts, (("Trend", 0.3), ("Momentum", 0.2), ("Relative strength", 0.2), ("Volume", 0.1), ("Levels", 0.1), ("Backdrop", 0.1)))
    if len(scored) < 3 or sc is None:
        return None, parts, gaps + ["too few signals to score"], pillars
    if nifty is not None:
        sc += 0.25 if nifty == "up" else -0.25
    return max(-2.0, min(2.0, sc)), parts, gaps, pillars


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
    reg, nt, nrows = nifty_regime(raw)
    market = None
    if nt:
        if reg:
            text = (f"Nifty 50 at {nt['price']:,.0f} is {'above' if reg == 'up' else 'below'} its 200-day average ({nt['sma200']:,.0f}), "
                    f"so the broad market is in {'an uptrend' if reg == 'up' else 'a downtrend'}.")
        else:
            text = f"Nifty 50 at {nt['price']:,.0f}."
        text += f" 3-month change {pct(nt['ret_3m'], 1)}."
        market = {"price": nt["price"], "sma200": nt["sma200"], "sma50": nt["sma50"], "ret_3m": nt["ret_3m"], "rsi14": nt["rsi14"],
                  "ret_1m": nt.get("ret_1m"), "ret_6m": nt.get("ret_6m"), "ret_1y": nt.get("ret_1y"),
                  "regime": reg, "as_of": nt["as_of"], "text": text,
                  # last ~year of Nifty closes, so the page can compare your stocks with the index over 1 week, 1 month and 3 months
                  "closes": [[r["date"], round(r["close"], 2)] for r in (nrows or [])[-260:]]}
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
        fs, fparts, fgaps, fpil = score_fund(f)
        ts, tparts, tgaps, tpil = score_tech(t, reg, nt, sector_notes(macro.get("notes"), (f or {}).get("sector"), (f or {}).get("company")))
        cs, cat, why = consensus(fs, ts)
        qty, avg, lp = num(h.get("quantity")) or 0, num(h.get("average_price")) or 0, num(h.get("last_price")) or 0
        stocks.append({
            "symbol": sym, "company": (f or {}).get("company") or "", "sector": (f or {}).get("sector") or "",
            "value": qty * lp, "return": (lp / avg - 1) if avg else None,
            "fund": {"score": fs, "lean": lean(fs), "parts": fparts, "gaps": fgaps, "pillars": fpil,
                     "source": (f or {}).get("source"), "url": (f or {}).get("url"), "basis": (f or {}).get("basis"), "fetched": (f or {}).get("fetched") or fund.get("fetched")},
            "tech": {"score": ts, "lean": lean(ts), "parts": tparts, "gaps": tgaps, "pillars": tpil, "as_of": t["as_of"] if t else None, "days": t["days"] if t else 0, "ret_1w": t.get("ret_1w") if t else None,
                     "lv": levels(t)},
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


def fund_lookthrough(block, raw):
    """What sits inside each mutual fund (sector split and top companies, from its latest monthly portfolio) and a
    one-line view per sector, both gathered by the weekly run (fund_sectors.json, sector_views.json). Kept inside the
    encrypted rating block, so which funds you hold never appears in the public repo. Missing files leave them out."""
    f = load(os.path.join(raw, "fund_sectors.json"))
    funds = {}
    for name, v in ((f or {}).get("funds") or {}).items() if isinstance(f, dict) else []:
        if not isinstance(v, dict) or not isinstance(v.get("sectors"), dict):
            continue
        sec = {str(k): float(x) for k, x in v["sectors"].items() if num(x) is not None and float(x) > 0}
        top = [[str(t[0]), float(t[1])] for t in (v.get("top") or []) if isinstance(t, (list, tuple)) and len(t) == 2 and num(t[1]) is not None][:10]
        if sec:
            funds[str(name)] = {"sectors": sec, "top": top, "as_of": v.get("as_of"), "source": v.get("source"), "url": v.get("url")}
    if funds:
        block["funds"] = funds
    sv = load(os.path.join(raw, "sector_views.json"))
    items = (sv or {}).get("items") if isinstance(sv, dict) else None
    views = []
    for it in items or []:
        if isinstance(it, dict) and it.get("sector") and it.get("view") in ("positive", "neutral", "negative"):
            views.append({"sector": str(it["sector"]), "view": it["view"], "why": str(it.get("why") or "")[:300],
                          "source": str(it.get("source") or "")[:80], "url": str(it.get("url") or "")[:300]})
    if views:
        block["sector_views"] = views
    return block


def build_block(raw, holdings, today):
    if not os.path.isdir(raw):
        return None
    has_any = os.path.exists(os.path.join(raw, "fundamentals.json")) or os.path.isdir(os.path.join(raw, "hist"))
    if not has_any:
        return None
    b = compute(raw, holdings, today)
    apply_debate(b, load(os.path.join(raw, "debate.json")))
    fund_lookthrough(b, raw)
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
            pil = " · ".join(f"{x['name']} {x['score']:+.1f}" for x in s[side].get("pillars") or [])
            if pil:
                print(f"    {side} pillars: {pil}")
            for p in s[side]["parts"]:
                print(f"    {side} · [{p.get('group', '')}] {p['name']}: {p['value']} -> {p['points'] if p['points'] is not None else '-'} ({p['why']})")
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
