"""
blueprints/dashboard.py — the Dashboard landing page + poll endpoint.

Access control:
  * super_admin       — always
  * admin / user      — only if `dashboard_view` is in their extra_roles

Performance rule (see services/dashboard.py):
  The route NEVER blocks on Tracksolid or Supabase admin calls.
  It returns whatever is currently in the cache (or placeholders)
  and kicks off background refreshes. The page polls
  `/api/dashboard` every 5 s until `all_ready` is true.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import Blueprint, render_template, session, jsonify

from decorators import login_required
from services import dashboard as dashboard_svc


log = logging.getLogger(__name__)
bp = Blueprint("dashboard", __name__)


def _can_use_dashboard() -> bool:
    if session.get("role") == "super_admin":
        return True
    return "dashboard_view" in (session.get("extra_roles") or [])


@bp.route("/dashboard")
@login_required
def index():
    if not _can_use_dashboard():
        from flask import abort
        abort(403)

    payload = dashboard_svc.snapshot(
        session_id=session.get("session_id"),
        is_admin=session.get("role") in ("admin", "super_admin"),
        is_super_admin=session.get("role") == "super_admin",
    )

    return render_template(
        "dashboard.html",
        payload=payload,
        now=datetime.now(timezone.utc),
    )


@bp.route("/api/dashboard")
@login_required
def api_dashboard():
    """JSON version — polled by the page JS until `all_ready` is true."""
    if not _can_use_dashboard():
        from flask import abort
        abort(403)

    payload = dashboard_svc.snapshot(
        session_id=session.get("session_id"),
        is_admin=session.get("role") in ("admin", "super_admin"),
        is_super_admin=session.get("role") == "super_admin",
    )
    # Serialise datetimes the way Flask's default JSON encoder can't
    # — convert to ISO strings up front.
    return jsonify(_jsonable(payload))


def _jsonable(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj