# NSE Market Watch files (manual backup source)

Download from nseindia.com → Market Data → Live Equity Market → choose an index (e.g. NIFTY 500)
→ "Download (.csv)". Keep NSE's file name (e.g. `MW-NIFTY-500-27-Nov-2026.csv`): the index and
date are read from it. Commit the file here; the next collector run loads it into the dashboard.
The collector also fetches NIFTY 500 automatically from NSE on every run.
