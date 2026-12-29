#!/usr/bin/env python3
"""Build the password-locked PM Dashboard page.

Usage:
  build.py init --password PW          -> writes build/keywrap.json, prints the content key (hex). Run once.
  build.py build --raw DIR --key HEX --out index.html [--name Aman] [--today YYYY-MM-DD]
  build.py prior --html index.html --key HEX --out DIR/prior_ratings.json   -> last weekly verdicts, for the debate
  build.py rerate --html index.html --key HEX --raw DIR --out index.html [--today YYYY-MM-DD] [--no-refresh-check]
                                  -> swap fresh weekly verdicts into the live page, leaving every other section as the
                                     daily refresh built it. Refuses to write unless the page decrypts, today's
                                     "Daily refresh <date>" commit is in the repo holding --html, and DIR has rating inputs.

--raw DIR holds whatever was fetched this morning (any file may be missing):
  fold_cur.json, fold_prev.json   list_transactions answers ({"transactions":[...]}) for this and last month
  kite_holdings.json              Kite portfolio mode=holdings type=full answer ({"data":[...]})
  kite_summary.json               Kite portfolio mode=holdings type=summary answer
  fold_cards.json                 Fold list_credit_cards answer ({"credit_cards":[...]})
  kite_mf.json                    Kite mutual_funds mode=holdings answer (list)
  history.json                    list of snapshots {date, stocks_value, stocks_invested, mf_value, mf_invested}
  brief.json, news.json           the dashboard's daily_brief / ai_news files ({"rows":[...]})
  linkedin.json                   list of summarised LinkedIn shares (see the scheduled task prompt for fields)
build/fintech_concepts.json is the bank for the daily fintech concept (one per weekday, in order); no fetch needed.
The "Past 3 days" strip needs no fetch either: the build lists the last 3 days' commits of index.html from git history.
build/fintech_teardowns.json is the bank for the weekly fintech app teardown (one per Monday-to-Sunday week); no fetch needed.
The monthly budget (BUDGET below) is worked out from fold_cur.json; no fetch needed.
  fundamentals.json, hist/*.json, macro.json, debate.json
                                  inputs for the weekly two-analyst stock verdicts (see build/analysts.py);
                                  when absent, the last weekly verdicts are carried forward from the page being replaced
Plaintext never leaves this machine: only the encrypted blob is written into index.html.
"""
import argparse, base64, gzip, calendar, datetime as dt, json, os, re, secrets, sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

HERE = os.path.dirname(os.path.abspath(__file__))
EXCL = {"Untagged", "Credit Bill", "Investment", "Rent"}
BUDGET = 50000  # monthly spending budget in rupees; resets on the 1st. Counts the same spending as Daily spend.
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
b64 = lambda b: base64.b64encode(b).decode()


def top_news(obj, n=3):
    """The page shows only the top 3 AI stories, by rank (rows without a rank keep their order, after ranked ones)."""
    rows = [r for r in (rows_of(obj) or []) if isinstance(r, dict)]
    def rk(r):
        try:
            return float(r.get("rank"))
        except (TypeError, ValueError):
            return 99.0
    return sorted(rows, key=rk)[:n]


def load(raw, name):
    p = os.path.join(raw, name)
    if not os.path.exists(p):
        return None
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return None


def txns(obj):
    if isinstance(obj, dict) and isinstance(obj.get("transactions"), list):
        return obj["transactions"]
    if isinstance(obj, list):
        return obj
    return None


def ist_day(iso):
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(IST)
    return t.date().isoformat()


CARD_BILL = re.compile(r"BILLPAY|CC BILL|CREDIT ?CARD|CRED CLUB|CHEQ", re.I)


RENT = re.compile(r"(^|/)\s*rent\s*(/|$)|house ?rent", re.I)


def cat_of(t):
    if RENT.search(t.get("narration") or "") or ((t.get("category") or {}).get("name") or "").lower() == "rent":
        return "Rent"
    c = (t.get("category") or {}).get("name") or "Untagged"
    if c == "Bill" and CARD_BILL.search(t.get("narration") or ""):
        return "Credit Bill"
    return c


def amt(t):
    return float(t.get("effective_amount") or t.get("amount") or 0)


def spends(rows):
    for t in rows or []:
        if (t.get("type") or "DEBIT").upper() != "DEBIT" or t.get("excluded_from_cash_flow"):
            continue
        if cat_of(t) in EXCL:
            continue
        yield t


ALIASES = [("uber", "Uber"), ("swiggy", "Swiggy"), ("instamart", "Instamart"), ("zomato", "Zomato"), ("blinkit", "Blinkit"),
           ("zepto", "Zepto"), ("amazon", "Amazon"), ("amzn", "Amazon"), ("flipkart", "Flipkart"), ("myntra", "Myntra"),
           ("districtdining", "District Dining"), ("district", "District"), ("bigbasket", "BigBasket"), ("irctc", "IRCTC"),
           ("indianrailways", "Indian Railways"), ("ola", "Ola"), ("rapido", "Rapido"), ("netflix", "Netflix"),
           ("spotify", "Spotify"), ("apple", "Apple"), ("google", "Google"), ("jio", "Jio"), ("airtel", "Airtel"),
           ("urbancompany", "Urban Company"), ("bookmyshow", "BookMyShow"), ("makemytrip", "MakeMyTrip")]


def tidy(name):
    k = re.sub(r"[^a-z]", "", name.lower())
    k = re.sub(r"^(ptm|pyu|razp|paytm|payu|cybs)", "", k)
    for key, nice in ALIASES:
        if key == "ola" and not k.startswith("ola"):
            continue
        if key in k:
            return nice
    return name


def merchant(t):
    m = t.get("merchant_name")
    if m:
        return tidy(m.strip().title() if (m.isupper() or m.islower()) else m.strip())
    for seg in (t.get("narration") or "").split("/")[1:]:
        seg = seg.strip()
        if not seg or re.fullmatch(r"(CARD|UPI|NEFT|IMPS|POS|ACH|OUTGOING|INCOMING|Rs\.?)", seg, re.I) or re.fullmatch(r"[0-9a-fA-F]{10,}|[\d.,]+", seg):
            continue
        return tidy(seg.title())
    return "Other"


def group_recent(tx, n=6):
    out, idx = [], {}
    for t in tx:
        key = (ist_day(t["date"]), merchant(t))
        if key in idx:
            r = idx[key]; r["amount"] += amt(t); r["n"] += 1
        else:
            r = {"day": key[0], "merchant": key[1], "category": cat_of(t), "amount": amt(t), "n": 1}
            idx[key] = r; out.append(r)
    for r in out:
        if r["n"] > 1:
            r["merchant"] += f" ×{r['n']}"
    return out[:n]


def cat_totals(rows):
    out = {}
    for t in rows or []:
        if (t.get("type") or "DEBIT").upper() != "DEBIT" or t.get("excluded_from_cash_flow"):
            continue
        c = cat_of(t)
        out[c] = out.get(c, 0) + amt(t)
    return out


def top_merchants(rows, cat, n=3):
    m = {}
    for t in spends(rows):
        if cat_of(t) == cat:
            k = merchant(t)
            a = m.setdefault(k, [0.0, 0])
            a[0] += amt(t); a[1] += 1
    return [{"name": k, "amount": v[0], "count": v[1]} for k, v in sorted(m.items(), key=lambda kv: -kv[1][0])[:n]]


def why(rows, cat):
    ms = top_merchants(rows, cat)
    return ", ".join(f"{m['name']} ₹{round(m['amount']):,}" + (f" ({m['count']}x)" if m["count"] > 1 else "") for m in ms)


def fin_block(cur, prev, today):
    if cur is None:
        return {"ok": False}
    y, m = today.year, today.month
    days_in = calendar.monthrange(y, m)[1]
    py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
    prev_days = calendar.monthrange(py, pm)[1]
    days = today.day
    oneoff = None
    if prev:
        ps = list(spends(prev)); ptot = sum(amt(t) for t in ps)
        big = max(ps, key=amt, default=None)
        if big is not None and ptot and amt(big) > 0.3 * ptot:
            oneoff = big
            prev = [t for t in prev if t is not big]
    ct = {k: v for k, v in cat_totals(cur).items() if k not in EXCL}
    pt = {k: v for k, v in cat_totals(prev or []).items() if k not in EXCL}
    spent, pspent = sum(ct.values()), sum(pt.values())
    avg, pavg = spent / days, (pspent / prev_days if prev else None)
    change = (avg - pavg) / pavg if pavg else None
    daily = {f"{y}-{m:02d}-{d:02d}": 0.0 for d in range(1, days_in + 1)}
    items = {}
    for t in spends(cur):
        d = ist_day(t["date"])
        if d in daily:
            daily[d] += amt(t)
            dm = items.setdefault(d, {})
            k = merchant(t)
            r = dm.setdefault(k, [0.0, k, cat_of(t), 0]); r[0] += amt(t); r[3] += 1
    fmt = lambda v: "₹" + f"{round(v):,}"
    ins = []
    if change is not None:
        if change <= 0:
            ins.append({"tone": "good", "text": f"You're spending {round(-change*100)}% less per day than last month ({fmt(avg)} vs {fmt(pavg)})."})
        else:
            ins.append({"tone": "bad", "text": f"You're spending {round(change*100)}% more per day than last month ({fmt(avg)} vs {fmt(pavg)})."})
    if oneoff is not None:
        ins.append({"tone": "info", "text": f"Last month's comparison leaves out one big payment of {fmt(amt(oneoff))} to {merchant(oneoff)} on {dt.date.fromisoformat(ist_day(oneoff['date'])).strftime('%d %b')} (tagged {cat_of(oneoff)}), so it doesn't distort the numbers."})
    deltas = [(c, v / days, pt.get(c, 0) / prev_days) for c, v in ct.items()] if prev else []
    ups = sorted([d for d in deltas if d[1] - d[2] > 50], key=lambda d: d[2] - d[1])
    if ups:
        c, n, w = ups[0]
        ins.append({"tone": "bad", "text": f"{c} is up to {fmt(n)}/day from {fmt(w)}/day. This month that's {why(cur, c)}."})
    downs = sorted([d for d in deltas if d[2] > 0 and d[1] - d[2] < -50], key=lambda d: d[1] - d[2])
    if downs:
        c, n, w = downs[0]
        lw = why(prev, c)
        ins.append({"tone": "good", "text": f"{c} is down to {fmt(n)}/day from {fmt(w)}/day." + (f" Last month it was mostly {lw}." if lw else "")})
    food = ct.get("Food & Drinks", 0)
    if spent and food / spent > 0.25:
        ins.append({"tone": "bad", "text": f"Food & Drinks is {round(food/spent*100)}% of your spending: {why(cur, 'Food & Drinks')}."})
    rents = [t for t in (cur or []) if (t.get("type") or "DEBIT").upper() == "DEBIT" and cat_of(t) == "Rent"]
    if rents:
        ins.append({"tone": "info", "text": "Rent " + " and ".join(f"{fmt(amt(t))} on {dt.date.fromisoformat(ist_day(t['date'])).strftime('%d %b')}" for t in rents) + " is left out of daily spending so it doesn't swamp the picture."})
    big = max(spends(cur), key=amt, default=None)
    if big is not None:
        ins.append({"tone": "info", "text": f"Biggest single spend: {fmt(amt(big))} at {merchant(big)} ({cat_of(big)}) on {dt.date.fromisoformat(ist_day(big['date'])).strftime('%d %b')}."})
    yday = (today - dt.timedelta(days=1)).isoformat()
    ym = {}
    for t in list(spends(cur)) + list(spends(prev or [])):
        if ist_day(t["date"]) == yday:
            k = merchant(t); r = ym.setdefault(k, [0.0, 0]); r[0] += amt(t); r[1] += 1
    yesterday = {"day": yday, "amount": sum(v[0] for v in ym.values()),
                 "items": [{"merchant": k + (f" ×{v[1]}" if v[1] > 1 else ""), "amount": v[0]} for k, v in sorted(ym.items(), key=lambda kv: -kv[1][0])[:3]], "n": len(ym)}
    return {
        "ok": True,
        "yesterday": yesterday,
        "month_label": today.strftime("%B %Y") + " so far",
        "avg_per_day": avg, "change": change,
        "total": spent,
        "cats": [{"category": k, "amount": v, "merchants": top_merchants(cur, k)} for k, v in sorted(ct.items(), key=lambda kv: -kv[1])],
        "daily": [{"day": k, "amount": v, "items": [{"amount": a, "merchant": mm + (f" ×{n}" if n > 1 else ""), "category": cc} for a, mm, cc, n in sorted(items.get(k, {}).values(), key=lambda r: -r[0])[:4]], "n": len(items.get(k, {}))} for k, v in daily.items()],
        "insights": ins[:6],
    }


def find_bill_payment(bank_rows, bill, start, until, used):
    """A bank debit that looks like this card's bill payment (via CheQ, CRED, net-banking BillPay)."""
    best = None
    for t in bank_rows or []:
        if (t.get("type") or "DEBIT").upper() != "DEBIT" or t.get("id") in used or t.get("source") == "CREDIT_CARD":
            continue
        if not CARD_BILL.search(t.get("narration") or ""):
            continue
        d = ist_day(t["date"])
        a = amt(t)
        if start <= d <= until and bill * 0.97 <= a <= bill + 10:
            if best is None or abs(a - bill) < abs(amt(best) - bill):
                best = t
    return best


def cards_block(cards, cur, today, bank_rows=None):
    lst = cards.get("credit_cards") if isinstance(cards, dict) else cards
    if not isinstance(lst, list):
        return []
    out, used = [], set()
    for c in lst:
        if c.get("is_closed") or (c.get("relationship") or {}).get("role") == "CHILD":
            continue
        cc, pc = c.get("current_cycle") or {}, c.get("previous_cycle") or {}
        # A statement dated D includes spends made on D, so the new cycle starts the day after.
        # Fold's own amount_spent_this_cycle counts from D itself, which overstates the cycle.
        sd = (pc.get("statement_date") or "")[:10]
        start = (dt.date.fromisoformat(sd) + dt.timedelta(days=1)).isoformat() if sd else ""
        mine = [t for t in (cur or []) if t.get("account_id") == c["id"]]
        tx = [t for t in mine if (t.get("type") or "DEBIT").upper() == "DEBIT" and ist_day(t["date"]) >= (start or "0")]
        refunds = sum(amt(t) for t in mine if (t.get("type") or "").upper() == "CREDIT" and ist_day(t["date"]) >= (start or "0"))
        tx.sort(key=lambda t: t["date"], reverse=True)
        synced = (c.get("last_synced_at") or "")[:10]
        stale_days = (today - dt.date.fromisoformat(synced)).days if synced else None
        lim = float(cc.get("credit_limit") or pc.get("credit_limit") or 0)
        bill, paid_f = float(pc.get("total_amount_due") or 0), float(pc.get("amount_paid") or 0)
        guess = None
        if bill > 0 and paid_f < bill - 1 and sd:
            due = (pc.get("payment_due_date") or "")[:10] or sd
            until = (dt.date.fromisoformat(due) + dt.timedelta(days=5)).isoformat()
            p = find_bill_payment(bank_rows, bill - paid_f, sd, until, used)
            if p is not None:
                used.add(p.get("id"))
                via = "CheQ" if "cheq" in (p.get("narration") or "").lower() else "CRED" if "cred" in (p.get("narration") or "").lower() else "net banking"
                guess = {"amount": amt(p), "day": ist_day(p["date"]), "via": via}
        fold_out = float(c.get("outstanding") or 0)
        out_now = max(0.0, fold_out - guess["amount"]) if guess else fold_out
        out.append({
            "name": (lambda i, n: n if n.lower().startswith(i.lower()) else f"{i} {n}".strip())(c.get('issuer_name') or '', (c.get('card_name') or '').title()), "last4": c.get("card_last_four"),
            "spent_cycle": (sum(amt(t) for t in tx) - refunds) if (start and tx) else float(cc.get("amount_spent_this_cycle") or 0),
            "cycle_start": start, "statement_date": (cc.get("statement_date") or "")[:10],
            "outstanding": out_now, "outstanding_fold": fold_out, "paid_guess": guess, "limit": lim,
            "last_bill": float(pc.get("total_amount_due") or 0), "last_due": (pc.get("payment_due_date") or "")[:10],
            "last_paid_recorded": float(pc.get("amount_paid") or 0),
            "synced": synced, "stale_days": stale_days,
            "txns": group_recent(tx),
            "n_txns": len(tx),
        })
    return out


def pf_block(hold, summ, mf, history, today_iso):
    hist = sorted([h for h in (history or []) if isinstance(h, dict) and h.get("date")], key=lambda h: h["date"])
    ok = isinstance(hold, dict) and isinstance(hold.get("data"), list) and isinstance(summ, dict) and "current_value" in summ
    mfl = mf if isinstance(mf, list) else (mf.get("data") if isinstance(mf, dict) else None)
    if ok:
        H = [{"tradingsymbol": h["tradingsymbol"], "quantity": float(h["quantity"]) + float(h.get("t1_quantity") or 0),
              "average_price": float(h["average_price"]), "last_price": float(h["last_price"]),
              "pnl": float(h["pnl"]), "day_change_percentage": float(h.get("day_change_percentage") or 0)} for h in hold["data"]]
        M = []
        for m in (mfl or []):
            v, i = float(m["quantity"]) * float(m["last_price"]), float(m["quantity"]) * float(m["average_price"])
            name = re.sub(r" - DIRECT PLAN.*$", "", m["fund"]).title()
            M.append({"fund": name, "value": v, "invested": i, "pnl": v - i, "pnl_pct": (v - i) / i if i else 0,
                      "units": float(m["quantity"]), "avg_nav": float(m["average_price"]), "nav": float(m["last_price"])})
        M.sort(key=lambda r: -r["value"])
        sv, si = float(summ["current_value"]), float(summ["invested_amount"])
        mv, mi = sum(r["value"] for r in M), sum(r["invested"] for r in M)
        snap = {"date": today_iso, "stocks_value": round(sv, 2), "stocks_invested": round(si, 2), "mf_value": round(mv, 2), "mf_invested": round(mi, 2)}
        hist = [h for h in hist if h["date"] != today_iso] + [snap]
        # allocation
        idx, gold = {"NIFTYBEES"}, {"GOLDCASE", "GOLDBEES"}
        b = {"Individual stocks": 0, "Active mutual funds": 0, "Index funds & ETFs": 0, "Gold": 0}
        for h in H:
            v = h["quantity"] * h["last_price"]
            b["Index funds & ETFs" if h["tradingsymbol"] in idx else "Gold" if h["tradingsymbol"] in gold else "Individual stocks"] += v
        for m in M:
            b["Index funds & ETFs" if re.search(r"INDEX|NIFTY 50", m["fund"], re.I) else "Active mutual funds"] += m["value"]
        t = sum(b.values()) or 1
        alloc = [{"bucket": k, "value": v, "share": v / t} for k, v in b.items()]
        value, invested = sv + mv, si + mi
        out = {"stale": False, "as_of": today_iso, "value": value, "invested": invested, "pnl": value - invested,
               "pnl_pct": (value - invested) / invested if invested else 0,
               "today_pnl": float(summ.get("today_pnl") or 0), "today_pct": float(summ.get("today_pnl_percent") or 0) / 100,
               "holdings": H, "mf": M, "alloc": alloc}
        # equity on Kite alone (stocks and ETFs, as the Kite app shows it), for the rebuilt stock section
        nb = next((h for h in H if h["tradingsymbol"] == "NIFTYBEES"), None)
        out["equity"] = {"value": sv, "invested": si, "pnl": sv - si, "pnl_pct": (sv - si) / si if si else 0,
                         "day_pnl": out["today_pnl"], "day_pct": out["today_pct"],
                         # Nifty 50's last session, read from the NIFTYBEES ETF you hold (it tracks the index)
                         "nifty_day": nb["day_change_percentage"] / 100 if nb else None}
    else:
        last = hist[-1] if hist else None
        value = (last["stocks_value"] + last["mf_value"]) if last else None
        invested = (last["stocks_invested"] + last["mf_invested"]) if last else None
        out = {"stale": True, "as_of": last["date"] if last else today_iso, "value": value, "invested": invested,
               "pnl": (value - invested) if last else None, "pnl_pct": ((value - invested) / invested) if last and invested else None,
               "holdings": [], "mf": [], "alloc": []}
    out["history"] = [{"date": h["date"], "value": h["stocks_value"] + h["mf_value"], "invested": h["stocks_invested"] + h["mf_invested"],
                       "eq": h["stocks_value"], "eqi": h["stocks_invested"]} for h in hist]
    out["snapshot"] = hist[-1] if (ok and hist) else None
    return out


TRACK_DAYS = 260  # about a year of weekdays


def track_block(prev, pf, today_iso):
    """Rolling daily record kept inside the encrypted page, carried forward from the page being replaced:
    each stock's closing price (for its peak since tracking began and how much it has given back), and each day's
    move of your Kite equity next to Nifty's. Kite prices come once a day from the refresh, so this grows one row a day.
    When Kite was signed out the record is carried forward unchanged."""
    t = prev if isinstance(prev, dict) else {}
    dates = [d for d in (t.get("dates") or []) if isinstance(d, str)]
    px = {k: list(v) for k, v in (t.get("px") or {}).items() if isinstance(v, list) and len(v) == len(dates)}
    log = [r for r in (t.get("log") or []) if isinstance(r, list) and len(r) == 3]
    H, E = pf.get("holdings") or [], pf.get("equity")
    if pf.get("stale") or not H:
        return {"dates": dates, "px": px, "log": log}
    if dates and dates[-1] == today_iso:  # a second build on the same day replaces that day's row
        dates.pop()
        for v in px.values():
            v.pop()
        log = [r for r in log if r[0] != today_iso]
    if dates and dates[-1] > today_iso:  # never write history backwards
        return {"dates": dates, "px": px, "log": log}
    dates.append(today_iso)
    for v in px.values():
        v.append(None)
    for h in H:
        sym = h["tradingsymbol"]
        if sym not in px:
            px[sym] = [None] * len(dates)
        px[sym][-1] = round(h["last_price"], 2)
    if E:
        log.append([today_iso, round(E["day_pct"], 5), None if E.get("nifty_day") is None else round(E["nifty_day"], 5)])
    cut = max(0, len(dates) - TRACK_DAYS)
    dates = dates[cut:]
    px = {k: v[cut:] for k, v in px.items() if any(x is not None for x in v[cut:])}
    return {"dates": dates, "px": px, "log": log[-TRACK_DAYS:]}


def rows_of(obj):
    if isinstance(obj, dict) and isinstance(obj.get("rows"), list):
        return obj["rows"]
    return obj if isinstance(obj, list) else []


def cmd_init(a):
    key = AESGCM.generate_key(256)
    salt, wiv = secrets.token_bytes(16), secrets.token_bytes(12)
    it = 600000
    kek = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(a.password.encode())
    wk = AESGCM(kek).encrypt(wiv, key, None)
    with open(os.path.join(HERE, "keywrap.json"), "w") as f:
        json.dump({"salt": b64(salt), "iter": it, "wiv": b64(wiv), "wk": b64(wk)}, f)
    print(key.hex())


def alerts(fin, pf, li, today):
    out, stale = [], []
    money = lambda v: "₹" + f"{round(v):,}"
    for c in (fin.get("cards") or []):
        nm = f"{c['name']} ••{c.get('last4') or ''}"
        bill, due, paid = c.get("last_bill") or 0, c.get("last_due") or "", c.get("last_paid_recorded") or 0
        left = bill - paid
        if bill > 0 and due and left > 1 and not c.get("paid_guess"):
            d = dt.date.fromisoformat(due)
            if d < today:
                out.append({"tone": "bad", "text": f"{nm}: the {money(bill)} bill was due {d.strftime('%d %b')} and Fold shows {'no payment' if paid <= 0 else 'only ' + money(paid) + ' paid'}. If you've paid, Fold just hasn't recorded it. If not, pay it soon to avoid late fees and interest."})
            elif (d - today).days <= 7:
                out.append({"tone": "info", "text": f"{nm}: {money(left)} due {d.strftime('%d %b')} (in {(d - today).days} days)."})
        if (c.get("stale_days") or 0) > 14:
            stale.append(nm)
    if stale:
        out.append({"tone": "info", "text": f"{len(stale)} card{'s' if len(stale) > 1 else ''} ({', '.join(stale)}) haven't synced in Fold for over 2 weeks, so their numbers may be out of date. Re-link them in Fold if you still use them."})
    # Kite being signed out is shown as the red banner at the top of the page (template.html kiteBanner), not here.
    return out


PAST_KEYS = ["date", "case_type", "case_company", "case_difficulty", "case_prompt", "case_approach", "case_full_answer",
             "case_followups", "case_tip", "concept_name", "concept_eli5", "lab_title", "lab_term"]


def past_briefs(rows, today_brief):
    cur = (today_brief or {}).get("date") or ""
    keep = [r for r in (rows or []) if isinstance(r, dict) and r.get("date") and r["date"] != cur and r.get("case_prompt")]
    keep.sort(key=lambda r: r["date"], reverse=True)
    return [{k: r.get(k) for k in PAST_KEYS} for r in keep[:20]]


def prev_payload(html_path, key_hex):
    """Decrypt the data inside the page that is about to be replaced, so last week's verdicts carry forward.
    Returns None when there is no page, or it can't be read with this key."""
    try:
        with open(html_path) as f:
            m = re.search(r"const PAYLOAD = (\{.*?\});\n", f.read())
        if not m:
            return None
        pl = json.loads(m.group(1))
        pt = AESGCM(bytes.fromhex(key_hex)).decrypt(base64.b64decode(pl["iv"]), base64.b64decode(pl["ct"]), None)
        return json.loads(gzip.decompress(pt) if pl.get("z") else pt)
    except Exception as e:
        print(f"previous page not read: {type(e).__name__}", file=sys.stderr)
        return None


TBAND = {"super_bullish": (6, 10), "bullish": (2, 5), "okayish": (-1, 1), "bearish": (-5, -2), "super_bearish": (-10, -6)}


def tendency(score, category):
    """One number per stock, -10 to +10: the combined score after the debate, kept inside the agreed band.
    The page shows this instead of the five labels (template.html tend() does the same sum)."""
    if score is None or not category:
        return None
    lo, hi = TBAND.get(category, (-10, 10))
    return max(lo, min(hi, int(round(score * 5))))


def verdict_map(r):
    return {s["symbol"]: {"category": s.get("category"), "score": s.get("score"), "fund": (s.get("fund") or {}).get("score"), "tech": (s.get("tech") or {}).get("score")}
            for s in (r or {}).get("stocks") or [] if s.get("symbol")}


def week_changes(new, prev):
    """Ratings run weekly. Compare this week's verdicts with the last weekly rating kept in the previous page.
    A second run on the same day compares with the same baseline as the first, not with itself."""
    if prev and prev.get("date") and prev.get("date") != new.get("date"):
        base = {"date": prev["date"], "verdicts": verdict_map(prev)}
    else:
        base = (prev or {}).get("prior")
    new["prior"] = base
    names = {c["key"]: c["name"] for c in new.get("cats") or []}
    ch = []
    if base and base.get("verdicts"):
        bv = base["verdicts"]
        for s in new.get("stocks") or []:
            was, now = (bv.get(s["symbol"]) or {}), s.get("category")
            if not now or s["symbol"] not in bv or was.get("category") == now:
                continue
            why = (s.get("week_change") or "").strip()
            if not why:
                bits = []
                for side, label in (("fund", "fundamentals"), ("tech", "technicals")):
                    a, b = was.get(side), (s.get(side) or {}).get("score")
                    if a is not None and b is not None and abs(a - b) >= 0.05:
                        bits.append(f"{label} score {a:+.2f} to {b:+.2f}")
                why = ("Moved on " + " and ".join(bits) + ".") if bits else (s.get("consensus") or s.get("rule") or "")
            ki = [c["key"] for c in new.get("cats") or []]
            up = was.get("category") in ki and ki.index(now) < ki.index(was["category"])
            ch.append({"symbol": s["symbol"], "from": names.get(was.get("category"), "No verdict"), "to": names.get(now, now),
                       "from_t": tendency(was.get("score"), was.get("category")), "to_t": tendency(s.get("score"), now),
                       "dir": "up" if up else "down", "why": why[:300]})
        new["new_holdings"] = [s["symbol"] for s in new.get("stocks") or [] if s["symbol"] not in bv and s.get("category")]
    new["changes"] = ch
    for s in new.get("stocks") or []:
        s["tendency"] = tendency(s.get("score"), s.get("category"))
    return new


def ratings_block(raw, holdings, today, prev=None):
    """Two-analyst stock verdicts (build/analysts.py), refreshed weekly. On days without new rating inputs
    the last weekly rating is carried forward from the previous page. A failure here never stops the daily build."""
    try:
        sys.path.insert(0, HERE)
        import analysts
        new = analysts.build_block(raw, holdings or analysts.holdings_from(raw), today)
        if new is None:
            return prev
        return week_changes(new, prev)
    except Exception as e:  # keep the rest of the page working
        print(f"ratings skipped: {type(e).__name__}: {e}", file=sys.stderr)
        return prev


def cmd_prior(a):
    """Write last week's verdicts (symbol, category, scores) from the current page to a local file for the debate."""
    r = ((prev_payload(a.html, a.key) or {}).get("ratings")) or {}
    out = {"date": r.get("date"), "verdicts": verdict_map(r)}
    with open(a.out, "w") as f:
        json.dump(out, f)
    print(json.dumps({"prior_date": out["date"], "stocks": len(out["verdicts"])}))


PAYLOAD_RE = re.compile(r"const PAYLOAD = (\{.*?\});\n")


def seal(data, kw, key_hex):
    """Encrypt the page data with the content key; kw holds the password-wrapped key fields kept in the page."""
    iv = secrets.token_bytes(12)
    # gzip before encrypting: encrypted bytes can't be compressed later, and this makes the page several times smaller on mobile
    plain = gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), 9, mtime=0)
    ct = AESGCM(bytes.fromhex(key_hex)).encrypt(iv, plain, None)
    return dict(kw, iv=b64(iv), ct=b64(ct), z=1)


def refresh_commit_present(repo, today):
    """True when the repo's history has today's daily refresh commit (so the page is today's, not last week's)."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", repo, "log", "-n", "40", "--format=%s"], capture_output=True, text=True, check=True).stdout
    except Exception as e:
        print(f"git log failed: {type(e).__name__}", file=sys.stderr)
        return False
    return any(line.strip() == f"Daily refresh {today}" for line in out.splitlines())


def cmd_rerate(a):
    """Weekly verdicts as a separate run after the daily refresh: decrypt the live page, replace only data["ratings"],
    re-encrypt with the same password wrap, and check that nothing else changed before writing."""
    today = a.today or dt.datetime.now(IST).date().isoformat()
    def stop(code, why):
        print(json.dumps({"written": False, "why": why}))
        sys.exit(code)
    if not a.no_refresh_check and not refresh_commit_present(os.path.dirname(os.path.abspath(a.html)), today):
        stop(3, f"today's 'Daily refresh {today}' commit is not in the repo yet")
    with open(a.html) as f:
        html = f.read()
    m = PAYLOAD_RE.search(html)
    if not m:
        stop(2, "no encrypted data found in the page")
    old = prev_payload(a.html, a.key)
    if not isinstance(old, dict):
        stop(2, "the page could not be decrypted with this key")
    sys.path.insert(0, HERE)
    import analysts
    holdings = ((old.get("pf") or {}).get("holdings")) or analysts.holdings_from(a.raw)
    new = analysts.build_block(a.raw, holdings, today)
    if not new or not new.get("stocks"):
        stop(4, "no rating inputs (hist/ or fundamentals.json) found, or no stocks to rate")
    new = week_changes(new, old.get("ratings"))
    data = dict(old, ratings=new)
    kw = {k: v for k, v in json.loads(m.group(1)).items() if k not in ("iv", "ct", "z")}
    out_html = html[:m.start(1)] + json.dumps(seal(data, kw, a.key)) + html[m.end(1):]
    tmp = a.out + ".tmp"
    with open(tmp, "w") as f:
        f.write(out_html)
    back = prev_payload(tmp, a.key)
    same = isinstance(back, dict) and {k: v for k, v in back.items() if k != "ratings"} == {k: v for k, v in old.items() if k != "ratings"}
    if not same or back.get("ratings", {}).get("date") != today or html[:m.start(1)] != out_html[:m.start(1)]:
        os.remove(tmp)
        stop(5, "self-check failed: the rebuilt page did not match the old one outside the verdicts")
    os.replace(tmp, a.out)
    counts = {c["key"]: sum(1 for x in new["stocks"] if x.get("category") == c["key"]) for c in new["cats"]}
    print(json.dumps({"written": True, "date": today, "ratings": counts, "changes": len(new.get("changes") or []),
                      "prior_date": (new.get("prior") or {}).get("date")}))


FT_EPOCH = dt.date(2026, 12, 21)  # a Monday: card 1 of build/fintech_concepts.json


def fintech_concept(today):
    """One fintech concept per weekday from a fixed bank, in order, so it repeats only after the whole bank.
    Weekend builds show Friday's card. Needs no routine change: the bank lives in the repo."""
    try:
        with open(os.path.join(HERE, "fintech_concepts.json")) as f:
            bank = [c for c in json.load(f) if isinstance(c, dict) and c.get("name")]
    except Exception as e:
        print(f"fintech concept skipped: {type(e).__name__}", file=sys.stderr)
        return None
    if not bank:
        return None
    weeks, rem = divmod((today - FT_EPOCH).days, 7)
    i = (weeks * 5 + min(rem, 4)) % len(bank)
    return dict(bank[i], n=i + 1, total=len(bank))


def budget_block(fin, today, limit=BUDGET):
    """This month's spend against a fixed monthly budget that resets on the 1st. Uses the month total the
    Daily spend section already shows (rent, card bills, investments and untagged left out), so no new fetch."""
    if not fin.get("ok") or not limit:
        return None
    days_in = calendar.monthrange(today.year, today.month)[1]
    spent = float(fin.get("total") or 0)
    left = limit - spent
    days_left = days_in - today.day + 1  # today counts: the morning refresh holds only part of today's spending
    expected = limit * today.day / days_in
    return {"limit": limit, "spent": spent, "left": left, "days_left": days_left, "days_in": days_in,
            "per_day_left": left / days_left if left > 0 else 0, "expected": expected, "ahead": spent - expected,
            "projected": (fin.get("avg_per_day") or 0) * days_in, "month": today.strftime("%B"),
            "end": today.replace(day=days_in).isoformat()}


TD_EPOCH = dt.date(2026, 12, 21)  # a Monday: teardown 1 of build/fintech_teardowns.json


def fintech_teardown(today):
    """One fintech app teardown per week (Monday to Sunday) from a fixed bank, in order. Needs no routine change."""
    try:
        with open(os.path.join(HERE, "fintech_teardowns.json")) as f:
            bank = [t for t in json.load(f) if isinstance(t, dict) and t.get("name")]
    except Exception as e:
        print(f"fintech teardown skipped: {type(e).__name__}", file=sys.stderr)
        return None
    if not bank:
        return None
    i = ((today - TD_EPOCH).days // 7) % len(bank)
    monday = today - dt.timedelta(days=today.weekday())
    return dict(bank[i], idx=i + 1, total=len(bank), week_of=monday.isoformat())


def week_spend(cur, prev, today):
    """Last full Monday-to-Sunday week of spending, against the week before. Same exclusions as daily spend
    (rent, card bills, investments, untagged). Uses this and last month's transactions, which the daily run already fetches."""
    end = today - dt.timedelta(days=today.weekday() + 1)
    start = end - dt.timedelta(days=6)
    pstart, pend = start - dt.timedelta(days=7), start - dt.timedelta(days=1)
    if prev is None and pstart < today.replace(day=1):
        return None  # the comparison week reaches into a month we don't have
    seen, rows = set(), []
    for t in (cur or []) + (prev or []):
        k = t.get("id") or id(t)
        if k not in seen:
            seen.add(k); rows.append(t)
    def tot(a, b):
        return [t for t in spends(rows) if a.isoformat() <= ist_day(t["date"]) <= b.isoformat()]
    wk, pw = tot(start, end), tot(pstart, pend)
    cats = {}
    for t in wk:
        cats[cat_of(t)] = cats.get(cat_of(t), 0) + amt(t)
    big = max(wk, key=amt, default=None)
    return {"start": start.isoformat(), "end": end.isoformat(), "total": sum(amt(t) for t in wk), "prev_total": sum(amt(t) for t in pw),
            "cats": [{"category": k, "amount": v, "merchants": top_merchants(wk, k, 2)} for k, v in sorted(cats.items(), key=lambda kv: -kv[1])[:3]],
            "biggest": {"merchant": merchant(big), "amount": amt(big), "day": ist_day(big["date"])} if big is not None else None}


DAY_COMMIT = re.compile(r"(?:Daily refresh|Weekly verdicts) (\d{4}-\d{2}-\d{2})$")


def recent_pages(today, n=3):
    """The last n daily pages before today, as commits in this repo, for the page's "Past 3 days" strip.
    For each day the newest of its "Daily refresh <date>" / "Weekly verdicts <date>" commits (the Monday verdict run
    lands after the refresh). The page fetches that commit's index.html and opens it with the same key, so nothing
    extra is stored or committed. Empty when the checkout has no history; the page then asks GitHub for the list."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", os.path.dirname(HERE), "log", "-n", "80", "--format=%H %s", "--", "index.html"],
                             capture_output=True, text=True, check=True, timeout=30).stdout
    except Exception as e:
        print(f"past days skipped: {type(e).__name__}", file=sys.stderr)
        return []
    seen = {}
    for line in out.splitlines():
        sha, _, msg = line.partition(" ")
        m = DAY_COMMIT.match(msg.strip())
        if m and re.fullmatch(r"[0-9a-f]{40}", sha) and m.group(1) < today and m.group(1) not in seen:
            seen[m.group(1)] = sha
    return [{"date": d, "sha": seen[d]} for d in sorted(seen, reverse=True)[:n]]


def cmd_build(a):
    now = dt.datetime.now(IST)
    today = dt.date.fromisoformat(a.today) if a.today else now.date()
    raw = a.raw
    cur_t = txns(load(raw, "fold_cur.json"))
    fin = fin_block(cur_t, txns(load(raw, "fold_prev.json")), today)
    if fin.get("ok"):
        fin["cards"] = cards_block(load(raw, "fold_cards.json"), cur_t, today, (cur_t or []) + (txns(load(raw, "fold_prev.json")) or []))
        fin["week"] = week_spend(cur_t, txns(load(raw, "fold_prev.json")), today)
        fin["budget"] = budget_block(fin, today)
    prev = prev_payload(a.out, a.key)
    pf = pf_block(load(raw, "kite_holdings.json"), load(raw, "kite_summary.json"), load(raw, "kite_mf.json"), load(raw, "history.json"), today.isoformat())
    snap = pf.pop("snapshot")
    try:
        pf["track"] = track_block(((prev or {}).get("pf") or {}).get("track"), pf, today.isoformat())
    except Exception as e:  # never let this stop the daily build
        print(f"track skipped: {type(e).__name__}: {e}", file=sys.stderr)
        pf["track"] = ((prev or {}).get("pf") or {}).get("track")
    brief = (rows_of(load(raw, "brief.json")) or [{}])[0]
    data = {"name": a.name, "today": today.isoformat(), "generated_label": now.strftime("%d %b %Y, %I:%M %p IST"),
            "fin": fin, "pf": pf, "brief": brief, "news": top_news(load(raw, "news.json")),
            "past": past_briefs(load(raw, "briefs.json"), brief),
            "li": sorted([r for r in rows_of(load(raw, "linkedin.json")) if isinstance(r, dict)], key=lambda r: r.get("shown_on") or r.get("shared_at") or "", reverse=True)[:40]}
    data["alerts"] = alerts(fin, pf, data["li"], today)
    data["fintech"] = fintech_concept(today)
    data["teardown"] = fintech_teardown(today)
    data["days"] = recent_pages(today.isoformat())
    held = {h["tradingsymbol"]: h["quantity"] * h["last_price"] for h in (pf.get("holdings") or [])}
    cn = [c for c in (load(raw, "concalls.json") or []) if isinstance(c, dict) and c.get("points")]
    if held:
        cn = [c for c in cn if c.get("symbol") in held]
    order = {"positive": 0, "mixed": 1, "negative": 2}
    cn.sort(key=lambda c: (order.get(c.get("tone"), 1), -held.get(c.get("symbol"), 0)))
    data["concalls"] = cn
    data["ratings"] = ratings_block(raw, pf.get("holdings") or [], today.isoformat(), (prev or {}).get("ratings"))
    with open(os.path.join(HERE, "keywrap.json")) as f:
        kw = json.load(f)
    payload = seal(data, kw, a.key)
    with open(os.path.join(HERE, "template.html")) as f:
        html = f.read()
    html = html.replace("/*__PAYLOAD__*/null", json.dumps(payload))
    with open(a.out, "w") as f:
        f.write(html)
    if snap and a.snapshot_out:
        with open(a.snapshot_out, "w") as f:
            json.dump(snap, f)
    print(json.dumps({"fin_ok": fin.get("ok"), "cards": len(fin.get("cards") or []), "pf_stale": pf["stale"], "holdings": len(pf["holdings"]), "brief_date": brief.get("date"), "news": len(data["news"]), "linkedin": len(data["li"]), "past_days": [d["date"] for d in data["days"]], "ratings": ({c["key"]: sum(1 for x in data["ratings"]["stocks"] if x.get("category") == c["key"]) for c in data["ratings"]["cats"]} if data.get("ratings") else None), "snapshot": snap}))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="cmd", required=True)
    i = s.add_parser("init"); i.add_argument("--password", required=True)
    b = s.add_parser("build"); b.add_argument("--raw", required=True); b.add_argument("--key", required=True); b.add_argument("--out", required=True)
    b.add_argument("--name", default="Aman"); b.add_argument("--today"); b.add_argument("--snapshot-out")
    r = s.add_parser("prior"); r.add_argument("--html", required=True); r.add_argument("--key", required=True); r.add_argument("--out", required=True)
    w = s.add_parser("rerate"); w.add_argument("--html", required=True); w.add_argument("--key", required=True)
    w.add_argument("--raw", required=True); w.add_argument("--out", required=True); w.add_argument("--today")
    w.add_argument("--no-refresh-check", action="store_true")
    a = p.parse_args()
    {"init": cmd_init, "build": cmd_build, "prior": cmd_prior, "rerate": cmd_rerate}[a.cmd](a)
