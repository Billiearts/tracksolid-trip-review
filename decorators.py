"""
decorators.py — auth guards for Flask routes.

Session shape (set by blueprints/auth.py):
  session['session_id']             -> uuid string from user_sessions table
  session['user_id']                -> cached for convenience
  session['email']                  -> cached
  session['role']                   -> cached ('user' | 'admin' | 'super_admin')
  session['full_name']              -> cached
  session['extra_roles']            -> cached list
  session['is_primary_super_admin'] -> cached bool (only true for the primary)

Every request verifies the session row still exists in Postgres.
If not, the cookie is cleared and the user is bounced to /login.
"""
from functools import wraps

from flask import session, redirect, url_for, request, abort

from services import sessions as sessions_svc


def _current_session():
    sid = session.get("session_id")
    if not sid:
        return None
    return sessions_svc.load(sid)


def _refresh_session_from_record(record: dict) -> None:
    session["user_id"]     = record["user_id"]
    session["email"]       = record["email"]
    session["role"]        = record["role"]
    session["full_name"]   = record["full_name"]
    session["extra_roles"] = record.get("extra_roles") or []
    session["is_primary_super_admin"] = bool(
        record.get("is_primary_super_admin")
    )


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        record = _current_session()
        if record is None:
            session.clear()
            return redirect(url_for("auth.login", next=request.path))
        _refresh_session_from_record(record)
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    """Any admin OR super_admin passes."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        record = _current_session()
        if record is None:
            session.clear()
            return redirect(url_for("auth.login", next=request.path))
        if record["role"] not in ("admin", "super_admin"):
            abort(403)
        _refresh_session_from_record(record)
        return f(*args, **kwargs)
    return wrapper


def super_admin_required(f):
    """Only super_admin passes (primary or secondary)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        record = _current_session()
        if record is None:
            session.clear()
            return redirect(url_for("auth.login", next=request.path))
        if record["role"] != "super_admin":
            abort(403)
        _refresh_session_from_record(record)
        return f(*args, **kwargs)
    return wrapper


def is_primary_super_admin() -> bool:
    """True only for the primary super-admin account."""
    return bool(session.get("is_primary_super_admin"))


def is_super_admin() -> bool:
    """True for any super-admin (primary or not)."""
    return session.get("role") == "super_admin"


def has_role(role_name: str):
    """Require a specific extra_role on top of any base role.

    Admins do NOT automatically pass this — the role must be present in
    profiles.extra_roles. Use for capabilities that must be granted
    independently of the admin role.
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            record = _current_session()
            if record is None:
                session.clear()
                return redirect(url_for("auth.login", next=request.path))

            from services.auth import get_user_profile
            profile = get_user_profile(record["user_id"])
            extra_roles = profile.get("extra_roles") or []

            if role_name not in extra_roles:
                abort(403)

            _refresh_session_from_record(record)
            session["extra_roles"] = extra_roles
            return f(*args, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# Capability checks (role-in-extra_roles OR admin/super_admin)
# ---------------------------------------------------------------------------
#
# These are the "can do X" helpers the incidents blueprint uses. They
# intentionally let admin and super_admin through *without* the role,
# because admins already have all capabilities by their base role.
#
# Every check returns a bool. Callers decide whether a missing
# capability should 403 or just hide a button.

def _session_roles() -> set[str]:
    return set(session.get("extra_roles") or [])


def _is_admin_like() -> bool:
    return session.get("role") in ("admin", "super_admin")


def has_any_role(*role_names: str) -> bool:
    """True if the session has any of the given extra_roles, or is admin.

    Admins pass unconditionally — this is what makes "add a new role"
    additive rather than a whack-a-mole of new checks on the admin
    path.
    """
    if _is_admin_like():
        return True
    roles = _session_roles()
    return any(r in roles for r in role_names)