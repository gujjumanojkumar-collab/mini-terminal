"""Daily Kite Connect login (SEBI requires a fresh 2FA session every trading day).

1. python scripts/kite_login.py            -> prints the login URL
2. Log in with your Zerodha ID + 2FA; you are redirected to your app's redirect URL
   with ?request_token=XXXX in the address bar.
3. python scripts/kite_login.py XXXX       -> saves today's access token to data/.kite_token.json
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terminal.config import get_settings  # noqa: E402
from terminal.execution.brokers import KiteBroker  # noqa: E402


def main() -> None:
    from kiteconnect import KiteConnect

    s = get_settings()
    if not (s.kite_api_key and s.kite_api_secret):
        sys.exit("Set KITE_API_KEY and KITE_API_SECRET in .env first")
    kite = KiteConnect(api_key=s.kite_api_key)
    if len(sys.argv) < 2:
        print("Open this URL, log in, then rerun with the request_token:\n" + kite.login_url())
        return
    data = kite.generate_session(sys.argv[1], api_secret=s.kite_api_secret)
    KiteBroker.save_token(s.kite_token_file, data["access_token"])
    print(f"Logged in as {data.get('user_id')}. Token saved; it expires at 06:00 IST tomorrow.")


if __name__ == "__main__":
    main()
