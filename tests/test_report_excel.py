"""
test_report_write.py — export pipeline: write_excel / write_bulk_excel /
regenerate round-trips.

Covers:
  * report.write_excel(computed, None, output_path, manual=…) writes a
    file with the code-built layout (no template path)
  * report_excel.write_bulk_excel(reports, output_path, …) writes one
    sheet per trip
  * the arity fixes: write_excel accepts template_path as an ignored
    positional; write_bulk_excel accepts the old 3-positional call
    (reports, TEMPLATE_PATH, output_path) — but our current call sites
    use the 2-positional form
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from openpyxl import load_workbook

import report as rp
import report_excel as rx


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _empty_events():
    kinds = ("hard_braking", "hard_acceleration", "hard_cornering",
             "speeding_10", "speeding_20", "speeding_over_20")
    return {
        "counts":    {k: 0 for k in kinds},
        "max_speed": {k: 0.0 for k in kinds},
    }


def _empty_stops():
    return {
        "count": 0, "total_seconds": 0,
        "rest_break_seconds": 0, "rest_break_count": 0,
        "rest_break_longest_s": 0,
    }


def _empty_town_overspeed():
    return {
        "limit_kph": 50.0,
        "counts":    {"town_10": 0, "town_20": 0, "town_over_20": 0},
        "max_speed": {"town_10": 0.0, "town_20": 0.0, "town_over_20": 0.0},
        "towns": [],
        "events": [],
        "total": 0,
    }


def _computed(truck_id="GT TEST-1", driver_name="Test Driver"):
    return {
        "truck_id":          truck_id,
        "driver_id":         None,
        "driver_name":       driver_name,
        "imei":              "865135061397954",
        "assignment_id":     None,
        "query_begin":       datetime(2026, 12, 18, tzinfo=timezone.utc),
        "query_end":         datetime(2026, 12, 21, tzinfo=timezone.utc),
        "trip_start":        datetime(2026, 12, 18, 17, 28, 6, tzinfo=timezone.utc),
        "trip_end":          datetime(2026, 12, 21, 12, 34, 46, tzinfo=timezone.utc),
        "stops":             _empty_stops(),
        "events":            _empty_events(),
        "town_overspeed":    _empty_town_overspeed(),
        "yard":              None,
        "history":           None,
        "history_by_driver": False,
        "trips":             [],
        "alarm_count":       0,
        "parking_count":     0,
        "track_count":       0,
        "incidents":         [],
        "generated_at":      datetime.now(timezone.utc),
    }


# ---------------------------------------------------------------------------
# 1. write_excel — the new signature (computed, None, output_path, …)
# ---------------------------------------------------------------------------

class TestWriteExcel:
    def test_writes_valid_workbook(self, tmp_path):
        out = tmp_path / "single.xlsx"
        rp.write_excel(_computed(), None, out, manual={})
        assert out.exists()
        wb = load_workbook(out)
        assert "Sheet1" in wb.sheetnames
        ws = wb["Sheet1"]
        assert ws["D8"].value == "GT TEST-1"
        assert ws["D9"].value == "Test Driver"

    def test_accepts_template_path_as_ignored_positional(self, tmp_path):
        """The old 3-positional form (computed, TEMPLATE_PATH, out)
        still binds — template_path is ignored but doesn't crash."""
        out = tmp_path / "single.xlsx"
        rp.write_excel(_computed(), Path("/nonexistent/template.xlsx"), out,
                       manual={})
        assert out.exists()

    def test_writes_meta_sidecar(self, tmp_path):
        out = tmp_path / "single.xlsx"
        rp.write_excel(_computed(), None, out, manual={})
        sidecar = out.with_suffix(".meta.json")
        assert sidecar.exists()


# ---------------------------------------------------------------------------
# 2. write_bulk_excel — one sheet per trip
# ---------------------------------------------------------------------------

class TestWriteBulkExcel:
    def test_one_sheet_per_report(self, tmp_path):
        reports = [_computed(truck_id="GT A-1"),
                   _computed(truck_id="GT B-2"),
                   _computed(truck_id="GT C-3")]
        out = tmp_path / "bulk.xlsx"
        rx.write_bulk_excel(reports, out)
        wb = load_workbook(out)
        assert len(wb.sheetnames) == 3
        # Each sheet's D8 carries the truck id from that report.
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            assert ws["D8"].value in ("GT A-1", "GT B-2", "GT C-3")

    def test_sheet_names_deduplicated(self, tmp_path):
        reports = [_computed(truck_id="GT SAME"),
                   _computed(truck_id="GT SAME")]
        out = tmp_path / "bulk.xlsx"
        rx.write_bulk_excel(reports, out)
        wb = load_workbook(out)
        # Two sheets, different names (e.g. "GT SAME" and "GT SAME (2)").
        assert len(wb.sheetnames) == 2
        assert len(set(wb.sheetnames)) == 2

    def test_sheet_name_sanitised(self, tmp_path):
        """Characters invalid for a sheet name are replaced."""
        reports = [_computed(truck_id="GT/WEIRD:NAME?*[]")]
        out = tmp_path / "bulk.xlsx"
        rx.write_bulk_excel(reports, out)
        wb = load_workbook(out)
        # The sheet name must be ≤31 chars, no forbidden chars.
        name = wb.sheetnames[0]
        assert len(name) <= 31
        for bad in '[]:*?/\\':
            assert bad not in name

    def test_empty_reports_raises(self, tmp_path):
        with pytest.raises(ValueError):
            rx.write_bulk_excel([], tmp_path / "empty.xlsx")


# ---------------------------------------------------------------------------
# 3. write_excel via app.py:report_edit_meta — regenerate path
# ---------------------------------------------------------------------------
# The route path (app.py:report_edit_meta) calls
#   write_excel(computed, None, out_path, manual=merged_manual)   [single]
#   write_bulk_excel(reports, out_path, per_trip_manual=…, …)     [bulk]
# — the arities are the ones the tests above cover. Here we just verify
# the single-trip route's write path produces a valid file end-to-end
# against a fake computed dict.

class TestReportRegenerateArity:
    def test_write_excel_from_route_positional_match(self, tmp_path):
        """Mirror the exact call the route does so a signature change
        breaks the test."""
        out = tmp_path / "regenerate.xlsx"
        computed = _computed()
        manual = {"waybill_no": "HLG-1254"}
        # This is the exact call from app.py:report_edit_meta:
        rp.write_excel(computed, None, out, manual=manual)
        assert out.exists()
        wb = load_workbook(out)
        ws = wb["Sheet1"]
        assert ws["D7"].value == "HLG-1254"

    def test_write_bulk_excel_from_worker_positional_match(self, tmp_path):
        """Mirror the exact call from job_worker._run_export_job."""
        reports = [_computed(truck_id="GT A-1")]
        out = tmp_path / "bulk.xlsx"
        rx.write_bulk_excel(reports, out,
                            per_trip_manual={},
                            naming_field="truck")
        assert out.exists()
        wb = load_workbook(out)
        assert len(wb.sheetnames) == 1