"""Formatted xlsx workbook for the final export (moved from data/sheet_build/build_fmt.py, 10 Dec 2026).

write_workbook(path, tabs) writes one sheet per tab: header colours, auto column width and row height, wrapped text,
clickable Website / LinkedIn columns, formula-injection guard, Excel's 32,000-character cell cap, frozen header row (Sales: also Tier + Firma); feedback columns after Fragen are yellow.
Google Sheets limits are checked by sheet_limits(): 10M cells per file, 50,000 characters per cell.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

from lead_scraper.erklaerung import ROWS as ERKLAERUNG_ROWS

URL = re.compile(r'https?://\S+')
UNSURE_RX = re.compile(r'(https?://\S+) \(unsicher\)')       # LinkedIn line '<url> (unsicher)': only the URL is the link


def link_runs(line: str) -> tuple[str | None, str]:
    """(url, plain text) of one cell line: a line starting with 'http' links only its first token; a trailing
    ' (unsicher)' is plain text. (None, line) for a line without a link."""
    if not line.startswith('http'):
        return None, line
    url, _, rest = line.partition(' ')
    return url, (' ' + rest if rest else '')
BLUE = PatternFill('solid', fgColor='E8EDF7')
YELLOW = PatternFill('solid', fgColor='FFF2CC')
LINK = Font(color='1155CC', underline='single')
WRAP = Alignment(wrap_text=True, vertical='top')
CLIP = Alignment(wrap_text=False, vertical='top')
LINK_COLS = ('Website', 'website', 'LinkedIn')
CELL_CAP = 32000                      # Excel limit 32,767
SHEETS_MAX_CELLS = 10_000_000
SHEETS_MAX_CELL_CHARS = 50_000
ERKLAERUNG_HEADER = ['Bereich', 'Spalte / Begriff', 'Bedeutung', 'Werte / Beispiel']


def sheet_limits(tabs: dict[str, list[list]]) -> list[str]:
    """Warnings for Google Sheets import: > 10M cells in the file, a cell with > 50,000 characters."""
    out = []
    cells = sum(len(rows) * max((len(r) for r in rows), default=0) for rows in tabs.values())
    if cells > SHEETS_MAX_CELLS:
        out.append(f'{cells:,} cells exceed the Google Sheets limit of {SHEETS_MAX_CELLS:,} per file')
    for name, rows in tabs.items():
        long_ = sum(1 for r in rows for v in r if isinstance(v, str) and len(v) > SHEETS_MAX_CELL_CHARS)
        if long_:
            out.append(f'tab {name}: {long_} cell(s) over {SHEETS_MAX_CELL_CHARS:,} characters (cut to {CELL_CAP:,} in the xlsx)')
    return out


def clean(v) -> str:
    v = '' if v is None else str(v)
    v = ILLEGAL_CHARACTERS_RE.sub('', v)[:CELL_CAP]
    return ' ' + v if v[:1] in ('=', '+', '-', '@') else v


def _add_sheet(wb, name: str, data: list[list], row_links: dict | None = None, yellow_after: str | None = None) -> None:
    """row_links: {(row, col0): 'Sheet!A5:O9'} internal hyperlinks (row 1-based, col 0-based)."""
    rows = [[clean(v) for v in r] for r in data]
    ncol = len(rows[0])
    for r in rows:
        r.extend([''] * (ncol - len(r)))
    ws = wb.create_sheet(name)
    links = {}
    for i, r in enumerate(rows[1:], 2):
        for c, v in enumerate(r):
            if URL.fullmatch(v.strip()) and rows[0][c] in LINK_COLS:
                links[(i, c)] = v.strip()
                r[c] = v.strip()
            elif rows[0][c] == 'LinkedIn' and (m := UNSURE_RX.fullmatch(v.strip())):
                links[(i, c)] = m.group(1)                  # text stays '<url> (unsicher)', link = the URL only
                r[c] = v.strip()
    px = []
    for c in range(ncol):
        hdr = len(rows[0][c]) * 8 + 24
        body = max([max((len(x) for x in r[c].split('\n')), default=0) for r in rows[1:]] or [0]) * 7 + 16
        px.append(max(70, min(max(hdr, body), 340)))
        ws.column_dimensions[get_column_letter(c + 1)].width = px[-1] / 7
    for i, r in enumerate(rows, 1):
        ws.append(r)
        n = 1
        for c, v in enumerate(r):
            w = px[c] - 10
            if rows[0][c] == 'Quellen':
                n = max(n, len(v.split('\n')))
                continue
            n = max(n, sum(max(1, math.ceil(len(x) * 7 / w)) for x in v.split('\n')))
        ws.row_dimensions[i].height = min(15 * n + 3, 300)
        for cell in ws[i]:
            cell.alignment = CLIP if rows[0][cell.column - 1] == 'Quellen' and i > 1 else WRAP
    for (i, c), u in links.items():
        cell = ws.cell(i, c + 1)
        cell.hyperlink = u
        cell.font = LINK
    for (i, c), loc in (row_links or {}).items():
        cell = ws.cell(i, c + 1)
        cell.hyperlink = Hyperlink(ref=cell.coordinate, location=loc, display=cell.value)
        cell.font = LINK
    yi = rows[0].index(yellow_after) + 1 if yellow_after in rows[0] else None
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = YELLOW if yi is not None and c.column > yi else BLUE
    ws.freeze_panes = 'C2' if name == 'Sales' else 'A2'      # Sales: Tier + Firma and the header row stay


def write_workbook(path: Path | str, tabs: dict[str, list[list]], row_links: dict[str, dict] | None = None,
                   erklaerung: list | None = None) -> list[str]:
    """tabs: {name: rows incl. header}; the Erklärung tab is appended last. Returns the Google Sheets warnings."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, data in tabs.items():
        _add_sheet(wb, name, data, (row_links or {}).get(name), 'Fragen' if name == 'Sales' else None)
    er = [ERKLAERUNG_HEADER] + [list(r) for r in (ERKLAERUNG_ROWS if erklaerung is None else erklaerung)]
    ws = wb.create_sheet('Erklärung')
    for r in er:
        ws.append(r)
    for col, w in zip('ABCD', (12, 26, 90, 45)):
        ws.column_dimensions[col].width = w
    for i, row in enumerate(ws.iter_rows(), 1):
        n = max(1, max(math.ceil(len(str(c.value or '')) / (ws.column_dimensions[c.column_letter].width * 1.1)) for c in row))
        ws.row_dimensions[i].height = 15 * n + 3
        for c in row:
            c.alignment = WRAP
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = BLUE
    ws.freeze_panes = 'A2'
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return sheet_limits({**tabs, 'Erklärung': er})
