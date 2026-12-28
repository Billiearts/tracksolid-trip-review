# dump_borders.py — dump every bordered cell from the original template.
# Run: python dump_borders.py
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

SRC = "Trip review template_original.xlsx"

wb = load_workbook(SRC)
ws = wb["Sheet1"]

def side_style(side):
    """Return a short tag for a Border side: 'thin', 'medium', 'dashed',
    'double', 'hair', 'thick', 'dotted', etc., or '' if None."""
    if side is None or side.style is None:
        return ""
    return side.style

def edge_code(b):
    """Compact code for a cell's border: first letter of each side's style,
    uppercase for left/right/top/bottom in that order. '' = none."""
    parts = []
    for s in (b.left, b.right, b.top, b.bottom):
        st = side_style(s)
        parts.append(st[:1].upper() if st else "-")
    return "".join(parts)   # e.g. "-T--" = top thin only; "TRTB" = all four

print(f"=== BORDERS in {SRC} (Sheet1) ===")
print("Legend: L=left R=right T=top B=bottom; "
      "letter = side has a style (T=thin, M=medium, D=dashed, H=hair, "
      "K=thick, O=dotted, B=double, S=slantDashDot, ...); '-' = none.")
print()

# 1. Every bordered cell, row by row.
rows_with_borders = {}
for row in ws.iter_rows():
    for cell in row:
        b = cell.border
        if b is None:
            continue
        code = edge_code(b)
        if code == "----":
            continue
        rows_with_borders.setdefault(cell.row, []).append(
            (cell.column, cell.coordinate, code)
        )

if not rows_with_borders:
    print("(no bordered cells found)")
else:
    for r in sorted(rows_with_borders):
        cells = sorted(rows_with_borders[r])
        line = ", ".join(f"{coord}={code}" for _c, coord, code in cells)
        print(f"row {r:>3}: {line}")

print()
print("=== BORDER SUMMARY BY STYLE ===")
from collections import Counter
counts = Counter()
for cells in rows_with_borders.values():
    for _c, _coord, code in cells:
        for ch in code:
            if ch != "-":
                counts[ch] += 1
for ch, n in counts.most_common():
    print(f"  {ch}: {n} edge(s)")

print()
print("=== MERGED RANGES (for reference — merged cells' border is "
      "inherited from the top-left cell) ===")
for mr in sorted(ws.merged_cells.ranges, key=lambda m: (m.min_row, m.min_col)):
    print(str(mr))

print()
print("=== BORDERED CELLS THAT ARE PART OF A MERGE ===")
# Shows which edge(s) of a merged range carry the border, useful to
# reproduce exact lines around headings/tables.
for mr in sorted(ws.merged_cells.ranges, key=lambda m: (m.min_row, m.min_col)):
    tl = ws.cell(row=mr.min_row, column=mr.min_col)
    code = edge_code(tl.border)
    if code != "----":
        print(f"  {mr}  top-left={tl.coordinate}  edges={code}")