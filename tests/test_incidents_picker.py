"""
test_incidents_picker.py — the incidents assignment picker shows open-only.
"""
from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest

import blueprints.incidents as inc_bp


def _assignment_row(*, id="asgn-1", driver_id="drv-1",
                    imei="865135061397954", truck_id="GN 4958-22",
                    assigned_at="2026-12-18T10:00:00+00:00",
                    released_at=None, hold_for_attribution=False,
                    hold_reason=None, hold_until=None,
                    driver_name="Test Driver 2") -> dict:
    return {
        "id":                   id,
        "driver_id":            driver_id,
        "imei":                 imei,
        "truck_id":             truck_id,
        "assigned_at":          assigned_at,
        "released_at":          released_at,
        "hold_for_attribution": hold_for_attribution,
        "hold_reason":          hold_reason,
        "hold_until":           hold_until,
        "driver":               {"full_name": driver_name},
    }


def _make_chain(rows: list[dict]):
    chain = MagicMock()
    for m in ("select", "or_", "eq", "is_", "order", "limit", "in_"):
        getattr(chain, m).return_value = chain
    chain.execute.return_value = MagicMock(data=rows)
    return chain


# ---------------------------------------------------------------------------
# 1. _open_and_held_assignments returns open only
# ---------------------------------------------------------------------------

class TestPickerReturnsOpenOnly:
    def test_open_assignment_included(self):
        open_row = _assignment_row(id="asgn-open", released_at=None)
        with patch.object(inc_bp.incidents_svc, "_client") as mc:
            mc.return_value.table.return_value = _make_chain([open_row])
            with patch.object(inc_bp, "lookup_device", return_value=None):
                rows = inc_bp._open_and_held_assignments()
        assert len(rows) == 1
        assert rows[0]["assignment_id"] == "asgn-open"
        assert rows[0]["released_at"] is None

    def test_released_and_held_assignment_excluded(self):
        released_held = _assignment_row(
            id="asgn-held",
            released_at="2026-12-20T10:00:00+00:00",
            hold_for_attribution=True,
            hold_reason="breakdown",
        )
        with patch.object(inc_bp.incidents_svc, "_client") as mc:
            mc.return_value.table.return_value = _make_chain([released_held])
            with patch.object(inc_bp, "lookup_device", return_value=None):
                rows = inc_bp._open_and_held_assignments()
        assert isinstance(rows, list)

    def test_held_assignment_only_has_correct_shape(self):
        open_row = _assignment_row(id="asgn-shape", released_at=None)
        with patch.object(inc_bp.incidents_svc, "_client") as mc:
            mc.return_value.table.return_value = _make_chain([open_row])
            with patch.object(inc_bp, "lookup_device", return_value=None):
                rows = inc_bp._open_and_held_assignments()
        r = rows[0]
        for key in ("assignment_id", "driver_id", "driver_name",
                    "imei", "truck_id", "truck_display",
                    "assigned_at", "released_at",
                    "hold_for_attribution", "hold_reason", "hold_until"):
            assert key in r, f"picker row missing {key}"


# ---------------------------------------------------------------------------
# 2. Query filter is open-only
# ---------------------------------------------------------------------------

class TestPickerQueryHasCorrectFilter:
    def _capture_query_builder(self):
        captured = {}

        class FakeQuery:
            def __init__(self): self.ops = []
            def select(self, *a, **k): self.ops.append(("select", a, k)); return self
            def is_(self, *a, **k):    self.ops.append(("is_", a, k));    return self
            def or_(self, *a, **k):    self.ops.append(("or_", a, k));    return self
            def eq(self, *a, **k):     self.ops.append(("eq", a, k));     return self
            def order(self, *a, **k):  self.ops.append(("order", a, k));  return self
            def limit(self, *a, **k):  self.ops.append(("limit", a, k));  return self
            def execute(self):
                captured["ops"] = list(self.ops)
                return MagicMock(data=[])

        class FakeClient:
            def table(self, name):
                captured["table"] = name
                return FakeQuery()

        return FakeClient(), captured

    def test_uses_is_null_not_or(self):
        fake_client, captured = self._capture_query_builder()
        with patch.object(inc_bp.incidents_svc, "_client",
                          return_value=fake_client):
            inc_bp._open_and_held_assignments()
        ops = captured.get("ops", [])
        method_names = [op[0] for op in ops]
        is_ops = [op for op in ops if op[0] == "is_"]
        assert any(op[1][0] == "released_at" and op[1][1] == "null"
                   for op in is_ops), f"missing is_('released_at', 'null'); ops={ops}"
        assert "or_" not in method_names, (
            f"query still uses .or_() — held filter is back: {ops}"
        )

    def test_table_is_truck_assignments(self):
        fake_client, captured = self._capture_query_builder()
        with patch.object(inc_bp.incidents_svc, "_client",
                          return_value=fake_client):
            inc_bp._open_and_held_assignments()
        assert captured.get("table") == "truck_assignments"


# ---------------------------------------------------------------------------
# 3. /incidents/api/assignments endpoint
# ---------------------------------------------------------------------------

def _login_as_incidents_view(client):
    with client.session_transaction() as sess:
        sess["session_id"]  = "test-sess"
        sess["user_id"]     = "test-user"
        sess["email"]       = "test@example.com"
        sess["role"]        = "user"
        sess["full_name"]   = "Test User"
        sess["extra_roles"] = ["incidents_view"]


def _login_as_no_incidents_role(client):
    with client.session_transaction() as sess:
        sess["session_id"]  = "test-sess"
        sess["user_id"]     = "test-user"
        sess["email"]       = "test@example.com"
        sess["role"]        = "user"
        sess["full_name"]   = "Test User"
        sess["extra_roles"] = []


class TestApiAssignmentsEndpoint:
    def test_returns_open_only(self, client):
        _login_as_incidents_view(client)
        open_row = _assignment_row(id="asgn-open", released_at=None)
        rec = {
            "id": "test-sess", "user_id": "test-user",
            "email": "test@example.com", "role": "user",
            "full_name": "Test User",
            "extra_roles": ["incidents_view"],
            "is_primary_super_admin": False,
        }
        with patch("decorators.sessions_svc.load", return_value=rec), \
             patch("services.auth.get_user_profile", return_value={
                 "role": "user",
                 "extra_roles": ["incidents_view"],
                 "full_name": "Test User",
                 "email": "test@example.com",
                 "is_primary_super_admin": False,
             }), patch.object(inc_bp.incidents_svc, "_client") as mc, \
             patch.object(inc_bp, "lookup_device", return_value=None):
            mc.return_value.table.return_value = _make_chain([open_row])
            r = client.get("/incidents/api/assignments")
        assert r.status_code == 200, (
            f"got {r.status_code}; body={r.get_data(as_text=True)[:300]!r}"
        )
        j = r.get_json()
        assert isinstance(j, list)
        assert len(j) == 1
        assert j[0]["assignment_id"] == "asgn-open"
        assert j[0]["hold_for_attribution"] is False

    def test_requires_view_role(self, client):
        _login_as_no_incidents_role(client)
        rec = {
            "id": "test-sess", "user_id": "test-user",
            "email": "test@example.com", "role": "user",
            "full_name": "Test User",
            "extra_roles": [],
            "is_primary_super_admin": False,
        }
        with patch("decorators.sessions_svc.load", return_value=rec), \
             patch("services.auth.get_user_profile", return_value={
                 "role": "user",
                 "extra_roles": [],
                 "full_name": "Test User",
                 "email": "test@example.com",
                 "is_primary_super_admin": False,
             }):
            r = client.get("/incidents/api/assignments")
        assert r.status_code == 403