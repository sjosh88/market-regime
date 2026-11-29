# Market Regime Dashboard

Live page: https://sjosh88.github.io/market-regime/

A single-page market regime dashboard for QQQ / SPY swing trading. It scores trend, volatility, breadth, risk appetite and macro into one composite (-100 to +100) and labels the regime Bull Trend, Chop / Neutral, Correction or Bear. Every rule and weight is shown on the page.

- Data: Yahoo Finance via yfinance, embedded in the HTML at build time. The INDEX NEW HIGHS/LOW REGIME chart uses Nasdaq-100 52-week highs minus lows computed from those prices (not the official exchange HIGQ/LOWQ series).
- Refresh: GitHub Actions runs `build_dashboard.py` Mon-Fri at 21:30 UTC (3:30 PM CST in winter, 4:30 PM CDT in summer, after the US close) and commits `index.html` if it changed. Run it by hand from the Actions tab (workflow_dispatch).
- Local: `pip install -r requirements.txt && python3 build_dashboard.py` writes `index.html`.
- Charts load Plotly from a CDN and need internet. Not investment advice.
