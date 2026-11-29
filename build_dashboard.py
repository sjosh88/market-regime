#!/usr/bin/env python3
"""Regenerate market_regime_dashboard.html with fresh data.

Usage:  python3 build_dashboard.py
Needs:  pip install yfinance pandas numpy
Reads dashboard_template.html (same folder), writes index.html (or the path given as first argument).
All numbers come from Yahoo Finance via yfinance. Nothing is invented: any series that
cannot be fetched is listed under "Data gaps" on the dashboard and its score components
drop out (weights renormalise).
"""
import json, os, re, sys, time, datetime as dt, urllib.request
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import yfinance as yf

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "dashboard_template.html")
OUT = os.path.join(HERE, "index.html")  # override: python3 build_dashboard.py path/to/out.html
PERIOD = "4y"          # fetch; 200 SMA + slope needs ~220 bars of warmup
SHOW_DAYS = 504        # ~2 years of trading days shown/embedded
SPARK_DAYS = 120
STALE_DAYS = 5
# QQQ swing filter lengths (EMAs). Change here if needed.
SWING_FAST, SWING_MID, SWING_SLOW = 10, 20, 50
SWING_VIX_FAST, SWING_VIX_MID, SWING_VIX_SLOW = 10, 20, 50  # VIX EMA lengths: VIX condition FAILS when VIX 10 EMA > 20 EMA > 50 EMA
CONFIRM_DAYS = 3         # displayed swing state changes only after the raw state holds the new value this many closes in a row
SWING_SETTLE = 150       # bars skipped at the start of history so the slow EMA is warmed up

# ticker -> (label, fallbacks)
UNIVERSE = {
    "SPY": ("S&P 500 ETF", []), "QQQ": ("Nasdaq-100 ETF", []),
    "^VIX": ("VIX", []), "^VIX3M": ("VIX3M", []),
    "RSP": ("Equal-weight S&P", []), "IWM": ("Russell 2000", []),
    "XLY": ("Cons. Discretionary", []), "XLP": ("Cons. Staples", []),
    "HYG": ("High Yield Credit", []), "IEF": ("7-10Y Treasuries", []),
    "SMH": ("Semiconductors", []),
    "^TNX": ("10Y Yield", []),
    "DX-Y.NYB": ("US Dollar Index", ["UUP"]),
    "GC=F": ("Gold", ["GLD"]), "CL=F": ("WTI Crude", ["USO"]), "BTC-USD": ("Bitcoin", []),
    "XLK": ("Technology", []), "XLF": ("Financials", []), "XLV": ("Health Care", []),
    "XLE": ("Energy", []), "XLI": ("Industrials", []), "XLB": ("Materials", []),
    "XLU": ("Utilities", []), "XLRE": ("Real Estate", []), "XLC": ("Communication", []),
}
SECTORS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLRE", "XLC"]


def fetch_one(tk, tries=3):
    for i in range(tries):
        try:
            df = yf.Ticker(tk).history(period=PERIOD, interval="1d", auto_adjust=True)
            s = df["Close"].dropna()
            if len(s) > 250:
                s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                return s[~s.index.duplicated(keep="last")]
        except Exception as e:  # noqa
            err = e
        time.sleep(1.5)
    return None


def load():
    series, meta, gaps = {}, {}, []
    for tk, (label, fbs) in UNIVERSE.items():
        used, s = tk, fetch_one(tk)
        if s is None:
            for fb in fbs:
                s = fetch_one(fb)
                if s is not None:
                    used = fb
                    gaps.append(f"{tk} unavailable; using {fb} as a proxy.")
                    break
        if s is None:
            gaps.append(f"{tk} ({label}) could not be fetched; related components are excluded from the score.")
            meta[tk] = {"label": label, "ok": False}
            continue
        series[tk] = s
        meta[tk] = {"label": label, "ok": True, "used": used, "last": s.index[-1].strftime("%Y-%m-%d"),
                    "lastValue": float(s.iloc[-1])}
    return series, meta, gaps


def ema(s, n): return s.ewm(span=n, adjust=False).mean()
def sma(s, n): return s.rolling(n).mean()


def fetch_ohlc_atr(tk, n=14):
    df = yf.Ticker(tk).history(period=PERIOD, interval="1d", auto_adjust=True)
    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    pc = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / n, adjust=False).mean()  # Wilder
    return (atr / df["Close"] * 100).dropna(), atr


def graded_ratio(x, invert=False):
    """+1 above rising 50 SMA, +0.5 above falling, -0.5 below rising, -1 below falling."""
    m = sma(x, 50)
    above = x > m
    rising = m > m.shift(10)
    sig = pd.Series(np.where(above & rising, 1.0, np.where(above, 0.5, np.where(rising, -0.5, -1.0))), index=x.index)
    sig[m.isna() | m.shift(10).isna()] = np.nan
    return -sig if invert else sig


def pct(a, b): return (a / b - 1) * 100


def nz(v):
    if v is None: return None
    try:
        if isinstance(v, (float, np.floating)) and (np.isnan(v) or np.isinf(v)): return None
    except Exception: pass
    return float(v) if isinstance(v, (float, np.floating, int, np.integer)) else v


def ser(s, nd=4):
    return [None if (pd.isna(v)) else round(float(v), nd) for v in s]


# Nasdaq-100 net new 52-week highs/lows (for the INDEX NEW HIGHS/LOW REGIME chart).
# Official exchange series (HIGQ/LOWQ, $NAHL) are not available from a free scriptable API
# with history. Finviz has today's Nasdaq count only (no free historical export).
# We compute highs-minus-lows from Nasdaq-100 constituents' daily highs and lows via yfinance.
NHNL_LOOKBACK = 252
NHNL_CONFIRM = 3
# Fallback list, Nasdaq-100 tickers as of 2026-11-29 (slickcharts). Live fetch is preferred.
NDX_FALLBACK = [
    "AAPL","MSFT","NVDA","AMZN","GOOGL","GOOG","META","TSLA","AVGO","WMT","MU","AMD","ASML","COST",
    "PLTR","CSCO","INTC","PANW","TXN","AMGN","AMAT","NFLX","LIN","LRCX","CRWD","GILD","PEP","QCOM",
    "ARM","KLAC","SHOP","TMUS","ADI","ISRG","VRTX","APP","MRVL","ADP","PDD","SBUX","STX","BKNG",
    "WDC","MAR","ABNB","REGN","FTNT","SNDK","CSX","CMCSA","MRNA","ADBE","CTAS","MDLZ","CEG","CDNS",
    "MNST","SNPS","MELI","ORLY","DASH","HON","INTU","ROST","AEP","NXPI","MPWR","FAST","DDOG","PCAR",
    "IDXX","ADSK","XEL","CCEP","FANG","KDP","PYPL","TRI","EXC","ROP","BKR","LITE","WDAY","FER",
    "TTWO","PAYX","GEHC","ODFL","ALAB","TER","MSTR","RKLB","MCHP","DXCM","CPRT","AXON","NBIS",
    "CRWV","ALNY","SPCX","HONA",
]
UA = "Mozilla/5.0 (compatible; market-regime-dashboard/1.0; +https://sjosh88.github.io/market-regime/)"


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_ndx_tickers():
    """Current Nasdaq-100 symbols. Live list from slickcharts; baked-in fallback if that fails."""
    try:
        html = http_get("https://www.slickcharts.com/nasdaq100")
        syms = re.findall(r'<td><a href="/symbol/([A-Z][A-Z0-9.-]{0,6})">\1</a></td>', html)
        out, seen = [], set()
        for s in syms:
            s = s.replace(".", "-")
            if s not in seen:
                seen.add(s); out.append(s)
        if len(out) >= 90:
            return out, "slickcharts.com/nasdaq100 (current Nasdaq-100 list)"
    except Exception:
        pass
    return list(NDX_FALLBACK), "baked-in Nasdaq-100 list (slickcharts fetch failed)"


def nhnl_regime(net, n=NHNL_CONFIRM):
    """BULL after n straight days of net>0, BEAR after n straight days of net<0, else hold prior. No back-adjust."""
    out, cur = [], None
    vals = list(net)
    for i, v in enumerate(vals):
        if i >= n - 1:
            window = vals[i - n + 1:i + 1]
            if all(pd.notna(x) and x > 0 for x in window):
                cur = "BULL"
            elif all(pd.notna(x) and x < 0 for x in window):
                cur = "BEAR"
        out.append(cur)
    return pd.Series(out, index=net.index)


def compute_nhnl(idx, gaps):
    """Return a dict of Nasdaq-100 net new high/low series aligned to `idx`, or a failed stub."""
    tickers, list_src = fetch_ndx_tickers()
    try:
        data = yf.download(tickers, period=PERIOD, interval="1d", auto_adjust=True,
                           group_by="column", threads=True, progress=False)
    except Exception as e:
        gaps.append(f"Nasdaq-100 net highs/lows could not be computed ({e}). Chart shading is omitted.")
        return dict(ok=False, source="Yahoo Finance via yfinance, Nasdaq-100", error=str(e))
    if data is None or data.empty:
        gaps.append("Nasdaq-100 net highs/lows: yfinance returned no prices. Chart shading is omitted.")
        return dict(ok=False, source="Yahoo Finance via yfinance, Nasdaq-100")
    if isinstance(data.columns, pd.MultiIndex) and "High" in data.columns.get_level_values(0):
        high, low = data["High"].copy(), data["Low"].copy()
    else:
        gaps.append("Nasdaq-100 net highs/lows: unexpected yfinance layout. Chart shading is omitted.")
        return dict(ok=False, source="Yahoo Finance via yfinance, Nasdaq-100")
    high.columns = [str(c) for c in high.columns]
    low.columns = [str(c) for c in low.columns]
    high.index = pd.to_datetime(high.index).tz_localize(None).normalize()
    low.index = pd.to_datetime(low.index).tz_localize(None).normalize()
    high, low = high[~high.index.duplicated(keep="last")], low[~low.index.duplicated(keep="last")]
    ok = [c for c in high.columns if high[c].notna().sum() > NHNL_LOOKBACK]
    if len(ok) < 50:
        gaps.append(f"Nasdaq-100 net highs/lows: only {len(ok)} constituents had enough history. Chart shading is omitted.")
        return dict(ok=False, source="Yahoo Finance via yfinance, Nasdaq-100", n=len(ok))
    high, low = high[ok], low[ok]
    rh = high.rolling(NHNL_LOOKBACK, min_periods=NHNL_LOOKBACK).max()
    rl = low.rolling(NHNL_LOOKBACK, min_periods=NHNL_LOOKBACK).min()
    nh = ((high >= rh) & rh.notna()).sum(axis=1).astype(float)
    nl = ((low <= rl) & rl.notna()).sum(axis=1).astype(float)
    nh, nl = nh.reindex(idx), nl.reindex(idx)
    net = nh - nl
    regime = nhnl_regime(net, NHNL_CONFIRM)
    last_i = net.last_valid_index()
    if last_i is None or regime[last_i] is None:
        cur, days, since = None, 0, None
    else:
        cur = regime[last_i]
        run = 1
        loc = regime.index.get_loc(last_i)
        for i in range(loc - 1, -1, -1):
            if regime.iloc[i] == cur: run += 1
            else: break
        days, since = run, regime.index[loc - run + 1].strftime("%Y-%m-%d")
    source = ("Nasdaq-100 52-week highs minus 52-week lows, computed from Yahoo Finance daily highs and lows. "
              f"Constituents: {list_src}. Not the official Nasdaq Composite HIGQ/LOWQ series.")
    return dict(
        ok=True, source=source, list_src=list_src, n_constituents=len(ok),
        lookback=NHNL_LOOKBACK, confirm=NHNL_CONFIRM,
        nh=nh, nl=nl, net=net, regime=regime,
        current=cur, days=days, since=since,
        today_highs=int(nh[last_i]) if last_i is not None and pd.notna(nh[last_i]) else None,
        today_lows=int(nl[last_i]) if last_i is not None and pd.notna(nl[last_i]) else None,
        today_net=int(net[last_i]) if last_i is not None and pd.notna(net[last_i]) else None,
    )



def hysteresis(on, off, init=False):
    """Boolean series that turns True when `on` is True, False when `off` is True, otherwise holds its previous value."""
    out, cur = [], bool(init)
    for a, b in zip(on.values, off.values):
        if a: cur = True
        elif b: cur = False
        out.append(cur)
    return pd.Series(out, index=on.index)


def confirm_state(raw, n):
    """Displayed state changes only after `raw` shows the new value n closes in a row."""
    out, cur, cand, cnt = [], raw.iloc[0], None, 0
    for r in raw.values:
        if r == cur: cand, cnt = None, 0
        else:
            cand, cnt = (r, cnt + 1) if r == cand else (r, 1)
            if cnt >= n: cur, cand, cnt = r, None, 0
        out.append(cur)
    return pd.Series(out, index=raw.index)


def main():
    series, meta, gaps = load()
    if "SPY" not in series or "QQQ" not in series:
        sys.exit("FATAL: SPY or QQQ could not be fetched; cannot build.")
    idx = series["SPY"].index
    # align everything to SPY trading calendar (BTC etc. forward-filled over weekends/holidays)
    P = pd.DataFrame({k: v.reindex(idx.union(v.index)).ffill(limit=5).reindex(idx) for k, v in series.items()})
    asof = idx[-1]
    for tk, m in meta.items():
        if m.get("ok"):
            age = (asof - pd.Timestamp(m["last"])).days
            if age > STALE_DAYS:
                gaps.append(f"{tk} is stale: last data {m['last']}.")
    have = lambda *t: all(x in P.columns and not pd.isna(P[x].iloc[-1]) for x in t)

    spy, qqq = P["SPY"], P["QQQ"]
    comps = []  # each: dict(id, group, label, weight, rule, value(Series), signal(Series), fmt)

    def add(id_, group, label, weight, rule, value, signal, unit=""):
        comps.append(dict(id=id_, group=group, label=label, weight=weight, rule=rule, value=value, signal=signal, unit=unit))

    # ---------------- TREND (40) ----------------
    for tk, sh in (("SPY", "SPY"), ("QQQ", "QQQ")):
        x = P[tk]
        e20, s50, s200 = ema(x, 20), sma(x, 50), sma(x, 200)
        add(f"{tk}_200", "Trend", f"{sh} vs 200 SMA", 6, "+1 if close above 200 SMA, else -1", pct(x, s200), np.where(x > s200, 1.0, -1.0), "%")
        add(f"{tk}_50", "Trend", f"{sh} vs 50 SMA", 5, "+1 if close above 50 SMA, else -1", pct(x, s50), np.where(x > s50, 1.0, -1.0), "%")
        add(f"{tk}_20", "Trend", f"{sh} vs 20 EMA", 3, "+1 if close above 20 EMA, else -1", pct(x, e20), np.where(x > e20, 1.0, -1.0), "%")
        sl = pct(s200, s200.shift(20))
        add(f"{tk}_slope", "Trend", f"{sh} 200 SMA slope (20d)", 6, "+1 if 200 SMA up >0.25% over 20d, -1 if down >0.25%, else 0", sl,
            np.where(sl > 0.25, 1.0, np.where(sl < -0.25, -1.0, 0.0)), "%")

    # ---------------- VOLATILITY (20) ----------------
    if "^VIX" in P:
        v = P["^VIX"]
        add("VIX", "Volatility", "VIX level", 8, "+1 if <16, +0.5 if 16-20, -0.5 if 20-25, -1 if >=25", v,
            np.where(v < 16, 1.0, np.where(v < 20, 0.5, np.where(v < 25, -0.5, -1.0))), "")
    if "^VIX" in P and "^VIX3M" in P:
        r = P["^VIX"] / P["^VIX3M"]
        add("TERM", "Volatility", "VIX / VIX3M term structure", 7, "+1 if ratio <0.90 (contango), 0 if 0.90-1.00, -1 if >=1.00 (inversion)", r,
            np.where(r < 0.90, 1.0, np.where(r < 1.0, 0.0, -1.0)), "x")
    try:
        atrp, _ = fetch_ohlc_atr("SPY")
        atrp = atrp.reindex(idx)
        pr = atrp.rolling(252, min_periods=126).apply(lambda w: (w[:-1] < w[-1]).mean() * 100, raw=True)
        add("ATR", "Volatility", "SPY ATR% (14d) percentile, 1y", 5, "+1 if in lowest third of past year, -1 if in top third, else 0", atrp,
            pd.Series(np.where(pr <= 33.3, 1.0, np.where(pr >= 66.7, -1.0, 0.0)), index=idx).where(pr.notna()), "%")
        comps[-1]["pctile"] = pr
    except Exception as e:
        gaps.append(f"SPY ATR% could not be computed ({e}).")

    # ---------------- BREADTH (10) ----------------
    if "RSP" in P:
        r = P["RSP"] / spy
        add("RSP", "Breadth", "RSP/SPY (equal-weight vs cap-weight)", 5, "Ratio vs its 50 SMA & 50 SMA direction (10d): +1 above & rising, +0.5 above & falling, -0.5 below & rising, -1 below & falling", r, graded_ratio(r), "")
    if "IWM" in P:
        r = P["IWM"] / spy
        add("IWM", "Breadth", "IWM/SPY (small caps vs large)", 5, "Same graded rule on ratio vs 50 SMA", r, graded_ratio(r), "")

    # ---------------- RISK APPETITE (20) ----------------
    if "XLY" in P and "XLP" in P:
        r = P["XLY"] / P["XLP"]
        add("XLYXLP", "Risk appetite", "XLY/XLP (discretionary vs staples)", 6, "Graded rule on ratio vs 50 SMA", r, graded_ratio(r), "")
    if "HYG" in P and "IEF" in P:
        r = P["HYG"] / P["IEF"]
        add("HYGIEF", "Risk appetite", "HYG/IEF (credit risk appetite)", 8, "Graded rule on ratio vs 50 SMA", r, graded_ratio(r), "")
    if "SMH" in P:
        r = P["SMH"] / spy
        add("SMH", "Risk appetite", "SMH/SPY (semis leadership)", 6, "Graded rule on ratio vs 50 SMA", r, graded_ratio(r), "")

    # ---------------- MACRO (10) ----------------
    if "^TNX" in P:
        t = P["^TNX"]
        d = t - t.shift(20)
        add("TNX", "Macro", "10Y yield 20d change (pts)", 4, "-1 if up >=0.30, -0.5 if up 0.10-0.30, +0.5 if down >=0.10, else 0 (fast-rising yields = headwind)", d,
            np.where(d >= 0.30, -1.0, np.where(d >= 0.10, -0.5, np.where(d <= -0.10, 0.5, 0.0))), "pt")
    dk = "DX-Y.NYB" if "DX-Y.NYB" in P else None
    if dk:
        x = P[dk]
        add("DXY", "Macro", "US Dollar vs 50 SMA (inverse)", 3, "Graded rule on level vs 50 SMA, sign flipped (strong, rising dollar = headwind)", pct(x, sma(x, 50)), graded_ratio(x, invert=True), "%")
    if "BTC-USD" in P:
        x = P["BTC-USD"]
        add("BTC", "Macro", "Bitcoin vs 50 SMA", 3, "Graded rule on price vs 50 SMA (risk-appetite proxy)", pct(x, sma(x, 50)), graded_ratio(x), "%")

    # ---------------- composite ----------------
    sigdf = pd.DataFrame({c["id"]: pd.Series(np.asarray(c["signal"], dtype=float), index=idx) for c in comps})
    # mask signals where the underlying value is NaN
    for c in comps:
        sigdf.loc[pd.Series(np.asarray(c["value"], dtype=float), index=idx).isna(), c["id"]] = np.nan
    w = pd.Series({c["id"]: c["weight"] for c in comps})
    avail = sigdf.notna()
    wsum = (avail * w).sum(axis=1)
    raw = (sigdf.fillna(0) * w).sum(axis=1) / wsum.replace(0, np.nan) * 100
    # only count days where all four trend MAs + slope are available (so history is comparable)
    trend_ids = [c["id"] for c in comps if c["group"] == "Trend"]
    raw[~avail[trend_ids].all(axis=1)] = np.nan
    score = raw.rolling(3, min_periods=1).mean().where(raw.notna())
    BANDS = [(40, "Bull Trend", "Risk-On", "#22c55e"), (0, "Chop / Neutral", "Neutral", "#f59e0b"),
             (-40, "Correction", "Risk-Off", "#f97316"), (-1e9, "Bear", "Risk-Off", "#ef4444")]

    def regime(sc):
        for th, name, risk, col in BANDS:
            if sc >= th: return name, risk, col
    reg = score.map(lambda v: regime(v)[0] if pd.notna(v) else None)

    # ---------------- current-state tables ----------------
    last = -1
    cur_score = float(score.iloc[last]); cur_raw = float(raw.iloc[last])
    cname, crisk, ccol = regime(cur_score)
    comp_out = []
    for c in comps:
        if c["group"] in ("Breadth", "Risk appetite"):
            v_ = pd.Series(np.asarray(c["value"], dtype=float), index=idx)
            c["aux"] = pct(v_, sma(v_, 50))
    for c in comps:
        s_now = sigdf[c["id"]].iloc[last]
        val = pd.Series(np.asarray(c["value"], dtype=float), index=idx).iloc[last]
        full_w = float(wsum.iloc[last])
        comp_out.append(dict(id=c["id"], group=c["group"], label=c["label"], weight=c["weight"], rule=c["rule"], unit=c["unit"],
                             value=nz(val), signal=nz(s_now),
                             aux=nz(c["aux"].iloc[last]) if "aux" in c else None,
                             points=None if pd.isna(s_now) else round(float(s_now) * c["weight"] * 100 / full_w, 2),
                             maxpoints=round(c["weight"] * 100 / full_w, 2),
                             spark=ser(pd.Series(np.asarray(c["value"], dtype=float), index=idx).iloc[-SPARK_DAYS:], 4)))
    groups = {}
    for c in comp_out:
        g = groups.setdefault(c["group"], dict(name=c["group"], points=0.0, maxpoints=0.0))
        g["maxpoints"] += c["maxpoints"]
        if c["points"] is not None: g["points"] += c["points"]
    for g in groups.values():
        g["points"] = round(g["points"], 2); g["maxpoints"] = round(g["maxpoints"], 2)
    excluded = [k for k in ("^VIX", "^VIX3M", "RSP", "IWM", "XLY", "XLP", "HYG", "IEF", "SMH", "^TNX", "DX-Y.NYB", "BTC-USD") if k not in P.columns]

    # trend table
    atr_spy = fetch_ohlc_atr("SPY")[0].reindex(idx)
    atr_qqq = fetch_ohlc_atr("QQQ")[0].reindex(idx)
    trend_rows = []
    for tk, atr in (("SPY", atr_spy), ("QQQ", atr_qqq)):
        x = P[tk]; e20, s50, s200 = ema(x, 20), sma(x, 50), sma(x, 200)
        ext = pct(x, e20)
        trend_rows.append(dict(tk=tk, close=float(x.iloc[last]), ema20=float(e20.iloc[last]), sma50=float(s50.iloc[last]), sma200=float(s200.iloc[last]),
                               d20=float(pct(x, e20).iloc[last]), d50=float(pct(x, s50).iloc[last]), d200=float(pct(x, s200).iloc[last]),
                               slope200=float(pct(s200, s200.shift(20)).iloc[last]), atrp=float(atr.iloc[last]),
                               ext_atr=float(ext.iloc[last] / atr.iloc[last]),
                               ret1d=float(pct(x, x.shift(1)).iloc[last]), ret1m=float(pct(x, x.shift(21)).iloc[last]),
                               hi52=float(pct(x, x.rolling(252).max()).iloc[last])))

    # macro / info tiles (incl. unscored gold, oil)
    def tile(tk, label, fmt, scored):
        if tk not in P.columns: return dict(tk=tk, label=label, ok=False)
        x = P[tk]
        return dict(tk=tk, label=label, ok=True, used=meta[tk]["used"], value=float(x.iloc[last]), fmt=fmt,
                    chg1d=float(pct(x, x.shift(1)).iloc[last]) if tk != "^TNX" else float((x - x.shift(1)).iloc[last]),
                    chg1m=float(pct(x, x.shift(21)).iloc[last]) if tk != "^TNX" else float((x - x.shift(21)).iloc[last]),
                    vs50=float(pct(x, sma(x, 50)).iloc[last]) if tk != "^TNX" else None,
                    scored=scored, spark=ser(x.iloc[-SPARK_DAYS:], 4), last=meta[tk]["last"], diff=(tk == "^TNX"))
    tiles = [tile("^TNX", "10Y Yield (%)", "yield", True), tile("DX-Y.NYB", "US Dollar (DXY)", "px", True),
             tile("GC=F", "Gold", "px", False), tile("CL=F", "WTI Crude", "px", False), tile("BTC-USD", "Bitcoin", "px", True)]

    vix_tile = None
    if "^VIX" in P:
        vix_tile = dict(vix=nz(P["^VIX"].iloc[last]), vix3m=nz(P["^VIX3M"].iloc[last]) if "^VIX3M" in P else None,
                        ratio=nz((P["^VIX"] / P["^VIX3M"]).iloc[last]) if "^VIX3M" in P else None,
                        sparkVix=ser(P["^VIX"].iloc[-SPARK_DAYS:], 2),
                        sparkTerm=ser((P["^VIX"] / P["^VIX3M"]).iloc[-SPARK_DAYS:], 3) if "^VIX3M" in P else None,
                        atrp=nz(atr_spy.iloc[last]), atr_pctile=nz(next((c["pctile"].iloc[last] for c in comps if c["id"] == "ATR"), None)),
                        sparkAtr=ser(atr_spy.iloc[-SPARK_DAYS:], 3))

    # sectors
    sec = []
    for tk in SECTORS:
        if tk not in P.columns: continue
        x = P[tk]
        sec.append(dict(tk=tk, name=UNIVERSE[tk][0], r1m=float(pct(x, x.shift(21)).iloc[last]), r3m=float(pct(x, x.shift(63)).iloc[last]),
                        vs50=float(pct(x, sma(x, 50)).iloc[last]), above50=bool(x.iloc[last] > sma(x, 50).iloc[last]),
                        rs3m=float(pct(x, x.shift(63)).iloc[last] - pct(spy, spy.shift(63)).iloc[last]),
                        spark=ser(x.iloc[-SPARK_DAYS:], 3)))
    r1 = pd.Series({s["tk"]: s["r1m"] for s in sec}).rank(ascending=False)
    r3 = pd.Series({s["tk"]: s["r3m"] for s in sec}).rank(ascending=False)
    comb = (r1 + r3) / 2
    r3v = pd.Series({s["tk"]: s["r3m"] for s in sec})
    order = pd.Series(range(1, len(comb) + 1), index=pd.DataFrame({"c": comb, "r": -r3v}).sort_values(["c", "r"]).index)  # ties broken by 3M return
    for s in sec:
        s["rank"] = int(order[s["tk"]]); s["rank1m"] = int(r1[s["tk"]]); s["rank3m"] = int(r3[s["tk"]])
    sec.sort(key=lambda s: (s["rank"], -s["r3m"]))

    # chart series (last SHOW_DAYS days)
    sl = slice(-SHOW_DAYS, None)
    q = qqq
    chart = dict(
        dates=[d.strftime("%Y-%m-%d") for d in idx[sl]],
        qqq=ser(q.iloc[sl], 2), ema20=ser(ema(q, 20).iloc[sl], 2), sma50=ser(sma(q, 50).iloc[sl], 2), sma200=ser(sma(q, 200).iloc[sl], 2),
        spy=ser(spy.iloc[sl], 2),
        score=ser(score.iloc[sl], 2), raw=ser(raw.iloc[sl], 2), regime=[x if x else None for x in reg.iloc[sl]],
    )
    # ---- INDEX NEW HIGHS/LOW REGIME (QQQ chart shading; separate from the composite score) ----
    nhnl_raw = compute_nhnl(idx, gaps)
    if nhnl_raw.get("ok"):
        chart["nh"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["nh"].iloc[sl]]
        chart["nl"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["nl"].iloc[sl]]
        chart["net"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["net"].iloc[sl]]
        chart["nhnl_regime"] = [x if x else None for x in nhnl_raw["regime"].iloc[sl]]
        nhnl = dict(ok=True, source=nhnl_raw["source"], list_src=nhnl_raw["list_src"],
                    n_constituents=nhnl_raw["n_constituents"], lookback=nhnl_raw["lookback"],
                    confirm=nhnl_raw["confirm"], current=nhnl_raw["current"], days=nhnl_raw["days"],
                    since=nhnl_raw["since"], today_highs=nhnl_raw["today_highs"],
                    today_lows=nhnl_raw["today_lows"], today_net=nhnl_raw["today_net"])
        print(f"NHNL: {nhnl['current']} since {nhnl['since']} ({nhnl['days']} days)  "
              f"today nh={nhnl['today_highs']} nl={nhnl['today_lows']} net={nhnl['today_net']}  "
              f"n={nhnl['n_constituents']}")
    else:
        chart["nh"] = chart["nl"] = chart["net"] = chart["nhnl_regime"] = [None] * len(chart["dates"])
        nhnl = dict(ok=False, source=nhnl_raw.get("source") or "Yahoo Finance via yfinance, Nasdaq-100",
                    current=None, days=0, since=None, today_highs=None, today_lows=None, today_net=None,
                    confirm=NHNL_CONFIRM, lookback=NHNL_LOOKBACK, n_constituents=0)
    # ---- QQQ swing filter (separate from the composite score) ----
    ef, em, es = ema(qqq, SWING_FAST), ema(qqq, SWING_MID), ema(qqq, SWING_SLOW)
    c0, c1, c2 = (qqq > em), (ef > em), (em > es)   # plain close vs 20 EMA (no buffer)
    has_vix = "^VIX" in P
    vx = P["^VIX"] if has_vix else None  # aligned to QQQ/SPY dates, last value carried forward (max 5 days)
    if has_vix:
        vf, vm, vs = ema(vx, SWING_VIX_FAST), ema(vx, SWING_VIX_MID), ema(vx, SWING_VIX_SLOW)
        vix_stack = (vf > vm) & (vm > vs)      # rising-volatility stack = FAIL
        c3 = ~vix_stack
    else: c3 = None
    nconds = 4 if has_vix else 3
    npass = c0.astype(int) + c1.astype(int) + c2.astype(int) + (c3.astype(int) if has_vix else 0)
    lab = lambda n: "SWING OK" if n == nconds else ("NO SWINGS" if n == 0 else "CAUTION")
    raw_state = npass.map(lab)
    conf = confirm_state(raw_state, CONFIRM_DAYS).iloc[SWING_SETTLE:]   # confirmed (displayed) state
    raw_state = raw_state.iloc[SWING_SETTLE:]
    runlen = 1
    for i in range(len(conf) - 2, -1, -1):
        if conf.iloc[i] == conf.iloc[-1]: runlen += 1
        else: break
    flip_date = conf.index[-runlen]
    prev_state = conf.iloc[-runlen - 1] if len(conf) > runlen else None
    pending = 0
    if raw_state.iloc[-1] != conf.iloc[-1]:
        while pending < len(raw_state) and raw_state.iloc[-1 - pending] == raw_state.iloc[-1]: pending += 1
    def cond(a, b, la, lb):
        va, vb = float(a.iloc[last]), float(b.iloc[last])
        return dict(a=la, b=lb, va=va, vb=vb, gap=(va / vb - 1) * 100, ok=bool(va > vb))
    d0 = cond(qqq, em, "Close", SWING_MID)
    swing = dict(fast=SWING_FAST, mid=SWING_MID, slow=SWING_SLOW, close=float(qqq.iloc[last]),
                 c0=d0, c1=cond(ef, em, SWING_FAST, SWING_MID), c2=cond(em, es, SWING_MID, SWING_SLOW),
                 c3=(dict(vix=float(vx.iloc[last]), e10=float(vf.iloc[last]), e20=float(vm.iloc[last]), e50=float(vs.iloc[last]), ok=bool(c3.iloc[last]),
                          fast=SWING_VIX_FAST, mid=SWING_VIX_MID, slow=SWING_VIX_SLOW, asof=meta["^VIX"]["last"]) if has_vix and not pd.isna(vx.iloc[last]) else None),
                 nconds=nconds, npass=int(npass.iloc[last]), state=conf.iloc[-1], raw_state=raw_state.iloc[-1], pending=pending, confirm=CONFIRM_DAYS,
                 days=runlen, since=flip_date.strftime("%Y-%m-%d"), prev=prev_state,
                 trading_days_note="Trading days in the current confirmed state, counting the as-of day.")
    if swing["c3"] is None and has_vix: swing["nconds"] = 3
    if not has_vix: gaps.append("VIX unavailable: QQQ swing filter uses 3 conditions only.")
    chart["ema10"] = ser(ef.iloc[sl], 2); chart["ema50"] = ser(es.iloc[sl], 2)
    # regime history stats
    rs = reg.iloc[sl].dropna()
    dist = rs.value_counts(normalize=True).mul(100).round(1).to_dict()
    run = 1
    for i in range(len(rs) - 2, -1, -1):
        if rs.iloc[i] == rs.iloc[-1]: run += 1
        else: break
    first_valid = score.dropna().index[0]
    data = dict(
        generated=dt.datetime.now(ZoneInfo("America/Chicago")).strftime("%a %b %d, %Y %I:%M %p %Z").replace(" 0", " "), asof=asof.strftime("%Y-%m-%d"),
        asof_pretty=asof.strftime("%A, %B %d, %Y").replace(" 0", " "),
        verdict=dict(score=round(cur_score, 1), raw=round(cur_raw, 1), regime=cname, risk=crisk, color=ccol,
                     prev5=nz(round(float(score.iloc[-6]), 1)) if len(score) > 6 else None,
                     prev20=nz(round(float(score.iloc[-21]), 1)) if len(score) > 21 else None,
                     days_in_regime=run, dist=dist, histStart=chart["dates"][0] if chart["dates"][0] > first_valid.strftime("%Y-%m-%d") else first_valid.strftime("%Y-%m-%d")),
        bands=[dict(min=b[0] if b[0] > -1e8 else -100, name=b[1], risk=b[2], color=b[3]) for b in BANDS],
        groups=list(groups.values()), components=comp_out, excluded=excluded,
        swing=swing, trend=trend_rows, tiles=tiles, vol=vix_tile, sectors=sec, chart=chart, nhnl=nhnl,
        gaps=gaps, meta={k: v for k, v in meta.items()},
        weights_total=int(sum(c["weight"] for c in comps)),
    )
    html = open(TEMPLATE, encoding="utf-8").read()
    html = html.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":"), allow_nan=False))
    out = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else OUT
    open(out, "w", encoding="utf-8").write(html)
    print(f"Wrote {out}  ({os.path.getsize(out)/1024:.0f} KB)")
    print(f"As of {data['asof']}: score {cur_score:+.1f} (raw {cur_raw:+.1f}) -> {cname} / {crisk}")
    for g in groups.values(): print(f"  {g['name']:<14}{g['points']:+6.1f} / {g['maxpoints']:.1f}")
    for c in comp_out: print(f"  {c['id']:<10}{c['label']:<42} val={c['value'] if c['value'] is None else round(c['value'],3)!s:<9} sig={c['signal']} pts={c['points']}")
    print("SWING:", json.dumps(swing))
    for g in gaps: print("GAP:", g)


if __name__ == "__main__":
    main()
