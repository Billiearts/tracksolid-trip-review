from __future__ import annotations

import base64
import io
import json
import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.drawing.spreadsheet_drawing import OneCellAnchor, AnchorMarker
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter, column_index_from_string
from openpyxl.utils.units import pixels_to_EMU

from report_analysis import FMT, YARD_STATIONS, utc_str


log = logging.getLogger(__name__)

try:
    from PIL import Image as _PILImage  # noqa: F401
    _PIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    _PIL_AVAILABLE = False
    log.warning(
        "Pillow is not installed — signatures will fall back to text. "
        "Add 'Pillow' to requirements.txt and redeploy."
    )


DURATION_FORMAT = "[h]:mm:ss"
FMT_DT = "%Y-%m-%d %H:%M:%S"

YARD_STATION_LABELS = {
    "maintenance": "Time at Maintenance",
    "waybill":     "Time for Waybill",
    "fueling":     "Time for Fueling",
    "loading":     "Time for Loading",
    "weighing":    "Time for weighing",
    "waiting":     "Time at Waiting (Dispatch)",
}

BOARD_TEXT_FIELDS = (
    (("Maintenance side", "Maintenance"), "maintenance_issues"),
    (("Comments",),                       "comments"),
)

SIG_IMAGE_MAX_W_PX = 220
SIG_IMAGE_MAX_H_PX = 60

_DEFAULT_COL_WIDTH_CHARS = 8.43
_DEFAULT_ROW_HEIGHT_PT   = 15.0

_WRAP_CHARS_PER_LINE = 50
_LINE_HEIGHT_PT      = 15.0
_ROW_PADDING_PT      = 4.0
_MAX_ROW_HEIGHT_PT   = 409.0

# Town-overspeed rows — added to the Driver Behaviour block on both
# sides (This Trip + Previous 3 months). Labels mirror the six speeding
# rows (no-space 'kph'); the preview uses a space — one is cosmetic.
TOWN_ROWS = (
    ("town_10",      "Town overspeed <10kph over"),
    ("town_20",      "Town overspeed <20kph over"),
    ("town_over_20", "Town overspeed >20kph over"),
)

# ---------------------------------------------------------------------------
# Layout constants (reconstructed from Trip review template_original.xlsx)
# ---------------------------------------------------------------------------
#
#   Row 1      : title, G1:K1 merged
#   Rows 4-9   : metadata label A:C merged, value D:F merged
#   Row 12     : "Before Trip" (E12:F13), "Previous 3 months" (H12:J12)
#   Row 13     : "Yard Operations" heading (A13:B13), 3-month col headers
#   Rows 14-20 : yard station rows (label A:D merged, Hours in F)
#   Row 23     : "This Trip" (E23:F24), "Previous 3 months" (H23:J23)
#   Row 24     : "Rest and Breaks" heading (A24:D24), col headers
#   Rows 25-27 : rest/stops rows
#   Row 29     : "Previous 3 months" (H29:J29)
#   Row 30     : "Driver Behaviour" heading + col headers
#   Rows 31-36 : six behaviour rows
#   Rows 37-39 : three town-overspeed rows
#   Rows 41-45 : Notes 1-5
#   Row 47     : "Statistics" heading
#   Rows 48-51 : stats rows (A:B merged label, E value, H border)
#   Row 53     : "Maintenance" heading
#   Rows 54-57 : maintenance block (merged C54:H57)
#   Row 59     : "Comments" heading
#   Rows 60-63 : comments block (merged C59:H62 — wait, header row 59)
#   Row 64-67  : driver signature block (merged C64:H67)
#   Row 69-72  : officer signature block (merged C69:H72)

_COL_WIDTHS = {
    "A": 10.109375,
    "E": 9.44140625,
    "H": 11.77734375,
    "I": 12.6640625,
    "J": 13.88671875,
}

_ROW_HEIGHTS = {
    1: 25.8,
    4: 15.6, 5: 15.6, 6: 15.6, 7: 15.6, 8: 15.6, 9: 15.6,
    13: 21.6,
    14: 16.2,
    24: 15.6,
    30: 15.6,
    44: 15.6,
}


# ---------------------------------------------------------------------------
# Style builders
# ---------------------------------------------------------------------------

_THIN = Side(style="thin")

# A border that has specific sides set. We compose them per call because
# the original grid is per-cell (a merge's outline lives on the cells of
# the merged range, not just the top-left).
def _bd(left: bool = False, right: bool = False,
        top: bool = False, bottom: bool = False) -> Border:
    return Border(
        left=_THIN if left else None,
        right=_THIN if right else None,
        top=_THIN if top else None,
        bottom=_THIN if bottom else None,
    )


_FONT_TITLE    = Font(bold=True, size=20)
_FONT_HEADING  = Font(bold=True, size=12)
_FONT_LABEL    = Font(size=12)
_FONT_SUBLABEL = Font(size=11)
_FONT_NOTE     = Font(size=9)
_FONT_COLHEAD  = Font(size=9)

_ALIGN_LEFT_CENTER   = Alignment(horizontal="left",   vertical="center")
_ALIGN_CENTER_CENTER = Alignment(horizontal="center", vertical="center")
_ALIGN_CENTER_WRAP   = Alignment(horizontal="center", vertical="center",
                                 wrap_text=True)


# ---------------------------------------------------------------------------
# Low-level cell helpers
# ---------------------------------------------------------------------------

def _merge(ws, spec: str):
    ws.merge_cells(spec)


def _set(ws, coord: str, value, *, font=None, alignment=None,
         number_format=None):
    cell = ws[coord]
    if value is not None:
        cell.value = value
    if font is not None:
        cell.font = font
    if alignment is not None:
        cell.alignment = alignment
    if number_format:
        cell.number_format = number_format
    return cell


def _border(ws, coord: str, *, left=False, right=False,
            top=False, bottom=False):
    """Apply a border to one cell with only the listed sides."""
    ws[coord].border = _bd(left=left, right=right, top=top, bottom=bottom)


def _border_box(ws, min_col: int, max_col: int, min_row: int, max_row: int):
    """Draw a thin box around a rectangular range (inclusive).

    Interior cells get their top/bottom/left/right edges set so the box
    is visually continuous even when the range is merged. This matches
    the original template — it bordered every cell in the merged range.
    """
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            coord = f"{get_column_letter(c)}{r}"
            left   = (c == min_col)
            right  = (c == max_col)
            top    = (r == min_row)
            bottom = (r == max_row)
            _border(ws, coord, left=left, right=right,
                    top=top, bottom=bottom)


def _border_bottom_only(ws, min_col: int, max_col: int, row: int):
    """Draw a thin bottom edge under a merged label row (the '-'T--'
    pattern the original used for label cells)."""
    for c in range(min_col, max_col + 1):
        _border(ws, f"{get_column_letter(c)}{row}", bottom=True)


def _write_at(ws, row, column, value, number_format=None):
    if row is None:
        return
    coord = f"{column}{row}"
    for mr in ws.merged_cells.ranges:
        if coord in mr:
            anchor = str(mr).split(":")[0]
            if anchor != coord:
                coord = anchor
            break
    ws[coord] = value
    if number_format:
        ws[coord].number_format = number_format


def _write_wrapped(ws, row, column, value,
                   chars_per_line=_WRAP_CHARS_PER_LINE,
                   horizontal="center",
                   vertical="center"):
    if row is None:
        return
    coord = f"{column}{row}"
    for mr in ws.merged_cells.ranges:
        if coord in mr:
            anchor = str(mr).split(":")[0]
            if anchor != coord:
                coord = anchor
            break
    ws[coord] = value
    ws[coord].alignment = Alignment(
        wrap_text=True, vertical=vertical, horizontal=horizontal,
    )

    text = "" if value is None else str(value)
    if not text:
        return
    line_count = 0
    for segment in text.split("\n"):
        if not segment:
            line_count += 1
            continue
        line_count += max(1, math.ceil(len(segment) / chars_per_line))

    needed_pt = min(
        _MAX_ROW_HEIGHT_PT,
        line_count * _LINE_HEIGHT_PT + _ROW_PADDING_PT,
    )
    target_col = column_index_from_string(re.match(r"[A-Z]+", coord).group(0))
    merge = None
    for mr in ws.merged_cells.ranges:
        if (mr.min_row <= row <= mr.max_row
                and mr.min_col <= target_col <= mr.max_col):
            merge = mr
            break
    if merge is None:
        rd = ws.row_dimensions.get(row)
        current = float(rd.height) if (rd is not None and rd.height) else 0.0
        if needed_pt > current:
            ws.row_dimensions[row].height = needed_pt
        return
    n_rows = merge.max_row - merge.min_row + 1
    current_total = 0.0
    for r in range(merge.min_row, merge.max_row + 1):
        rd = ws.row_dimensions.get(r)
        current_total += (float(rd.height) if (rd is not None and rd.height)
                          else _DEFAULT_ROW_HEIGHT_PT)
    if current_total >= needed_pt:
        return
    extra = needed_pt - current_total
    per_row = extra / n_rows
    for r in range(merge.min_row, merge.max_row + 1):
        rd = ws.row_dimensions.get(r)
        base = (float(rd.height) if (rd is not None and rd.height)
                else _DEFAULT_ROW_HEIGHT_PT)
        ws.row_dimensions[r].height = base + per_row


def _duration(seconds):
    try:
        s = float(seconds or 0)
    except (TypeError, ValueError):
        s = 0.0
    return s / 86400.0


def _blank_to_none(v):
    if v is None:
        return None
    if isinstance(v, str) and v.strip() == "":
        return None
    return v

# ---------------------------------------------------------------------------
# Incident summary strings (for the Statistics block)
# ---------------------------------------------------------------------------
# `computed["incidents"]` is a list of dicts shaped by
# services.incidents._row_to_incident() — keys we use:
#   incident_type, severity, issue_label / issue_code, quantity,
#   out_of_fuel_events[{occurred_at, location_text}], tyre_details
#   [{position, side, damage}], location_text, notes, reported_at.
#
# The Statistics rows in the Excel have always been free-text — we
# replace them with one-line summaries built from those structured
# incidents, and fall back to the legacy `manual` field when there are
# no structured incidents on the report.

_SEV_ORDER = {"minor": 0, "major": 1}


def _short_dt(iso: str | None) -> str:
    """'2026-12-19T14:30:00+00:00' -> '12-19 14:30'."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)[:16]
    return dt.strftime("%m-%d %H:%M")


def _incidents_of(incidents, itype) -> list[dict]:
    return [i for i in (incidents or [])
            if (i.get("incident_type") or "") == itype]


def _summarise_incidents(incidents) -> dict[str, str]:
    """Build one-line summaries for each of the four Statistics rows.

    Returns {"out_of_fuel": "...", "accidents": "...",
             "tyres_damaged": "...", "breakdown": "..."}.
    Empty string when the type has no incidents.
    """
    out = {
        "out_of_fuel":   "",
        "accidents":     "",
        "tyres_damaged": "",
        "breakdown":     "",
    }

    # --- Out of fuel ---------------------------------------------------
    oof = _incidents_of(incidents, "out_of_fuel")
    if oof:
        # Total events across all out-of-fuel incident rows.
        total_events = 0
        event_bits: list[str] = []
        for inc in oof:
            events = inc.get("out_of_fuel_events") or []
            total_events += (inc.get("quantity") or len(events) or 0)
            for ev in events:
                when = _short_dt(ev.get("occurred_at"))
                where = (ev.get("location_text") or "").strip()
                if when and where:
                    event_bits.append(f"{when} @ {where}")
                elif where:
                    event_bits.append(where)
                elif when:
                    event_bits.append(when)
        if total_events and event_bits:
            event_bits.sort()
            out["out_of_fuel"] = (
                f"{total_events} ({'; '.join(event_bits)})"
            )
        elif total_events:
            out["out_of_fuel"] = str(total_events)

    # --- Accidents -----------------------------------------------------
    acc = _incidents_of(incidents, "accident")
    if acc:
        sev_counts = {"minor": 0, "major": 0}
        locs: list[str] = []
        for inc in acc:
            sev = (inc.get("severity") or "").lower()
            if sev in sev_counts:
                sev_counts[sev] += 1
            loc = (inc.get("location_text") or "").strip()
            if loc:
                locs.append(loc)
        bits = []
        for sev in ("major", "minor"):
            if sev_counts[sev]:
                bits.append(f"{sev_counts[sev]} {sev}")
        summary = str(len(acc))
        if bits:
            summary += " (" + ", ".join(bits) + ")"
        if locs:
            summary += " @ " + ", ".join(sorted(set(locs)))
        out["accidents"] = summary

    # --- Tyres damaged -------------------------------------------------
    tyres = _incidents_of(incidents, "tyres_damaged")
    if tyres:
        # Aggregate every tyre row across incidents; dedupe on
        # (position, side).
        seen: dict[tuple[int, str], dict] = {}
        for inc in tyres:
            for t in (inc.get("tyre_details") or []):
                try:
                    pos = int(t.get("position"))
                except (TypeError, ValueError):
                    continue
                side   = (t.get("side") or "").strip().lower()
                damage = (t.get("damage") or "").strip().lower()
                if not side or not damage:
                    continue
                seen[(pos, side)] = {"damage": damage}
        if seen:
            tyre_bits = [
                f"#{pos} {side[0].upper()}/{d['damage'][0].upper()}"
                for (pos, side), d in sorted(seen.items())
            ]
            out["tyres_damaged"] = (
                f"{len(tyre_bits)} — " + ", ".join(tyre_bits)
            )
        else:
            out["tyres_damaged"] = str(len(tyres))

    # --- Breakdown -----------------------------------------------------
    brk = _incidents_of(incidents, "breakdown")
    if brk:
        bits = []
        for inc in brk:
            label = (inc.get("issue_label")
                     or inc.get("issue_code") or "").strip()
            loc = (inc.get("location_text") or "").strip()
            if label and loc:
                bits.append(f"{label} @ {loc}")
            elif label:
                bits.append(label)
            elif loc:
                bits.append(loc)
        if bits:
            out["breakdown"] = f"{len(brk)} — " + "; ".join(bits)
        else:
            out["breakdown"] = str(len(brk))

    return out

# ---------------------------------------------------------------------------
# Signatures
# ---------------------------------------------------------------------------

_DATA_URL_PNG_RE = re.compile(
    r"^data:image/(png|jpeg|jpg);base64,(.+)$", re.DOTALL
)


def _is_image_signature(kind_field, sig_value):
    if (kind_field or "").strip().lower() != "image":
        return False, None
    value = (sig_value or "").strip()
    m = _DATA_URL_PNG_RE.match(value)
    if not m:
        return False, None
    try:
        raw = base64.b64decode(m.group(2))
    except (ValueError, TypeError):
        return False, None
    return True, raw


def _col_width_px(ws, col_letter):
    dim = ws.column_dimensions.get(col_letter)
    if dim is not None and dim.width:
        char_w = float(dim.width)
    else:
        char_w = _DEFAULT_COL_WIDTH_CHARS
    return int(round(char_w * 7 + 5))


def _row_height_px(ws, row, fallback_pt=None):
    dim = ws.row_dimensions.get(row)
    if dim is not None and dim.height:
        points = float(dim.height)
    elif fallback_pt:
        points = float(fallback_pt)
    else:
        points = _DEFAULT_ROW_HEIGHT_PT
    return int(round(points * 4 / 3))


def _effective_row_px(ws, row):
    dim = ws.row_dimensions.get(row)
    if dim is not None and dim.height:
        points = float(dim.height)
    else:
        points = _DEFAULT_ROW_HEIGHT_PT
    return int(round(points * 4 / 3))


def _embed_signature(ws, row, image_bytes, col_start="C", col_end="H"):
    if not _PIL_AVAILABLE:
        log.error("Cannot embed signature at row %d: Pillow not installed.", row)
        return

    try:
        img = XLImage(io.BytesIO(image_bytes))
    except Exception as exc:
        log.warning("could not build signature image: %s", exc)
        return

    w, h = img.width, img.height
    if not w or not h:
        log.warning("signature image has zero dimension: %r×%r", w, h)
        return
    if w > SIG_IMAGE_MAX_W_PX:
        scale = SIG_IMAGE_MAX_W_PX / w
        w = int(w * scale)
        h = int(h * scale)
    if h > SIG_IMAGE_MAX_H_PX:
        scale = SIG_IMAGE_MAX_H_PX / h
        h = int(h * scale)
        w = int(w * scale)
    img.width = w
    img.height = h

    cs = column_index_from_string(col_start)
    ce = column_index_from_string(col_end)
    if ce < cs:
        cs, ce = ce, cs

    # Signature block spans 4 rows (matching the C69:H72 merge).
    block_rows = 4
    block_h_px = sum(_effective_row_px(ws, r)
                     for r in range(row, row + block_rows))
    total_width_px = sum(_col_width_px(ws, get_column_letter(c))
                         for c in range(cs, ce + 1))

    x_off_px = max(0, (total_width_px - w) // 2)
    y_off_px = max(0, (block_h_px - h) // 2)

    marker = AnchorMarker(
        col=cs - 1,
        colOff=pixels_to_EMU(x_off_px),
        row=row - 1,
        rowOff=pixels_to_EMU(y_off_px),
    )
    size = XDRPositiveSize2D(pixels_to_EMU(w), pixels_to_EMU(h))
    anchor = OneCellAnchor(_from=marker, ext=size)

    try:
        ws.add_image(img, anchor)
        log.info("embedded signature at row %d (%d×%d px)", row, w, h)
    except Exception as exc:
        log.warning("could not add signature image: %s", exc)


# ---------------------------------------------------------------------------
# Layout — build one sheet, then fill
# ---------------------------------------------------------------------------

def _build_layout(ws):
    """Create labels, merges, column widths, static headers and the
    exact border grid of the original template."""

    # Column widths
    for col, w in _COL_WIDTHS.items():
        ws.column_dimensions[col].width = w

    # Row heights
    for r, h in _ROW_HEIGHTS.items():
        ws.row_dimensions[r].height = h

    # ---- Title ---------------------------------------------------------
    _merge(ws, "G1:K1")
    _set(ws, "G1", "Haulage Trip Review ",
         font=_FONT_TITLE, alignment=_ALIGN_CENTER_CENTER)

    # ---- Metadata (rows 4-9) ------------------------------------------
    meta_labels = [
        ("Report Generated:",      4),
        ("Trip Start Date/Time:",  5),
        ("Trip End Date/Time:",    6),
        ("Waybill No:",            7),
        ("Truck ID:",              8),
        ("Drivers Name:",          9),
    ]
    for text, row in meta_labels:
        _merge(ws, f"A{row}:C{row}")
        _merge(ws, f"D{row}:F{row}")
        _set(ws, f"A{row}", text, font=_FONT_LABEL,
             alignment=_ALIGN_LEFT_CENTER)
        # Border: bottom-only on the label cell (A), full box on the value
        # cell (D:F), which means every cell in D:F gets its sides set.
        _border_bottom_only(ws, 1, 3, row)     # A:C
        _border_box(ws, 4, 6, row, row)        # D:F

    # ---- Yard Operations ----------------------------------------------
    _merge(ws, "E12:F13")
    _merge(ws, "H12:J12")
    _set(ws, "E12", "Before Trip", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)
    _set(ws, "H12", "Previous 3 months", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)

    _merge(ws, "A13:B13")
    _set(ws, "A13", "Yard Operations", font=_FONT_HEADING)
    _set(ws, "H13", "Average per visit", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "I13", "Longest  / Largest", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "J13", "Shortest / Smallest", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)

    yard_rows = [
        ("Time at Maintenance",          14),
        ("Time for Waybill",             15),
        ("Time for Fueling",             16),
        ("Time for Loading",             17),
        ("Time for weighing",            18),
        ("Time at Waiting (Dispatch)",   19),
        ("Total Yard Time",              20),
    ]
    for label, row in yard_rows:
        _merge(ws, f"A{row}:D{row}")
        _set(ws, f"A{row}", label, font=_FONT_SUBLABEL,
             alignment=_ALIGN_LEFT_CENTER)
        _set(ws, f"F{row}", "Hours", font=_FONT_SUBLABEL)
        # Border: box only on E, H, I, J (the value cells).
        _border_box(ws, 5, 5, row, row)   # E
        _border_box(ws, 8, 8, row, row)   # H
        _border_box(ws, 9, 9, row, row)   # I
        _border_box(ws, 10, 10, row, row) # J

    # ---- Rest and Breaks ----------------------------------------------
    _merge(ws, "E23:F24")
    _merge(ws, "H23:J23")
    _set(ws, "E23", "This Trip", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)
    _set(ws, "H23", "Previous 3 months", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)

    _merge(ws, "A24:D24")
    _set(ws, "A24", "Rest and Breaks", font=_FONT_HEADING)
    _set(ws, "H24", "Average per trip", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "I24", "Longest  / Largest", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "J24", "Shortest / Smallest", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)

    rest_rows = [
        ("Duration of Manditory rest break",    25, True),
        ("Number of stops exceeding 5 mins",    26, False),
        ("Duration of stops exceeding 5 mins",  27, True),
    ]
    for label, row, has_hours in rest_rows:
        _merge(ws, f"A{row}:D{row}")
        _set(ws, f"A{row}", label, font=_FONT_SUBLABEL,
             alignment=_ALIGN_LEFT_CENTER)
        if has_hours:
            _set(ws, f"F{row}", "Hours", font=_FONT_SUBLABEL)
        _border_bottom_only(ws, 1, 4, row)     # A:D bottom
        _border_box(ws, 5, 5, row, row)        # E
        _border_box(ws, 8, 8, row, row)        # H
        _border_box(ws, 9, 9, row, row)        # I
        _border_box(ws, 10, 10, row, row)      # J

    # ---- Driver Behaviour ---------------------------------------------
    _merge(ws, "H29:J29")
    _set(ws, "H29", "Previous 3 months", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)

    _set(ws, "A30", "Driver Behaviour", font=_FONT_HEADING)
    _set(ws, "E30", "Events", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_CENTER)
    _set(ws, "F30", "Max Sped", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "H30", "Total Events", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "I30", "Max Sped", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)
    _set(ws, "J30", "Average Max", font=_FONT_COLHEAD,
         alignment=_ALIGN_CENTER_WRAP)

    behaviour_rows = [
        ("Hard breaking (Note 1)",                              31),
        ("Hard acceleration (Note 1)",                          32),
        ("Hard cornering (Note 2)",                             33),
        ("Speeding event <10kph over, > 20 secs (Note 3)",      34),
        ("Speeding event <20kph over, > 20 secs (Note 4)",      35),
        ("Speeding events >20kph over (Note 5)",                36),
    ]
    for label, row in behaviour_rows:
        _merge(ws, f"A{row}:D{row}")
        _set(ws, f"A{row}", label, font=_FONT_SUBLABEL,
             alignment=_ALIGN_LEFT_CENTER)
        _set(ws, f"G{row}", "kph", font=_FONT_SUBLABEL)
        _border_bottom_only(ws, 1, 4, row)
        _border_box(ws, 5, 5, row, row)   # E
        _border_box(ws, 6, 6, row, row)   # F
        _border_box(ws, 8, 8, row, row)   # H
        _border_box(ws, 9, 9, row, row)   # I
        _border_box(ws, 10, 10, row, row) # J

    # Town rows — same border pattern, no bottom-only on label (the
    # original template didn't have these rows so we match the behaviour
    # row pattern exactly).
    for i, (_kind, label) in enumerate(TOWN_ROWS):
        row = 37 + i
        _merge(ws, f"A{row}:D{row}")
        _set(ws, f"A{row}", label, font=_FONT_SUBLABEL,
             alignment=_ALIGN_LEFT_CENTER)
        _set(ws, f"G{row}", "kph", font=_FONT_SUBLABEL)
        _border_bottom_only(ws, 1, 4, row)
        _border_box(ws, 5, 5, row, row)
        _border_box(ws, 6, 6, row, row)
        _border_box(ws, 8, 8, row, row)
        _border_box(ws, 9, 9, row, row)
        _border_box(ws, 10, 10, row, row)

    # ---- Notes (41-45) ------------------------------------------------
    notes = [
        ("Note 1 - if more than 2 events in 3 months senior driver "
         "reassessment of driver behaviour "),
        ("Note 2 - if more than 2 events in 3 months senior driver "
         "reassessment of driver behaviour "),
        ("Note 3 - Automatic verbal warning, if more than 3 events in "
         "3 months written warning issued"),
        ("Note 4 - Automatic written warning, if more than 3 events in "
         "3 months termination of employment"),
        ("Note 5 - Automatic termination of employment"),
    ]
    for i, text in enumerate(notes):
        row = 41 + i
        _set(ws, f"A{row}", text, font=_FONT_NOTE)

    # ---- Statistics (47-51) -------------------------------------------
    _set(ws, "A47", "Statistics", font=_FONT_HEADING)
    stats_rows = [
        ("Out of fuel event", 48),
        ("Accidents",         49),
        ("Tyres damaged",     50),
        ("Breakdown",         51),
    ]
    for label, row in stats_rows:
        _merge(ws, f"A{row}:B{row}")
        _merge(ws, f"E{row}:H{row}")   # summary gets E..H width
        _set(ws, f"A{row}", label, font=_FONT_SUBLABEL,
             alignment=_ALIGN_LEFT_CENTER)
        # Border the merged E:H block (outline): L on E, R on H, T/B on
        # all cells in the range — same per-cell style the template used.
        _border_box(ws, 5, 8, row, row)

    # ---- Maintenance / Comments / Signatures ---------------------------
    # Each block: label row (heading in col A) + a merged C:H value box.
    # The original template draws each box with a full outline.
    blocks = [
        ("Maintenance",        53, 54, 57),   # heading row, box rows
        ("Comments",           58, 59, 62),
        ("Drivers Signature:", 63, 64, 67),
        ("Officer's Signature:", 68, 69, 72),
    ]
    for label, heading_row, box_min_row, box_max_row in blocks:
        _set(ws, f"A{heading_row}", label, font=_FONT_SUBLABEL)
        _merge(ws, f"C{box_min_row}:H{box_max_row}")
        _border_box(ws, 3, 8, box_min_row, box_max_row)   # C:H outline


def _fill_data(ws, *, truck_id, driver_name, trip_start, trip_end,
               stops, events, yard, history, town_overspeed, manual,
               incidents=None):
    """Write the dynamic values onto a sheet already built by _build_layout."""
    manual = manual or {}
    town_overspeed = town_overspeed or {}

    # ---- Metadata ------------------------------------------------------
    _write_at(ws, 4, "D", datetime.now(timezone.utc).strftime(FMT_DT))
    _write_at(ws, 5, "D",
              trip_start.strftime(FMT_DT) if trip_start else None)
    _write_at(ws, 6, "D",
              trip_end.strftime(FMT_DT) if trip_end else None)
    _write_at(ws, 7, "D", _blank_to_none(manual.get("waybill_no")))
    _write_at(ws, 8, "D", truck_id)

    effective_driver = _blank_to_none(manual.get("driver_name"))
    final_driver = (effective_driver if effective_driver is not None
                    else driver_name) or "—"
    _write_at(ws, 9, "D", final_driver)

    # ---- Yard Operations (This Trip) ----------------------------------
    if yard is not None:
        yard_row_map = {
            "maintenance": 14, "waybill": 15, "fueling": 16,
            "loading": 17, "weighing": 18, "waiting": 19,
        }
        for key, row in yard_row_map.items():
            _write_at(ws, row, "E",
                      _duration(yard["operations"][key]["total_seconds"]),
                      DURATION_FORMAT)
        _write_at(ws, 20, "E",
                  _duration(yard["total_seconds"]), DURATION_FORMAT)

    # ---- Rest and Breaks (This Trip) ----------------------------------
    _write_at(ws, 25, "E", _duration(stops["rest_break_seconds"]),
              DURATION_FORMAT)
    _write_at(ws, 26, "E", stops["count"])
    _write_at(ws, 27, "E", _duration(stops["total_seconds"]),
              DURATION_FORMAT)

    # ---- Driver Behaviour (This Trip) ---------------------------------
    c, m = events["counts"], events["max_speed"]
    this_trip_behaviour = [
        ("hard_braking",      31),
        ("hard_acceleration", 32),
        ("hard_cornering",    33),
        ("speeding_10",       34),
        ("speeding_20",       35),
        ("speeding_over_20",  36),
    ]
    for kind, row in this_trip_behaviour:
        _write_at(ws, row, "E", c[kind])
        _write_at(ws, row, "F", round(m[kind], 1))

    town_c = town_overspeed.get("counts") or {}
    town_m = town_overspeed.get("max_speed") or {}
    for i, (kind, _label) in enumerate(TOWN_ROWS):
        row = 37 + i
        _write_at(ws, row, "E", town_c.get(kind, 0))
        _write_at(ws, row, "F", round(town_m.get(kind, 0.0), 1))

    # ---- 3-month history ----------------------------------------------
    if history and history["trip_count"] > 0:
        h = history

        if h.get("yard"):
            yh = h["yard"]
            yard_row_map = {
                "maintenance": 14, "waybill": 15, "fueling": 16,
                "loading": 17, "weighing": 18, "waiting": 19,
            }
            for key, row in yard_row_map.items():
                op = yh["operations"][key]
                _write_at(ws, row, "H",
                          _duration(op["avg_seconds"]), DURATION_FORMAT)
                _write_at(ws, row, "I",
                          _duration(op["max_seconds"]), DURATION_FORMAT)
                _write_at(ws, row, "J",
                          _duration(op["min_seconds"]), DURATION_FORMAT)
            _write_at(ws, 20, "H",
                      _duration(yh["avg_total_seconds"]), DURATION_FORMAT)
            _write_at(ws, 20, "I",
                      _duration(yh["max_total_seconds"]), DURATION_FORMAT)
            _write_at(ws, 20, "J",
                      _duration(yh["min_total_seconds"]), DURATION_FORMAT)

        _write_at(ws, 25, "H", _duration(h["rests"]["avg_seconds"]),
                  DURATION_FORMAT)
        _write_at(ws, 25, "I", _duration(h["rests"]["max_seconds"]),
                  DURATION_FORMAT)
        _write_at(ws, 25, "J", _duration(h["rests"]["min_seconds"]),
                  DURATION_FORMAT)

        _write_at(ws, 26, "H", round(h["stops"]["avg_count"], 1))
        _write_at(ws, 26, "I", h["stops"]["max_count"])
        _write_at(ws, 26, "J", h["stops"]["min_count"])

        _write_at(ws, 27, "H", _duration(h["stops"]["avg_seconds"]),
                  DURATION_FORMAT)
        _write_at(ws, 27, "I", _duration(h["stops"]["max_seconds"]),
                  DURATION_FORMAT)
        _write_at(ws, 27, "J", _duration(h["stops"]["min_seconds"]),
                  DURATION_FORMAT)

        b = h["behaviours"]
        for kind, row in this_trip_behaviour:
            _write_at(ws, row, "H", b[kind]["total_events"])
            _write_at(ws, row, "I", round(b[kind]["max_speed"], 1))
            _write_at(ws, row, "J", round(b[kind]["avg_max_speed"], 1))

        for i, (kind, _label) in enumerate(TOWN_ROWS):
            row = 37 + i
            entry = b.get(kind) or {}
            _write_at(ws, row, "H", entry.get("total_events", 0))
            _write_at(ws, row, "I", round(entry.get("max_speed", 0.0), 1))
            _write_at(ws, row, "J",
                      round(entry.get("avg_max_speed", 0.0), 1))

    # ---- Statistics ---------------------------------------------------
    # Structured incidents (authoritative) first; fall back to the
    # legacy free-text `manual` fields when a report predates the
    # structured-incidents feature (computed["incidents"] empty).
    incident_summary = _summarise_incidents(incidents or [])
    for label, key, row in (
        ("Out of fuel event", "out_of_fuel",    48),
        ("Accidents",         "accidents",      49),
        ("Tyres damaged",     "tyres_damaged",  50),
        ("Breakdown",         "breakdown",      51),
    ):
        summary = (incident_summary.get(key) or "").strip()
        val = summary or _blank_to_none(manual.get(key))
        if val is None:
            continue
        # Wrapped — long summaries (e.g. the out-of-fuel events list)
        # grow the row height; borders/merges stay put.
        _write_wrapped(ws, row, "E", val)

    # ---- Maintenance / Comments (wrapped) -----------------------------
    val_m = _blank_to_none(manual.get("maintenance_issues"))
    if val_m is not None:
        _write_wrapped(ws, 54, "C", val_m)

    val_c = _blank_to_none(manual.get("comments"))
    if val_c is not None:
        _write_wrapped(ws, 59, "C", val_c)

    # ---- Signatures ---------------------------------------------------
    is_img, img_bytes = _is_image_signature(
        manual.get("signature_kind"), manual.get("signature"),
    )
    if is_img and img_bytes and _PIL_AVAILABLE:
        _embed_signature(ws, 64, img_bytes, col_start="C", col_end="H")
    else:
        signature = _blank_to_none(manual.get("signature"))
        if signature is not None:
            _write_wrapped(ws, 64, "C", signature)

    is_img_o, img_bytes_o = _is_image_signature(
        manual.get("officer_signature_kind"),
        manual.get("officer_signature"),
    )
    if is_img_o and img_bytes_o and _PIL_AVAILABLE:
        _embed_signature(ws, 69, img_bytes_o, col_start="C", col_end="H")
    else:
        officer_sig = _blank_to_none(manual.get("officer_signature"))
        if officer_sig is not None:
            _write_wrapped(ws, 69, "C", officer_sig)


# ---------------------------------------------------------------------------
# Public API — build (single) and bulk
# ---------------------------------------------------------------------------

def build_workbook(*, truck_id, driver_name, trip_start, trip_end,
                   stops, events, yard, history, town_overspeed=None,
                   manual=None, incidents=None):
    """Create a fresh workbook with one filled sheet. No template."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    _build_layout(ws)
    _fill_data(
        ws,
        truck_id=truck_id, driver_name=driver_name,
        trip_start=trip_start, trip_end=trip_end,
        stops=stops, events=events, yard=yard, history=history,
        town_overspeed=town_overspeed, manual=manual,
        incidents=incidents,
    )
    return wb


def fill_template(output_path, *, truck_id, driver_name,
                  trip_start, trip_end, stops, events, yard, history,
                  town_overspeed=None, manual=None, incidents=None):
    """Backwards-compatible entry point: builds the workbook in code and
    writes it to `output_path`. The `template_path` argument is gone —
    the sheet is now created from scratch."""
    wb = build_workbook(
        truck_id=truck_id, driver_name=driver_name,
        trip_start=trip_start, trip_end=trip_end,
        stops=stops, events=events, yard=yard, history=history,
        town_overspeed=town_overspeed, manual=manual,
        incidents=incidents,
    )
    wb.save(output_path)


_SHEET_NAME_BAD_CHARS = set('[]:*?/\\')


def _sanitise_sheet_name(name, existing):
    base = "".join(
        "_" if (ch in _SHEET_NAME_BAD_CHARS or ord(ch) < 32) else ch
        for ch in (name or "Report")
    ).strip() or "Report"
    base = base[:31]
    if base not in existing:
        existing.add(base)
        return base
    for n in range(2, 1000):
        suffix = f" ({n})"
        candidate = base[: 31 - len(suffix)] + suffix
        if candidate not in existing:
            existing.add(candidate)
            return candidate
    fallback = "Sheet" + str(len(existing) + 1)
    existing.add(fallback)
    return fallback


def _sheet_label_for(report: dict, naming_field: str) -> str:
    if naming_field == "driver":
        name = (report.get("driver_name") or "").strip()
        if name:
            return name
    return report.get("truck_id") or "Report"


def write_bulk_excel(reports, output_path,
                     per_trip_manual=None, naming_field="truck"):
    """Build one sheet per report from scratch (no template copy)."""
    if not reports:
        raise ValueError("write_bulk_excel: reports list is empty")
    if naming_field not in ("truck", "driver"):
        naming_field = "truck"
    per_trip_manual = per_trip_manual or {}

    wb = Workbook()
    default_ws = wb.active
    default_ws.title = "_placeholder"

    used_names = set()
    sheet_meta = []
    for i, report in enumerate(reports):
        desired = _sheet_label_for(report, naming_field)
        target_name = _sanitise_sheet_name(desired, used_names)
        if target_name in ("Sheet1", "_placeholder"):
            target_name = _sanitise_sheet_name(
                f"{desired} (trip)", used_names)

        ws = wb.create_sheet(title=target_name)
        _build_layout(ws)
        _fill_data(
            ws,
            truck_id=report["truck_id"],
            driver_name=report.get("driver_name") or "",
            trip_start=report.get("trip_start"),
            trip_end=report.get("trip_end"),
            stops=report["stops"],
            events=report["events"],
            yard=report.get("yard"),
            history=report.get("history"),
            town_overspeed=report.get("town_overspeed"),
            manual=per_trip_manual.get(str(i), {}),
            incidents=report.get("incidents"),
        )

        sheet_meta.append({
            "sheet_name":  target_name,
            "truck_id":    report["truck_id"],
            "imei":        report.get("imei"),
            "driver_id":   report.get("driver_id"),
            "driver_name": report.get("driver_name") or "",
            "trip_start":  utc_str(report["trip_start"]) if report.get("trip_start") else None,
            "trip_end":    utc_str(report["trip_end"]) if report.get("trip_end") else None,
        })

    if "_placeholder" in wb.sheetnames and len(wb.sheetnames) > 1:
        del wb["_placeholder"]

    wb.save(output_path)

    meta = {
        "kind":         "bulk",
        "naming_field": naming_field,
        "sheet_count":  len(sheet_meta),
        "sheets":       sheet_meta,
        "generated_at": utc_str(datetime.now(timezone.utc)),
    }
    try:
        output_path.with_suffix(".meta.json").write_text(
            json.dumps(meta, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("could not write bulk metadata sidecar: %s", exc)