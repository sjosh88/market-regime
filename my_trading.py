#!/usr/bin/env python3
"""MY TRADING: fetch the IBKR Activity Flex statement (read-only Flex Web Service) and
write PERCENT-ONLY data to data/my_trading.json for the public dashboard.

Env: IBKR_FLEX_TOKEN, IBKR_FLEX_QUERY_ID. Never prints the token, account id, NAV or any
dollar value. Raw XML is never written inside the repo. On any failure the existing
data/my_trading.json is left untouched and the script exits 0 so the build continues.

parse_statement() also returns dollar figures in memory; the private journal on the box
(/workspace/ibkr-journal) imports it. Only percent values are written by this script.
"""
import json, os, sys, time, datetime as dt, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "my_trading.json")
BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
UA = "Python/3.12"
STREAK_FLAG = 5          # losing streak of closed trades that raises a caution
SWING_REV = 0.03         # 3% reversal defines a swing low on the equity curve
DD_FLAG = 10.0           # drawdown from peak (%) that raises a caution
RETRY_CODES = {"1001", "1004", "1018", "1019", "1021"}


class FlexError(RuntimeError):
    pass


def _get(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def fetch_statement(token, query_id, max_wait=900, log=print):
    """SendRequest then GetStatement, retrying while IBKR reports the statement is generating."""
    if not token or not query_id:
        raise FlexError("IBKR Flex token or query id is not set")
    url = f"{BASE}/SendRequest?" + urllib.parse.urlencode({"t": token, "q": query_id, "v": 3})
    ref = None
    for attempt in range(5):
        try:
            root = ET.fromstring(_get(url))
        except Exception as e:
            raise FlexError(f"SendRequest failed: {type(e).__name__}")
        if (root.findtext("Status") or "").strip() == "Success":
            ref = (root.findtext("ReferenceCode") or "").strip()
            log("IBKR Flex: request accepted, waiting for the statement")
            break
        code = (root.findtext("ErrorCode") or "").strip()
        msg = (root.findtext("ErrorMessage") or "").strip()
        log(f"IBKR Flex: SendRequest error {code}: {msg}")
        if code in RETRY_CODES and attempt < 4:
            time.sleep(20 * (attempt + 1))
            continue
        hint = " (token invalid or expired: generate a new one in Flex Web Service Configuration)" if code in ("1012", "1015") else ""
        raise FlexError(f"SendRequest error {code}: {msg}{hint}")
    gurl = f"{BASE}/GetStatement?" + urllib.parse.urlencode({"t": token, "q": ref, "v": 3})
    t0, delay = time.time(), 5
    while True:
        time.sleep(delay)
        try:
            txt = _get(gurl, timeout=180)
        except Exception as e:
            raise FlexError(f"GetStatement failed: {type(e).__name__}")
        if "<FlexQueryResponse" in txt[:1000]:
            log(f"IBKR Flex: statement received after {time.time() - t0:.0f}s")
            return txt
        try:
            root = ET.fromstring(txt)
        except ET.ParseError:
            raise FlexError("GetStatement returned unreadable content")
        code = (root.findtext("ErrorCode") or "").strip()
        msg = (root.findtext("ErrorMessage") or "").strip()
        if code in RETRY_CODES and time.time() - t0 < max_wait:
            log(f"IBKR Flex: not ready yet ({code}: {msg}), retrying")
            delay = min(delay * 1.5, 30)
            continue
        raise FlexError(f"GetStatement error {code}: {msg}")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _d(s):
    s = (s or "")[:8]
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else None


def parse_statement(xml_text):
    """Returns a dict with NAV, cash flows, executions and round-trip trades (dollars in memory)."""
    root = ET.fromstring(xml_text)
    st = root.find(".//FlexStatement")
    if st is None:
        raise FlexError("No FlexStatement in the response")
    sections = {c.tag: len(list(c)) for c in st}
    nav = {}
    for e in st.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase"):
        d = _d(e.get("reportDate"))
        if d:
            nav[d] = _f(e.get("total"))
    # Daily deposits and withdrawals, if the query includes Cash Transactions.
    flows = defaultdict(float)
    has_flows = False
    for c in st.findall("./CashTransactions/CashTransaction"):
        typ = (c.get("type") or "")
        if "Deposit" in typ or "Withdraw" in typ:
            if (c.get("levelOfDetail") or "DETAIL").upper() not in ("DETAIL", ""):
                continue
            d = _d(c.get("reportDate") or c.get("dateTime") or c.get("settleDate"))
            if d:
                flows[d] += _f(c.get("amount")) * (_f(c.get("fxRateToBase")) or 1.0)
                has_flows = True
    if "CashTransactions" in sections:
        has_flows = True  # section present; zero rows means no deposits or withdrawals in the period
    cin = st.find("ChangeInNAV")
    cin_twr = _f(cin.get("twr")) if cin is not None and cin.get("twr") else None

    execs = []
    for t in st.findall("./Trades/Trade"):
        if (t.get("levelOfDetail") or "EXECUTION") != "EXECUTION":
            continue
        execs.append(dict(
            key=t.get("conid") or t.get("symbol"), symbol=t.get("symbol"), desc=t.get("description"),
            under=t.get("underlyingSymbol") or t.get("symbol"),
            asset=t.get("assetCategory"), date=_d(t.get("tradeDate")), dt=t.get("dateTime") or t.get("tradeDate"),
            qty=_f(t.get("quantity")), price=_f(t.get("tradePrice")), mult=_f(t.get("multiplier")) or 1.0,
            oc=t.get("openCloseIndicator") or "", pnl=_f(t.get("fifoPnlRealized")) * (_f(t.get("fxRateToBase")) or 1.0),
            cost=_f(t.get("cost")) * (_f(t.get("fxRateToBase")) or 1.0),
            comm=_f(t.get("ibCommission")) * (_f(t.get("fxRateToBase")) or 1.0),
            net=_f(t.get("netCash")) * (_f(t.get("fxRateToBase")) or 1.0),
        ))
    execs.sort(key=lambda x: (x["dt"], x["key"]))
    trades = round_trips(execs)
    meta = dict(
        from_date=_d(st.get("fromDate")), to_date=_d(st.get("toDate")), generated=st.get("whenGenerated"),
        query=root.get("queryName"), sections=sections,
        n_executions=len(execs), has_flows=has_flows, cin_twr=cin_twr,
    )
    return dict(meta=meta, nav=dict(sorted(nav.items())), flows=dict(flows), execs=execs, trades=trades)


def round_trips(execs):
    """Group executions per contract into flat-to-flat round trips.

    P&L is cash based (sum of netCash, commissions included), not fifoPnlRealized: IBKR moves
    wash-sale losses onto the next opening execution, which would distort per-trade results.
    Cost basis for % P&L is the cash paid (or received, for shorts) on the opening executions.
    """
    pos, cur, out = defaultdict(float), {}, []

    def new(x, side, open_date, partial=False):
        return dict(symbol=x["symbol"], desc=x["desc"], under=x["under"], asset=x["asset"], open_date=open_date, side=side,
                    pnl=0.0, basis=0.0, in_qty=0.0, in_val=0.0, out_qty=0.0, out_val=0.0, partial=partial)

    for x in execs:
        k, q = x["key"], x["qty"]
        before = pos[k]
        after = before + q
        if abs(q) < 1e-12:
            continue
        if abs(before) < 1e-9:
            cur[k] = new(x, "LONG" if q > 0 else "SHORT", x["date"])
        rt = cur.get(k)
        if rt is None:
            rt = cur[k] = new(x, "LONG" if q < 0 else "SHORT", None, partial=True)
        same_dir = before == 0 or (before > 0) == (q > 0)
        if same_dir:
            open_q, close_q = abs(q), 0.0
        else:
            close_q = min(abs(q), abs(before)); open_q = abs(q) - close_q
        f_close = close_q / abs(q)
        f_open = open_q / abs(q)
        if close_q:
            rt["out_qty"] += close_q; rt["out_val"] += close_q * x["price"]
            rt["pnl"] += x["net"] * f_close
        if open_q and same_dir:
            rt["in_qty"] += open_q; rt["in_val"] += open_q * x["price"]
            rt["pnl"] += x["net"]
            rt["basis"] += abs(x["net"])
        if abs(after) < 1e-9 or (before != 0 and not same_dir and open_q > 0):
            rt["close_date"] = x["date"]
            out.append(dict(rt))
            del cur[k]
            if open_q and not same_dir:  # reversal through zero opens a new trade with the remainder
                nr = cur[k] = new(x, "LONG" if after > 0 else "SHORT", x["date"])
                nr["in_qty"] = open_q; nr["in_val"] = open_q * x["price"]
                nr["pnl"] = x["net"] * f_open; nr["basis"] = abs(x["net"] * f_open)
        pos[k] = after
    for t in out:
        t["entry"] = t["in_val"] / t["in_qty"] if t["in_qty"] else None
        t["exit"] = t["out_val"] / t["out_qty"] if t["out_qty"] else None
        t["qty"] = t["out_qty"]
        t["pct"] = (t["pnl"] / t["basis"] * 100) if t["basis"] else None
        od, cd = t.get("open_date"), t.get("close_date")
        t["hold_days"] = (dt.date.fromisoformat(cd) - dt.date.fromisoformat(od)).days if od and cd else None
    out.sort(key=lambda t: (t["close_date"] or "", t["symbol"] or ""))
    return out


def trade_stats(trades):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] < 0]
    gw, gl = sum(t["pnl"] for t in wins), -sum(t["pnl"] for t in losses)
    pw = [t["pct"] for t in wins if t["pct"] is not None]
    pl = [t["pct"] for t in losses if t["pct"] is not None]
    decided = len(wins) + len(losses)
    streak, kind = 0, None
    for t in reversed(trades):
        if t["pnl"] == 0:
            continue
        k = "W" if t["pnl"] > 0 else "L"
        if kind is None:
            kind = k
        if k != kind:
            break
        streak += 1
    return dict(
        n=len(trades), wins=len(wins), losses=len(losses), scratch=len(trades) - decided,
        win_rate=(len(wins) / decided * 100) if decided else None,
        avg_win_pct=(sum(pw) / len(pw)) if pw else None, avg_loss_pct=(sum(pl) / len(pl)) if pl else None,
        profit_factor=(gw / gl) if gl else None,
        expectancy_pct=((sum(pw) + sum(pl)) / (len(pw) + len(pl))) if (pw or pl) else None,
        streak=streak, streak_kind=kind,
        losing_streak=streak if kind == "L" else 0,
        gross_win=gw, gross_loss=gl,
    )


def equity_curve(parsed):
    """Cumulative % series. With daily cash flows: time-weighted NAV return (IBKR start-of-day
    flow convention, from the day before funding). Without: closed-trade
    curve (cumulative realized P&L as % of NAV on the first trading day)."""
    nav, flows, trades = parsed["nav"], parsed["flows"], parsed["trades"]
    dates = sorted(d for d, v in nav.items())
    first_trade = min((t["open_date"] for t in trades if t.get("open_date")), default=None)
    # start where the account is funded: first date NAV is at least 5% of its median non-zero value
    floor = max(nav.values()) * 0.05 if nav else 0
    funded = [d for d in dates if nav[d] >= floor]
    start = funded[0] if funded else None
    if parsed["meta"]["has_flows"] and start:
        # IBKR convention: r = NAV_d / (NAV_prev + flow_d) - 1 (flow treated as start of day).
        # Start the day before funding so the deposit day counts; the total then equals IBKR's own TWR.
        fi = dates.index(start)
        dates = dates[max(0, fi - 1):]
        start = dates[0]
        idx, out = 1.0, []
        for i, d in enumerate(dates):
            if i:
                prev = nav[dates[i - 1]]
                den = prev + flows.get(d, 0.0)
                r = nav[d] / den - 1 if den > 0 else 0.0
                idx *= 1 + r
            out.append(round((idx - 1) * 100, 3))
        return dict(method="twr", dates=dates, pct=out, start=start)
    dates = [d for d in dates if start and d >= start]
    base = nav.get(start) or 0
    real = defaultdict(float)
    for t in trades:
        if t.get("close_date"):
            real[t["close_date"]] += t["pnl"]
    cum, out = 0.0, []
    for d in dates:
        if d != start:
            cum += real.get(d, 0.0)
        out.append(round(cum / base * 100, 3) if base else 0.0)
    return dict(method="closed_trades", dates=dates, pct=out, start=start)


def caution(curve, stats):
    pct = curve["pct"]
    idx = [1 + p / 100 for p in pct]
    peak, dd_now, max_dd = 0.0, 0.0, 0.0
    for v in idx:
        peak = max(peak, v)
        dd = (v / peak - 1) * 100 if peak else 0
        max_dd = min(max_dd, dd)
    dd_now = (idx[-1] / max(idx) - 1) * 100 if idx else 0
    # zig-zag swing lows with a 3% reversal
    lows, mode, ext_i = [], "down", 0
    for i, v in enumerate(idx):
        if mode == "down":
            if v < idx[ext_i]:
                ext_i = i
            elif v >= idx[ext_i] * (1 + SWING_REV):
                lows.append(ext_i); mode, ext_i = "up", i
        else:
            if v > idx[ext_i]:
                ext_i = i
            elif v <= idx[ext_i] * (1 - SWING_REV):
                mode, ext_i = "down", i
    current_low = None
    if mode == "down" and idx and idx[ext_i] < idx[-1] * (1 + SWING_REV) and (not lows or ext_i > lows[-1]):
        current_low = ext_i
    cands = lows + ([current_low] if current_low is not None else [])
    lower_low = len(cands) >= 2 and idx[cands[-1]] < idx[cands[-2]]
    sl = lambda i: dict(date=curve["dates"][i], pct=pct[i])
    flags = dict(
        streak=stats["losing_streak"] >= STREAK_FLAG,
        lower_low=bool(lower_low),
        drawdown=dd_now <= -DD_FLAG,
    )
    return dict(
        losing_streak=stats["losing_streak"], streak_flag=STREAK_FLAG,
        lower_low=bool(lower_low),
        last_low=sl(cands[-1]) if cands else None, prior_low=sl(cands[-2]) if len(cands) >= 2 else None,
        drawdown_pct=round(dd_now, 2), max_drawdown_pct=round(max_dd, 2), dd_flag=DD_FLAG,
        flags=flags, status="CAUTION" if any(flags.values()) else "OK",
    )


def public_payload(parsed):
    curve = equity_curve(parsed)
    stats = trade_stats(parsed["trades"])
    c = caution(curve, stats)
    r = lambda v, n=2: None if v is None else round(v, n)
    m = parsed["meta"]
    return dict(
        ok=True, updated=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        asof=curve["dates"][-1] if curve["dates"] else m["to_date"],
        method=curve["method"], start=curve["start"], dates=curve["dates"], pct=curve["pct"],
        total_pct=curve["pct"][-1] if curve["pct"] else None,
        ibkr_twr_pct=r(m["cin_twr"]) if m.get("cin_twr") is not None else None,
        period=dict(start=m["from_date"], end=m["to_date"]),
        stats=dict(trades=stats["n"], wins=stats["wins"], losses=stats["losses"], scratch=stats["scratch"],
                   win_rate=r(stats["win_rate"], 1), avg_win_pct=r(stats["avg_win_pct"]), avg_loss_pct=r(stats["avg_loss_pct"]),
                   profit_factor=r(stats["profit_factor"]), expectancy_pct=r(stats["expectancy_pct"]),
                   streak=stats["streak"], streak_kind=stats["streak_kind"]),
        by_asset={lab: _pct_stats([t for t in parsed["trades"] if t["asset"] == a])
                  for a, lab in (("STK", "stocks"), ("OPT", "options"))
                  if any(t["asset"] == a for t in parsed["trades"])},
        caution=c,
        rules=dict(swing_reversal_pct=SWING_REV * 100, streak_flag=STREAK_FLAG, dd_flag=DD_FLAG),
    )


def _pct_stats(trades):
    s = trade_stats(trades)
    r = lambda v, n=2: None if v is None else round(v, n)
    return dict(trades=s["n"], win_rate=r(s["win_rate"], 1), avg_win_pct=r(s["avg_win_pct"]),
                avg_loss_pct=r(s["avg_loss_pct"]), profit_factor=r(s["profit_factor"]))


def assert_percent_only(payload):
    """Guard: refuse to write anything that looks like an account id or a dollar field."""
    s = json.dumps(payload)
    for bad in ("accountId", "acctAlias", "U1", "nav", "pnl", "gross_", "basis", "amount", "$"):
        if bad in s:
            raise FlexError(f"public payload failed the percent-only check ({bad!r})")


def main():
    token = os.environ.get("IBKR_FLEX_TOKEN", "").strip()
    qid = os.environ.get("IBKR_FLEX_QUERY_ID", "").strip()
    try:
        xml_text = fetch_statement(token, qid)
        parsed = parse_statement(xml_text)
        payload = public_payload(parsed)
        assert_percent_only(payload)
    except Exception as e:
        print(f"MY TRADING: IBKR refresh failed, keeping the last cached data ({type(e).__name__}: {e})")
        return 0
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(payload, f, separators=(",", ":"))
    s, c = payload["stats"], payload["caution"]
    print(f"MY TRADING: {payload['method']} curve {payload['start']} to {payload['asof']} ({len(payload['dates'])} days), "
          f"total {payload['total_pct']:+.2f}%, {s['trades']} closed trades, win rate {s['win_rate']}%, "
          f"status {c['status']} (losing streak {c['losing_streak']}, lower low {c['lower_low']}, drawdown {c['drawdown_pct']}%)")
    if parsed["meta"]["has_flows"] is False:
        print("MY TRADING: no Cash Transactions section, so the curve is closed-trade P&L, not flow-adjusted NAV")
    return 0


if __name__ == "__main__":
    sys.exit(main())
