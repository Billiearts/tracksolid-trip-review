"""
config.py — central configuration loaded from .env.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(_PROJECT_ROOT / ".env")


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(
            f"Missing required environment variable {name!r}. "
            f"Copy .env.example to .env and fill it in."
        )
    return value


# --- Tracksolid Pro credentials ---
APP_KEY      = _require("TRACKSOLID_APP_KEY")
APP_SECRET   = _require("TRACKSOLID_APP_SECRET")
USER_ID      = _require("TRACKSOLID_USER_ID")
USER_PWD_MD5 = _require("TRACKSOLID_USER_PWD_MD5")

# --- Paths ---
TEMPLATE_PATH = Path(os.environ.get(
    "TRACKSOLID_TEMPLATE_PATH",
    str(_PROJECT_ROOT / "Trip review template.xlsx"),
))
OUTPUT_DIR = Path(os.environ.get(
    "TRACKSOLID_OUTPUT_DIR",
    str(_PROJECT_ROOT / "reports"),
))

# --- Flask ---
# Required. A known-default secret lets anyone forge a session cookie and
# become super_admin. No fallback — refuse to start if it is missing.
FLASK_SECRET = _require("FLASK_SECRET")
FLASK_DEBUG  = os.environ.get("FLASK_DEBUG", "0") == "1"

# --- Registration ---
# If empty, /register is disabled entirely and accounts must be created
# by a super-admin. If set, the value must match the `invite_code` field
# on the registration form.
REGISTRATION_INVITE_CODE = os.environ.get("REGISTRATION_INVITE_CODE", "").strip()

# --- Primary super-admin ---
# Overridable via env so you can rotate the protected account without a
# code deploy.
_primary_email_env = os.environ.get("PRIMARY_SUPER_ADMIN_EMAIL", "").strip()
if _primary_email_env:
    PRIMARY_SUPER_ADMIN_EMAIL = _primary_email_env.lower()
else:
    PRIMARY_SUPER_ADMIN_EMAIL = "williamokyere360@gmail.com"
    import warnings as _warnings
    _warnings.warn(
        "PRIMARY_SUPER_ADMIN_EMAIL is not set; falling back to a "
        "hardcoded default. Set it in .env before deploying.",
        RuntimeWarning,
    )

# --- Supabase ---
SUPABASE_URL              = _require("SUPABASE_URL")
SUPABASE_ANON_KEY         = _require("SUPABASE_ANON_KEY")
SUPABASE_SERVICE_ROLE_KEY = _require("SUPABASE_SERVICE_ROLE_KEY")
