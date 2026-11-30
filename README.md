# Market Regime Dashboard

Live page: https://sjosh88.github.io/market-regime/

A single-page dashboard for QQQ / SPY swing trading. It shows the QQQ swing filter, an INDEX NEW HIGHS/LOW REGIME chart of QQQ with Nasdaq net new 52-week highs and lows, plus volatility, breadth, macro and sector leadership readings.

- Data: Yahoo Finance via yfinance, embedded in the HTML at build time. The INDEX NEW HIGHS/LOW REGIME chart counts 52-week highs minus lows across Nasdaq-listed common stocks (from nasdaqtrader.com, computed via yfinance daily highs and lows). The background shades green on the 3rd consecutive day of positive net, red on the 3rd consecutive day of negative net, and is unshaded otherwise (no carry-forward). Daily totals are cached in data/nhnl_nasdaq.csv.
- Refresh: GitHub Actions runs `build_dashboard.py` Mon-Fri at 21:30 UTC (3:30 PM CST / 4:30 PM CDT) and again at 23:00 UTC (5:00 PM CST / 6:00 PM CDT). The second run covers GitHub dropping a scheduled job and Yahoo lagging the official close. It commits `index.html` and `data/nhnl_nasdaq.csv` only if the close date is current. Run it by hand from the Actions tab (workflow_dispatch).
- Local: `pip install -r requirements.txt && python3 build_dashboard.py` writes `index.html`.
- Charts load Plotly from a CDN and need internet. Not investment advice.
