"""Settings in one place. Secrets come from .env, never from code."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

SITE_BASE = os.environ.get("SITE_BASE", "").rstrip("/")
CRM_BASE = os.environ.get("CRM_BASE", "").rstrip("/")
CRM_TOKEN = os.environ.get("CRM_TOKEN", "")

# Who is reviewing, if set here. Otherwise the reviewer types a name in the review app, and no
# decision is recorded without one. This build has no login, so the name is declared, not proven.
# A deployment would take it from single sign-on.
DEFAULT_REVIEWER = os.environ.get("REVIEWER", "").strip()

# The operator whose website we follow, as its parent account is named in the CRM.
OPERATOR_PARENT_NAME = "Bellhaven Senior Living (Parent Account)"

DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT / "data")
DB_PATH = DATA_DIR / "sync.db"

# Scrape guard: stop the run if the site returns fewer than this share
# of the locations seen on the last good run.
MIN_SHARE_OF_LAST_RUN = 0.8
