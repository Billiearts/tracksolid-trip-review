"""
test_report_excel_built.py — tests for the code-built Excel workbook.

Replaces the old test_report_excel.py (which imported `fill_sheet`,
a function that no longer exists after the code-built rewrite).

Covers:
  * the border grid (spot-checks the sides per cell from the
    original template dump)
  * merge ranges
  * town overspeed rows on both columns
  * the Statistics block — built from computed["incidents"] with a
    fallback to legacy manual fields
  * the per-incident summary formatter
  * signature anchor rows
  * fill_template produces a valid workbook

Run:  pytest test_report_excel_built.py -v
"""
from __future__ import annotations

import io
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook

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


def _make_workbook(**overrides):
    """Build a workbook with sensible defaults; overrides replace values."""
    kw = dict(
        truck_id="GT TEST-1",
        driver_name="Test Driver",
        trip_start=datetime(2026, 12, 18, 17, 28, 6, tzinfo=timezone.utc),
        trip_end=datetime(2026, 12, 21, 12, 34, 46, tzinfo=timezone.utc),
        stops=_empty_stops(),
        events=_empty_events(),
        yard=None,
        history=None,
        town_overspeed=_empty_town_overspeed(),
        manual={},
        incidents=None,
    )
    kw.update(overrides)
    return rx.build_workbook(**kw)


# ---------------------------------------------------------------------------
# 1. Border grid — spot-checks
# ---------------------------------------------------------------------------
# The exact border grid is the fidelity-critical part of the code-built
# sheet. These spot-check the pattern from the original template dump:
#   - metadata label cell: bottom-only
#   - metadata value cell (D:F merged): box on every cell
#   - yard value cells E/H/I/J: full box
#   - behaviour value cells: full box
#   - Statistics E and H: full box
#   - block outlines (C:H) around Maintenance / Comments / signatures

class TestBorderGrid:
    def test_metadata_label_has_bottom_only(self):
        ws = _make_workbook().active
        b = ws["A4"].border
        assert b.bottom.style == "thin"
        assert b.left is None
        assert b.right is None
        assert b.top is None

    def test_metadata_value_is_boxed(self):
        ws = _make_workbook().active
        # D4 is the anchor of the D4:F4 merge; the box is spread across
        # D4 (L+T+B), E4 (T+B), F4 (R+T+B).
        d, e, f = ws["D4"].border, ws["E4"].border, ws["F4"].border
        assert d.left.style == "thin"
        assert d.top.style == "thin"
        assert d.bottom.style == "thin"
        assert e.top.style == "thin"
        assert e.bottom.style == "thin"
        assert f.right.style == "thin"
        assert f.top.style == "thin"
        assert f.bottom.style == "thin"

    def test_yard_value_cells_boxed(self):
        ws = _make_workbook().active
        for col in ("E", "H", "I", "J"):
            b = ws[f"{col}14"].border
            assert b.left.style == "thin", f"{col}14 missing left"
            assert b.right.style == "thin", f"{col}14 missing right"
            assert b.top.style == "thin", f"{col}14 missing top"
            assert b.bottom.style == "thin", f"{col}14 missing bottom"

    def test_behaviour_rows_have_full_borders(self):
        ws = _make_workbook().active
        # Row 31 = "Hard breaking (Note 1)"
        for col in ("E", "F", "H", "I", "J"):
            b = ws[f"{col}31"].border
            assert b.left.style == "thin"
            assert b.right.style == "thin"
            assert b.top.style == "thin"
            assert b.bottom.style == "thin"

    def test_town_rows_have_full_borders(self):
        ws = _make_workbook().active
        # Rows 37-39 are the three town overspeed rows.
        for row in (37, 38, 39):
            for col in ("E", "F", "H", "I", "J"):
                b = ws[f"{col}{row}"].border
                assert b.left.style == "thin", f"{col}{row}"
                assert b.right.style == "thin", f"{col}{row}"
                assert b.top.style == "thin", f"{col}{row}"
                assert b.bottom.style == "thin", f"{col}{row}"

    def test_statistics_value_cells_boxed(self):
        """The Statistics row has a merged E:H summary block. Per the
        template pattern (_border_box), the left edge lives only on E,
        the right edge only on H, and top+bottom on all four cells."""
        ws = _make_workbook().active
        for row in (48, 49, 50, 51):
            e = ws[f"E{row}"].border
            h = ws[f"H{row}"].border
            # Box outline: left on E, right on H
            assert e.left.style == "thin", f"E{row} left"
            assert h.right.style == "thin", f"H{row} right"
            # Top and bottom span the whole E:H block
            for col in ("E", "F", "G", "H"):
                b = ws[f"{col}{row}"].border
                assert b.top.style == "thin", f"{col}{row} top"
                assert b.bottom.style == "thin", f"{col}{row} bottom"

    def test_maintenance_block_has_outline(self):
        ws = _make_workbook().active
        # C54:H57 is the maintenance block (merged C:H).
        # Outline = C54 top-left, H54 top-right, C57 bottom-left,
        # H57 bottom-right, plus the interior edges.
        assert ws["C54"].border.left.style == "thin"
        assert ws["C54"].border.top.style == "thin"
        assert ws["H54"].border.right.style == "thin"
        assert ws["C57"].border.left.style == "thin"
        assert ws["C57"].border.bottom.style == "thin"
        assert ws["H57"].border.right.style == "thin"
        assert ws["H57"].border.bottom.style == "thin"

    def test_signature_blocks_have_outline(self):
        ws = _make_workbook().active
        # Driver sig: C64:H67. Officer sig: C69:H72.
        assert ws["C64"].border.left.style == "thin"
        assert ws["C64"].border.top.style == "thin"
        assert ws["H72"].border.right.style == "thin"
        assert ws["H72"].border.bottom.style == "thin"


# ---------------------------------------------------------------------------
# 2. Merge ranges
# ---------------------------------------------------------------------------

class TestMerges:
    def test_metadata_merges(self):
        ws = _make_workbook().active
        ranges = {str(m) for m in ws.merged_cells.ranges}
        for r in (4, 5, 6, 7, 8, 9):
            assert f"A{r}:C{r}" in ranges
            assert f"D{r}:F{r}" in ranges

    def test_section_header_merges(self):
        ws = _make_workbook().active
        ranges = {str(m) for m in ws.merged_cells.ranges}
        assert "E12:F13" in ranges   # "Before Trip"
        assert "H12:J12" in ranges   # "Previous 3 months"
        assert "E23:F24" in ranges   # "This Trip"
        assert "H23:J23" in ranges
        assert "H29:J29" in ranges

    def test_behaviour_row_label_merges(self):
        ws = _make_workbook().active
        ranges = {str(m) for m in ws.merged_cells.ranges}
        for row in range(31, 40):    # 6 behaviour + 3 town rows
            assert f"A{row}:D{row}" in ranges

    def test_statistics_label_merges(self):
        ws = _make_workbook().active
        ranges = {str(m) for m in ws.merged_cells.ranges}
        for row in (48, 49, 50, 51):
            assert f"A{row}:B{row}" in ranges

    def test_block_merges(self):
        ws = _make_workbook().active
        ranges = {str(m) for m in ws.merged_cells.ranges}
        # Maintenance / Comments / Driver sig / Officer sig — the 4 blocks.
        assert "C54:H57" in ranges
        assert "C59:H62" in ranges
        assert "C64:H67" in ranges
        assert "C69:H72" in ranges


# ---------------------------------------------------------------------------
# 3. Town overspeed rows
# ---------------------------------------------------------------------------

class TestTownRows:
    def _town_overspeed(self):
        return {
            "limit_kph": 50.0,
            "counts":    {"town_10": 22, "town_20": 9, "town_over_20": 1},
            "max_speed": {"town_10": 59.0, "town_20": 67.0, "town_over_20": 70.0},
            "towns":     [],
            "events":    [],
            "total":     32,
        }

    def test_current_trip_side_values(self):
        ws = _make_workbook(town_overspeed=self._town_overspeed()).active
        # Row 37 = town_10, 38 = town_20, 39 = town_over_20
        assert ws["E37"].value == 22
        assert ws["F37"].value == 59.0
        assert ws["E38"].value == 9
        assert ws["F38"].value == 67.0
        assert ws["E39"].value == 1
        assert ws["F39"].value == 70.0

    def test_labels(self):
        ws = _make_workbook().active
        assert "Town overspeed <10kph over" in str(ws["A37"].value)
        assert "Town overspeed <20kph over" in str(ws["A38"].value)
        assert "Town overspeed >20kph over" in str(ws["A39"].value)

    def test_three_month_side_present(self):
        """After the town-overspeed fix, h.behaviours carries town_*
        keys. This test verifies the code-built sheet reads them into
        the H/I/J columns."""
        # `build_history` / `build_driver_history` always return all NINE
        # behaviour kinds (6 general + 3 town). The writer iterates the
        # general kinds first (`b[kind]["total_events"]`) — so the fixture
        # must include those keys too or the writer raises KeyError.
        _zero = {"total_events": 0, "max_speed": 0.0, "avg_max_speed": 0.0}
        history = {
            "trip_count": 3,
            "behaviours": {
                "hard_braking":      dict(_zero),
                "hard_acceleration": dict(_zero),
                "hard_cornering":    dict(_zero),
                "speeding_10":       dict(_zero),
                "speeding_20":       dict(_zero),
                "speeding_over_20":  dict(_zero),
                "town_10":      {"total_events": 12, "max_speed": 59.0, "avg_max_speed": 59.0},
                "town_20":      {"total_events": 3,  "max_speed": 63.0, "avg_max_speed": 63.0},
                "town_over_20": {"total_events": 0,  "max_speed": 0.0,  "avg_max_speed": 0.0},
            },
            "stops": {"avg_count": 0, "max_count": 0, "min_count": 0,
                      "avg_seconds": 0, "max_seconds": 0, "min_seconds": 0},
            "rests": {"avg_seconds": 0, "max_seconds": 0, "min_seconds": 0},
            "yard": None,
        }
        ws = _make_workbook(history=history).active
        assert ws["H37"].value == 12
        assert ws["I37"].value == 59.0
        assert ws["J37"].value == 59.0
        assert ws["H38"].value == 3
        assert ws["H39"].value == 0


# ---------------------------------------------------------------------------
# 4. Statistics block from incidents
# ---------------------------------------------------------------------------

class TestStatisticsBlock:
    def test_four_rows_labelled(self):
        ws = _make_workbook().active
        assert ws["A48"].value == "Out of fuel event"
        assert ws["A49"].value == "Accidents"
        assert ws["A50"].value == "Tyres damaged"
        assert ws["A51"].value == "Breakdown"

    def test_accident_summary(self):
        incidents = [{
            "incident_type": "accident",
            "severity": "minor",
            "location_text": "Takoradi",
            "reported_at": datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc),
        }]
        ws = _make_workbook(incidents=incidents).active
        # _write_wrapped writes to E, and the merge is E:H
        val = str(ws["E49"].value or "")
        assert "1" in val
        assert "minor" in val
        assert "Takoradi" in val

    def test_breakdown_summary(self):
        incidents = [
            {"incident_type": "breakdown",
             "issue_label": "Faulty air system",
             "location_text": "Abreshia"},
            {"incident_type": "breakdown",
             "issue_label": "Engine belt torn",
             "location_text": "Wassa Akropong"},
        ]
        ws = _make_workbook(incidents=incidents).active
        val = str(ws["E51"].value or "")
        assert "2" in val
        assert "Faulty air system" in val
        assert "Abreshia" in val

    def test_tyres_summary(self):
        incidents = [{
            "incident_type": "tyres_damaged",
            "tyre_details": [
                {"position": 1, "side": "single", "damage": "blast"},
                {"position": 3, "side": "outer", "damage": "worn"},
            ],
        }]
        ws = _make_workbook(incidents=incidents).active
        val = str(ws["E50"].value or "")
        assert "#1" in val
        assert "#3" in val
        assert "2" in val

    def test_out_of_fuel_locations_from_events(self):
        """out_of_fuel has no top-level location_text — the locations
        live in out_of_fuel_events. _summarise_incidents must pull them
        out so the tile shows a real location."""
        incidents = [{
            "incident_type": "out_of_fuel",
            "quantity": 3,
            "out_of_fuel_events": [
                {"occurred_at": "2026-12-23T13:51:00+00:00",
                 "location_text": "Aboadze"},
                {"occurred_at": "2026-12-24T11:20:00+00:00",
                 "location_text": "Apimanim"},
            ],
        }]
        ws = _make_workbook(incidents=incidents).active
        val = str(ws["E48"].value or "")
        assert "3" in val
        assert "Aboadze" in val
        assert "Apimanim" in val

    def test_legacy_manual_fallback(self):
        """No structured incidents → falls back to the manual fields."""
        ws = _make_workbook(
            manual={"accidents": "1 (1 minor)", "breakdown": "2"},
            incidents=[],
        ).active
        assert ws["E49"].value == "1 (1 minor)"
        assert ws["E51"].value == "2"


# ---------------------------------------------------------------------------
# 5. _summarise_incidents unit tests
# ---------------------------------------------------------------------------

class TestSummariseIncidents:
    def test_empty(self):
        out = rx._summarise_incidents([])
        for k in ("out_of_fuel", "accidents", "tyres_damaged", "breakdown"):
            assert out[k] == ""

    def test_accident_singular_lookup(self):
        """The DB stores incident_type='accident' singular. The summary
        must find it — the earlier bug was searching for 'accidents'."""
        out = rx._summarise_incidents([
            {"incident_type": "accident", "severity": "major",
             "location_text": "Awasa"},
        ])
        assert "1" in out["accidents"]
        assert "major" in out["accidents"]
        assert "Awasa" in out["accidents"]

    def test_multiple_accidents_major_minor_counts(self):
        out = rx._summarise_incidents([
            {"incident_type": "accident", "severity": "major"},
            {"incident_type": "accident", "severity": "minor"},
            {"incident_type": "accident", "severity": "minor"},
        ])
        assert "3" in out["accidents"]
        assert "1 major" in out["accidents"]
        assert "2 minor" in out["accidents"]

    def test_tyre_format(self):
        out = rx._summarise_incidents([{
            "incident_type": "tyres_damaged",
            "tyre_details": [
                {"position": 1, "side": "single", "damage": "blast"},
                {"position": 3, "side": "outer", "damage": "worn"},
                {"position": 12, "side": "inner", "damage": "blast"},
            ],
        }])
        assert "3" in out["tyres_damaged"]
        assert "#1" in out["tyres_damaged"]
        assert "#3" in out["tyres_damaged"]

    def test_breakdown_format(self):
        out = rx._summarise_incidents([
            {"incident_type": "breakdown",
             "issue_label": "Air system", "location_text": "Abreshia"},
        ])
        assert "1" in out["breakdown"]
        assert "Air system" in out["breakdown"]
        assert "Abreshia" in out["breakdown"]

    def test_out_of_fuel_sorted_chronologically(self):
        out = rx._summarise_incidents([{
            "incident_type": "out_of_fuel",
            "quantity": 3,
            "out_of_fuel_events": [
                {"occurred_at": "2026-12-24T11:20:00+00:00",
                 "location_text": "Apimanim"},
                {"occurred_at": "2026-12-23T13:51:00+00:00",
                 "location_text": "Aboadze"},
            ],
        }])
        # The events must be sorted by time — 12-23 before 12-24.
        assert out["out_of_fuel"].index("12-23") < out["out_of_fuel"].index("12-24")


# ---------------------------------------------------------------------------
# 6. Signatures — anchors
# ---------------------------------------------------------------------------

class TestSignatureAnchors:
    def _sig_data_url(self):
        # A 1x1 transparent PNG — smallest valid image.
        import base64
        png = bytes([
            0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,
            0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
            0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
            0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
            0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41,
            0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
            0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00,
            0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
            0x42, 0x60, 0x82,
        ])
        return "data:image/png;base64," + base64.b64encode(png).decode()

    def test_driver_signature_sets_value_or_image(self):
        sig = self._sig_data_url()
        ws = _make_workbook(manual={
            "signature": sig,
            "signature_kind": "image",
        }).active
        # Either an image is anchored (in ws._images) OR the cell C64
        # holds the raw data URL if PIL isn't available.
        has_img = len(getattr(ws, "_images", [])) > 0
        cell_val = str(ws["C64"].value or "")
        assert has_img or cell_val == sig

    def test_officer_signature_on_row_69(self):
        sig = self._sig_data_url()
        ws = _make_workbook(manual={
            "officer_signature": sig,
            "officer_signature_kind": "image",
        }).active
        has_img = len(getattr(ws, "_images", [])) > 0
        cell_val = str(ws["C69"].value or "")
        assert has_img or cell_val == sig


# ---------------------------------------------------------------------------
# 7. Comments / maintenance wrapped
# ---------------------------------------------------------------------------

class TestWrappedFields:
    def test_comments_written_to_c59(self):
        ws = _make_workbook(manual={"comments": "Line one\nLine two"}).active
        assert ws["C59"].value == "Line one\nLine two"
        assert ws["C59"].alignment.wrap_text is True

    def test_maintenance_written_to_c54(self):
        ws = _make_workbook(manual={
            "maintenance_issues": "Oil change needed",
        }).active
        assert ws["C54"].value == "Oil change needed"
        assert ws["C54"].alignment.wrap_text is True


# ---------------------------------------------------------------------------
# 8. fill_template produces a valid workbook
# ---------------------------------------------------------------------------

class TestFillTemplateRoundtrip:
    def test_fill_template_saves_valid_file(self, tmp_path):
        out = tmp_path / "out.xlsx"
        rx.fill_template(
            out,
            truck_id="GN 4958-22",
            driver_name="Test Driver 2",
            trip_start=datetime(2026, 12, 18, 17, 28, 6, tzinfo=timezone.utc),
            trip_end=datetime(2026, 12, 21, 12, 34, 46, tzinfo=timezone.utc),
            stops=_empty_stops(),
            events=_empty_events(),
            yard=None,
            history=None,
            town_overspeed=_empty_town_overspeed(),
            manual={},
            incidents=None,
        )
        assert out.exists()
        wb = load_workbook(out)
        ws = wb["Sheet1"]
        # Metadata was written.
        assert ws["D4"].value is not None  # "Report Generated" value
        assert ws["D8"].value == "GN 4958-22"
        assert ws["D9"].value == "Test Driver 2"