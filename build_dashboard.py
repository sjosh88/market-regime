#!/usr/bin/env python3
"""Regenerate the market regime dashboard HTML with fresh data.

Usage:  python3 build_dashboard.py
Needs:  pip install yfinance pandas numpy xlrd
Reads dashboard_template.html (same folder), writes index.html (or the path given as first argument).
Price series come from Yahoo Finance via yfinance. NYMO uses NYSE advances and declines
from the McClellan Financial Publications daily oscillator file (WSJ/Barron's issue counts).
Nothing is invented: any series that cannot be fetched is listed under "Data gaps" on the dashboard.
"""
import io, json, os, re, sys, time, datetime as dt, urllib.request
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
SWING_VIX_FAST, SWING_VIX_MID, SWING_VIX_SLOW = 10, 20, 50  # VIX EMAs shown on the card for reference only; they do not affect pass/fail
VIX_CLOSE_MAX = 20  # condition 5 PASSES when the VIX daily close is strictly below this (raised from 18 on Dec 14, 2026)
CONFIRM_DAYS = 3         # displayed swing state changes only after the raw state holds the new value this many closes in a row
SWING_SETTLE = 150       # bars skipped at the start of history so the slow EMA is warmed up

# ticker -> (label, fallbacks)
UNIVERSE = {
    "SPY": ("S&P 500 ETF", []), "QQQ": ("Nasdaq-100 ETF", []),
    "^VIX": ("VIX", []),
    "XLY": ("Consumer Discretionary", []), "XLP": ("Consumer Staples", []),
    "^TNX": ("10Y Yield", []),
    "DX-Y.NYB": ("US Dollar Index", ["UUP"]),
    "GC=F": ("Gold", ["GLD"]), "CL=F": ("WTI Crude", ["USO"]), "BTC-USD": ("Bitcoin", []),
    "XLK": ("Technology", []), "XLF": ("Financials", []), "XLV": ("Health Care", []),
    "XLE": ("Energy", []), "XLI": ("Industrials", []), "XLB": ("Materials", []),
    "XLU": ("Utilities", []), "XLRE": ("Real Estate", []), "XLC": ("Communication Services", []),
}
SECTORS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLRE", "XLC"]


def fetch_one(tk, tries=5):
    err = None
    for i in range(tries):
        try:
            df = yf.Ticker(tk).history(period=PERIOD, interval="1d", auto_adjust=True)
            s = df["Close"].dropna()
            if len(s) > 250:
                s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
                return s[~s.index.duplicated(keep="last")]
        except Exception as e:  # noqa
            err = e
        time.sleep(3)
    if err:
        print(f"fetch_one({tk}) failed after {tries} tries: {err}")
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
            gaps.append(f"{tk} ({label}) could not be fetched; related readings are omitted.")
            meta[tk] = {"label": label, "ok": False}
            continue
        series[tk] = s
        meta[tk] = {"label": label, "ok": True, "used": used, "last": s.index[-1].strftime("%Y-%m-%d"),
                    "lastValue": float(s.iloc[-1])}
    return series, meta, gaps


def ema(s, n): return s.ewm(span=n, adjust=False).mean()
def sma(s, n): return s.rolling(n).mean()


def fetch_ohlc_atr(tk, n=14, close=None):
    """14-day Wilder ATR as a percent of close. `close` can fill a missing last print."""
    df = yf.Ticker(tk).history(period=PERIOD, interval="1d", auto_adjust=True)
    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    df = df[~df.index.duplicated(keep="last")]
    if df["Close"].isna().any() or df["High"].isna().any():
        raw = yf.Ticker(tk).history(period=PERIOD, interval="1d", auto_adjust=False)
        raw.index = pd.to_datetime(raw.index).tz_localize(None).normalize()
        raw = raw[~raw.index.duplicated(keep="last")]
        for col in ("Open", "High", "Low", "Close"):
            if col in raw.columns:
                df[col] = df[col].fillna(raw[col]) if col in df.columns else raw[col]
        if "Adj Close" in raw.columns:
            df["Close"] = df["Close"].fillna(raw["Adj Close"])
    if close is not None:
        c = close.copy()
        c.index = pd.to_datetime(c.index).tz_localize(None).normalize() if getattr(c.index, "tz", None) else pd.to_datetime(c.index).normalize()
        df["Close"] = df["Close"].fillna(c.reindex(df.index))
    df = df.dropna(subset=["High", "Low", "Close"])
    pc = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / n, adjust=False).mean()  # Wilder
    return (atr / df["Close"] * 100).dropna(), atr


def pct(a, b): return (a / b - 1) * 100


def nz(v):
    if v is None: return None
    try:
        if isinstance(v, (float, np.floating)) and (np.isnan(v) or np.isinf(v)): return None
    except Exception: pass
    return float(v) if isinstance(v, (float, np.floating, int, np.integer)) else v


def ser(s, nd=4):
    return [None if (pd.isna(v)) else round(float(v), nd) for v in s]


# Nasdaq-listed net new 52-week highs/lows (for the INDEX NEW HIGHS/LOW REGIME chart).
# Official HIGQ/LOWQ history is not on a free API. Finviz has today's Nasdaq count only.
# We count new 52-week highs minus new 52-week lows across Nasdaq-listed common stocks
# (nasdaqtrader.com nasdaqlisted.txt, excluding ETFs, test issues, warrants, units,
# preferreds, rights, notes and closed-end funds), using Yahoo Finance daily highs and lows.
# Daily totals are cached in data/nhnl_nasdaq.csv so weekday refreshes can append new days.
NHNL_LOOKBACK = 252
NHNL_CONFIRM = 3
NHNL_CHUNK = 250
NHNL_CACHE = os.path.join(HERE, "data", "nhnl_nasdaq.csv")
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
# MMFD / MMTW / MMFI: % of US listed common stocks above their 5 / 20 / 50-day SMAs.
# These TradingView / MarketMinds / Barchart tickers are broad-market, not S&P 500
# (the S&P 500 versions are S5FD / S5TW / S5FI).
MM_CACHE = os.path.join(HERE, "data", "mm_breadth.csv")
MM_FAST, MM_MID, MM_SLOW = 5, 20, 50
MM_MIN_HIST = 126   # ~6 months of trading days, per Barchart $BCMM rules
MM_MIN_PRICE = 2.0
MM_CHUNK = 250
# NYSE McClellan Oscillator (ratio-adjusted NYMO): official NYSE advances/declines.
NYMO_CACHE = os.path.join(HERE, "data", "nymo_ad.csv")
NYMO_XLS_URL = "https://www.mcoscillator.com/data/osc_data/OSC-DATA.xls"
NYMO_EMA_FAST, NYMO_EMA_SLOW = 19, 39
NYMO_ALPHA_FAST, NYMO_ALPHA_SLOW = 0.10, 0.05
UA = "Mozilla/5.0 (compatible; market-regime-dashboard/1.0; +https://sjosh88.github.io/market-regime/)"


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/plain,text/html,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_nasdaq_common():
    """Nasdaq-listed common stocks from the official symbol directory."""
    text = http_get(NASDAQ_LISTED_URL)
    rows = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("File Creation") and not ln.startswith("Symbol|")]
    recs = []
    for ln in rows:
        parts = ln.split("|")
        if len(parts) < 8:
            continue
        recs.append(dict(Symbol=parts[0].strip(), Name=parts[1], Market=parts[2],
                         Test=parts[3], ETF=parts[6], NextShares=parts[7] if len(parts) > 7 else "N"))
    df = pd.DataFrame(recs)
    if df.empty:
        raise RuntimeError("nasdaqlisted.txt parsed empty")
    name = df["Name"].fillna("")
    pat = lambda p: name.str.contains(p, case=False, regex=True)
    excl = (
        (df["ETF"] == "Y") | (df["Test"] == "Y") | (df["NextShares"] == "Y") |
        pat(r"\bwarrant") | pat(r"\bunits?\b") | pat(r"preferr") | pat(r"\brights?\b") |
        pat(r"\bnotes?\b|senior note|convertible note") | pat(r"debenture") |
        pat(r"closed[- ]end fund") | pat(r"\betf\b|\betn\b")
    )
    kept = df.loc[~excl, "Symbol"].astype(str).str.replace(".", "-", regex=False).str.strip()
    kept = [s for s in kept if s and s.isalnum() or (s and all(ch.isalnum() or ch == "-" for ch in s))]
    kept = list(dict.fromkeys(kept))
    src = (f"nasdaqtrader.com nasdaqlisted.txt ({len(kept)} common stocks; "
           "ETFs, test issues, warrants, units, preferreds, rights, notes and CEFs excluded)")
    return kept, src


def nhnl_regime(net, n=NHNL_CONFIRM):
    """BULL on the nth+ consecutive day of net>0, BEAR on the nth+ consecutive day of net<0.
    Otherwise unshaded. No carry-forward: the shade ends the first day the sign flips or net is 0.
    """
    out = []
    vals = list(net)
    for i, v in enumerate(vals):
        cur = None
        if i >= n - 1:
            window = vals[i - n + 1:i + 1]
            if all(pd.notna(x) and x > 0 for x in window):
                cur = "BULL"
            elif all(pd.notna(x) and x < 0 for x in window):
                cur = "BEAR"
        out.append(cur)
    return pd.Series(out, index=net.index, dtype=object)


def nhnl_status(net, last_i, n=NHNL_CONFIRM):
    """Current readout, e.g. 'BEAR, day 5 of streak' or 'No signal, 1 day net highs'."""
    if last_i is None or pd.isna(net[last_i]):
        return dict(current=None, days=0, since=None, readout="No signal")
    v = float(net[last_i])
    if v > 0:
        sign, word = 1, "net highs"
    elif v < 0:
        sign, word = -1, "net lows"
    else:
        return dict(current=None, days=0, since=last_i.strftime("%Y-%m-%d"), readout="No signal, net is 0")
    loc = net.index.get_loc(last_i)
    days, start_i = 0, loc
    for i in range(loc, -1, -1):
        x = net.iloc[i]
        if pd.isna(x) or (sign == 1 and not x > 0) or (sign == -1 and not x < 0):
            break
        days += 1
        start_i = i
    since = net.index[start_i].strftime("%Y-%m-%d")
    if days >= n:
        current = "BULL" if sign == 1 else "BEAR"
        readout = f"{current}, day {days} of streak"
    else:
        current = None
        unit = "day" if days == 1 else "days"
        readout = f"No signal, {days} {unit} {word}"
    return dict(current=current, days=days, since=since, readout=readout)


def _take_ohlc(data, field):
    if data is None or data.empty:
        return None
    if isinstance(data.columns, pd.MultiIndex) and field in data.columns.get_level_values(0):
        d = data[field].copy()
    elif field in data.columns:
        d = data[[field]].copy()
    else:
        return None
    d.columns = [str(c) for c in d.columns]
    d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
    return d[~d.index.duplicated(keep="last")]


def download_nasdaq_prices(tickers, start, end=None):
    """Batch-download daily highs and lows. Returns (high_df, low_df, n_ok, elapsed_sec)."""
    highs, lows = [], []
    t0 = time.time()
    for i in range(0, len(tickers), NHNL_CHUNK):
        ch = tickers[i:i + NHNL_CHUNK]
        data = None
        for attempt in range(2):
            try:
                data = yf.download(ch, start=start, end=end, interval="1d", auto_adjust=True,
                                   group_by="column", threads=True, progress=False, timeout=60)
                break
            except Exception as e:
                print(f"NHNL chunk {i // NHNL_CHUNK + 1} attempt {attempt + 1} failed: {e}")
                time.sleep(2)
        h, l = _take_ohlc(data, "High"), _take_ohlc(data, "Low")
        if h is not None:
            highs.append(h)
        if l is not None:
            lows.append(l)
        time.sleep(0.3)
    if not highs or not lows:
        return None, None, 0, time.time() - t0
    high = pd.concat(highs, axis=1)
    low = pd.concat(lows, axis=1)
    high, low = high.loc[:, ~high.columns.duplicated()], low.loc[:, ~low.columns.duplicated()]
    n_ok = int((high.notna().sum() > 30).sum())
    return high, low, n_ok, time.time() - t0


def counts_from_prices(high, low):
    ok = [c for c in high.columns if high[c].notna().sum() > NHNL_LOOKBACK]
    if len(ok) < 200:
        return None, None, None, len(ok)
    h, l = high[ok], low.reindex(columns=ok)
    rh = h.rolling(NHNL_LOOKBACK, min_periods=NHNL_LOOKBACK).max()
    rl = l.rolling(NHNL_LOOKBACK, min_periods=NHNL_LOOKBACK).min()
    nh = ((h >= rh) & rh.notna()).sum(axis=1).astype(float)
    nl = ((l <= rl) & rl.notna()).sum(axis=1).astype(float)
    return nh, nl, nh - nl, len(ok)


def load_nhnl_cache():
    if not os.path.exists(NHNL_CACHE):
        return None
    try:
        df = pd.read_csv(NHNL_CACHE, parse_dates=["date"])
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
        df = df.dropna(subset=["date", "highs", "lows"]).drop_duplicates("date").sort_values("date")
        return df if len(df) >= 20 else None
    except Exception:
        return None


def save_nhnl_cache(nh, nl, n_universe):
    os.makedirs(os.path.dirname(NHNL_CACHE), exist_ok=True)
    valid = nh.dropna()
    df = pd.DataFrame({
        "date": valid.index.strftime("%Y-%m-%d"),
        "highs": valid.astype(int).values,
        "lows": nl.reindex(valid.index).astype(int).values,
        "net": (valid - nl.reindex(valid.index)).astype(int).values,
        "n_universe": int(n_universe),
    })
    df.to_csv(NHNL_CACHE, index=False)
    print(f"NHNL cache wrote {len(df)} days to {NHNL_CACHE}")


def series_from_cache(cache, idx):
    s = cache.set_index("date")
    nh = s["highs"].reindex(idx).astype(float)
    nl = s["lows"].reindex(idx).astype(float)
    return nh, nl, nh - nl, int(s["n_universe"].iloc[-1]) if "n_universe" in s else None


def compute_nhnl(idx, gaps):
    """Nasdaq-listed common-stock net new 52-week highs/lows, aligned to `idx`."""
    source_base = "Nasdaq-listed common stocks, 52-week highs minus 52-week lows, computed from Yahoo Finance daily highs and lows (not the official HIGQ/LOWQ feed)."
    cache = load_nhnl_cache()
    try:
        tickers, list_src = fetch_nasdaq_common()
    except Exception as e:
        if cache is not None:
            gaps.append(f"Nasdaq symbol directory could not be fetched ({e}); using cached highs/lows history.")
            tickers, list_src = [], f"(symbol list failed; cache used)"
        else:
            gaps.append(f"Nasdaq symbol directory could not be fetched ({e}). Chart shading is omitted.")
            return dict(ok=False, source=source_base, error=str(e))
    asof = pd.Timestamp(idx[-1]).normalize()
    last_cached = pd.Timestamp(cache["date"].max()).normalize() if cache is not None else None

    nh = nl = net = None
    n_ok = 0
    mode = "cache"
    elapsed = 0.0
    if cache is not None and (last_cached >= asof or not tickers):
        if last_cached < asof:
            gaps.append(f"Nasdaq highs/lows cache ends {last_cached.date()}; could not refresh to {asof.date()}.")
        nh, nl, net, n_ok = series_from_cache(cache, idx)
        print(f"NHNL: using cache through {last_cached.date()} ({len(cache)} days, n={n_ok})")
    else:
        # Incremental if the cache is only a few sessions behind; otherwise a full rebuild.
        incremental = cache is not None and last_cached is not None and (asof - last_cached).days <= 14
        if incremental:
            start = (last_cached - pd.Timedelta(days=400)).strftime("%Y-%m-%d")
            mode = "incremental"
        else:
            start = (asof - pd.Timedelta(days=int(365 * 3.2))).strftime("%Y-%m-%d")
            mode = "full"
        print(f"NHNL: {mode} download of {len(tickers)} tickers from {start} ...")
        try:
            high, low, n_dl, elapsed = download_nasdaq_prices(tickers, start)
        except Exception as e:
            print(f"NHNL: download raised {e}")
            high, low, n_dl, elapsed = None, None, 0, 0.0
            gaps.append(f"Nasdaq net highs/lows download error ({e}).")
        if high is None:
            if cache is not None:
                gaps.append("Nasdaq net highs/lows price download failed; using cached history (may be stale).")
                nh, nl, net, n_ok = series_from_cache(cache, idx)
                mode = "cache-fallback"
            else:
                gaps.append("Nasdaq net highs/lows could not be computed (price download failed). Chart shading is omitted.")
                return dict(ok=False, source=source_base + " " + list_src)
        else:
            cnh, cnl, cnet, n_ok = counts_from_prices(high, low)
            if cnh is None or n_ok < 200:
                if cache is not None:
                    gaps.append(f"Nasdaq net highs/lows: only {n_ok} names had enough history; using cached history.")
                    nh, nl, net, n_ok = series_from_cache(cache, idx)
                    mode = "cache-fallback"
                    cnh = None  # skip the save/merge path
                else:
                    gaps.append(f"Nasdaq net highs/lows: only {n_ok} names had enough history. Chart shading is omitted.")
                    return dict(ok=False, source=source_base + " " + list_src, n=n_ok)
            if cnh is not None:
                if incremental and cache is not None:
                    old_nh, old_nl, old_net, old_n = series_from_cache(cache, cnh.index.union(idx))
                    # Keep cached values through last_cached; overwrite/append computed days after that.
                    new_days = cnh.index[cnh.index > last_cached]
                    nh = old_nh.copy(); nl = old_nl.copy()
                    nh.loc[new_days] = cnh.loc[new_days]
                    nl.loc[new_days] = cnl.loc[new_days]
                    n_ok = n_ok or old_n
                else:
                    nh, nl = cnh, cnl
                nh, nl = nh.reindex(idx), nl.reindex(idx)
                net = nh - nl
                save_nhnl_cache(nh, nl, n_ok)
        print(f"NHNL: {mode} done in {elapsed:.0f}s, universe={n_ok}")

    if net is None:
        net = nh - nl
    regime = nhnl_regime(net, NHNL_CONFIRM)
    last_i = net.last_valid_index()
    st = nhnl_status(net, last_i, NHNL_CONFIRM)
    source = source_base + " " + list_src + f" Used {n_ok} names with a 52-week history."
    return dict(
        ok=True, source=source, list_src=list_src, n_constituents=int(n_ok or 0),
        lookback=NHNL_LOOKBACK, confirm=NHNL_CONFIRM,
        nh=nh, nl=nl, net=net, regime=regime,
        current=st["current"], days=st["days"], since=st["since"], readout=st["readout"],
        today_highs=int(nh[last_i]) if last_i is not None and pd.notna(nh[last_i]) else None,
        today_lows=int(nl[last_i]) if last_i is not None and pd.notna(nl[last_i]) else None,
        today_net=int(net[last_i]) if last_i is not None and pd.notna(net[last_i]) else None,
    )


def http_get_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.ms-excel,application/octet-stream,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def ema_sma_seed(values, n, alpha):
    """StockCharts-style EMA: first value is the SMA of the first n observations, then recurse."""
    x = np.asarray(values, dtype=float)
    out = np.full(len(x), np.nan)
    if len(x) < n or np.isnan(x[:n]).any():
        return out
    out[n - 1] = np.mean(x[:n])
    for i in range(n, len(x)):
        if np.isnan(x[i]) or np.isnan(out[i - 1]):
            out[i] = np.nan
        else:
            out[i] = (x[i] - out[i - 1]) * alpha + out[i - 1]
    return out


def parse_mcclellan_xls(blob):
    """Parse the public McClellan OSC-DATA.xls sheet of daily NYSE advances and declines."""
    df = pd.read_excel(io.BytesIO(blob), sheet_name="A", header=None, engine="xlrd")
    recs = []
    for _, row in df.iterrows():
        date = pd.to_datetime(row.iloc[0], errors="coerce")
        adv = pd.to_numeric(row.iloc[1], errors="coerce")
        dec = pd.to_numeric(row.iloc[2], errors="coerce")
        if pd.isna(date) or pd.isna(adv) or pd.isna(dec):
            continue
        if adv < 0 or dec < 0 or (adv + dec) <= 0:
            continue
        recs.append(dict(date=pd.Timestamp(date).normalize(), adv=int(adv), dec=int(dec)))
    if len(recs) < 40:
        raise RuntimeError(f"McClellan oscillator file parsed only {len(recs)} days")
    out = pd.DataFrame(recs).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    return out


def load_nymo_cache():
    if not os.path.exists(NYMO_CACHE):
        return None
    try:
        df = pd.read_csv(NYMO_CACHE, parse_dates=["date"])
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
        df = df.dropna(subset=["date", "adv", "dec"]).drop_duplicates("date").sort_values("date")
        return df if len(df) >= 40 else None
    except Exception:
        return None


def save_nymo_cache(df):
    os.makedirs(os.path.dirname(NYMO_CACHE), exist_ok=True)
    out = df[["date", "adv", "dec"]].copy()
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    out.to_csv(NYMO_CACHE, index=False)
    print(f"NYMO cache wrote {len(out)} days to {NYMO_CACHE}")


def nymo_from_ad(ad):
    """Ratio-adjusted NYMO = EMA19(RANA) - EMA39(RANA), RANA = 1000 * (adv-dec)/(adv+dec)."""
    d = ad.copy().sort_values("date")
    tot = d["adv"] + d["dec"]
    d["rana"] = 1000.0 * (d["adv"] - d["dec"]) / tot
    d["ema19"] = ema_sma_seed(d["rana"].values, NYMO_EMA_FAST, NYMO_ALPHA_FAST)
    d["ema39"] = ema_sma_seed(d["rana"].values, NYMO_EMA_SLOW, NYMO_ALPHA_SLOW)
    d["nymo"] = d["ema19"] - d["ema39"]
    return d


def yahoo_symbol(sym):
    s = str(sym).strip().replace(".", "-")
    return s if s and all(ch.isalnum() or ch == "-" for ch in s) else None


def is_non_common_name(name):
    name = name or ""
    pat = re.compile(
        r"warrant|\bunits?\b|preferr|\brights?\b|\bnotes?\b|senior note|"
        r"convertible note|debenture|closed[- ]end fund|\betf\b|\betn\b|"
        r"unit investment|nextshares|test share",
        re.I,
    )
    return bool(pat.search(name))


def fetch_nyse_common():
    """NYSE, NYSE American and NYSE Arca common stocks from otherlisted.txt."""
    text = http_get(OTHER_LISTED_URL)
    recs = []
    for ln in text.splitlines():
        if not ln.strip() or ln.startswith("File Creation") or ln.startswith("ACT Symbol"):
            continue
        parts = ln.split("|")
        if len(parts) < 7:
            continue
        recs.append(dict(Symbol=parts[0].strip(), Name=parts[1], Ex=parts[2],
                         ETF=parts[4], Test=parts[6]))
    df = pd.DataFrame(recs)
    if df.empty:
        raise RuntimeError("otherlisted.txt parsed empty")
    keep = df["Ex"].isin(["N", "A", "P"])
    excl = (df["ETF"] == "Y") | (df["Test"] == "Y") | df["Name"].map(is_non_common_name)
    kept = [yahoo_symbol(s) for s in df.loc[keep & ~excl, "Symbol"]]
    kept = list(dict.fromkeys(s for s in kept if s))
    src = (f"nasdaqtrader.com otherlisted.txt ({len(kept)} NYSE, NYSE American and NYSE Arca common stocks; "
           "ETFs, test issues, warrants, units, preferreds, rights, notes and CEFs excluded)")
    return kept, src


def fetch_us_common():
    """Nasdaq + NYSE-family common stocks used for MMFD / MMTW / MMFI."""
    nasdaq, nsrc = fetch_nasdaq_common()
    nyse, ysrc = fetch_nyse_common()
    tickers = list(dict.fromkeys(nasdaq + nyse))
    src = (f"{nsrc} {ysrc} Combined {len(tickers)} unique common stocks. "
           "A name is counted on a day if it has at least 126 trading days of history, "
           "a close above $2, and a defined moving average.")
    return tickers, src


def download_closes(tickers, start, end=None, label="MM"):
    """Batch-download daily closes. Returns (close_df, n_ok, elapsed_sec)."""
    frames = []
    t0 = time.time()
    nchunk = max(1, (len(tickers) - 1) // MM_CHUNK + 1)
    for i in range(0, len(tickers), MM_CHUNK):
        ch = tickers[i:i + MM_CHUNK]
        data = None
        for attempt in range(2):
            try:
                data = yf.download(ch, start=start, end=end, interval="1d", auto_adjust=False,
                                   group_by="column", threads=True, progress=False, timeout=90)
                break
            except Exception as e:
                print(f"{label} chunk {i // MM_CHUNK + 1}/{nchunk} attempt {attempt + 1} failed: {e}")
                time.sleep(2)
        c = _take_ohlc(data, "Close")
        if c is not None:
            frames.append(c)
        print(f"{label} chunk {i // MM_CHUNK + 1}/{nchunk} cols={0 if c is None else c.shape[1]} "
              f"elapsed={time.time() - t0:.0f}s")
        time.sleep(0.25)
    if not frames:
        return None, 0, time.time() - t0
    px = pd.concat(frames, axis=1)
    px = px.loc[:, ~px.columns.duplicated()]
    n_ok = int((px.notna().sum() > 30).sum())
    return px, n_ok, time.time() - t0


def mm_from_closes(px, min_hist=MM_MIN_HIST, min_price=MM_MIN_PRICE):
    """Daily % of names with close > 5/20/50-day SMA, among those with history and price > $2."""
    hist = px.notna().rolling(min_hist, min_periods=min_hist).sum()
    out = {}
    n_ref = None
    for key, window in (("mmfd", MM_FAST), ("mmtw", MM_MID), ("mmfi", MM_SLOW)):
        sma = px.rolling(window, min_periods=window).mean()
        ok = px.notna() & sma.notna() & (hist >= min_hist) & (px > min_price)
        above = (px > sma) & ok
        n = ok.sum(axis=1)
        pct = pd.Series(np.where(n > 0, above.sum(axis=1) / n * 100, np.nan), index=px.index)
        out[key] = pct
        n_ref = n if n_ref is None else n
    df = pd.DataFrame({"mmfd": out["mmfd"], "mmtw": out["mmtw"], "mmfi": out["mmfi"], "n": n_ref})
    df = df.dropna(subset=["mmfd", "mmtw", "mmfi"])
    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df


def load_mm_cache():
    if not os.path.exists(MM_CACHE):
        return None
    try:
        df = pd.read_csv(MM_CACHE, parse_dates=["date"])
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
        df = df.dropna(subset=["date", "mmfd", "mmtw", "mmfi"]).drop_duplicates("date").sort_values("date")
        return df.set_index("date") if len(df) >= 20 else None
    except Exception:
        return None


def save_mm_cache(df):
    os.makedirs(os.path.dirname(MM_CACHE), exist_ok=True)
    out = df.reset_index().rename(columns={df.index.name or "index": "date"})
    if "date" not in out.columns:
        out = df.copy()
        out.index.name = "date"
        out = out.reset_index()
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    cols = [c for c in ("date", "mmfd", "mmtw", "mmfi", "n") if c in out.columns]
    out[cols].to_csv(MM_CACHE, index=False, float_format="%.4f")
    print(f"MM cache wrote {len(out)} days to {MM_CACHE}")


def compute_mm_breadth(idx, gaps):
    """Percent of US listed common stocks above their 5, 20 and 50-day SMAs (MMFD, MMTW, MMFI)."""
    source = ("Percent of Nasdaq, NYSE and NYSE American common stocks above their 5-day (MMFD), "
              "20-day (MMTW) and 50-day (MMFI) simple moving averages. Close must be strictly above "
              "the SMA. Universe and $2 / 6-month history screens follow the Barchart Market Momentum "
              "($BCMM) rules used by the MarketMinds / TradingView tickers. These are not the S&P 500 "
              "series (S5FD, S5TW, S5FI). Prices from Yahoo Finance via yfinance (split-adjusted closes).")
    cache = load_mm_cache()
    asof = pd.Timestamp(idx[-1]).normalize()
    last_cached = pd.Timestamp(cache.index.max()).normalize() if cache is not None and len(cache) else None
    series = None
    mode = "cache"
    elapsed = 0.0
    n_ok = int(cache["n"].iloc[-1]) if cache is not None and "n" in cache.columns and len(cache) else 0
    list_src = ""
    if cache is not None and last_cached >= asof:
        series = cache[cache.index <= asof]
        print(f"MM: using cache through {last_cached.date()} ({len(cache)} days, n={n_ok})")
    else:
        try:
            tickers, list_src = fetch_us_common()
        except Exception as e:
            if cache is not None:
                gaps.append(f"US symbol directories could not be fetched ({e}); using cached MMFD/MMTW/MMFI history.")
                tickers, list_src = [], f"(symbol list failed; cache used)"
            else:
                gaps.append(f"US symbol directories could not be fetched ({e}). MMFD/MMTW/MMFI omitted.")
                return dict(ok=False, source=source, error=str(e))
        if not tickers and cache is not None:
            series = cache[cache.index <= asof]
            mode = "cache-fallback"
        else:
            incremental = cache is not None and last_cached is not None and (asof - last_cached).days <= 21
            if incremental:
                start = (asof - pd.Timedelta(days=400)).strftime("%Y-%m-%d")
                mode = "incremental"
            else:
                start = (asof - pd.Timedelta(days=800)).strftime("%Y-%m-%d")
                mode = "full"
            print(f"MM: {mode} download of {len(tickers)} tickers from {start} ...")
            try:
                px, n_dl, elapsed = download_closes(tickers, start, end=(asof + pd.Timedelta(days=1)).strftime("%Y-%m-%d"))
            except Exception as e:
                print(f"MM: download raised {e}")
                px, n_dl, elapsed = None, 0, 0.0
                gaps.append(f"MMFD/MMTW/MMFI price download error ({e}).")
            if px is None:
                if cache is not None:
                    gaps.append("MMFD/MMTW/MMFI price download failed; using cached history (may be stale).")
                    series = cache[cache.index <= asof]
                    mode = "cache-fallback"
                else:
                    gaps.append("MMFD/MMTW/MMFI could not be computed (price download failed).")
                    return dict(ok=False, source=source + " " + list_src)
            else:
                px = px[px.index <= asof]
                computed = mm_from_closes(px)
                n_ok = int(computed["n"].iloc[-1]) if len(computed) else n_dl
                if incremental and cache is not None:
                    # Keep cached history before the computed window; overwrite the overlap and append new days.
                    keep = cache[cache.index < computed.index.min()]
                    series = pd.concat([keep, computed])
                    series = series[~series.index.duplicated(keep="last")].sort_index()
                else:
                    if cache is not None and len(computed):
                        keep = cache[cache.index < computed.index.min()]
                        series = pd.concat([keep, computed])
                        series = series[~series.index.duplicated(keep="last")].sort_index()
                    else:
                        series = computed
                series = series[series.index <= asof]
                save_mm_cache(series)
        print(f"MM: {mode} done in {elapsed:.0f}s, last n={n_ok}")

    if series is None or series.empty:
        gaps.append("MMFD/MMTW/MMFI has no usable history.")
        return dict(ok=False, source=source)
    last = series.iloc[-1]
    last_date = pd.Timestamp(series.index[-1]).normalize()
    if last_date < asof:
        gaps.append(f"MMFD/MMTW/MMFI last date is {last_date.date()}, earlier than the dashboard as-of date {asof.date()}.")
    prev = series.iloc[-2] if len(series) > 1 else None
    def reading(key):
        val = float(last[key])
        rec = dict(value=round(val, 2), prev=None, chg=None, chg_pct=None)
        if prev is not None and pd.notna(prev[key]):
            rec["prev"] = round(float(prev[key]), 2)
            rec["chg"] = round(val - float(prev[key]), 2)
            rec["chg_pct"] = round((val / float(prev[key]) - 1) * 100, 2) if prev[key] else None
        return rec
    print(f"MM: {last_date.date()}  MMFD {float(last['mmfd']):.2f}  MMTW {float(last['mmtw']):.2f}  "
          f"MMFI {float(last['mmfi']):.2f}  n={int(last['n'])}  history {series.index.min().date()} to {last_date.date()} "
          f"({len(series)} days)")
    return dict(
        ok=True, source=source + ((" " + list_src) if list_src else ""),
        dates=[d.strftime("%Y-%m-%d") for d in series.index],
        mmfd=[None if pd.isna(v) else round(float(v), 2) for v in series["mmfd"]],
        mmtw=[None if pd.isna(v) else round(float(v), 2) for v in series["mmtw"]],
        mmfi=[None if pd.isna(v) else round(float(v), 2) for v in series["mmfi"]],
        current=dict(mmfd=reading("mmfd"), mmtw=reading("mmtw"), mmfi=reading("mmfi")),
        asof=last_date.strftime("%Y-%m-%d"),
        n=int(last["n"]),
        first=series.index.min().strftime("%Y-%m-%d"),
        n_days=int(len(series)),
    )


MY_TRADING_FILE = os.path.join(HERE, "data", "my_trading.json")


def load_my_trading(gaps):
    """Percent-only IBKR summary written by my_trading.py. Missing or stale data never breaks the build."""
    if not os.path.exists(MY_TRADING_FILE):
        gaps.append("MY TRADING: no IBKR data yet (data/my_trading.json missing).")
        return dict(ok=False)
    try:
        d = json.load(open(MY_TRADING_FILE))
    except Exception as e:
        gaps.append(f"MY TRADING: cached IBKR data unreadable ({e}).")
        return dict(ok=False)
    try:
        age = (dt.date.today() - dt.date.fromisoformat(d.get("asof"))).days
        if age > 5:
            gaps.append(f"MY TRADING: IBKR data last updated through {d.get('asof')}.")
    except Exception:
        pass
    return d


def compute_nymo(idx, gaps):
    """Build the ratio-adjusted NYSE McClellan Oscillator, with a cached fallback."""
    source = ("Ratio-adjusted NYSE McClellan Oscillator (NYMO): "
              "RANA = 1000 x (advances - declines) / (advances + declines); "
              "NYMO = 19-day EMA of RANA minus 39-day EMA of RANA, with each EMA seeded by a simple average. "
              "NYSE advances and declines from McClellan Financial Publications daily oscillator file "
              "(WSJ/Barron's issue counts).")
    cache = load_nymo_cache()
    fetched = None
    try:
        blob = http_get_bytes(NYMO_XLS_URL, timeout=40)
        fetched = parse_mcclellan_xls(blob)
        print(f"NYMO: fetched {len(fetched)} days through {fetched['date'].max().date()}")
    except Exception as e:
        print(f"NYMO: download/parse failed: {e}")
        gaps.append(f"McClellan NYSE advances/declines file could not be fetched ({e}).")
    if fetched is not None:
        if cache is not None:
            # Keep any older cached days the free file no longer carries.
            older = cache[cache["date"] < fetched["date"].min()]
            if len(older):
                fetched = pd.concat([older[["date", "adv", "dec"]], fetched], ignore_index=True)
                fetched = fetched.drop_duplicates("date").sort_values("date")
        save_nymo_cache(fetched)
        ad = fetched
    elif cache is not None:
        gaps.append("Using cached NYSE advances/declines history for NYMO (may be stale).")
        ad = cache
        print(f"NYMO: using cache through {ad['date'].max().date()} ({len(ad)} days)")
    else:
        gaps.append("NYMO could not be computed (no advances/declines file and no cache).")
        return dict(ok=False, source=source)
    series = nymo_from_ad(ad)
    asof = pd.Timestamp(idx[-1]).normalize()
    series = series[series["date"] <= asof]
    valid = series.dropna(subset=["nymo"])
    if valid.empty:
        gaps.append("NYMO does not yet have enough days to seed the 19-day and 39-day EMAs.")
        return dict(ok=False, source=source)
    last = valid.iloc[-1]
    last_date = pd.Timestamp(last["date"]).normalize()
    if last_date < asof:
        gaps.append(f"NYMO last date is {last_date.date()}, earlier than the dashboard as-of date {asof.date()}.")
    # Chart only the seeded window; earlier days exist only to warm the EMAs.
    series = valid
    print(f"NYMO: {float(last['nymo']):+.2f} on {last_date.date()}  "
          f"adv={int(last['adv'])} dec={int(last['dec'])} rana={float(last['rana']):+.2f}  "
          f"history {valid['date'].min().date()} to {last_date.date()} ({len(valid)} days)")
    return dict(
        ok=True, source=source,
        dates=[d.strftime("%Y-%m-%d") for d in series["date"]],
        rana=[None if pd.isna(v) else round(float(v), 2) for v in series["rana"]],
        nymo=[None if pd.isna(v) else round(float(v), 2) for v in series["nymo"]],
        current=round(float(last["nymo"]), 2),
        asof=last_date.strftime("%Y-%m-%d"),
        adv=int(last["adv"]), dec=int(last["dec"]),
        net=int(last["adv"] - last["dec"]),
        rana_last=round(float(last["rana"]), 2),
        first=valid["date"].min().strftime("%Y-%m-%d"),
        n_days=int(len(valid)),
    )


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


# US equity market calendar. Holidays and early closes match the NYSE schedule.
import functools

def nth_weekday(y, m, wd, n):
    d = dt.date(y, m, 1)
    return d + dt.timedelta(days=(wd - d.weekday()) % 7 + 7 * (n - 1))

def last_weekday(y, m, wd):
    d = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)

def easter(y):
    a = y % 19
    b, c = divmod(y, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(y, month, day + 1)

def holidays(y, federal=False):
    out = {}
    fixed = [(1, 1, "New Year's Day"), (7, 4, 'Independence Day'), (12, 25, 'Christmas Day')]
    if y >= (2021 if federal else 2022):
        fixed.append((6, 19, 'Juneteenth'))
    if federal:
        fixed += [(11, 11, 'Veterans Day')]
    for m, d, name in fixed:
        x = dt.date(y, m, d)
        if x.weekday() == 5:
            if federal or (m, d) != (1, 1):
                out[x - dt.timedelta(days=1)] = name
        elif x.weekday() == 6:
            out[x + dt.timedelta(days=1)] = name
        else:
            out[x] = name
    for m, n, name in [(1, 3, 'Martin Luther King Jr. Day'), (2, 3, "Washington's Birthday"), (9, 1, 'Labor Day')]:
        out[nth_weekday(y, m, 0, n)] = name
    out[last_weekday(y, 5, 0)] = 'Memorial Day'
    out[nth_weekday(y, 11, 3, 4)] = 'Thanksgiving Day'
    if federal:
        out[nth_weekday(y, 10, 0, 2)] = 'Columbus Day'
    else:
        out[easter(y) - dt.timedelta(days=2)] = 'Good Friday'
    return out

def is_trading(d):
    return d.weekday() < 5 and d not in holidays(d.year)

def close_time(d):
    early = d == nth_weekday(d.year, 11, 3, 4) + dt.timedelta(days=1) or (d.month, d.day) == (12, 24) or ((d.month, d.day) == (7, 3) and dt.date(d.year, 7, 4).weekday() in (1, 2, 3, 4))
    return dt.time(12, 0) if early and is_trading(d) else dt.time(15, 0)

def prev_day(d):
    d -= dt.timedelta(days=1)
    while not is_trading(d):
        d -= dt.timedelta(days=1)
    return d

def completed_day(now):
    d = now.date()
    if is_trading(d) and now.time() >= close_time(d):
        return d
    return prev_day(d)

def expected_asof_after_close(now=None):
    """Latest completed US trading session, including on mornings, weekends and holidays."""
    now = now or dt.datetime.now(ZoneInfo("America/Chicago"))
    return completed_day(now.astimezone(ZoneInfo("America/Chicago")))


def session_close(d):
    return dt.datetime.combine(d, close_time(d), ZoneInfo("America/Chicago"))


def read_previous_dashboard():
    try:
        text = open(OUT, encoding="utf-8").read()
        m = re.search(r"const D\s*=\s*", text)
        return json.JSONDecoder().raw_decode(text[m.end():])[0]
    except (OSError, ValueError, AttributeError):
        return {}


def previous_data_final(d):
    """False if the previous dashboard captured a session before that session closed."""
    try:
        day = dt.date.fromisoformat(d["asof"])
        if d.get("fetched_at_ct"):
            fetched = dt.datetime.fromisoformat(d["fetched_at_ct"])
        else:
            s = d["generated"].rsplit(" ", 1)[0]
            fetched = dt.datetime.strptime(s, "%a %b %d, %Y %I:%M %p").replace(tzinfo=ZoneInfo("America/Chicago"))
        return fetched >= session_close(day)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def invalidate_partial_breadth(now):
    prev = read_previous_dashboard()
    if not prev or previous_data_final(prev):
        return
    day = prev.get("asof")
    try:
        d = dt.date.fromisoformat(day)
    except (TypeError, ValueError):
        return
    if now < session_close(d):
        return
    # The previous build saved intraday breadth for this date. Recompute it after the close.
    import csv
    for path in (NHNL_CACHE, MM_CACHE):
        if os.path.exists(path):
            with open(path, encoding="utf-8", newline="") as f:
                rows = f.read().splitlines(keepends=True)
            kept = rows[:1] + [r for r in rows[1:] if r.split(",", 1)[0] < day]
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.writelines(kept)
            print(f"Recomputing intraday breadth cache for {day}: {os.path.basename(path)}")


def fail_stale(details, expected):
    print(f"REFRESH_STATUS=stale expected={expected}")
    print(f"STALE: {details}; expected completed session {expected}. Dashboard was not updated.")
    raise SystemExit(2)


def main():
    # Use the start of the fetch: a fetch that crosses the close may contain intraday prices.
    fetched_at = dt.datetime.now(ZoneInfo("America/Chicago"))
    series, meta, gaps = load()
    expected = expected_asof_after_close()

    def prices_current(ss, exp):
        for tk in ("SPY", "QQQ"):
            v = ss.get(tk)
            if v is None or len(v) == 0 or v.index[-1].date() < exp:
                return False
            # Check the completed session itself as well as the latest bar.
            completed = v[v.index.date == exp]
            if completed.empty:
                return False
            price = float(completed.iloc[-1])
            if not np.isfinite(price) or price <= 0:
                return False
        return True

    for attempt in range(3):
        expected = expected_asof_after_close()
        q_asof = series["QQQ"].index[-1].date() if "QQQ" in series else None
        if prices_current(series, expected) and fetched_at >= session_close(expected):
            break
        print(f"Data incomplete or stale (QQQ asof={q_asof}, expected={expected}); retry {attempt + 1}/3 in 20s")
        time.sleep(20)
        fetched_at = dt.datetime.now(ZoneInfo("America/Chicago"))
        series, meta, gaps = load()
    if "SPY" not in series or "QQQ" not in series:
        sys.exit("FATAL: SPY or QQQ could not be fetched; cannot build.")
    expected = expected_asof_after_close()
    if not prices_current(series, expected):
        details = ", ".join(f"{tk} latest bar={series[tk].index[-1].date()}" for tk in ("QQQ", "SPY"))
        fail_stale(details, expected)
    invalidate_partial_breadth(dt.datetime.now(ZoneInfo("America/Chicago")))
    idx = series["SPY"].index
    # align everything to SPY trading calendar (BTC etc. forward-filled over weekends/holidays)
    P = pd.DataFrame({k: v.reindex(idx.union(v.index)).ffill(limit=5).reindex(idx) for k, v in series.items()})
    asof = idx[-1]
    for tk, m in meta.items():
        if m.get("ok"):
            age = (asof - pd.Timestamp(m["last"])).days
            if age > STALE_DAYS:
                gaps.append(f"{tk} is stale: last data {m['last']}.")
    spy, qqq = P["SPY"], P["QQQ"]
    last = -1

    # ---------------- volatility readings ----------------
    def chg_n(s, n):
        """Percent change versus n trading days ago."""
        if s is None or len(s) <= n:
            return None
        a, b = s.iloc[last], s.iloc[last - n]
        if pd.isna(a) or pd.isna(b) or b == 0:
            return None
        return nz((a / b - 1) * 100)

    atr_qqq = None
    try:
        atr_qqq, _ = fetch_ohlc_atr("QQQ", close=qqq)
        atr_qqq = atr_qqq.reindex(idx)
    except Exception as e:
        gaps.append(f"QQQ ATR% could not be computed ({e}).")

    vix_tile = None
    if "^VIX" in P:
        vx = P["^VIX"]
        vix_tile = dict(
            vix=nz(vx.iloc[last]),
            sparkVix=ser(vx.iloc[-SPARK_DAYS:], 2),
            vix_ret_1d=chg_n(vx, 1),
            vix_ret_1w=chg_n(vx, 5),
            vix_ret_1m=chg_n(vx, 21),
            atrp=nz(atr_qqq.iloc[last]) if atr_qqq is not None else None,
            atr_chg_1w=chg_n(atr_qqq, 5) if atr_qqq is not None else None,
            atr_chg_1m=chg_n(atr_qqq, 21) if atr_qqq is not None else None,
            sparkAtr=ser(atr_qqq.iloc[-SPARK_DAYS:], 3) if atr_qqq is not None else None,
        )

    # ---------------- macro tiles ----------------
    def tile(tk, label, fmt):
        if tk not in P.columns:
            return dict(tk=tk, label=label, ok=False)
        x = P[tk]
        return dict(
            tk=tk, label=label, ok=True, used=meta[tk]["used"], value=float(x.iloc[last]), fmt=fmt,
            chg1d=float(pct(x, x.shift(1)).iloc[last]) if tk != "^TNX" else float((x - x.shift(1)).iloc[last]),
            chg1m=float(pct(x, x.shift(21)).iloc[last]) if tk != "^TNX" else float((x - x.shift(21)).iloc[last]),
            vs50=float(pct(x, sma(x, 50)).iloc[last]) if tk != "^TNX" else None,
            spark=ser(x.iloc[-SPARK_DAYS:], 4), last=meta[tk]["last"], diff=(tk == "^TNX"),
        )
    tiles = [tile("^TNX", "10Y Yield (%)", "yield"), tile("DX-Y.NYB", "US Dollar (DXY)", "px"),
             tile("GC=F", "Gold", "px"), tile("CL=F", "WTI Crude", "px"), tile("BTC-USD", "Bitcoin", "px")]

    # ---------------- sector leadership ----------------
    sec = []
    for tk in SECTORS:
        if tk not in P.columns:
            continue
        x = P[tk]
        sec.append(dict(
            tk=tk, name=UNIVERSE[tk][0],
            r1w=float(pct(x, x.shift(5)).iloc[last]), r1m=float(pct(x, x.shift(21)).iloc[last]), r3m=float(pct(x, x.shift(63)).iloc[last]),
            vs50=float(pct(x, sma(x, 50)).iloc[last]), above50=bool(x.iloc[last] > sma(x, 50).iloc[last]),
            rs3m=float(pct(x, x.shift(63)).iloc[last] - pct(spy, spy.shift(63)).iloc[last]),
            spark=ser(x.iloc[-SPARK_DAYS:], 3),
        ))
    r1 = pd.Series({s["tk"]: s["r1m"] for s in sec}).rank(ascending=False)
    r3 = pd.Series({s["tk"]: s["r3m"] for s in sec}).rank(ascending=False)
    comb = (r1 + r3) / 2
    r3v = pd.Series({s["tk"]: s["r3m"] for s in sec})
    order = pd.Series(
        range(1, len(comb) + 1),
        index=pd.DataFrame({"c": comb, "r": -r3v}).sort_values(["c", "r"]).index,
    )
    for s in sec:
        s["rank"] = int(order[s["tk"]]); s["rank1m"] = int(r1[s["tk"]]); s["rank3m"] = int(r3[s["tk"]])
    sec.sort(key=lambda s: (s["rank"], -s["r3m"]))

    # chart series (last SHOW_DAYS days)
    sl = slice(-SHOW_DAYS, None)
    q = qqq
    chart = dict(
        dates=[d.strftime("%Y-%m-%d") for d in idx[sl]],
        qqq=ser(q.iloc[sl], 2), ema20=ser(ema(q, 20).iloc[sl], 2),
        sma50=ser(sma(q, 50).iloc[sl], 2), sma200=ser(sma(q, 200).iloc[sl], 2),
    )
    # ---- INDEX NEW HIGHS/LOW REGIME ----
    nhnl_raw = compute_nhnl(idx, gaps)
    if nhnl_raw.get("ok"):
        chart["nh"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["nh"].iloc[sl]]
        chart["nl"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["nl"].iloc[sl]]
        chart["net"] = [None if pd.isna(v) else int(v) for v in nhnl_raw["net"].iloc[sl]]
        chart["nhnl_regime"] = [x if x in ("BULL", "BEAR") else None for x in nhnl_raw["regime"].iloc[sl]]
        nhnl = dict(ok=True, source=nhnl_raw["source"], list_src=nhnl_raw["list_src"],
                    n_constituents=nhnl_raw["n_constituents"], lookback=nhnl_raw["lookback"],
                    confirm=nhnl_raw["confirm"], current=nhnl_raw["current"], days=nhnl_raw["days"],
                    since=nhnl_raw["since"], readout=nhnl_raw.get("readout"),
                    today_highs=nhnl_raw["today_highs"],
                    today_lows=nhnl_raw["today_lows"], today_net=nhnl_raw["today_net"])
        print(f"NHNL: {nhnl.get('readout')}  since {nhnl['since']} ({nhnl['days']} days)  "
              f"today nh={nhnl['today_highs']} nl={nhnl['today_lows']} net={nhnl['today_net']}  "
              f"n={nhnl['n_constituents']}")
    else:
        chart["nh"] = chart["nl"] = chart["net"] = chart["nhnl_regime"] = [None] * len(chart["dates"])
        nhnl = dict(ok=False, source=nhnl_raw.get("source") or "Yahoo Finance via yfinance, Nasdaq-listed common stocks",
                    current=None, days=0, since=None, readout="No signal",
                    today_highs=None, today_lows=None, today_net=None,
                    confirm=NHNL_CONFIRM, lookback=NHNL_LOOKBACK, n_constituents=0)

    # ---- QQQ swing filter ----
    # 1: close > 10 EMA, 2: close > 20 EMA, 3: 10 EMA > 20 EMA, 4: 20 EMA > 50 EMA, 5: VIX close < VIX_CLOSE_MAX (20)
    ef, em, es = ema(qqq, SWING_FAST), ema(qqq, SWING_MID), ema(qqq, SWING_SLOW)
    c0, c1, c2, c3 = (qqq > ef), (qqq > em), (ef > em), (em > es)
    has_vix = "^VIX" in P
    vx = P["^VIX"] if has_vix else None  # aligned to QQQ/SPY dates, last value carried forward (max 5 days)
    if has_vix:
        vf, vm, vs = ema(vx, SWING_VIX_FAST), ema(vx, SWING_VIX_MID), ema(vx, SWING_VIX_SLOW)  # display only
        c4 = vx < VIX_CLOSE_MAX  # passes on a close strictly under VIX_CLOSE_MAX, regardless of EMA order
    else:
        c4 = None
    nconds = 5 if has_vix else 4
    npass = c0.astype(int) + c1.astype(int) + c2.astype(int) + c3.astype(int) + (c4.astype(int) if has_vix else 0)
    # RUN IT = all conditions pass; DAY TRADES ONLY = none pass; BASE HITS = 1 to nconds-1 pass, any mix
    all_pass = c0 & c1 & c2 & c3 & (c4 if has_vix else True)
    none_pass = (npass == 0)
    raw_state = pd.Series("BASE HITS", index=c0.index, dtype=object)
    raw_state = raw_state.mask(all_pass, "RUN IT")
    raw_state = raw_state.mask(none_pass, "DAY TRADES ONLY")
    conf = confirm_state(raw_state, CONFIRM_DAYS).iloc[SWING_SETTLE:]   # confirmed (displayed) state
    raw_state = raw_state.iloc[SWING_SETTLE:]
    runlen = 1
    for i in range(len(conf) - 2, -1, -1):
        if conf.iloc[i] == conf.iloc[-1]:
            runlen += 1
        else:
            break
    flip_date = conf.index[-runlen]
    prev_state = conf.iloc[-runlen - 1] if len(conf) > runlen else None
    pending = 0
    if raw_state.iloc[-1] != conf.iloc[-1]:
        while pending < len(raw_state) and raw_state.iloc[-1 - pending] == raw_state.iloc[-1]:
            pending += 1
    def cond(a, b, la, lb):
        va, vb = float(a.iloc[last]), float(b.iloc[last])
        return dict(a=la, b=lb, va=va, vb=vb, gap=(va / vb - 1) * 100, ok=bool(va > vb))
    swing = dict(fast=SWING_FAST, mid=SWING_MID, slow=SWING_SLOW, close=float(qqq.iloc[last]),
                 c0=cond(qqq, ef, "Close", SWING_FAST),
                 c1=cond(qqq, em, "Close", SWING_MID),
                 c2=cond(ef, em, SWING_FAST, SWING_MID),
                 c3=cond(em, es, SWING_MID, SWING_SLOW),
                 c4=(dict(vix=float(vx.iloc[last]), threshold=VIX_CLOSE_MAX,
                          e10=float(vf.iloc[last]), e20=float(vm.iloc[last]), e50=float(vs.iloc[last]),
                          ok=bool(c4.iloc[last]),
                          fast=SWING_VIX_FAST, mid=SWING_VIX_MID, slow=SWING_VIX_SLOW, asof=meta["^VIX"]["last"]) if has_vix and not pd.isna(vx.iloc[last]) else None),
                 nconds=nconds, npass=int(npass.iloc[last]), state=conf.iloc[-1], raw_state=raw_state.iloc[-1], pending=pending, confirm=CONFIRM_DAYS,
                 days=runlen, since=flip_date.strftime("%Y-%m-%d"), prev=prev_state,
                 trading_days_note="Trading days in the current confirmed state, counting the as-of day.")
    if swing["c4"] is None and has_vix:
        swing["nconds"] = 4
    if not has_vix:
        gaps.append("VIX unavailable: QQQ swing filter uses 4 conditions only.")
    settled_npass = npass.iloc[SWING_SETTLE:]
    last6 = settled_npass.iloc[-126:] if len(settled_npass) >= 126 else settled_npass
    zero6 = int((last6 == 0).sum())
    print(f"SWING zero-pass: {zero6} of last {len(last6)} trading days had 0 of {nconds} passing "
          f"({last6.index[0].date()} to {last6.index[-1].date()})")
    chart["ema10"] = ser(ef.iloc[sl], 2)
    chart["ema50"] = ser(es.iloc[sl], 2)

    nymo = compute_nymo(idx, gaps)
    mm = compute_mm_breadth(idx, gaps)
    trading = load_my_trading(gaps)

    data = dict(
        generated=dt.datetime.now(ZoneInfo("America/Chicago")).strftime("%a %b %d, %Y %I:%M %p %Z").replace(" 0", " "),
        asof=asof.strftime("%Y-%m-%d"),
        asof_pretty=asof.strftime("%A, %B %d, %Y").replace(" 0", " "),
        swing=swing, tiles=tiles, vol=vix_tile, sectors=sec, chart=chart, nhnl=nhnl, nymo=nymo, mm=mm, trading=trading,
        gaps=gaps, meta={k: v for k, v in meta.items()},
    )
    def jsonable(o):
        if o is None or isinstance(o, (str, bool)):
            return o
        if isinstance(o, (int, np.integer)) and not isinstance(o, bool):
            return int(o)
        if isinstance(o, (float, np.floating)):
            return None if (np.isnan(o) or np.isinf(o)) else float(o)
        if isinstance(o, dict):
            return {k: jsonable(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [jsonable(v) for v in o]
        return o
    expected = expected_asof_after_close()
    problems = []
    if data["asof"] < expected.isoformat():
        problems.append(f"dashboard asof={data['asof']}")
    if fetched_at < session_close(expected) and data["asof"] >= expected.isoformat():
        problems.append("prices were fetched before the completed session closed")
    mm_date = mm.get("asof") if isinstance(mm, dict) else None
    if not mm.get("ok") or not mm_date or mm_date < expected.isoformat():
        problems.append(f"MM breadth asof={mm_date}")
    if not nhnl_raw.get("ok"):
        problems.append("Nasdaq highs/lows unavailable")
    else:
        net_values = nhnl_raw["net"]
        ts = pd.Timestamp(expected)
        if ts not in net_values.index or pd.isna(net_values.loc[ts]):
            problems.append(f"Nasdaq highs/lows missing {expected}")
    if problems:
        fail_stale("; ".join(problems), expected)
    asof_day = dt.date.fromisoformat(data["asof"])
    data["fetched_at_ct"] = fetched_at.isoformat(timespec="seconds")
    data["market_data_final"] = fetched_at >= session_close(asof_day)
    print(f"REFRESH_STATUS=ok asof={data['asof']} expected={expected} final={str(data['market_data_final']).lower()}")

    html = open(TEMPLATE, encoding="utf-8").read()
    html = html.replace("/*__DATA__*/null", json.dumps(jsonable(data), separators=(",", ":"), allow_nan=False))
    out = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else OUT
    open(out, "w", encoding="utf-8").write(html)
    print(f"Wrote {out}  ({os.path.getsize(out)/1024:.0f} KB)")
    print(f"As of {data['asof']}")
    print("SWING:", json.dumps(swing))
    for g in gaps: print("GAP:", g)


def guarded_main():
    """Restore the previous dashboard and breadth caches if any part of the build fails."""
    out = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else OUT
    paths = list(dict.fromkeys([out, NHNL_CACHE, MM_CACHE, NYMO_CACHE]))
    before = {p: open(p, "rb").read() if os.path.exists(p) else None for p in paths}
    try:
        main()
    except BaseException:
        for p, content in before.items():
            if content is None:
                if os.path.exists(p):
                    os.remove(p)
            else:
                with open(p, "wb") as f:
                    f.write(content)
        raise


if __name__ == "__main__":
    guarded_main()
