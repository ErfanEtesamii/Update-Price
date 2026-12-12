"""One-time (and occasionally repeated) DigiKala seller-panel login, for the
reference-price-change feature. Run this in an interactive Windows session on the
machine that runs the service (NOT as a service - it opens a visible Chrome window):

    venv\\Scripts\\python -m faraz_honar.platforms.digikala.panel_login

Log in normally (phone number, reCAPTCHA, SMS code). The window closes by itself as
soon as the panel accepts the session, and the login stays in the dedicated profile
folder for the service to reuse. The service must not be using the browser at that
moment (a Chrome profile opens in one process at a time); it only opens it briefly
while changing reference prices.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from faraz_honar.platforms.digikala.panel_session import PanelBrowserSession


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile-dir", default="data/digikala_panel_profile", type=Path)
    parser.add_argument("--channel", default="chrome", help="Playwright browser channel ('' = bundled Chromium)")
    parser.add_argument("--timeout-seconds", default=900.0, type=float)
    args = parser.parse_args(argv)

    session = PanelBrowserSession(profile_dir=args.profile_dir, channel=args.channel or None)
    print("Opening the DigiKala seller panel - please log in in the window that appears...")
    ok = session.run_login_window(timeout_seconds=args.timeout_seconds)
    if ok:
        print("Logged in. The session is saved; you can go back to Telegram and press Continue.")
        return 0
    print("Not logged in (window closed or timed out). Run this again to retry.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
