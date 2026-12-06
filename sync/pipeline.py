"""The daily run: scrape, guard, match, store. It reads the CRM and never writes to it.

    uv run python -m sync.pipeline

Exit code 1 means the run stopped before proposing anything.
"""
from __future__ import annotations

import sys
from datetime import date

import requests

from . import config
from .crm import Crm, CrmError
from .match import build_plan
from .scrape import ScrapeError, check_against_last_run, scrape
from .store import Store


def run(store: Store | None = None, crm: Crm | None = None) -> dict:
    missing = [name for name in ("SITE_BASE", "CRM_BASE", "CRM_TOKEN") if not getattr(config, name)]
    if missing:
        raise ValueError(f"Missing settings: {', '.join(missing)}. Copy .env.example to .env and fill it in.")
    store, crm = store or Store(), crm or Crm()
    try:
        locations = scrape()
        check_against_last_run(len(locations), store.last_good_location_count())
        plan = build_plan(
            locations, crm.list_accounts(), crm.list_contacts(), date.today().isoformat(),
            declined=store.declined_lines(),
        )
    except (ScrapeError, CrmError, ValueError, requests.RequestException) as error:
        store.record_failed_run(str(error))
        raise
    counts = store.save_plan(plan)
    return {"locations": len(plan.locations), "proposed_this_run": len(plan.proposals), **counts}


if __name__ == "__main__":
    try:
        summary = run()
    except Exception as error:
        print(f"Run stopped: {error}", file=sys.stderr)
        sys.exit(1)
    print(
        f"{summary['locations']} locations read. "
        f"{summary['new']} new proposals, {summary['still_pending']} still waiting for review, "
        f"{summary['already_decided']} already decided and not proposed again, "
        f"{summary['superseded']} withdrawn because the facts changed."
    )
