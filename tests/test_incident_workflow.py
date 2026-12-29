"""
test_incident_workflow.py — the incident lifecycle end-to-end.
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest

import blueprints.incidents as inc_bp


# ---------------------------------------------------------------------------
# Fake Supabase client
# ---------------------------------------------------------------------------

class _FakeTable:
    def __init__(self, rows=None):
        self._rows = list(rows or [])
        self._ops = []
    def select(self, *a, **k): self._ops.append(("select", a)); return self
    def insert(self, payload):
        self._ops.append(("insert", payload))
        if isinstance(payload, list):
            for p in payload:
                self._rows.append({**p, "id": f"inc-{len(self._rows)+1}"})
        else:
            self._rows.append({**payload, "id": f"inc-{len(self._rows)+1}"})
        return self
    def update(self, payload):
        self._ops.append(("update", payload)); return self
    def delete(self): self._ops.append(("delete",)); return self
    def eq(self, *a, **k): return self
    def in_(self, *a, **k): return self
    def is_(self, *a, **k): return self
    def order(self, *a, **k): return self
    def limit(self, *a, **k): return self
    def or_(self, *a, **k): return self
    def gte(self, *a, **k): return self
    def lt(self, *a, **k): return self
    def lte(self, *a, **k): return self
    def ilike(self, *a, **k): return self
    def execute(self):
        return MagicMock(data=list(self._rows))


def _fake_client(*, tables=None):
    tables = tables or {}
    store: dict[str, _FakeTable] = {}
    for name, rows in tables.items():
        store[name] = _FakeTable(rows)

    class FakeClient:
        def table(self, name):
            if name not in store:
                store[name] = _FakeTable([])
            return store[name]

    return FakeClient(), store


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def _session_record(extra_roles: list[str]) -> dict:
    return {
        "id": "sess", "user_id": "user-1",
        "email": "rep@example.com", "role": "user",
        "full_name": "Reporter",
        "extra_roles": list(extra_roles),
        "is_primary_super_admin": False,
    }


def _seed_session(client, extra_roles: list[str]) -> None:
    with client.session_transaction() as sess:
        sess["session_id"]  = "sess"
        sess["user_id"]     = "user-1"
        sess["email"]       = "rep@example.com"
        sess["role"]        = "user"
        sess["full_name"]   = "Reporter"
        sess["extra_roles"] = list(extra_roles)


def _patch_session(extra_roles: list[str]):
    rec = _session_record(extra_roles)
    return (
        patch("decorators.sessions_svc.load", return_value=rec),
        patch("services.auth.get_user_profile", return_value={
            "role": "user",
            "extra_roles": list(extra_roles),
            "full_name": "Reporter",
            "email": "rep@example.com",
            "is_primary_super_admin": False,
        }),
    )


# ---------------------------------------------------------------------------
# 1. inline_create — auth gating
# ---------------------------------------------------------------------------

class TestInlineCreateAuth:
    def test_requires_report_role(self, client):
        """A user with no incidents_report role → 403."""
        _seed_session(client, [])
        p1, p2 = _patch_session([])
        with p1, p2:
            r = client.post("/incidents/inline-create",
                            json={"incident_type": "accident",
                                  "truck_id": "GT A-1"})
        assert r.status_code == 403, (
            f"got {r.status_code}: {r.get_data(as_text=True)[:300]}"
        )

    def test_reporter_without_role_does_not_reach_create(self, client):
        """The role check fires before any DB call — the response is
        403 and no create_incident is attempted."""
        _seed_session(client, [])
        p1, p2 = _patch_session([])
        with p1, p2, patch.object(
            inc_bp.incidents_svc, "create_incident",
        ) as create_mock:
            r = client.post("/incidents/inline-create",
                            json={"incident_type": "accident",
                                  "truck_id": "GT A-1"})
        assert r.status_code == 403
        assert not create_mock.called


# ---------------------------------------------------------------------------
# 2. inline_create — happy path (accident)
# ---------------------------------------------------------------------------

class TestInlineCreateHappyPath:
    def test_accident_without_location(self, client):
        """An accident with just severity — no location_id — succeeds.

        (Sending location_id needs a valid row in `incident_locations`;
        the earlier test failed because `loc-1` isn't a real UUID/row.)
        """
        _seed_session(client, ["incidents_report"])
        p1, p2 = _patch_session(["incidents_report"])
        fake_client, _ = _fake_client(tables={
            "truck_incidents":  [],
            "truck_assignments": [],
        })
        with p1, p2, \
             patch.object(inc_bp.incidents_svc, "_client",
                          return_value=fake_client), \
             patch.object(inc_bp, "lookup_device", return_value=None), \
             patch.object(inc_bp, "_find_assignment", return_value=None), \
             patch.object(inc_bp, "_resolve_assignment_for_imei",
                          return_value=None):
            r = client.post("/incidents/inline-create", json={
                "incident_type": "accident",
                "truck_id":      "GT A-1",
                "imei":          "865135061397954",
                "trip_start":    "2026-12-18T10:00:00+00:00",
                "trip_end":      "2026-12-18T12:00:00+00:00",
                "severity":      "minor",
                "notes":         "Front bumper dent",
            })
        assert r.status_code == 200, (
            f"got {r.status_code}: {r.get_data(as_text=True)[:400]}"
        )
        j = r.get_json()
        assert "incident" in j
        assert j["incident"]["incident_type"] == "accident"
        assert j["incident"]["severity"] == "minor"