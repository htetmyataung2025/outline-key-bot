#!/usr/bin/env python3
"""Dry-run / execute the old key-record cleanup (owner 2026-12-23).

    python scripts/cleanup_old_records.py            # dry-run, counts only
    python scripts/cleanup_old_records.py --execute  # backup, then delete

Deletes only phantom sale_/ord_ registry mirrors, stale registry
rows not live on any probed server, and expired/gone purchase
records (see bot_app/services/cleanup.py). Sales accounting and
live keys are never touched. The report contains counts and sample
ids only — no access URLs or passwords. Run where production env
(Supabase + Outline API URLs) is configured, e.g. Vercel env pulled
locally; with no env it reports on local dev files only.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true",
                        help="actually delete (default: dry-run)")
    args = parser.parse_args()

    from bot_app.services.cleanup import run_cleanup
    report = run_cleanup(dry_run=not args.execute)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
