#!/usr/bin/env python3
"""
Kalshi BTC/ETH 15-minute PAPER-TRADING monitor, built to run on GitHub Actions.

  * Standard library only. No third-party packages.
  * Sends ONLY HTTP GET requests. It has no order, portfolio or login code, so it cannot trade.
  * Paper trading is always on: every qualifying signal is recorded as a hypothetical entry,
    and settled later from Kalshi's own published result.
  * Probabilities come only from (1) the EloEdge JSON API, if you add an ELOEDGE_API_KEY secret,
    or (2) your own entries in model_input.csv. If neither exists the answer is NO_TRADE.
    Nothing is ever invented or defaulted.

Modes (--mode):
  scan           one scan: discover markets, read books, compute EV after fees, log, paper-trade, settle
  check-kalshi   live connectivity test of Kalshi's public API from wherever this runs (fails loudly)
  check-eloedge  live test of the EloEdge API key (prints counts only, never the key)
  settle         only settle past predictions and paper trades
  selftest       offline tests with mocked HTTP (no network, no writes outside a temp dir)

STATUS OF EACH PART (see README):
  Offline-tested with mocks : fee math, order-book math, EV, model matching, CSV logging,
                              paper entries, settlement, alerts, no-order guard.
  NOT live-tested by the author: every real call to Kalshi and EloEdge. Run the check modes first.
"""
import argparse, contextlib, csv, glob, io, json, os, re, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING

# Kalshi documents both hosts for the same production public API.
BASES = ["https://external-api.kalshi.com/trade-api/v2",
         "https://api.elections.kalshi.com/trade-api/v2"]
ELOEDGE_URL = "https://eloedge.com/api/v1/windows"   # documented: JSON API twin of crypto15m_windows
UA = "kalshi-paper-monitor/2.0 (read-only)"
FALLBACK_SERIES = {"BTC": "KXBTC15M", "ETH": "KXETH15M"}
SERIES_RE = re.compile(r"^KX(BTC|ETH)15M$")
DATA_DIR = "data"
DEADLINE = [None]
MAX_LOOKUPS = 20

SCAN_FIELDS = ["ts_utc", "asset", "series", "discovery", "ticker", "close_time", "secs_to_close", "strike",
               "yes_bid", "yes_bid_size", "yes_ask", "no_bid", "no_bid_size", "spread", "last_trade",
               "trades_60s", "vol_60s", "fee_type", "fee_mult", "model_p", "model_src", "model_age_s",
               "eloedge_status", "side", "contracts", "avg_fill", "fill_price", "fee", "all_in", "edge",
               "ev_usd", "confidence", "decision", "reason"]
PAPER_FIELDS = ["entry_ts", "asset", "ticker", "side", "contracts", "fill_price", "fee", "all_in", "model_p",
                "model_src", "model_age_s", "edge", "ev_usd", "strike", "close_time", "confidence",
                "status", "result", "outcome", "pnl", "settled_ts"]
RESULT_FIELDS = ["ticker", "close_time", "result", "settled_ts"]


# ------------------------------------------------------------------ paths ----------
def scan_path(now): return os.path.join(DATA_DIR, f"scan_log-{now:%Y-%m}.csv")
def paper_path(): return os.path.join(DATA_DIR, "paper_trades.csv")
def results_path(): return os.path.join(DATA_DIR, "results.csv")
def summary_path(): return os.path.join(DATA_DIR, "summary.md")


# ------------------------------------------------------------------ CSV ------------
def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def append_csv(path, fields, row):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


# ------------------------------------------------------------------ HTTP (GET only) -
def parse_ts(s):
    d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def get(path, params=None, retries=2):
    """GET from Kalshi's public API. Tries each documented host. Raises RuntimeError on failure."""
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    last = "no attempt made"
    for base in BASES:
        host = base.split("/")[2]
        for i in range(retries):
            if DEADLINE[0] and time.time() > DEADLINE[0]:
                raise RuntimeError("run time budget exhausted")
            try:
                req = urllib.request.Request(base + path + q, method="GET",
                                             headers={"Accept": "application/json", "User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code} from {host} on {path}"
                if e.code == 429 and i < retries - 1:
                    time.sleep(2 * (i + 1))
                    continue
                break
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                last = f"{type(e).__name__} from {host} on {path}: {str(e)[:80]}"
                time.sleep(1)
    raise RuntimeError(last)


# ------------------------------------------------------------------ fees -----------
def taker_fee(contracts, price, fee_type, mult):
    """Kalshi's published taker formula, rounded UP to the next cent. None if fee_type is unsupported."""
    if not str(fee_type).startswith("quadratic"):
        return None
    d = Decimal
    raw = d(str(mult)) * d("0.07") * d(str(contracts)) * d(str(price)) * (1 - d(str(price)))
    return float((raw / d("0.01")).to_integral_value(rounding=ROUND_CEILING) * d("0.01"))


# ------------------------------------------------------------------ order book -----
def parse_book(ob):
    b = ob["orderbook_fp"]
    yes = sorted(((float(p), float(c)) for p, c in (b.get("yes_dollars") or [])), reverse=True)
    no = sorted(((float(p), float(c)) for p, c in (b.get("no_dollars") or [])), reverse=True)
    return yes, no


def asks_from(opposite_bids):
    """Buying X means hitting the opposite side's bids: ask = 1 - bid, cheapest first."""
    return [(round(1 - p, 4), c) for p, c in opposite_bids]


def walk(asks, n):
    need, cost = n, 0.0
    for p, sz in asks:
        take = min(need, sz)
        cost += take * p
        need -= take
        if need <= 1e-9:
            break
    filled = n - need
    return filled, (cost / filled if filled > 1e-9 else None)


def evaluate_side(p_win, asks, n, fee_type, mult, haircut, slippage=0.0):
    filled, avg = walk(asks, n)
    if filled < n - 1e-9:
        return {"ok": False, "reason": f"depth {filled:g}/{n:g} contracts"}
    fill = min(0.99, avg + slippage)
    fee = taker_fee(n, fill, fee_type, mult)
    if fee is None:
        return {"ok": False, "reason": f"unsupported fee_type {fee_type}"}
    all_in = fill + fee / n
    p_adj = max(0.0, p_win - haircut)
    return {"ok": True, "avg": avg, "fill": fill, "fee": fee, "all_in": all_in, "p_win": p_win,
            "p_adj": p_adj, "edge": p_adj - all_in, "ev_usd": n * (p_adj - all_in)}


# ------------------------------------------------------------------ probabilities --
def extract_windows(obj, out=None):
    """Find EloEdge window rows anywhere in a JSON blob."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        mk = obj.get("market")
        tk = (mk.get("kalshi_ticker") or mk.get("ticker")) if isinstance(mk, dict) else None
        if tk and "model_p" in obj:
            out[tk] = {"model_p": obj["model_p"], "strike": mk.get("strike"), "closes_at": mk.get("closes_at"),
                       "age_sec": obj.get("age_sec"), "refreshed_at": obj.get("refreshed_at")}
        for v in obj.values():
            extract_windows(v, out)
    elif isinstance(obj, list):
        for v in obj:
            extract_windows(v, out)
    return out


def eloedge_fetch(key):
    """Documented EloEdge JSON API: GET /api/v1/windows with 'Authorization: Bearer ek_...'.
    Returns (rows, status_text). The key is never printed or stored."""
    req = urllib.request.Request(ELOEDGE_URL, method="GET",
                                 headers={"Authorization": "Bearer " + key, "Accept": "application/json",
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
            plan = r.headers.get("X-EloEdge-Plan", "")
    except urllib.error.HTTPError as e:
        meaning = {401: "key missing or invalid", 402: "account has no Plus/Pro plan", 429: "rate limited"}
        return {}, f"http_{e.code}: {meaning.get(e.code, 'error')}"
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return {}, f"unreachable: {type(e).__name__}"
    rows = extract_windows(body)
    now = time.time()
    for v in rows.values():
        v["received_at"], v["src"] = now, "eloedge_api"
        if v.get("age_sec") is None and v.get("refreshed_at"):
            try:
                v["age_sec"] = max(0.0, now - parse_ts(v["refreshed_at"]).timestamp())
            except ValueError:
                pass
    text = f"ok: {len(rows)} windows" if rows else "ok but no windows parsed"
    return rows, text + (f" (plan {plan})" if plan else "")


def load_manual(path, now_ts):
    """model_input.csv: ticker,model_p,strike,as_of_utc. Only rows YOU typed; header-only means none."""
    if not os.path.exists(path):
        return {}, "manual: no model_input.csv"
    rows, bad = {}, 0
    for r in read_csv(path):
        t = (r.get("ticker") or "").strip()
        if not t or t.startswith("#"):
            continue
        try:
            p = float(r["model_p"])
            if not 0.0 <= p <= 1.0:
                raise ValueError
            as_of = parse_ts(r["as_of_utc"]).timestamp()
            if as_of > now_ts + 60:
                raise ValueError
            s = (r.get("strike") or "").strip()
            strike = float(s) if s else None
        except (KeyError, ValueError, TypeError):
            bad += 1
            continue
        rows[t] = {"model_p": p, "strike": strike, "closes_at": None, "age_sec": 0.0,
                   "received_at": as_of, "src": "manual" if strike is not None else "manual_nostrike"}
    return rows, f"manual: {len(rows)} usable rows" + (f", {bad} invalid ignored" if bad else "")


def match_model(mkt, models, now_ts, max_api_age, max_manual_age):
    """Returns (p_yes, src, age_s, reason_if_unusable)."""
    m = models.get(mkt["ticker"])
    if not m:
        return None, "", None, "no model probability for this ticker (none supplied; nothing invented)"
    src = m.get("src", "eloedge_api")
    ks = mkt.get("floor_strike")
    if m.get("strike") is not None and ks is not None and abs(float(m["strike"]) - float(ks)) > 0.011:
        return None, src, None, "model strike differs from Kalshi strike"
    if m.get("closes_at") and mkt.get("close_time"):
        try:
            if abs(parse_ts(m["closes_at"]).timestamp() - parse_ts(mkt["close_time"]).timestamp()) > 5:
                return None, src, None, "model close time differs from Kalshi close time"
        except ValueError:
            return None, src, None, "model close time unreadable"
    if m.get("model_p") is None:
        return None, src, None, "model not priced right now"
    if m.get("age_sec") is None:
        return None, src, None, "model age unknown"
    age = (now_ts - m["received_at"]) + float(m["age_sec"])
    limit = max_manual_age if src.startswith("manual") else max_api_age
    if age > limit:
        return None, src, age, f"model stale ({age:.0f}s old, limit {limit:.0f}s)"
    return float(m["model_p"]), src, age, None


# ------------------------------------------------------------------ discovery ------
def discover_series():
    """Find BTC/ETH 15-minute series. Falls back to known tickers and SAYS so."""
    try:
        r = get("/series", {"category": "Crypto"})
        found = {}
        for s in r.get("series", []):
            m = SERIES_RE.match(s.get("ticker", ""))
            if m:
                found[m.group(1)] = s["ticker"]
        if found:
            return found, "discovered"
        return dict(FALLBACK_SERIES), "fallback: no BTC/ETH 15m series in /series list"
    except RuntimeError as e:
        return dict(FALLBACK_SERIES), f"fallback: {str(e)[:70]}"


def pick_market(series, now):
    r = get("/markets", {"series_ticker": series, "status": "open", "limit": 20})
    live = []
    for m in r.get("markets", []):
        try:
            if m.get("status") == "active" and parse_ts(m["open_time"]) <= now < parse_ts(m["close_time"]):
                live.append(m)
        except (KeyError, ValueError):
            continue
    return min(live, key=lambda m: parse_ts(m["close_time"])) if live else None


def trade_summary(ticker, now):
    t = get("/markets/trades", {"ticker": ticker, "limit": 100}).get("trades", [])
    if not t:
        return {"last": "", "n60": 0, "vol60": 0.0}
    t.sort(key=lambda x: x["created_time"], reverse=True)
    w60 = [x for x in t if (now - parse_ts(x["created_time"])).total_seconds() <= 60]
    return {"last": float(t[0]["yes_price_dollars"]), "n60": len(w60),
            "vol60": sum(float(x["count_fp"]) for x in w60)}


# ------------------------------------------------------------------ analysis -------
def confidence(src, age, edge, spread, secs, min_edge):
    """Rule-based tier, NOT a calibrated probability."""
    if src.startswith("manual"):
        return "LOW"
    if age is not None and age <= 5 and edge >= 2 * min_edge and spread <= 0.02 and secs >= 300:
        return "HIGH"
    return "MEDIUM"


def analyse(asset, series, ctx, args, now):
    row = {k: "" for k in SCAN_FIELDS}
    row.update(ts_utc=now.isoformat(timespec="seconds"), asset=asset, series=series,
               discovery=ctx["discovery"], eloedge_status=ctx["eloedge_status"],
               contracts=args.contracts, decision="NO_TRADE")
    if series not in ctx["fees"]:
        s = get(f"/series/{series}")["series"]
        ctx["fees"][series] = (s["fee_type"], float(s["fee_multiplier"]))
    fee_type, mult = ctx["fees"][series]
    row.update(fee_type=fee_type, fee_mult=mult)

    mkt = pick_market(series, now)
    if not mkt:
        row["reason"] = "no open 15-minute market right now"
        return row, None
    tk = mkt["ticker"]
    secs = (parse_ts(mkt["close_time"]) - now).total_seconds()
    row.update(ticker=tk, close_time=mkt["close_time"], secs_to_close=round(secs),
               strike="" if mkt.get("floor_strike") is None else mkt["floor_strike"])
    if mkt.get("floor_strike") is None:
        row["reason"] = "strike not published yet"
        return row, None

    yes_bids, no_bids = parse_book(get(f"/markets/{tk}/orderbook"))
    try:
        tr = trade_summary(tk, now)
        row.update(last_trade=tr["last"], trades_60s=tr["n60"], vol_60s=tr["vol60"])
    except RuntimeError:
        pass  # trade history is informational only
    if not yes_bids or not no_bids:
        row["reason"] = "one side of the order book is empty"
        return row, None
    yes_bid, yes_ask = yes_bids[0][0], round(1 - no_bids[0][0], 4)
    row.update(yes_bid=yes_bid, yes_bid_size=yes_bids[0][1], yes_ask=yes_ask, no_bid=no_bids[0][0],
               no_bid_size=no_bids[0][1], spread=round(yes_ask - yes_bid, 4))

    p, src, age, why = match_model(mkt, ctx["models"], now.timestamp(), args.max_api_age, args.max_manual_age)
    row["model_src"] = src
    if age is not None:
        row["model_age_s"] = round(age, 1)
    if p is None:
        row["reason"] = why
        return row, None
    row["model_p"] = p

    asks = {"YES": asks_from(no_bids), "NO": asks_from(yes_bids)}
    best, notes = None, []
    for side, pw in (("YES", p), ("NO", 1 - p)):
        ev = evaluate_side(pw, asks[side], args.contracts, fee_type, mult, args.haircut, args.slippage)
        if not ev["ok"]:
            notes.append(f"{side}: {ev['reason']}")
        elif best is None or ev["edge"] > best[1]["edge"]:
            best = (side, ev)
    if best is None:
        row["reason"] = "; ".join(notes)
        return row, None
    side, ev = best
    spread = yes_ask - yes_bid
    row.update(side=side, avg_fill=round(ev["avg"], 4), fill_price=round(ev["fill"], 4), fee=ev["fee"],
               all_in=round(ev["all_in"], 4), edge=round(ev["edge"], 4), ev_usd=round(ev["ev_usd"], 4))
    blockers = []
    if secs < args.min_secs:
        blockers.append(f"only {secs:.0f}s left")
    if spread > args.max_spread:
        blockers.append(f"spread {spread:.2f} too wide")
    if ev["edge"] < args.min_edge:
        blockers.append(f"edge {ev['edge']:+.3f} below minimum {args.min_edge}")
    if blockers:
        row["reason"] = "; ".join(blockers)
        return row, None
    row["confidence"] = confidence(src, age, ev["edge"], spread, secs, args.min_edge)
    row["decision"] = f"PAPER_BUY_{side}"
    row["reason"] = (f"model {ev['p_win']:.1%} for {side} (counted as {ev['p_adj']:.1%} after "
                     f"{args.haircut:.0%} haircut) vs all-in cost ${ev['all_in']:.2f}; edge "
                     f"{ev['edge']:+.3f}/contract after fees; spread {spread:.2f}")
    return row, ev


# ------------------------------------------------------------------ alerts ---------
def write_alert(row, ev, args):
    side, n = row["side"], float(row["contracts"])
    mm, ss = divmod(int(row["secs_to_close"]), 60)
    title = (f"PAPER ALERT {row['asset']} BUY {side} @ ${float(row['fill_price']):.2f} "
             f"(edge {float(row['edge']):+.3f}) {row['ticker']}")
    cap = args.bankroll * args.risk_pct
    risk = n * float(row["all_in"])
    lines = [
        "**PAPER TRADING ONLY. No real order was placed and none can be placed by this tool.**", "",
        "| Field | Value |", "|---|---|",
        f"| Asset | {row['asset']} |",
        f"| Action | BUY {side} (paper) |",
        f"| Market | {row['ticker']} (strike {row['strike']}) |",
        f"| Contract price (incl. {args.slippage:.2f} slippage) | ${float(row['fill_price']):.2f} |",
        f"| Fee (taker, series-specific) | ${float(row['fee']):.2f} for {n:g} contract(s) |",
        f"| All-in cost per contract | ${float(row['all_in']):.2f} |",
        f"| Estimated win probability | {ev['p_win']:.1%} model; {ev['p_adj']:.1%} after haircut |",
        f"| Expected profit after fees | ${float(row['ev_usd']):+.3f} on {n:g} contract(s) |",
        f"| Time remaining | {mm:02d}:{ss:02d} |",
        f"| Confidence | {row['confidence']} (rule-based tier, not a probability) |",
        f"| Probability source | {row['model_src']}, {row['model_age_s']}s old |",
        f"| Risk rule | {args.risk_pct:.0%} of ${args.bankroll:g} = ${cap:.2f}; this risks ${risk:.2f}"
        f"{' (EXCEEDS the rule)' if risk > cap else ''} |",
        "", f"**Reason:** {row['reason']}", "",
        "Verify the live price on Kalshi before acting. Public data can lag by several seconds, "
        "and the model can be wrong. Not financial advice."]
    with open("alert_title.txt", "w", encoding="utf-8") as f:
        f.write(title)
    with open("alert_body.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ settlement -----
def paper_outcome(row, result):
    n, fill, fee = float(row["contracts"]), float(row["fill_price"]), float(row["fee"])
    won = (result == "yes") == (row["side"] == "YES")
    return won, round((n * (1 - fill) if won else -n * fill) - fee, 4)


def settle_all(now):
    """Look up Kalshi's published result for past markets; settle paper trades. Returns notes."""
    paper = read_csv(paper_path())
    results = {r["ticker"]: r for r in read_csv(results_path())}
    todo, seen = [], set()
    for r in paper:
        if r["status"] == "open" and r["ticker"] not in results and r["ticker"] not in seen:
            todo.append((r["ticker"], r["close_time"], True))
            seen.add(r["ticker"])
    for f in sorted(glob.glob(os.path.join(DATA_DIR, "scan_log-*.csv")), reverse=True):
        for r in read_csv(f):
            t, ct = r.get("ticker"), r.get("close_time")
            if t and ct and t not in results and t not in seen:
                todo.append((t, ct, False))
                seen.add(t)
    lookups, notes = 0, []
    for t, ct, is_paper in todo:
        close = parse_ts(ct)
        if now < close + timedelta(seconds=60):
            continue
        if not is_paper and now - close > timedelta(hours=48):
            continue
        if lookups >= MAX_LOOKUPS:
            notes.append("lookup cap reached; rest next run")
            break
        lookups += 1
        try:
            m = get(f"/markets/{t}")
        except RuntimeError as e:
            notes.append(f"settle lookup failed: {str(e)[:60]}")
            continue
        m = m.get("market", m)
        if m.get("result") in ("yes", "no"):
            results[t] = {"ticker": t, "close_time": ct, "result": m["result"],
                          "settled_ts": now.isoformat(timespec="seconds")}
    changed = False
    for r in paper:
        if r["status"] == "open" and r["ticker"] in results:
            res = results[r["ticker"]]["result"]
            won, pnl = paper_outcome(r, res)
            r.update(status="settled", result=res, outcome="win" if won else "loss", pnl=pnl,
                     settled_ts=now.isoformat(timespec="seconds"))
            changed = True
    if changed:
        write_csv(paper_path(), PAPER_FIELDS, paper)
    if results:
        write_csv(results_path(), RESULT_FIELDS, list(results.values()))
    return notes


# ------------------------------------------------------------------ summary --------
def brier_stats():
    ys = {r["ticker"]: (1.0 if r["result"] == "yes" else 0.0) for r in read_csv(results_path())}
    mp, mk = [], []
    for f in sorted(glob.glob(os.path.join(DATA_DIR, "scan_log-*.csv"))):
        for r in read_csv(f):
            if r["ticker"] in ys and r["model_p"] and r["yes_bid"] and r["yes_ask"]:
                y = ys[r["ticker"]]
                mid = (float(r["yes_bid"]) + float(r["yes_ask"])) / 2
                mp.append((float(r["model_p"]) - y) ** 2)
                mk.append((mid - y) ** 2)
    n = len(mp)
    return n, (sum(mp) / n if n else None), (sum(mk) / n if n else None)


def build_summary(now, rows, ctx, notes):
    paper = read_csv(paper_path())
    done = [r for r in paper if r["status"] == "settled"]
    out = [f"# Kalshi paper monitor: {now:%Y-%m-%d %H:%M} UTC", "",
           "**PAPER ONLY. No real orders are ever placed.**", "",
           f"- Market discovery: {ctx['discovery']}",
           f"- EloEdge API: {ctx['eloedge_status']}",
           f"- Manual input: {ctx['manual_status']}"]
    out += [f"- Note: {n}" for n in notes]
    out += ["", "## This scan", "", "| Asset | Market | Left | Strike | YES bid/ask | Model | Decision |",
            "|---|---|---|---|---|---|---|"]
    for r in rows:
        ba = f"{r['yes_bid']}/{r['yes_ask']}" if r["yes_bid"] != "" else "-"
        mdl = f"{float(r['model_p']):.3f} ({r['model_src']})" if r["model_p"] != "" else "-"
        out.append(f"| {r['asset']} | {r['ticker'] or '-'} | {r['secs_to_close'] or '-'}s | "
                   f"{r['strike'] or '-'} | {ba} | {mdl} | {r['decision']}: {r['reason']} |")
    out += ["", "## Paper trading record", ""]
    out.append(f"- Open positions: {sum(r['status'] == 'open' for r in paper)}")
    if done:
        wins = sum(r["outcome"] == "win" for r in done)
        pnl = sum(float(r["pnl"]) for r in done)
        cost = sum(float(r["contracts"]) * float(r["fill_price"]) + float(r["fee"]) for r in done)
        out += [f"- Settled: {len(done)}  |  win rate {wins / len(done):.1%}",
                f"- Net P&L after fees: ${pnl:+.2f}  |  return on cost {pnl / cost:+.1%}"]
    else:
        out.append("- Settled: 0")
    n, bm, bk = brier_stats()
    if n:
        out.append(f"- Brier score, {n} scored predictions: model {bm:.4f} vs market midpoint {bk:.4f} "
                   f"(lower is better; samples overlap, so treat as rough)")
    out += ["", "Small samples prove nothing. Expect noise until there are hundreds of settled trades."]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ main flows -----
def run_scan(args, now=None):
    now = now or datetime.now(timezone.utc)
    os.makedirs(DATA_DIR, exist_ok=True)
    for f in ("alert_title.txt", "alert_body.md"):
        if os.path.exists(f):
            os.remove(f)
    series_map, discovery = discover_series()
    try:
        notes = settle_all(now)
    except Exception as e:  # settlement problems must not block scanning
        notes = [f"settlement error: {type(e).__name__}: {str(e)[:60]}"]

    models, manual_status = load_manual(args.manual_file, now.timestamp())
    key = os.environ.get("ELOEDGE_API_KEY", "").strip()
    if key:
        api_rows, eloedge_status = eloedge_fetch(key)
        models.update(api_rows)  # API values override manual ones for the same ticker
    else:
        eloedge_status = "not configured (no ELOEDGE_API_KEY secret)"
    ctx = {"discovery": discovery, "eloedge_status": eloedge_status, "manual_status": manual_status,
           "models": models, "fees": {}}

    entered = {r["ticker"] for r in read_csv(paper_path())}
    rows, internal_errors = [], 0
    for asset in ("BTC", "ETH"):
        series = series_map.get(asset)
        ev = None
        if not series:
            row = {k: "" for k in SCAN_FIELDS}
            row.update(ts_utc=now.isoformat(timespec="seconds"), asset=asset, decision="NO_TRADE",
                       discovery=discovery, eloedge_status=eloedge_status,
                       reason="no 15-minute series found for this asset")
        else:
            try:
                row, ev = analyse(asset, series, ctx, args, now)
            except RuntimeError as e:
                row = {k: "" for k in SCAN_FIELDS}
                row.update(ts_utc=now.isoformat(timespec="seconds"), asset=asset, series=series,
                           decision="NO_TRADE", discovery=discovery, eloedge_status=eloedge_status,
                           reason=f"DATA UNAVAILABLE: {e}")
            except Exception as e:  # bug: record it and make the run visibly fail
                internal_errors += 1
                row = {k: "" for k in SCAN_FIELDS}
                row.update(ts_utc=now.isoformat(timespec="seconds"), asset=asset, series=series,
                           decision="NO_TRADE", reason=f"INTERNAL ERROR {type(e).__name__}: {str(e)[:80]}")
        if row["decision"].startswith("PAPER_BUY") and row["ticker"] in entered:
            row["decision"] = "SIGNAL_ALREADY_ENTERED"
            ev = None
        append_csv(scan_path(now), SCAN_FIELDS, row)
        rows.append(row)
        if ev is not None:
            entry = {"entry_ts": row["ts_utc"], "asset": asset, "ticker": row["ticker"], "side": row["side"],
                     "contracts": row["contracts"], "fill_price": row["fill_price"], "fee": row["fee"],
                     "all_in": row["all_in"], "model_p": row["model_p"], "model_src": row["model_src"],
                     "model_age_s": row["model_age_s"], "edge": row["edge"], "ev_usd": row["ev_usd"],
                     "strike": row["strike"], "close_time": row["close_time"],
                     "confidence": row["confidence"], "status": "open"}
            append_csv(paper_path(), PAPER_FIELDS, entry)
            entered.add(row["ticker"])
            write_alert(row, ev, args)
        print(f"{row['ts_utc']} {asset} {row['ticker'] or '-'} t-{row['secs_to_close'] or '-'}s "
              f"yes {row['yes_bid'] or '-'}/{row['yes_ask'] or '-'} model={row['model_p'] or '-'} "
              f"[{row['model_src'] or '-'}] -> {row['decision']}: {row['reason']}")
    text = build_summary(now, rows, ctx, notes)
    with open(summary_path(), "w", encoding="utf-8") as f:
        f.write(text)
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if sp:
        with open(sp, "a", encoding="utf-8") as f:
            f.write(text)
            if os.path.exists("alert_body.md"):
                f.write("\n## ALERT\n" + open("alert_body.md", encoding="utf-8").read() + "\n")
    return 1 if internal_errors else 0


def check_kalshi():
    ok = True
    series_map, disc = discover_series()
    print(f"discovery: {disc}; series: {series_map}")
    now = datetime.now(timezone.utc)
    for asset, series in series_map.items():
        try:
            s = get(f"/series/{series}")["series"]
            print(f"{asset}: series {series} fee_type={s['fee_type']} fee_multiplier={s['fee_multiplier']}")
            m = pick_market(series, now)
            if not m:
                print(f"{asset}: no open market right now (weekend gap or between windows?)")
                ok = False
                continue
            yb, nb = parse_book(get(f"/markets/{m['ticker']}/orderbook"))
            print(f"{asset}: {m['ticker']} strike={m.get('floor_strike')} closes={m['close_time']} "
                  f"yes_bid={yb[0] if yb else None} no_bid={nb[0] if nb else None} "
                  f"levels={len(yb)}/{len(nb)}")
            ok &= bool(yb and nb)
        except RuntimeError as e:
            print(f"{asset}: FAILED {e}")
            ok = False
    print("KALSHI LIVE CHECK:", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


def check_eloedge():
    key = os.environ.get("ELOEDGE_API_KEY", "").strip()
    if not key:
        print("ELOEDGE_API_KEY secret is not set. Manual model_input.csv mode only.")
        return 1
    rows, status = eloedge_fetch(key)
    print("status:", status)
    priced = {t: v for t, v in rows.items() if v.get("model_p") is not None}
    print(f"windows parsed: {len(rows)}; with a probability: {len(priced)}")
    for t, v in sorted(priced.items())[:6]:
        print(f"  {t} strike={v.get('strike')} age_sec={v.get('age_sec')}")
    good = status.startswith("ok") and bool(rows)
    print("ELOEDGE LIVE CHECK:", "PASSED" if good else "FAILED")
    return 0 if good else 1


# ------------------------------------------------------------------ offline tests --
def selftest():
    """Offline tests with mocked HTTP. These prove the logic, NOT live connectivity."""
    global get, eloedge_fetch, DATA_DIR
    real_get, real_elo, real_dir, real_cwd = get, eloedge_fetch, DATA_DIR, os.getcwd()
    saved_deadline, saved_key = DEADLINE[0], os.environ.pop("ELOEDGE_API_KEY", None)
    DEADLINE[0] = None
    iso = lambda dt: dt.isoformat()
    state = {"fee_type": "quadratic", "result": "yes", "fail": False}

    def fake_get(path, params=None, retries=2):
        if state["fail"]:
            raise RuntimeError("HTTP 403 from mock on " + path)
        now = datetime.now(timezone.utc)
        if path == "/series":
            return {"series": [{"ticker": "KXBTC15M"}, {"ticker": "KXETH15M"}, {"ticker": "KXBTCD"}]}
        if path.startswith("/series/"):
            return {"series": {"ticker": path.split("/")[-1], "fee_type": state["fee_type"],
                               "fee_multiplier": 1.0}}
        if path == "/markets":
            if params["series_ticker"] != "KXBTC15M":
                return {"markets": []}
            return {"markets": [{"ticker": "KXBTC15M-TEST-00", "status": "active", "floor_strike": 48000.0,
                                 "open_time": iso(now - timedelta(seconds=300)),
                                 "close_time": iso(now + timedelta(seconds=600))}]}
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [["0.4800", "50.00"], ["0.4900", "100.00"]],
                                     "no_dollars": [["0.4900", "50.00"], ["0.5000", "100.00"]]}}
        if path == "/markets/trades":
            return {"trades": [{"created_time": iso(now - timedelta(seconds=20)),
                                "yes_price_dollars": "0.50", "count_fp": "5.00"}]}
        if path.startswith("/markets/"):
            return {"market": {"ticker": path.split("/")[-1], "result": state["result"]}}
        raise RuntimeError("unexpected path " + path)

    def model_row(p=0.62, strike=48000.0, age=1.0):
        return {"KXBTC15M-TEST-00": {"model_p": p, "strike": strike, "closes_at": None, "age_sec": age,
                                     "received_at": time.time(), "src": "eloedge_api"}}

    def args_for(manual="none.csv"):
        return ap_build().parse_args(["--manual-file", manual])

    def qscan(a):
        with contextlib.redirect_stdout(io.StringIO()):
            return run_scan(a)

    try:
        # ---- 1. fee schedule examples (Kalshi's published table)
        assert taker_fee(100, 0.50, "quadratic", 1) == 1.75
        assert taker_fee(100, 0.10, "quadratic", 1) == 0.63
        assert taker_fee(100, 0.25, "quadratic", 1) == 1.32
        assert taker_fee(100, 0.65, "quadratic", 1) == 1.60
        assert taker_fee(1, 0.50, "quadratic", 1) == 0.02
        assert taker_fee(1, 0.10, "quadratic", 1) == 0.01
        assert taker_fee(1, 0.5, "flat", 1) is None
        # ---- 2. order book, depth walk, EV
        ob = {"orderbook_fp": {"yes_dollars": [["0.4100", "10.00"], ["0.4200", "13.00"]],
                               "no_dollars": [["0.5500", "5.00"], ["0.5600", "17.00"]]}}
        yb, nb = parse_book(ob)
        ya, na = asks_from(nb), asks_from(yb)
        assert ya[0] == (0.44, 17.0) and na[0] == (0.58, 13.0)
        f, avg = walk(ya, 20)
        assert f == 20 and abs(avg - (17 * 0.44 + 3 * 0.45) / 20) < 1e-9 and walk(ya, 100)[0] == 22
        ev = evaluate_side(0.60, ya, 10, "quadratic", 1.0, 0.03)
        assert abs(ev["fee"] - 0.18) < 1e-9 and abs(ev["all_in"] - 0.458) < 1e-9
        assert not evaluate_side(0.6, ya, 100, "quadratic", 1.0, 0.0)["ok"]
        # ---- 3. model extraction and matching guards
        blob = {"windows": [{"market": {"kalshi_ticker": "KXBTC15M-X", "strike": 48179.27,
                                        "closes_at": "2026-12-09T10:00:00Z"}, "model_p": 0.31, "age_sec": 0.4}]}
        assert extract_windows(blob)["KXBTC15M-X"]["model_p"] == 0.31
        mk = {"ticker": "T", "floor_strike": 48000.0, "close_time": "2026-12-09T10:00:00+00:00"}
        base = {"model_p": 0.3, "strike": 48000.0, "closes_at": None, "age_sec": 0.0,
                "received_at": time.time(), "src": "eloedge_api"}
        assert match_model(mk, {"T": dict(base)}, time.time(), 10, 300)[0] == 0.3
        assert match_model(mk, {"T": dict(base, strike=47000.0)}, time.time(), 10, 300)[0] is None
        assert match_model(mk, {"T": dict(base, closes_at="2026-12-09T10:15:00Z")}, time.time(), 10, 300)[0] is None
        assert match_model(mk, {"T": dict(base, received_at=time.time() - 60)}, time.time(), 10, 300)[0] is None
        assert match_model(mk, {"T": dict(base, age_sec=None)}, time.time(), 10, 300)[0] is None
        assert match_model(mk, {"T": dict(base, model_p=None)}, time.time(), 10, 300)[0] is None
        assert match_model(mk, {}, time.time(), 10, 300)[0] is None

        # ---- 4. end-to-end scans on mocked Kalshi
        get = fake_get
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            DATA_DIR = os.path.join(tmp, "data")
            now = datetime.now(timezone.utc)
            # A. no key, no manual file -> NO_TRADE, nothing invented
            assert qscan(args_for()) == 0
            rows = read_csv(scan_path(now))
            assert len(rows) == 2 and all(r["decision"] == "NO_TRADE" for r in rows)
            assert "no model probability" in rows[0]["reason"] and rows[0]["yes_ask"] == "0.5"
            assert not read_csv(paper_path()) and not os.path.exists("alert_title.txt")
            # B. API probability present -> paper entry + alert; key must never leak
            os.environ["ELOEDGE_API_KEY"] = "ek_testsecret"
            eloedge_fetch = lambda key: (model_row(), "ok: 1 windows")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert run_scan(args_for()) == 0
            paper = read_csv(paper_path())
            assert len(paper) == 1 and paper[0]["side"] == "YES" and paper[0]["status"] == "open"
            assert paper[0]["fill_price"] == "0.51" and paper[0]["fee"] == "0.02"
            assert abs(float(paper[0]["edge"]) - 0.06) < 1e-9 and paper[0]["model_src"] == "eloedge_api"
            body = open("alert_body.md").read()
            for needle in ("BTC", "BUY YES", "$0.51", "62.0%", "Expected profit", "Time remaining",
                           "Confidence", "Reason", "PAPER TRADING ONLY"):
                assert needle in body, needle
            assert "ek_testsecret" not in buf.getvalue() + body + open(summary_path()).read()
            for fpath in glob.glob(os.path.join(DATA_DIR, "*")):
                assert "ek_testsecret" not in open(fpath).read()
            # C. second scan: no duplicate paper trade
            qscan(args_for())
            assert len(read_csv(paper_path())) == 1
            assert read_csv(scan_path(now))[-2]["decision"] == "SIGNAL_ALREADY_ENTERED"
            # D. settlement 20 minutes later: YES wins -> pnl = 1*(1-0.51) - 0.02 = 0.47
            settle_all(now + timedelta(minutes=20))
            p = read_csv(paper_path())[0]
            assert p["status"] == "settled" and p["outcome"] == "win" and abs(float(p["pnl"]) - 0.47) < 1e-9
            assert read_csv(results_path())[0]["result"] == "yes"
            n, bm, bk = brier_stats()
            assert n >= 1 and bm < bk
            # E. a losing settlement is computed correctly
            assert paper_outcome(dict(p, side="YES"), "no") == (False, -0.53)
            assert paper_outcome(dict(p, side="NO"), "no")[0] is True
            eloedge_fetch = real_elo
            os.environ.pop("ELOEDGE_API_KEY", None)

        with tempfile.TemporaryDirectory() as tmp:  # F. manual workflow
            os.chdir(tmp)
            DATA_DIR = os.path.join(tmp, "data")
            now = datetime.now(timezone.utc)
            hdr = "ticker,model_p,strike,as_of_utc\n"
            fresh = (now - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            old = (now - timedelta(seconds=1000)).strftime("%Y-%m-%dT%H:%M:%SZ")
            open("m.csv", "w").write(hdr)  # header only: must load nothing
            assert load_manual("m.csv", time.time())[0] == {}
            open("m.csv", "w").write(hdr + f"KXBTC15M-TEST-00,0.62,,{fresh}\n")
            qscan(args_for("m.csv"))
            p = read_csv(paper_path())
            assert len(p) == 1 and p[0]["model_src"] == "manual_nostrike" and p[0]["confidence"] == "LOW"
            open("m.csv", "w").write(hdr + f"KXBTC15M-TEST-00,0.62,47000,{fresh}\n")
            DATA_DIR = os.path.join(tmp, "data2")
            qscan(args_for("m.csv"))
            assert "strike differs" in read_csv(scan_path(now))[0]["reason"]
            open("m.csv", "w").write(hdr + f"KXBTC15M-TEST-00,0.62,48000,{old}\n")
            DATA_DIR = os.path.join(tmp, "data3")
            qscan(args_for("m.csv"))
            assert "stale" in read_csv(scan_path(now))[0]["reason"]
            open("m.csv", "w").write(hdr + "KXBTC15M-TEST-00,1.7,48000,2026-12-09T10:00:00Z\n")
            assert load_manual("m.csv", time.time())[0] == {}  # out-of-range probability rejected

        with tempfile.TemporaryDirectory() as tmp:  # G. unsupported fee type and data outage
            os.chdir(tmp)
            DATA_DIR = os.path.join(tmp, "data")
            eloedge_fetch = lambda key: (model_row(), "ok")
            os.environ["ELOEDGE_API_KEY"] = "ek_x"
            state["fee_type"] = "flat"
            qscan(args_for())
            assert not read_csv(paper_path()) and "unsupported fee_type" in read_csv(scan_path(datetime.now(timezone.utc)))[0]["reason"]
            state["fee_type"], state["fail"] = "quadratic", True
            assert qscan(args_for()) == 0
            assert "DATA UNAVAILABLE" in read_csv(scan_path(datetime.now(timezone.utc)))[-1]["reason"]
            state["fail"] = False
            eloedge_fetch = real_elo
            os.environ.pop("ELOEDGE_API_KEY", None)

        # ---- 5. no-order guard: the source must not contain any trading endpoint or non-GET verb
        src = open(__file__, encoding="utf-8").read()
        banned = ["/port" + "folio", "/ord" + "ers", 'method="PO' + 'ST"', 'method="DEL' + 'ETE"',
                  'method="P' + 'UT"', "private_" + "key", "KALSHI-" + "ACCESS"]
        found = [b for b in banned if b in src]
        assert not found, f"trading-capable code found: {found}"
        n_req = src.count("urllib.request." + "Request(")   # pieces: the guard must not count itself
        n_get = src.count('method="G' + 'ET"')
        assert n_req == 2 and n_get == 2, f"expected 2 GET-only requests, found {n_req} requests/{n_get} GET"
        print("SELFTEST PASSED (offline, mocked HTTP only; live Kalshi/EloEdge calls NOT tested here)")
        return 0
    except AssertionError as e:
        import traceback
        traceback.print_exc()
        print("SELFTEST FAILED:", e)
        return 1
    finally:
        os.chdir(real_cwd)
        get, eloedge_fetch, DATA_DIR = real_get, real_elo, real_dir
        DEADLINE[0] = saved_deadline
        if saved_key is not None:
            os.environ["ELOEDGE_API_KEY"] = saved_key


def ap_build():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", default="scan",
                    choices=["scan", "check-kalshi", "check-eloedge", "settle", "selftest"])
    ap.add_argument("--selftest", action="store_true", help="same as --mode selftest")
    ap.add_argument("--contracts", type=float, default=1, help="paper position size")
    ap.add_argument("--haircut", type=float, default=0.03, help="subtracted from model win prob (model error)")
    ap.add_argument("--slippage", type=float, default=0.01, help="paper fills are this much worse than the ask")
    ap.add_argument("--min-edge", type=float, default=0.04, help="min edge per contract after fees+haircut")
    ap.add_argument("--max-spread", type=float, default=0.04)
    ap.add_argument("--min-secs", type=float, default=120)
    ap.add_argument("--max-api-age", type=float, default=10, help="max EloEdge age_sec accepted")
    ap.add_argument("--max-manual-age", type=float, default=300, help="max age of a manual entry")
    ap.add_argument("--bankroll", type=float, default=10.0)
    ap.add_argument("--risk-pct", type=float, default=0.02)
    ap.add_argument("--manual-file", default="model_input.csv")
    ap.add_argument("--budget-secs", type=float, default=200, help="abort network calls after this long")
    return ap


def main(argv=None):
    args = ap_build().parse_args(argv)
    if args.selftest or args.mode == "selftest":
        return selftest()
    DEADLINE[0] = time.time() + args.budget_secs
    if args.mode == "check-kalshi":
        return check_kalshi()
    if args.mode == "check-eloedge":
        return check_eloedge()
    if args.mode == "settle":
        for n in settle_all(datetime.now(timezone.utc)):
            print(n)
        return 0
    return run_scan(args)


if __name__ == "__main__":
    sys.exit(main())