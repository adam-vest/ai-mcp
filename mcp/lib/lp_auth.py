#!/usr/bin/env python3
# lib/lp_auth.py — one-time Launchpad authorization (headless-friendly).
#
# Usage:
#   python lp_auth.py                 # authorize a NEW app (default consumer)
#   python lp_auth.py --staging       # authorize against staging
#   python lp_auth.py --check         # verify cached credentials, no interaction
#
# First run prints a URL: open it in a browser (any machine), authorize,
# come back and hit Enter. Credentials are cached and reused thereafter.

import argparse
import os
import sys
from pathlib import Path

from launchpadlib.credentials import AuthorizeRequestTokenWithURL
from launchpadlib.launchpad import Launchpad

sys.path.insert(0, os.getcwd())

import config as cfg


def app_dir(consumer: str, staging: bool) -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    suffix = "-staging" if staging else ""
    return base / (consumer + suffix)


def credential_save_failed(path: Path):
    def _fail():
        print(f"ERROR: could not save credentials to {path}", file=sys.stderr)
        sys.exit(1)
    return _fail


def login(consumer: str, staging: bool) -> Launchpad:
    service_root = "staging" if staging else cfg.config()["launchpad"]["service_root"]
    access_levels = cfg.config()["launchpad"]["access_levels"]

    d = app_dir(consumer, staging)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    cred_file = d / "credentials"
    lpdir = Path.home() / ".launchpadlib"

    if not cred_file.exists() and not sys.stdin.isatty():
        sys.exit(
            "No cached credentials and no interactive terminal.\n"
            "Run once interactively, e.g.:\n"
            "  BROWSER=/bin/echo python lp_auth.py\n"
        )

    engine = AuthorizeRequestTokenWithURL(
        service_root=service_root,
        consumer_name=consumer,
        allow_access_levels=access_levels,
    )

    lp = Launchpad.login_with(
        service_root=service_root,
        launchpadlib_dir=str(lpdir),
        authorization_engine=engine,
        credentials_file=str(cred_file),
        credential_save_failed=credential_save_failed(cred_file),
        version="devel",
    )

    if cred_file.exists():
        os.chmod(cred_file, 0o600)
    return lp


def main():
    default_consumer = cfg.config()["launchpad"]["consumer_name"]

    ap = argparse.ArgumentParser(description="Authorize launchpadlib for headless use.")
    ap.add_argument("--consumer", default=default_consumer,
                    help=f"app name to register (default: {default_consumer})")
    ap.add_argument("--staging", action="store_true", help="use Launchpad staging")
    ap.add_argument("--check", action="store_true",
                    help="only verify existing credentials; do not re-auth")
    args = ap.parse_args()

    lp = login(args.consumer, args.staging)

    try:
        who = f"{lp.me.display_name} ({lp.me.name})"
    except Exception:
        who = "(could not resolve identity — auth may be partial)"

    root = "staging" if args.staging else cfg.config()["launchpad"]["service_root"]
    print(f"✓ Authenticated to {root} as {who}")
    print(f"  credentials cached at: {app_dir(args.consumer, args.staging) / 'credentials'}")
    print("  Subsequent launchpad_issues.refresh()/search() reuse this silently.")


if __name__ == "__main__":
    main()
