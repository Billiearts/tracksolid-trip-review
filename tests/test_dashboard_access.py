"""
test_dashboard_access.py — Dashboard access, payload gating, post-login redirect.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app import app


_USER_ID    = "00000000-0000-0000-0000-0000000000a1"
_SESSION_ID = "00000000-0000-0000-0000-0000000000a2"
_EMAIL      = "test-user@example.com"

# CSRF guard checks Origin against `{scheme}://{host}`. App sets
# PREFERRED_URL_SCHEME="https", so allowed origins are https://localhost.
_ORIGIN = "https://localhost"


def _session_record(role: str, extra_roles: list[str]) -> dict:
    return {
        "id":                     _SESSION_ID,
        "user_id":                _USER_ID,
        "email":                  _EMAIL,
        "role":                   role,
        "full_name":              "Test User",
        "extra_roles":            list(extra_roles),
        "is_primary_super_admin": role == "super_admin",
    }


def _login_as(client, role: str, extra_roles: list[str]):
    with client.session_transaction() as sess:
        sess["session_id"]  = _SESSION_ID
        sess["user_id"]     = _USER_ID
        sess["email"]       = _EMAIL
        sess["role"]        = role
        sess["full_name"]   = "Test User"
        sess["extra_roles"] = list(extra_roles)


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _patched_session(role: str, extra_roles: list[str]):
    rec = _session_record(role, extra_roles)
    return (
        patch("decorators.sessions_svc.load", return_value=rec),
        patch("services.auth.get_user_profile",
              return_value={"role": role,
                            "extra_roles": list(extra_roles),
                            "full_name": "Test User",
                            "email": _EMAIL,
                            "is_primary_super_admin": role == "super_admin"}),
    )


# ---------------------------------------------------------------------------
# 1. /dashboard access matrix
# ---------------------------------------------------------------------------

class TestDashboardAccess:
    def test_super_admin_allowed(self, client):
        _login_as(client, "super_admin", [])
        p1, p2 = _patched_session("super_admin", [])
        with p1, p2:
            r = client.get("/dashboard")
        assert r.status_code == 200

    def test_admin_without_dashboard_view_forbidden(self, client):
        _login_as(client, "admin", [])
        p1, p2 = _patched_session("admin", [])
        with p1, p2:
            r = client.get("/dashboard")
        assert r.status_code == 403

    def test_admin_with_dashboard_view_allowed(self, client):
        _login_as(client, "admin", ["dashboard_view"])
        p1, p2 = _patched_session("admin", ["dashboard_view"])
        with p1, p2:
            r = client.get("/dashboard")
        assert r.status_code == 200

    def test_user_with_dashboard_view_allowed(self, client):
        _login_as(client, "user", ["dashboard_view"])
        p1, p2 = _patched_session("user", ["dashboard_view"])
        with p1, p2:
            r = client.get("/dashboard")
        assert r.status_code == 200

    def test_user_without_dashboard_view_forbidden(self, client):
        _login_as(client, "user", [])
        p1, p2 = _patched_session("user", [])
        with p1, p2:
            r = client.get("/dashboard")
        assert r.status_code == 403

    def test_anonymous_redirects_to_login(self, client):
        r = client.get("/dashboard")
        assert r.status_code in (301, 302)
        assert "/login" in r.headers.get("Location", "")


# ---------------------------------------------------------------------------
# 2. /api/dashboard access matrix
# ---------------------------------------------------------------------------

class TestDashboardApiAccess:
    def test_super_admin_allowed(self, client):
        _login_as(client, "super_admin", [])
        p1, p2 = _patched_session("super_admin", [])
        with p1, p2:
            r = client.get("/api/dashboard")
        assert r.status_code == 200

    def test_admin_without_dashboard_view_forbidden(self, client):
        _login_as(client, "admin", [])
        p1, p2 = _patched_session("admin", [])
        with p1, p2:
            r = client.get("/api/dashboard")
        assert r.status_code == 403

    def test_user_without_dashboard_view_forbidden(self, client):
        _login_as(client, "user", [])
        p1, p2 = _patched_session("user", [])
        with p1, p2:
            r = client.get("/api/dashboard")
        assert r.status_code == 403

    def test_user_with_dashboard_view_allowed(self, client):
        _login_as(client, "user", ["dashboard_view"])
        p1, p2 = _patched_session("user", ["dashboard_view"])
        with p1, p2:
            r = client.get("/api/dashboard")
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# 3. Payload gating
# ---------------------------------------------------------------------------

class TestDashboardPayloadGating:
    def _stub_snapshot(self):
        calls = []

        def fake_snapshot(*, session_id, is_admin, is_super_admin):
            calls.append({"is_admin": is_admin,
                          "is_super_admin": is_super_admin})
            payload = {
                "drivers":         {"ready": True, "total": 1, "assigned": 0,
                                    "unassigned": 1, "assigned_rows": [],
                                    "unassigned_count": 1},
                "incidents_today": {"ready": True, "total": 0,
                                    "by_type": {"accident": 0, "breakdown": 0,
                                                "out_of_fuel": 0,
                                                "tyres_damaged": 0},
                                    "by_severity": {"minor": 0, "major": 0},
                                    "recent": []},
                "trucks_on_trip":  {"ready": True, "total": 0, "on_trip": 0,
                                    "recent_entries": []},
            }
            if is_admin or is_super_admin:
                payload["reports_today"] = {
                    "ready": True, "total": 0, "done": 0, "failed": 0,
                    "failed_rows": [],
                }
            if is_super_admin:
                payload["users"]          = {"ready": True, "total": 0,
                                             "by_role": {"super_admin": 0,
                                                         "admin": 0, "user": 0}}
                payload["unacked_alerts"] = {"ready": True, "count": 0}
                payload["audit_today"]    = {"ready": True, "count": 0,
                                             "rows": []}
            payload["all_ready"] = True
            return payload

        p = patch("services.dashboard.snapshot", side_effect=fake_snapshot)
        return p, calls

    def test_user_with_dashboard_view_gets_operational_cards_only(self, client):
        _login_as(client, "user", ["dashboard_view"])
        p1, p2 = _patched_session("user", ["dashboard_view"])
        sp, calls = self._stub_snapshot()
        with p1, p2, sp:
            r = client.get("/api/dashboard")
        assert r.status_code == 200
        j = r.get_json()
        assert "drivers" in j
        assert "incidents_today" in j
        assert "trucks_on_trip" in j
        assert "reports_today" not in j
        assert "users" not in j
        assert "unacked_alerts" not in j
        assert "audit_today" not in j
        assert calls and calls[0]["is_admin"] is False
        assert calls[0]["is_super_admin"] is False

    def test_admin_with_dashboard_view_gets_operational_plus_reports_only(self, client):
        _login_as(client, "admin", ["dashboard_view"])
        p1, p2 = _patched_session("admin", ["dashboard_view"])
        sp, calls = self._stub_snapshot()
        with p1, p2, sp:
            r = client.get("/api/dashboard")
        assert r.status_code == 200
        j = r.get_json()
        assert "reports_today" in j
        assert "users" not in j
        assert "unacked_alerts" not in j
        assert "audit_today" not in j
        assert calls and calls[0]["is_admin"] is True
        assert calls[0]["is_super_admin"] is False

    def test_super_admin_gets_all_cards(self, client):
        _login_as(client, "super_admin", [])
        p1, p2 = _patched_session("super_admin", [])
        sp, calls = self._stub_snapshot()
        with p1, p2, sp:
            r = client.get("/api/dashboard")
        assert r.status_code == 200
        j = r.get_json()
        for k in ("drivers", "incidents_today", "trucks_on_trip",
                  "reports_today", "users", "unacked_alerts", "audit_today"):
            assert k in j, f"super_admin payload missing {k}"
        assert calls and calls[0]["is_admin"] is True
        assert calls[0]["is_super_admin"] is True


# ---------------------------------------------------------------------------
# 4. Post-login redirect
# ---------------------------------------------------------------------------

class TestPostLoginRedirect:
    def _do_login(self, client, role: str, extra_roles: list[str],
                  next_url: str | None = None):
        profile = {
            "role":                   role,
            "full_name":              "Test User",
            "email":                  _EMAIL,
            "extra_roles":            list(extra_roles),
            "is_primary_super_admin": role == "super_admin",
        }
        login_result = {"id": _USER_ID, "email": _EMAIL}
        created_sid = _SESSION_ID

        qs = {"next": next_url} if next_url else None

        # Origin must match the app's PREFERRED_URL_SCHEME (https) —
        # otherwise the CSRF guard aborts 403.
        headers = {
            "Origin":  _ORIGIN,
            "Referer": f"{_ORIGIN}/login",
        }

        with patch("blueprints.auth.auth_login", return_value=login_result), \
             patch("blueprints.auth.get_user_profile", return_value=profile), \
             patch("blueprints.auth.sessions_svc.create",
                   return_value=created_sid):
            return client.post(
                "/login",
                data={"email": _EMAIL, "password": "some-password"},
                query_string=qs,
                headers=headers,
                follow_redirects=False,
            )

    def test_super_admin_redirects_to_dashboard(self, client):
        r = self._do_login(client, "super_admin", [])
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        assert r.headers["Location"].endswith("/dashboard")

    def test_admin_with_dashboard_view_redirects_to_dashboard(self, client):
        r = self._do_login(client, "admin", ["dashboard_view"])
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        assert r.headers["Location"].endswith("/dashboard")

    def test_user_with_dashboard_view_redirects_to_dashboard(self, client):
        r = self._do_login(client, "user", ["dashboard_view"])
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        assert r.headers["Location"].endswith("/dashboard")

    def test_admin_without_dashboard_view_redirects_to_index(self, client):
        r = self._do_login(client, "admin", [])
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        loc = r.headers["Location"]
        assert not loc.endswith("/dashboard")

    def test_user_without_dashboard_view_redirects_to_index(self, client):
        r = self._do_login(client, "user", [])
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        loc = r.headers["Location"]
        assert not loc.endswith("/dashboard")

    def test_next_url_wins_over_dashboard_redirect(self, client):
        r = self._do_login(client, "super_admin", [], next_url="/reports")
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        loc = r.headers["Location"]
        assert loc.endswith("/reports"), f"Location was {loc!r}"

    def test_evil_next_url_is_rejected(self, client):
        r = self._do_login(client, "super_admin", [], next_url="//evil.com")
        assert r.status_code in (301, 302), (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        loc = r.headers["Location"]
        assert "evil.com" not in loc, f"evil next leaked: {loc!r}"
        assert loc.endswith("/dashboard"), f"Location was {loc!r}"