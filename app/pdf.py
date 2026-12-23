"""PDF helpers: render architectural pages for Claude and build the mark-up set."""

from __future__ import annotations

import contextlib
from pathlib import Path
import dataclasses
import threading
import datetime as dt
import os
import math
import re
from dataclasses import dataclass

import pymupdf

from . import calcs, office_checks
from .footprint import Footprint
from .elevation import cross_check, snap_joint_elevation
from .elevation import find_openings as find_elevation_openings
from .lintel_check import check_lintels, find_openings
from .snap import (
    skew_walls,
    roof_lines,
    under_roof,
    BEAM_TAGS,
    FOOTING_TAGS,
    SPAN_TAGS,
    Geometry,
    bracing_length_mm,
    _wall_runs,
    _run,
    drawing_scale,
    mm_to_pt,
    point_targets,
    snap_bracing,
    snap_members,
    snap_point,
    snap_span,
    snap_span_ends,
    snap_to_wall,
)
from .schemas import (
    LEVEL_NAMES,
    SHEET_TITLES,
    UPPER_SHEETS,
    Point,
    DesignAssessment,
    Element,
    GeotechReview,
    MarkupSheet,
    ScheduleItem,
    SheetKind,
    base_kind,
)

# Claude accepts up to 100 images and 32 MB per request; stay well inside both.
MAX_PAGES = int(os.environ.get("MAX_DRAWING_PAGES", "60"))
MAX_EDGE_PX = 1568  # long edge sent to Claude; keeps detail without oversizing
IMAGE_BUDGET_BYTES = 18 * 1024 * 1024  # total JPEG bytes (~24 MB once base64-encoded)


@dataclass
class PageImage:
    number: int  # 1-based page number in the uploaded set
    width: int
    height: int
    jpeg: bytes
    text: str
    dims: str = ""  # written dimensions with their positions, e.g. "4030@(0.21,0.12)"
    label: str = ""  # where it came from when several sets were uploaded, e.g. "Set B.pdf page 3"
    scale_note: str = ""  # e.g. "1:100 - 1000 mm on site = 0.0238 of the image width ..."
    outline_note: str = ""  # measured building outline on a plan, e.g. "16.3 m across x 8.9 m up the page"
    roof_note: str = ""  # the architect's dashed roof lines (eaves, ridges, hips) read from a plan


DIM_WORD = re.compile(r"^\d{3,5}$|^\d{1,2}\.\d{2,3}$")  # 4030, 11.25 (levels)


def _dimension_text(page: pymupdf.Page, limit: int = 400) -> str:
    """Written dimensions / levels on the page with their position (normalised to the
    page image, 0-1), so each number can be tied to the wall or roof edge it labels.
    'v' marks text written vertically (a dimension along a vertical line)."""
    r = page.rect
    m = page.rotation_matrix
    out = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            dx, dy = line["dir"]
            vertical = abs(dy) > abs(dx)
            if page.rotation in (90, 270):
                vertical = not vertical
            for span in line["spans"]:
                for word in span["text"].split():
                    if DIM_WORD.match(word):
                        b = span["bbox"]
                        c = pymupdf.Point((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) * m
                        out.append(f"{word}@({c.x / r.width:.2f},{c.y / r.height:.2f}){'v' if vertical else ''}")
                        if len(out) >= limit:
                            return " ".join(out)
    return " ".join(out)


def parse_page_range(spec: str, page_count: int, what: str = "drawing set") -> list[int]:
    """'3-12, 15' -> [3..12, 15] (1-based). Empty -> every page. Raises ValueError."""
    spec = (spec or "").strip()
    if not spec or spec.lower() == "all":
        return list(range(1, page_count + 1))
    spec = re.sub(r"\s*(?:-|–|to)\s*", "-", spec)  # '1 - 2', '1–2', '1 to 2' -> '1-2'
    pages: list[int] = []
    for part in re.split(r"[,;\s]+", spec):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not m:
            raise ValueError(f"Could not read page range '{part}'. Use e.g. 3-12, 15.")
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if a > b:
            a, b = b, a
        if a < 1 or b > page_count:
            raise ValueError(f"Page range '{part}' is outside the {what} (1-{page_count}).")
        pages += [p for p in range(a, b + 1) if p not in pages]
    if not pages:
        raise ValueError("No drawing pages selected.")
    return sorted(pages)


def format_ranges(pages: list[int]) -> str:
    """[3,4,5,9] -> '3-5, 9'."""
    out, start = [], None
    for i, p in enumerate(pages):
        if start is None:
            start = p
        if i == len(pages) - 1 or pages[i + 1] != p + 1:
            out.append(f"{start}-{p}" if p != start else str(p))
            start = None
    return ", ".join(out)


def extract_pages(pdf_bytes: bytes, pages: list[int]) -> bytes:
    """New PDF holding only the selected (1-based) pages, in order."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as src:
        if pages == list(range(1, src.page_count + 1)):
            return pdf_bytes
        out = pymupdf.open()
        for p in pages:
            out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
        return out.tobytes(garbage=3, deflate=True)


def check_pages(pdf_bytes: bytes, spec: str = "", name: str = "Architectural PDF") -> list[int]:
    """Validate the set and selection up front so problems show at upload time."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        count = doc.page_count
    if count == 0:
        raise ValueError(f"{name} has no pages.")
    pages = parse_page_range(spec, count)
    if len(pages) > MAX_PAGES:
        raise ValueError(
            f"{len(pages)} drawing pages selected; the limit is {MAX_PAGES}. Use 'Drawing pages "
            "to review' to pick the plans, elevations and sections (e.g. 3-12)."
        )
    return pages


def combine_pdfs(parts: list[tuple[str, bytes, list[int]]]) -> tuple[bytes, list[str]]:
    """One PDF holding the chosen pages of each uploaded document, in upload order.
    Returns (pdf, label per page: '<file> page <n>')."""
    if len(parts) == 1 and parts[0][2] == list(range(1, _count(parts[0][1]) + 1)):
        name, data, pages = parts[0]
        return data, [f"{name} page {p}" for p in pages]
    out, labels = pymupdf.open(), []
    for name, data, pages in parts:
        with pymupdf.open(stream=data, filetype="pdf") as src:
            for p in pages:
                out.insert_pdf(src, from_page=p - 1, to_page=p - 1)
                labels.append(f"{name} page {p}")
    return out.tobytes(garbage=3, deflate=True), labels


def _count(data: bytes) -> int:
    with pymupdf.open(stream=data, filetype="pdf") as d:
        return d.page_count


def _scale_note(page: pymupdf.Page) -> str:
    """How long 1000 mm on site is on this page image, so Claude can lay members out at
    their real spacing (bearers at 2200 ctrs, rafters at 900 ctrs ...)."""
    try:
        scale, how = drawing_scale(page)
        if not scale:  # no printed scale (common on CAD sets): the one the wall thicknesses give
            scale, how = drawing_scale(page, Geometry(page))
    except Exception:
        return ""
    if not scale:
        return ""
    paper = 1000 / scale * 72 / 25.4  # points on the page for 1000 mm on site
    return (f"1:{scale} ({how}) - 1000 mm on site = {paper / page.rect.width:.4f} of the image width "
            f"= {paper / page.rect.height:.4f} of its height")


def _outline_note(page: pymupdf.Page) -> str:
    """The building's overall size measured from the wall line work (plans only), so the
    roof span direction isn't guessed: trusses normally span the shorter way."""
    try:
        geo = Geometry(page)
        if not geo.usable:
            return ""
        scale, _ = drawing_scale(page, geo)
        fp = Footprint(geo)
        if not scale or not fp.ok:
            return ""
        xs = [v for h, c, lo, hi, t in fp.walls for v in ((lo, hi) if h else (c,))]
        ys = [v for h, c, lo, hi, t in fp.walls for v in ((c,) if h else (lo, hi))]
        w_mm = (max(xs) - min(xs)) / mm_to_pt(1, scale)
        h_mm = (max(ys) - min(ys)) / mm_to_pt(1, scale)
    except Exception:
        return ""
    if min(w_mm, h_mm) < 4000 or max(w_mm, h_mm) > 60000:
        return ""
    short = "up / down the page" if h_mm < w_mm else "across the page (left / right)"
    return (f"main building walls measure about {w_mm / 1000:.1f} m across the page x {h_mm / 1000:.1f} m "
            f"up / down the page; the shorter direction is {short}")


def _roof_note(page: pymupdf.Page) -> str:
    """The architect's roof as drawn on a plan (dashed eaves outline, ridges, hips / valleys), in
    0-1 image coordinates, so the roof sheet follows the architect's roof form."""
    try:
        r = roof_lines(page)
    except Exception:
        return ""
    if not r["hips"] or len(r["eaves"]) < 3:
        return ""
    w, h = page.rect.width, page.rect.height

    def seg(a, b):
        return f"({a.x / w:.3f},{a.y / h:.3f})-({b.x / w:.3f},{b.y / h:.3f})"

    return ("dashed roof lines drawn on this plan (the architect's roof): EAVES / roof edge "
            + "; ".join(seg(a, b) for a, b in r["eaves"])
            + (". RIDGE " + "; ".join(seg(a, b) for a, b in r["ridges"]) if r["ridges"] else "")
            + ". HIPS / VALLEYS " + "; ".join(seg(a, b) for a, b in r["hips"])
            + ". Hip ends are where the hips meet a ridge end; everything inside the eaves is under that roof")


def render_pages(pdf_bytes: bytes, page_numbers: list[int] | None = None) -> list[PageImage]:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    numbers = page_numbers or list(range(1, doc.page_count + 1))
    # Large sets: step resolution / quality down until the images fit the request budget.
    for edge, quality in ((MAX_EDGE_PX, 85), (1400, 80), (1250, 75), (1100, 70), (1000, 65)):
        out = []
        for n in numbers:
            page = doc[n - 1]
            rect = page.rect  # rotated (as displayed) page size in points
            zoom = edge / max(rect.width, rect.height)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            out.append(
                PageImage(
                    number=n,
                    width=pix.width,
                    height=pix.height,
                    jpeg=pix.tobytes("jpeg", jpg_quality=quality),
                    text=page.get_text("text").strip(),
                    dims=_dimension_text(page),
                    scale_note=_scale_note(page),
                    outline_note=_outline_note(page),
                    roof_note=_roof_note(page),
                )
            )
        if sum(len(p.jpeg) for p in out) <= IMAGE_BUDGET_BYTES:
            break
    return out


# ---------------------------------------------------------------------------
# Mark-up sheets
#
# House style (from the engineer's own mark-up sets): A3 landscape, address and
# sheet name top-left, classification + notes down the left, the architectural
# plan faded in the middle with colour-coded members, schedule / legend boxes on
# the right and the title block bottom-right. EVERYTHING added here is a PDF
# annotation, so the whole mark-up stays editable in Bluebeam / Acrobat; only the
# faded architectural background is page content.
# ---------------------------------------------------------------------------

A3 = pymupdf.Rect(0, 0, 1190.55, 841.89)
TITLE = pymupdf.Rect(15, 10, 760, 80)
NOTES = pymupdf.Rect(15, 190, 335, 832)
PLAN = pymupdf.Rect(15, 150, 905, 600)  # no notes column: the plan takes the left side too
BAND_TOP = pymupdf.Rect(15, 84, 905, 146)
BAND_RIGHT = pymupdf.Rect(912, 405, 1180, 832)
BAND_BOTTOM = pymupdf.Rect(15, 606, 905, 832)
SCHEDULE = pymupdf.Rect(915, 10, 1180, 400)  # top right corner (office practice)

AUTHOR = os.environ.get("MARKUP_AUTHOR", "Resi Mark-Up Tool")

# Line weights, as on the Arete drawings (pt): leaders and dimensions 0.24, outlines 0.48 - 0.6,
# heavy outlines 0.96, members about 1.9.
LW_LEADER = 0.3
LW_FINE = 0.5
LW_OUTLINE = 0.6
LW_BOLD = 0.96
LW_HEAVY = 1.4
LW_MEMBER = 1.9

RED = (1.0, 0.0, 0.0)
BLUE = (0.0, 0.0, 1.0)
GREEN = (0.0, 0.5, 0.0)
VB_GREEN = (0.0, 0.5, 0.25)
LIGHT_BLUE = (0.0, 0.5, 0.75)
MAGENTA = (1.0, 0.0, 0.5)
ORANGE = (1.0, 0.5, 0.0)
TEAL = (0.0, 0.25, 0.25)
BLACK = (0.0, 0.0, 0.0)
GREY = (0.2, 0.2, 0.2)

# Tag prefix -> colour, matching the engineer's schedules.
TAG_COLOURS = {
    "VB": VB_GREEN, "LD": LIGHT_BLUE, "DS": RED, "LP": ORANGE,
    "EB": RED, "SF": RED, "IB": RED, "TH": RED, "PAD": RED, "P": RED, "F": RED,
    "B": BLUE, "L": BLUE, "J": GREEN, "R": MAGENTA, "C": RED, "S": RED, "T": RED,
    "UP": MAGENTA, "RB": MAGENTA, "HB": MAGENTA, "CJ": RED, "AJ": RED, "EJ": RED, "ST": BLUE,
}
FOOTING_PREFIXES = {"EB", "SF", "IB", "TH", "PAD", "F"}


def _prefix(tag: str) -> str:
    m = re.match(r"[A-Za-z]+", tag.strip())
    return m.group(0).upper() if m else ""


def tag_colour(tag: str, kind: str = "") -> tuple[float, float, float]:
    if kind == "bracing":
        return TEAL
    p = _prefix(tag)
    if p in TAG_COLOURS:
        return TAG_COLOURS[p]
    if p and p[0] in TAG_COLOURS:
        return TAG_COLOURS[p[0]]
    return GREY


# Office pier notation on the sheets: BP = bored pier, MP = masonry (brick) pier, EP = engaged pier.
# Internally (Claude's tags, the rules, the checks) bored piers are P and brick piers BP; the
# names are swapped only in the text written to the PDF and the warnings. One pass, so BP1 -> MP1
# and P1 -> BP1 never chain; EP1 / SP1 etc. are untouched, and NCC clauses like P2.1.1 are left.
_PIER_TAG = re.compile(r"\b(B?)P(\d+)\b(?!\.\d)")


def office_pier_tags(text: str) -> str:
    if not text or os.environ.get("OFFICE_PIER_TAGS", "1") == "0":
        return text
    return _PIER_TAG.sub(lambda m: ("MP" if m.group(1) else "BP") + m.group(2), text)


def _info(annot: pymupdf.Annot, subject: str, content: str = "", renamed: bool = False) -> None:
    annot.set_info(title=AUTHOR, subject=subject, content=content if renamed else office_pier_tags(content))


def _text_width(text: str, fs: float) -> float:
    return pymupdf.get_text_length(text, fontname="helv", fontsize=fs)


def _wrap(text: str, width: float, fs: float) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        words, cur = para.split(), ""
        for w in words:
            trial = f"{cur} {w}".strip()
            if cur and _text_width(trial, fs) > width:
                lines.append(cur)
                cur = w
            else:
                cur = trial
        lines.append(cur)
    return lines


def _text_height(lines: int, fs: float) -> float:
    return lines * fs * 1.18 + 6


def _text(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    fs: float,
    colour=BLACK,
    subject: str = "Text Box",
    align: int = 0,
    border: float = 0,
    fill=None,
    callout=None,
) -> pymupdf.Annot | None:
    rect = pymupdf.Rect(rect) & A3
    if rect.is_empty or rect.is_infinite or rect.height < fs * 0.8:
        return None
    text = office_pier_tags(text)
    kw = {}
    if callout:
        kw.update(callout=callout, line_end=pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
    a = page.add_freetext_annot(
        rect, text, fontsize=fs, fontname="Helv", text_color=colour, fill_color=fill,
        border_width=border, align=align, **kw,
    )
    _info(a, subject, text, renamed=True)
    a.update()
    if not callout:  # PyMuPDF writes a callout line (/CL) on every text box: none here
        try:
            page.parent.xref_set_key(a.xref, "CL", "null")
        except Exception:
            pass
    _editor_style(page, a, text, fs, colour, align)
    return a


def _editor_style(page: pymupdf.Page, a: pymupdf.Annot, text: str, fs: float, colour, align: int) -> None:
    """Tell PDF editors the text style to use when the box is clicked for editing.
    PyMuPDF writes only /DA; Bluebeam and Acrobat edit from the default style (/DS) and
    rich text (/RC) and, finding neither, fall back to their own default (12 pt) - so a
    6.5 pt callout jumped to 12 pt when clicked. Never fails the sheet."""
    try:
        doc = page.parent
        rgb = "#%02X%02X%02X" % tuple(round(max(0.0, min(1.0, c)) * 255) for c in (colour or BLACK))
        style = (f"font: Helvetica,sans-serif {fs:g}pt; text-align:{('left', 'center', 'right')[align]}; "
                 f"color:{rgb}")
        esc = lambda t: t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
        body = "".join(f"<p>{esc(line) or '&#160;'}</p>" for line in text.split("\n"))
        rc = ('<?xml version="1.0"?><body xmlns="http://www.w3.org/1999/xhtml" '
              'xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/" xfa:APIVersion="Acrobat:11.0.0" '
              f'xfa:spec="2.0.2" style="{style}">{body}</body>')
        doc.xref_set_key(a.xref, "DS", pymupdf.get_pdf_str(style))
        doc.xref_set_key(a.xref, "RC", pymupdf.get_pdf_str(rc))
    except Exception:
        pass


def _label(page: pymupdf.Page, at: pymupdf.Point, text: str, fs: float, colour, subject: str) -> None:
    w = _text_width(text, fs) + 8
    h = fs * 1.25 + 4
    r = pymupdf.Rect(at.x, at.y - h, at.x + w, at.y) & A3
    if r.is_empty:
        return
    _text(page, r, text, fs, colour, subject)


def _line(page, a, b, colour, width, subject, content="", dashes=None, arrows=False) -> None:
    ln = page.add_line_annot(a, b)
    ln.set_border(width=width, dashes=dashes)
    ln.set_colors(stroke=colour, fill=colour if arrows else None)
    if arrows:
        ln.set_line_ends(pymupdf.PDF_ANNOT_LE_CLOSED_ARROW, pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
    _info(ln, subject, content)
    ln.update()


ARROW_HEAD = 3.0  # pt: span arrowheads (a quarter of the default closed-arrow ends)


def _arrow(page, a, b, colour, width, subject, content="", head: float = ARROW_HEAD) -> None:
    """Double-headed arrow with small open heads, as ONE polyline annotation (so it moves
    and edits as a unit in Bluebeam / Acrobat)."""
    d = b - a
    n = abs(d)
    if n < 1e-6:
        return
    u = d / n
    v = pymupdf.Point(-u.y, u.x)
    h, w = min(head, n / 3), min(head, n / 3) * 0.6
    pts = [a + u * h + v * w, a, a + u * h - v * w, a, b, b - u * h + v * w, b, b - u * h - v * w]
    ln = page.add_polyline_annot(pts)
    ln.set_border(width=width)
    ln.set_colors(stroke=colour)
    _info(ln, subject, content)
    ln.update()


def _rect(page, r, colour, width, subject, fill=None, dashes=None, clouds=-1, content=None) -> None:
    a = page.add_rect_annot(r)
    a.set_border(width=width, dashes=dashes, clouds=clouds)
    a.set_colors(stroke=colour, fill=fill)
    _info(a, subject, *([content] if content else []))
    a.update()


# ---------------------------------------------------------------------------
# Frame: title, notes, title block
# ---------------------------------------------------------------------------


def _title(page, project: str, sheet_title: str) -> None:
    _text(page, pymupdf.Rect(TITLE.x0, TITLE.y0, TITLE.x1, TITLE.y0 + 40), (project or "PROJECT").upper(), 30, BLACK, "Title")
    _text(page, pymupdf.Rect(TITLE.x0, TITLE.y0 + 40, TITLE.x1, TITLE.y1), sheet_title, 20, BLACK, "Title")


def _notes(page, classification: str, notes: list[str]) -> list[str]:
    """Classification + notes column. Returns notes that did not fit (never dropped)."""
    y = NOTES.y0
    if classification:
        cls = classification.upper()
        for fs in (10, 9, 8, 7):
            lines = _wrap(cls, NOTES.width - 8, fs)
            if len(lines) <= 4:
                break
        lines = lines[:4]
        h = _text_height(len(lines), fs)
        _text(page, pymupdf.Rect(NOTES.x0, y, NOTES.x1, y + h), "\n".join(lines), fs, BLACK, "Classification")
        y += h + 8
    notes = [n if n.lstrip().startswith("-") else f"-{n}" for n in notes]
    if not notes:
        return []
    avail = NOTES.y1 - y
    for fs in (8.5, 8, 7.5, 7, 6.5, 6, 5.5, 5):
        lines = _wrap("NOTES:\n\n" + "\n\n".join(notes), NOTES.width - 8, fs)
        if _text_height(len(lines), fs) <= avail:
            _text(page, pymupdf.Rect(NOTES.x0, y, NOTES.x1, y + _text_height(len(lines), fs)), "\n".join(lines), fs, BLACK, "Notes")
            return []
    # Still too long at the smallest size: place as many whole notes as fit.
    fs, kept = 5, []
    for n in notes:
        lines = _wrap("NOTES:\n\n" + "\n\n".join(kept + [n]), NOTES.width - 8, fs)
        if _text_height(len(lines), fs) > avail:
            break
        kept.append(n)
    if kept:
        lines = _wrap("NOTES:\n\n" + "\n\n".join(kept), NOTES.width - 8, fs)
        _text(page, pymupdf.Rect(NOTES.x0, y, NOTES.x1, y + _text_height(len(lines), fs)), "\n".join(lines), fs, BLACK, "Notes")
    return notes[len(kept):]


def _schedule(page, title: str, items: list[ScheduleItem], legend_title: str, legend: list[ScheduleItem], box=SCHEDULE,
              masonry: bool = False) -> None:
    entries: list[tuple[str, tuple, bool, str]] = []  # text, colour, is_heading, legend tag
    if items:
        entries.append((title or "SCHEDULE:", BLACK, True, ""))
        entries += [(f"{i.tag}: {i.text}", tag_colour(i.tag), False, "") for i in items]
    if legend:
        if entries:
            entries.append(("", BLACK, False, ""))
        entries.append((legend_title or "LEGEND:", BLACK, True, ""))
        entries += [(i.text, TEAL, False, i.tag) for i in legend]
    if masonry:  # brick veneer / masonry: the office steel lintel schedule, as its own section
        if entries:
            entries.append(("", BLACK, False, ""))
        entries.append(("MASONRY LINTEL SCHEDULE:", BLACK, True, ""))
        entries.append(("SPAN - STEEL SIZE (GALVANISED)", RED, False, ""))
        entries += [(f"{span}: {size}", RED, False, "") for span, size in MASONRY_LINTELS]
        entries.append((MASONRY_LINTEL_NOTE, RED, False, ""))
    if not entries:
        return
    inner = box.width - 12
    for fs in (8, 7.5, 7, 6.5, 6, 5.5, 5):  # 8 pt: the Arete drawings' text size
        blocks = []
        for text, colour, head, ltag in entries:
            width = inner - (52 if ltag else 0)
            lines = _wrap(text, width, fs) if text else [""]
            height = _text_height(max(len(lines), 2 if ltag else 1), fs) - 4
            blocks.append((lines, colour, head, ltag, height))
        if sum(b[4] for b in blocks) + 10 <= box.height:
            break
    used = sum(b[4] for b in blocks) + 12
    _rect(page, pymupdf.Rect(box.x0, box.y0, box.x1, min(box.y1, box.y0 + used)), BLACK, LW_OUTLINE, "Schedule")
    y = box.y0 + 5
    for lines, colour, head, ltag, h in blocks:
        if lines != [""]:
            x0 = box.x0 + 6
            if ltag:  # bracing legend: sample line + type label
                dashed = ltag.strip().lower().startswith("d")
                line_y = y + fs * 1.25 + 2
                _line(page, (x0, line_y), (x0 + 44, line_y), TEAL, LW_HEAVY, "Legend", ltag, dashes=[3, 3] if dashed else None)
                _text(page, pymupdf.Rect(x0 + 8, y - 2, x0 + 44, line_y), ltag, fs, TEAL, "Legend")
                x0 += 52
            _text(page, pymupdf.Rect(x0, y - 2, box.x1 - 4, y + h + 2), "\n".join(lines), fs, colour, "Schedule" if not head else "Schedule Heading")
        y += h


# ---------------------------------------------------------------------------
# Plan background and coordinate mapping
# ---------------------------------------------------------------------------


def _fit_region(sheet: MarkupSheet, margin: float = 0.02) -> int:
    """Enlarge sheet.plan_region to take in mark-ups Claude placed outside it (otherwise
    they would be silently left off the sheet). Returns how many were outside."""
    r = sheet.plan_region
    x1, x2 = sorted((r.x1, r.x2))
    y1, y2 = sorted((r.y1, r.y2))
    if x2 - x1 < 0.1 or y2 - y1 < 0.1:
        return 0  # PlanMap uses the whole page anyway
    pts = [p for e in sheet.elements for p in ((e.start, e.end) if e.kind != "callout" else (e.start,))]
    out = [p for p in pts if not (x1 - margin <= p.x <= x2 + margin and y1 - margin <= p.y <= y2 + margin)]
    if not out:
        return 0
    xs, ys = [p.x for p in pts] + [x1, x2], [p.y for p in pts] + [y1, y2]
    sheet.plan_region = r.model_copy(update={
        "x1": max(0.0, min(xs) - margin), "y1": max(0.0, min(ys) - margin),
        "x2": min(1.0, max(xs) + margin), "y2": min(1.0, max(ys) + margin)})
    return len({id(e) for e in sheet.elements for p in (e.start, e.end) if any(p is q for q in out)})


def _tighten_region(sheet: MarkupSheet, margin: float = 0.06, min_pad: float = 0.025) -> bool:
    """Crop sheet.plan_region to the mark-up itself (every member, pier, bracing panel, tag
    on the plan) plus a margin, so the plan fills the drawing area instead of carrying the
    dimension strings and blank paper round it. Never grows it. Returns True if cropped."""
    r = sheet.plan_region
    x1, x2 = sorted((r.x1, r.x2))
    y1, y2 = sorted((r.y1, r.y2))
    if x2 - x1 < 0.1 or y2 - y1 < 0.1:
        return False
    pts = [p for e in sheet.elements if e.kind != "callout" for p in (e.start, e.end)
           if x1 <= p.x <= x2 and y1 <= p.y <= y2]
    if len(pts) < 3:
        return False
    bx1, bx2 = min(p.x for p in pts), max(p.x for p in pts)
    by1, by2 = min(p.y for p in pts), max(p.y for p in pts)
    px, py = max(min_pad, (bx2 - bx1) * margin), max(min_pad, (by2 - by1) * margin)
    nx1, nx2 = max(x1, bx1 - px), min(x2, bx2 + px)
    ny1, ny2 = max(y1, by1 - py), min(y2, by2 + py)
    for lo, hi, a, b in ((nx1, nx2, x1, x2), (ny1, ny2, y1, y2)):
        if hi - lo < 0.1:  # PlanMap needs at least 10 % of the page each way
            return False
    if (nx2 - nx1) * (ny2 - ny1) > 0.92 * (x2 - x1) * (y2 - y1):
        return False  # already tight
    sheet.plan_region = r.model_copy(update={"x1": nx1, "y1": ny1, "x2": nx2, "y2": ny2})
    return True


class PlanMap:
    """Maps normalised source-image coordinates onto the sheet."""

    def __init__(self, src_page: pymupdf.Page, region) -> None:
        r = src_page.rect
        x1, x2 = sorted((min(max(region.x1, 0), 1), min(max(region.x2, 0), 1)))
        y1, y2 = sorted((min(max(region.y1, 0), 1), min(max(region.y2, 0), 1)))
        if x2 - x1 < 0.1 or y2 - y1 < 0.1:  # implausible region: use the whole page
            x1, y1, x2, y2 = 0, 0, 1, 1
        self.src_w, self.src_h = r.width, r.height
        self.clip = pymupdf.Rect(x1 * r.width, y1 * r.height, x2 * r.width, y2 * r.height)
        s = min(PLAN.width / self.clip.width, PLAN.height / self.clip.height)
        w, h = self.clip.width * s, self.clip.height * s
        self.scale = s
        self.placed = pymupdf.Rect(
            PLAN.x0 + (PLAN.width - w) / 2, PLAN.y0 + (PLAN.height - h) / 2,
            PLAN.x0 + (PLAN.width + w) / 2, PLAN.y0 + (PLAN.height + h) / 2,
        )
        self.src_page = src_page
        self.mm_pt: float | None = None  # sheet points per real mm (set when the plan scale is known)
        self.specs: dict[str, str] = {}  # schedule text by tag
        self.bands: dict[int, list[tuple]] = {}  # footing lines by id(element), see _footing_bands
        self.masonry: set[str] = set()  # footing tags carrying a masonry wall (drawn as a solid wall line)
        self.masonry_lines: list[tuple] = []  # the wall lines drawn (to orient engaged piers)
        # Everything drawn on the plan, so tags can be placed clear of it (see _place_labels).
        self.segments: list[tuple] = []  # (a, b) of every line / arrow drawn
        self.boxes: list[pymupdf.Rect] = []  # piers, columns, clouds ...
        self.label_requests: list[tuple] = []  # (shape, geometry, text, fs, colour, subject)

    def spec(self, tag: str) -> str:
        return self.specs.get((tag or "").strip().upper(), "")

    def __call__(self, pt) -> pymupdf.Point:
        px = min(max(pt.x, 0), 1) * self.src_w
        py = min(max(pt.y, 0), 1) * self.src_h
        return pymupdf.Point(
            self.placed.x0 + (px - self.clip.x0) * self.scale,
            self.placed.y0 + (py - self.clip.y0) * self.scale,
        )

    def inside(self, pt, margin: float = 0.02) -> bool:
        x, y = pt.x * self.src_w, pt.y * self.src_h
        mx, my = margin * self.src_w, margin * self.src_h
        c = self.clip
        return c.x0 - mx <= x <= c.x1 + mx and c.y0 - my <= y <= c.y1 + my

    def clamp(self, pt, reach: float = 0.08):
        """A point a little outside the plan (within `reach` of the page) pulled onto its edge, as a
        normalised Point; None if it is further out."""
        x, y = pt.x * self.src_w, pt.y * self.src_h
        c = self.clip
        rx, ry = reach * self.src_w, reach * self.src_h
        if not (c.x0 - rx <= x <= c.x1 + rx and c.y0 - ry <= y <= c.y1 + ry):
            return None
        return Point(x=min(max(x, c.x0), c.x1) / self.src_w, y=min(max(y, c.y0), c.y1) / self.src_h)

    def draw_background(self, page: pymupdf.Page, src_doc: pymupdf.Document) -> None:
        sp = self.src_page
        clip = (self.clip * sp.derotation_matrix).normalize()
        page.show_pdf_page(self.placed, src_doc, sp.number, clip=clip, rotate=-sp.rotation)
        # Fade the architectural drawing so the mark-up reads clearly.
        page.draw_rect(self.placed, color=None, fill=(1, 1, 1), fill_opacity=0.45, overlay=True)


# ---------------------------------------------------------------------------
# Plan elements
# ---------------------------------------------------------------------------


WHITE = (1.0, 1.0, 1.0)
TAG_FS = float(os.environ.get("MARKUP_TAG_FONT_SIZE", "8"))  # tags on the plan (P1, EB1, L3 ...)


def _seg_hits_rect(p: pymupdf.Point, q: pymupdf.Point, r: pymupdf.Rect) -> bool:
    """Does the segment p-q pass through rect r (Liang-Barsky clip)?"""
    t0, t1 = 0.0, 1.0
    dx, dy = q.x - p.x, q.y - p.y
    for pk, qk in ((-dx, p.x - r.x0), (dx, r.x1 - p.x), (-dy, p.y - r.y0), (dy, r.y1 - p.y)):
        if abs(pk) < 1e-9:
            if qk < 0:
                return False
            continue
        t = qk / pk
        if pk < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


def _label_rect(text: str, fs: float, centre: pymupdf.Point) -> pymupdf.Rect:
    """Tight box for a tag: the text's width and line height plus a small margin."""
    w = _text_width(text, fs) + 3.5
    h = fs * 1.18 + 1.5
    return pymupdf.Rect(centre.x - w / 2, centre.y - h / 2, centre.x + w / 2, centre.y + h / 2)


TYPICAL_TAG_MM = float(os.environ.get("TYPICAL_TAG_MM", "3500"))
_TYPICAL_LINE = ("SF", "EB", "IB")  # footing runs: tagged once per stretch, like piers


def _thin_tags(m: "PlanMap") -> int:
    """House style: piers and footing runs are tagged once per stretch, not every one - a
    pier / footing tag is dropped where the same tag is already shown within about 3.5 m
    (the schedule and the 'TYPICAL' callouts cover the rest). Returns how many were dropped."""
    reach = TYPICAL_TAG_MM * m.mm_pt if m.mm_pt else 90.0
    kept: dict[str, list[pymupdf.Point]] = {}
    out, dropped = [], 0
    for req in m.label_requests:
        shape, geo, text, fs, colour, subject = req
        typical = subject == "Pier Tag" or (subject == "Member Tag" and _prefix(text) in _TYPICAL_LINE)
        if typical:
            at = geo[0] if shape == "point" else (geo[0] + geo[1]) * 0.5
            key = text.strip().upper()
            if any(abs(at - k) < reach for k in kept.get(key, [])):
                dropped += 1
                continue
            kept.setdefault(key, []).append(at)
        out.append(req)
    m.label_requests = out
    return dropped


def _place_labels(page: pymupdf.Page, m: "PlanMap") -> int:
    """Draw every tag (P1, EB1, L3 ...) in a tight box with a white background, in the first
    nearby spot that doesn't overlap another tag, a member line, an arrow, a pier, a column or
    a cloud. Tags are placed after everything else is drawn so they can see all of it. A tag
    with no clear spot is left out if the same tag is already shown nearby on the sheet;
    otherwise it goes where it overlaps least. Returns how many were left out."""
    placed: list[pymupdf.Rect] = []
    shown: dict[str, list[pymupdf.Point]] = {}
    left_out = 0
    area = m.placed  # the plan's area on the sheet

    def hits(r: pymupdf.Rect) -> int:
        pad = r + (-0.6, -0.6, 0.6, 0.6)
        n = sum(1 for o in placed if pad.intersects(o))
        n += sum(1 for o in m.boxes if pad.intersects(o))
        n += sum(1 for p, q in m.segments if _seg_hits_rect(p, q, pad))
        return n

    def candidates(shape, geo, text, fs):
        w0 = _label_rect(text, fs, pymupdf.Point(0, 0))
        hw, hh = w0.width / 2, w0.height / 2
        if shape == "line":
            a, b = geo
            d = b - a
            length = abs(d) or 1.0
            u = d / length
            n = pymupdf.Point(-u.y, u.x)
            if n.y > 0 or (abs(n.y) < 1e-9 and n.x < 0):
                n = n * -1  # try above / right of the line first
            ext = abs(n.x) * hw + abs(n.y) * hh
            for t in (0.5, 0.35, 0.65, 0.2, 0.8, 0.1, 0.9):
                base = a + d * t
                for gap in (1.5, 5.0, 10.0, 18.0, 28.0):
                    for side in (1, -1):
                        yield base + n * (side * (ext + gap))
        elif shape == "point":
            c, r = geo
            dirs = [(1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1)]
            for gap in (1.5, 5.0, 10.0, 16.0, 24.0, 34.0):
                for dx, dy in dirs:
                    v = pymupdf.Point(dx, dy)
                    v = v / abs(v)
                    ext = abs(v.x) * hw + abs(v.y) * hh
                    yield c + v * (r + gap + ext)
        else:  # box (cloud): just outside one of its sides
            r = geo
            for gap in (2.0, 6.0, 12.0):
                yield pymupdf.Point(r.x1 + gap + hw, r.y0 + hh)
                yield pymupdf.Point(r.x0 + hw, r.y0 - gap - hh)
                yield pymupdf.Point(r.x0 - gap - hw, r.y0 + hh)
                yield pymupdf.Point(r.x0 + hw, r.y1 + gap + hh)

    for shape, geo, text, fs, colour, subject in m.label_requests:
        best, best_hits = None, None
        for c in candidates(shape, geo, text, fs):
            r = _label_rect(text, fs, c)
            if not area.contains(r):
                continue
            n = hits(r)
            if n == 0:
                best, best_hits = r, 0
                break
            if best_hits is None or n < best_hits:
                best, best_hits = r, n
        if best is None:
            continue
        anchor = geo[0] if shape == "point" else ((geo[0] + geo[1]) * 0.5 if shape == "line" else geo.tl)
        if best_hits and any(abs(anchor - p) < 120 for p in shown.get(text, [])):
            left_out += 1  # no clear spot, and the same tag is already shown close by
            continue
        _text(page, best, text, fs, colour, subject, align=1, fill=WHITE)
        placed.append(best)
        # No leader back to what it names (office practice): the tag sits beside it.
        shown.setdefault(text, []).append(anchor)
    return left_out


def _offset_label_point(a: pymupdf.Point, b: pymupdf.Point, dist: float = 4) -> pymupdf.Point:
    mid = pymupdf.Point((a.x + b.x) / 2, (a.y + b.y) / 2)
    horizontal = abs(b.x - a.x) >= abs(b.y - a.y)
    return pymupdf.Point(mid.x - 8, mid.y - dist) if horizontal else pymupdf.Point(mid.x + dist, mid.y + 6)


# Real sizes of piers / columns, read from the schedule or the element's own text, so the
# symbols are drawn roughly to scale on the plan (e.g. a 450 dia pier at 1:100).
_DIA = re.compile(r"(\d{3,4})\s*(?:MM\s*)?(?:DIA\b|DIAM|Ø)", re.I)
_SQUARE = re.compile(r"(\d{2,3})\s*[xX×]\s*(\d{2,3})(?=\s*(?:[xX×]\s*[\d.]+\s*)?(?:SHS|RHS|CHS|POST|BRICK|MASONRY|BLOCK|COLUMN|PIER|F\d|TP|HW|MGP|LVL|GALV))", re.I)
_SHS = re.compile(r"(\d{2,3})\s*[xX×]\s*\d{1,2}(?:\.\d)?\s*(?:SHS|CHS|RHS)", re.I)
PIER_DEFAULT_MM = 450.0
_ON_PIER = re.compile(r"\bON\s+(P\d+)\b", re.I)


def _sizes(text: str) -> tuple[float | None, float | None]:
    """(bored pier diameter mm, square / post side mm) found in a schedule or note."""
    d = _DIA.search(text or "")
    # The largest square named: a 230x230 pier on a 350x350 pier is drawn at its 350 base.
    sqs = [max(int(m.group(1)), int(m.group(2))) for m in _SQUARE.finditer(text or "")]
    shs = _SHS.search(text or "")  # '89x3.5 SHS': size x wall thickness
    side = float(max(sqs)) if sqs else (float(shs.group(1)) if shs else None)
    return (float(d.group(1)) if d else None), side


_WIDTH = re.compile(r"(\d{3,4})\s*(?:MM\s*)?(?:W\b|WIDE)", re.I)


def _footing_width_pt(e: Element, m: PlanMap) -> float:
    m_ = _WIDTH.search(f"{e.text} {m.spec(e.tag)}")
    # To scale, as the engineers draw it (a zoomed-in plan shows a wide band; the face must sit
    # where the real footing face is, e.g. hard against an existing wall).
    return _scaled(m, (float(m_.group(1)) if m_ else 450.0) / 2, 4.0, 2.0, 30.0)


def _cross(p1, p2, q1, q2):
    """Intersection of the infinite lines p1-p2 and q1-q2 (None if parallel)."""
    d1, d2 = p2 - p1, q2 - q1
    den = d1.x * d2.y - d1.y * d2.x
    if abs(den) < 1e-6:
        return None
    t = ((q1.x - p1.x) * d2.y - (q1.y - p1.y) * d2.x) / den
    return p1 + d1 * t


def _footing_house_style(sheet: MarkupSheet, page: pymupdf.Page, title: str) -> list[str]:
    """Footing sheets as the engineers draw them, whatever Claude returned:
    - an untagged member (Claude sometimes leaves the footing runs untagged, so they were
      drawn as plain grey single lines) is tagged from the schedule: on the building's
      perimeter it is the edge beam / strip footing (EB / SF), inside it the internal beam (IB);
    - a cloud drawn round the slab (covering a large part of the plan) is replaced by the
      slab's single diagonal line, tagged S1 (or the schedule's slab tag)."""
    tags = [s.tag.strip().upper() for s in sheet.schedule]
    edge = next((t for t in tags if _prefix(t) in ("EB", "SF")), "EB1")
    internal = next((t for t in tags if _prefix(t) == "IB"), None)
    specs = {s.tag.strip().upper(): s.text.upper() for s in sheet.schedule}
    slab = next((t for t in tags if _prefix(t) == "S" and "SLAB" in specs.get(t, "")), "S1")
    out = []
    w, h = page.rect.width, page.rect.height
    untagged = [i for i, e in enumerate(sheet.elements) if e.kind == "member" and not e.tag.strip()]
    if untagged:
        segs = [(pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h))
                for e in sheet.elements
                if e.kind == "member" and (not e.tag.strip() or _prefix(e.tag) in ("EB", "SF", "IB"))]

        def ray_hits(p: pymupdf.Point, d: pymupdf.Point) -> bool:
            for q1, q2 in segs:
                e_ = q2 - q1
                den = d.x * e_.y - d.y * e_.x
                if abs(den) < 1e-9:
                    continue
                t = ((q1.x - p.x) * e_.y - (q1.y - p.y) * e_.x) / den
                s_ = ((q1.x - p.x) * d.y - (q1.y - p.y) * d.x) / den
                if t > 0 and -0.02 <= s_ <= 1.02:
                    return True
            return False

        def open_to_outside(p: pymupdf.Point) -> bool:
            """A point outside the footing outline can see out past every footing line in at
            least one direction (a recess is open on one side); inside, every way is blocked."""
            return any(not ray_hits(p, d) for d in (pymupdf.Point(1, 0), pymupdf.Point(-1, 0),
                                                       pymupdf.Point(0, 1), pymupdf.Point(0, -1)))

        named = {edge: 0, (internal or "IB1"): 0}
        for i in untagged:
            e = sheet.elements[i]
            a, b = pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)
            if abs(b - a) < 1:
                continue
            u = (b - a) / abs(b - a)
            n = pymupdf.Point(-u.y, u.x)
            perimeter = False
            for f in (0.25, 0.5, 0.75):  # a few points along it (a wall can be partly hidden)
                p = a + (b - a) * f
                if open_to_outside(p + n * 3) or open_to_outside(p - n * 3):
                    perimeter = True
                    break
            tag = edge if perimeter else (internal or "IB1")
            sheet.elements[i] = e.model_copy(update={"tag": tag})
            named[tag] = named.get(tag, 0) + 1
        done = ", ".join(f"{n} as {t}" for t, n in named.items() if n)
        if done:
            out.append(f"{title}: {len(untagged)} untagged footing line(s) were tagged from their position ({done}) - check")
    r = sheet.plan_region
    plan_area = max(1e-6, abs((r.x2 - r.x1) * (r.y2 - r.y1)))
    big = [i for i, e in enumerate(sheet.elements) if e.kind == "cloud"
           and abs((e.end.x - e.start.x) * (e.end.y - e.start.y)) > 0.2 * plan_area]
    if big:
        has_slab_line = any(e.kind == "member" and _prefix(e.tag) == "S" for e in sheet.elements)
        first = sheet.elements[big[0]]
        keep = [e for i, e in enumerate(sheet.elements) if i not in big]
        if not has_slab_line:
            x0_, x1_ = sorted((first.start.x, first.end.x))
            y0_, y1_ = sorted((first.start.y, first.end.y))
            keep.append(first.model_copy(update={"kind": "member", "tag": slab, "text": first.text,
                                                 "start": Point(x=x0_, y=y1_), "end": Point(x=x1_, y=y0_)}))
        sheet.elements = keep
        out.append(f"{title}: slab cloud(s) replaced by the slab's diagonal line ({slab}), as the engineers draw it")
    return out


def _footing_bands(sheet: MarkupSheet, m: PlanMap) -> dict[int, list[tuple]]:
    """The lines for every strip footing / edge beam / internal beam, as the engineers draw
    them: two lines at the footing's width (to scale). Edge beams (EB) have a solid line on
    the outside face and a dashed line on the inside face (strip footings, SF, are drawn with
    both dashed - see _draw_element) - which side is
    inside is found from the whole footing outline, so recesses come out right - and each
    corner is closed by meeting the neighbouring footing's lines. Internal beams (IB) are
    two dashed lines. Returns {id(element): [(a, b, dashed), ...]}."""
    segs = []
    for e in sheet.elements:
        if e.kind == "member" and _prefix(e.tag) in ("SF", "EB", "IB"):
            a, b = m(e.start), m(e.end)
            if abs(b - a) > 1:
                segs.append((e, a, b, _footing_width_pt(e, m)))
    perim = [(a, b) for e, a, b, _ in segs if _prefix(e.tag) in ("SF", "EB")]

    def inside(pt):
        n = 0
        for p, q in perim:
            if (p.y > pt.y) != (q.y > pt.y) and p.x + (pt.y - p.y) * (q.x - p.x) / (q.y - p.y) > pt.x:
                n += 1
        return n % 2 == 1

    cx = sum(p.x + q.x for p, q in perim) / (2 * len(perim)) if perim else 0
    cy = sum(p.y + q.y for p, q in perim) / (2 * len(perim)) if perim else 0
    info = {}
    for e, a, b, half in segs:
        u = (b - a) / abs(b - a)
        n = pymupdf.Point(-u.y, u.x)
        mid = (a + b) * 0.5
        side_in = [inside(mid + n * half * 1.5), inside(mid - n * half * 1.5)]
        if side_in[0] != side_in[1]:
            inward = n if side_in[0] else n * -1
        else:  # open or odd outline: fall back to the outline's middle
            inward = n if ((pymupdf.Point(cx, cy) - mid).x * n.x + (pymupdf.Point(cx, cy) - mid).y * n.y) >= 0 else n * -1
        info[id(e)] = (e, a, b, half, inward)

    out: dict[int, list[tuple]] = {}
    ib_keys = []
    for key, (e, a, b, half, inward) in info.items():
        if _prefix(e.tag) == "IB":
            out[key] = [(a + inward * half, b + inward * half, True), (a - inward * half, b - inward * half, True)]
            ib_keys.append(key)
            continue
        lines = []
        for sign, dashed in ((-1, False), (1, True)):  # outside face solid, inside face dashed
            off = inward * (half * sign)
            p, q = a + off, b + off
            ends = []
            for end in (a, b):
                # A neighbour is any footing whose line passes close to this end (after
                # snapping, corners rarely meet exactly) - the CLOSEST one that crosses it, so a
                # short step between two parallel runs closes onto each run at its own end.
                cands = []
                for k2, (e2, a2, b2, half2, in2) in info.items():
                    if k2 == key or _prefix(e2.tag) not in ("SF", "EB"):
                        continue
                    d2 = b2 - a2
                    t = max(0.0, min(1.0, ((end - a2).x * d2.x + (end - a2).y * d2.y) / max(1e-6, d2.x ** 2 + d2.y ** 2)))
                    gap = abs(end - (a2 + d2 * t))
                    if gap > max(6.0, 2.5 * max(half, half2)):
                        continue
                    off2 = in2 * (half2 * sign)
                    x = _cross(p, q, a2 + off2, b2 + off2)
                    if x is not None:
                        cands.append((gap, x))
                ends.append(min(cands, key=lambda c: c[0])[1] if cands else None)
            lines.append((ends[0] or p, ends[1] or q, dashed))
        out[key] = lines
    # Internal beams stop at the inside face of the perimeter footing (as drawn by the engineers).
    inner = [l for k, ls in out.items() if k not in ib_keys for l in ls if l[2]]
    for key in ib_keys:
        half = info[key][3]
        trimmed = []
        for p, q, dashed in out[key]:
            ends = [p, q]
            for i, end in enumerate((p, q)):
                best = None
                for a2, b2, _ in inner:
                    x = _cross(p, q, a2, b2)
                    if x is None:
                        continue
                    d2 = b2 - a2
                    t = ((x - a2).x * d2.x + (x - a2).y * d2.y) / max(1e-6, d2.x ** 2 + d2.y ** 2)
                    if -0.05 <= t <= 1.05 and abs(x - end) <= 3 * half + 4 and (best is None or abs(x - end) < abs(best - end)):
                        best = x
                if best is not None:
                    ends[i] = best
            trimmed.append((ends[0], ends[1], dashed))
        out[key] = trimmed
    return out

def _scaled(m: PlanMap, mm: float, fallback: float, lo: float, hi: float) -> float:
    """mm on site -> points on the sheet at the plan's scale, kept legible (lo..hi)."""
    return fallback if not m.mm_pt else min(hi, max(lo, mm * m.mm_pt))




def _slab_line(page, e: Element, a: pymupdf.Point, b: pymupdf.Point, colour, m: "PlanMap") -> None:
    """The slab as the engineers mark it: a line across the slab, corner to corner, with an
    arrow at each end, and the slab tag (S1, S2 - the schedule gives the detail) at the
    middle of the line in a tight circle with a white background."""
    _arrow(page, a, b, colour, LW_FINE, "Slab", e.text or e.tag, head=4.0)
    m.segments.append((a, b))
    spec = (e.text or m.spec(e.tag) or "CONCRETE SLAB").strip().upper()
    label = e.tag.strip().upper() or "SLAB"  # the schedule gives the detail
    w, h = _text_width(label, TAG_FS) + 2, TAG_FS * 1.18 + 1
    mid = (a + b) * 0.5
    r = max(w, h) / 2 + 1.5  # a circle just clear of the tag
    ring = pymupdf.Rect(mid.x - r, mid.y - r, mid.x + r, mid.y + r)
    c = page.add_circle_annot(ring)
    c.set_border(width=LW_FINE)
    c.set_colors(stroke=colour, fill=WHITE)
    _info(c, "Slab Callout", f"{label}: {spec}" if not spec.startswith(label) else spec)
    c.update()
    _text(page, pymupdf.Rect(mid.x - w / 2, mid.y - h / 2, mid.x + w / 2, mid.y + h / 2), label,
          TAG_FS, colour, "Slab Callout", align=1)
    m.boxes.append(ring)


def _reentrant_bars(page, sheet: MarkupSheet, m: "PlanMap") -> int:
    """Re-entrant bars at every re-entrant (inside) corner of the slab outline, as the
    engineers draw them: 3 short parallel bars across the corner at 45 degrees, 2000 long,
    100 apart, the first 40 from the corner, plus a note. Only on slab sheets. Returns the
    number of corners marked."""
    tags = {s.tag.strip().upper(): s.text.upper() for s in sheet.schedule}
    slab = any(e.kind == "member" and _prefix(e.tag) == "S" for e in sheet.elements) or \
        any("SLAB" in t for k, t in tags.items() if _prefix(k) == "S")
    if not slab:
        return 0
    segs = [(m(e.start), m(e.end), e) for e in sheet.elements
            if e.kind == "member" and _prefix(e.tag) in ("SF", "EB") and abs(m(e.end) - m(e.start)) > 1]
    if len(segs) < 4:
        return 0
    # Keep the closed slab outline only: drop runs with a free end (a porch / paving strip
    # or a stub that butts into the outline part-way along an edge), repeatedly, as they
    # throw out the inside / outside test.
    outline = segs
    while True:
        ends = [pt for p, q, _ in outline for pt in (p, q)]

        def joined(pt):
            return sum(abs(pt - o) <= 6 for o in ends) >= 2  # itself and another run

        kept = [s for s in outline if joined(s[0]) and joined(s[1])]
        if len(kept) == len(outline):
            break
        outline = kept
    if len(outline) >= 4:
        segs = outline

    def inside(pt):
        n = 0
        for p, q, _ in segs:
            if (p.y > pt.y) != (q.y > pt.y) and p.x + (pt.y - p.y) * (q.x - p.x) / (q.y - p.y) > pt.x:
                n += 1
        return n % 2 == 1

    def unit(v):
        return v / abs(v)

    # Only corners of a concrete slab: the footing outline can run round a suspended timber
    # floor too (strip footings under the brick base), whose corners need no bars. A slab is
    # drawn as its corner-to-corner line (S1 ...); a point is slab if it is inside the footing
    # outline AND inside a slab's extent, and a corner is re-entrant only if the SLAB fills
    # three of the four quadrants round it.
    slabs = [pymupdf.Rect(m(e.start), m(e.end)).normalize() for e in sheet.elements
             if e.kind == "member" and _prefix(e.tag) == "S" and abs(m(e.end) - m(e.start)) > 20]

    def slab_at(pt) -> bool:
        return inside(pt) and any(pymupdf.Rect(r.x0 - 2, r.y0 - 2, r.x1 + 2, r.y1 + 2).contains(pt) for r in slabs)

    corners = []
    for i, (p1, q1, e1) in enumerate(segs):
        for p2, q2, e2 in segs[i + 1:]:
            if abs(abs((unit(q1 - p1).x * unit(q2 - p2).x + unit(q1 - p1).y * unit(q2 - p2).y)) - 1) < 0.05:
                continue  # parallel
            c = _cross(p1, q1, p2, q2)
            if c is None or min(abs(c - p1), abs(c - q1)) > 6 or min(abs(c - p2), abs(c - q2)) > 6:
                continue
            # Look into the four quadrants round the corner: slab in three of them means a
            # re-entrant (inside) corner; the bars go across it, facing away from the gap.
            u1, u2 = unit(q1 - p1), unit(q2 - p2)
            quads = [(s1, s2, slab_at(c + (u1 * s1 + u2 * s2) * 8)) for s1 in (1, -1) for s2 in (1, -1)]
            if sum(q[2] for q in quads) != 3:
                continue
            s1, s2, _ = next(q for q in quads if not q[2])
            bis = unit((u1 * s1 + u2 * s2) * -1)
            if all(abs(c - k[0]) > 10 for k in corners):
                corners.append((c, bis, e1))
    if not corners:
        return 0
    half_len = _scaled(m, 1000, 28.0, 14.0, 60.0)
    first = _scaled(m, 40, 1.5, 1.0, 4.0)
    gap = _scaled(m, 100, 2.5, 1.6, 6.0)
    for c, bis, e in corners:
        t = pymupdf.Point(-bis.y, bis.x)
        footing_half = _footing_width_pt(e, m)
        for k in range(3):
            centre = c + bis * (footing_half + first + k * gap)
            p, q = centre - t * half_len, centre + t * half_len
            _line(page, p, q, RED, LW_OUTLINE, "Re-entrant Bars", "3/N12 2000 LONG RE-ENTRANT BARS")
            m.segments.append((p, q))
        m.label_requests.append(("line", (c + bis * (footing_half + first) - t * half_len,
                                          c + bis * (footing_half + first) + t * half_len),
                                 "3/N12", TAG_FS, RED, "Re-entrant Bars Tag"))
    note = ("-3/N12 2000 LONG RE-ENTRANT BARS TIED OVER SLAB MESH AT EACH RE-ENTRANT CORNER. "
            "100 BETWEEN BARS AND FIRST BAR 40 FROM CORNER.")
    if not any("RE-ENTRANT" in n.upper() for n in sheet.notes):
        sheet.notes.append(note)
    return len(corners)


EXTERNAL_SLAB = re.compile(r"PORCH|PAVING|PATIO|ALFRESCO|VERANDAH|TERRACE|CARPORT|ENTRY SLAB|PATH", re.I)


def _external_slab_note(sheet: MarkupSheet) -> bool:
    """Office practice: external slabs (porch, paving, patio, carport ...) are separate from
    the building slab, isolated with an expansion joint. Adds the note where the sheet has
    one and no note already covers it. Returns True when it added the note."""
    texts = [s.text for s in sheet.schedule if _prefix(s.tag) == "S"] + \
        [e.text for e in sheet.elements if e.kind == "member" and _prefix(e.tag) == "S"]
    if not any(EXTERNAL_SLAB.search(t or "") for t in texts):
        return False
    said = " ".join(sheet.notes + [e.text for e in sheet.elements if e.kind == "callout"]).upper()
    if "ABELFLEX" in said or "EXPANSION JOINT" in said:
        return False
    sheet.notes.append("-EXTERNAL SLABS (PORCH / PAVING / PATIO / CARPORT) ARE SEPARATE FROM THE BUILDING SLAB: "
                       "ISOLATE FROM BUILDING SLAB / FOOTING AND FROM POSTS / PIERS WITH 10 ABELFLEX EXPANSION "
                       "JOINT AND MASTIC SEAL. PAVING SLABS SAW CUT OR TOOLED JOINTS AT MAX 1500 CTRS.")
    return True


MASONRY_WALL_W = 1.4
_MASONRY_RX = re.compile(r"BRICK|BLOCK|MASONRY|\bMA\b|CORE[- ]?FILLED", re.I)


def _masonry_tags(sheet: MarkupSheet) -> set[str]:
    """Footing tags that carry a masonry wall: every strip footing (SF - office practice puts them
    under brick / block base walls), plus an edge / internal beam whose schedule item or a
    callout naming it mentions brick / block / masonry (e.g. a garage on 190 blockwork)."""
    tags = {e.tag.strip().upper() for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("SF", "EB", "IB")}
    out = {t for t in tags if _prefix(t) == "SF"}
    texts = [(s.tag.strip().upper(), s.text) for s in sheet.schedule] + \
        [("", e.text or "") for e in sheet.elements if e.kind == "callout"]
    for t in tags - out:
        if any((tag == t or re.search(rf"(?<![A-Z0-9]){re.escape(t)}(?![A-Z0-9])", text.upper()))
               and _MASONRY_RX.search(text) for tag, text in texts):
            out.add(t)
    return out


# An opening-side / point-load engaged pier within this of another on the same wall is the same pier
# (NCC 5.2.6(e): engaged piers BENEATH each side of openings and concentrated loads).
EP_MERGE_MM = float(os.environ.get("ENGAGED_PIER_MERGE_MM", "300"))


def _engaged_piers_along_walls(page, sheet: MarkupSheet, m: "PlanMap") -> int:
    """Office practice (31 Pulfers Rd, Bruny Island ENG MUPS): only the bearer-end engaged piers are
    drawn; the rest along a loadbearing brick base wall (SF) - max 1800 centres, under each side of
    every opening (NCC 5.2.6) - are a typical note, not drawn one by one. Adds that note once when
    the sheet has a loadbearing base wall. Draws nothing; returns 0."""
    from .pipeline import BASE_WALL_NOTE, non_bearing_footings  # (late import: pipeline imports this module)
    skip = non_bearing_footings(sheet)
    if not any(_prefix(tag) == "SF" and tag not in skip for _, _, tag in m.masonry_lines):
        return 0
    if not any("ENGAGED PIER" in n.upper() and "1800" in n for n in sheet.notes):
        sheet.notes.append(f"-{BASE_WALL_NOTE}")
    return 0


# Engaged piers supporting subfloor framing (NCC 2022 Housing Provisions 5.2.6): 350 wide along the
# wall - wider than the bearer they carry (2/240x45) - by 230 deep (the wall included), flush with the
# wall's outside face, projecting inside.
EP_ALONG_MM, EP_PROJECT_MM, BASE_WALL_MM = 350.0, 230.0, 110.0


def _ep_rect(m: "PlanMap", a: pymupdf.Point, horiz: bool) -> pymupdf.Rect:
    """The engaged pier at wall-line point a: B along the wall, A projecting inward from the
    wall's outside face."""
    hb = _scaled(m, EP_ALONG_MM / 2, 2.2, 1.4, 6.0)
    out_face = _scaled(m, BASE_WALL_MM / 2, 1.0, 0.6, 3.0)  # wall centre to its outside face
    proj = _scaled(m, EP_PROJECT_MM, 6.0, 3.0, 18.0)
    inward = 1.0
    if m.masonry_lines:  # inside = towards the middle of the base walls
        xs = [p.x + q.x for p, q, _ in m.masonry_lines]
        ys = [p.y + q.y for p, q, _ in m.masonry_lines]
        c = (sum(ys) / (2 * len(ys))) if horiz else (sum(xs) / (2 * len(xs)))
        inward = 1.0 if c >= (a.y if horiz else a.x) else -1.0
    lo, hi = sorted((-inward * out_face, -inward * out_face + inward * proj))
    if horiz:
        return pymupdf.Rect(a.x - hb, a.y + lo, a.x + hb, a.y + hi)
    return pymupdf.Rect(a.x + lo, a.y - hb, a.x + hi, a.y + hb)


def _engaged_pier(page, e: Element, a: pymupdf.Point, m: "PlanMap") -> None:
    """An engaged pier as the engineers draw it: a filled red rectangle on the wall, to scale -
    350 along the wall, 230 deep from its outside face into the building. It needs no bored pier of
    its own (the strip footing's P1s are at corners, steps, AJs and max 3000 centres) but may sit on
    one - a P1 under it is its own element, drawn as a dashed circle."""
    horiz = True
    if m.masonry_lines:
        def dist(pq):
            p, q = pq
            d = q - p
            L2 = max(1e-6, d.x * d.x + d.y * d.y)
            t = max(0.0, min(1.0, ((a - p).x * d.x + (a - p).y * d.y) / L2))
            return abs(a - (p + d * t))
        p, q = min(((p, q) for p, q, _ in m.masonry_lines), key=dist)
        horiz = abs(q.x - p.x) >= abs(q.y - p.y)
    rect = _ep_rect(m, a, horiz)
    _rect(page, rect, RED, 0.5, "Engaged Pier", fill=RED, content=e.text or e.tag)
    m.boxes.append(rect)
    if e.tag:
        r = max(rect.width, rect.height) / 2
        m.label_requests.append(("point", (a, r), e.tag, TAG_FS, RED, "Pier Tag"))


def _draw_element(page: pymupdf.Page, e: Element, m: PlanMap) -> None:
    a, b = m(e.start), m(e.end)
    colour = tag_colour(e.tag, e.kind)
    content = e.text or e.tag
    if e.kind == "member" and id(e) in m.bands:
        all_dashed = _prefix(e.tag) in ("SF", "EB")  # perimeter footings: both faces dashed (office practice)
        for p, q, dashed in m.bands[id(e)]:
            dashed = dashed or all_dashed
            _line(page, p, q, colour, LW_OUTLINE, f"Member {_prefix(e.tag)}", content,
                  dashes=[2, 2] if dashed else None)
            m.segments.append((p, q))
        lines = m.bands[id(e)]
        if e.tag.strip().upper() in m.masonry and len(lines) >= 2:
            # The masonry wall on the footing, as the engineers draw it: a solid line down the
            # middle of the dashed footing band.
            (p1, q1, _), (p2, q2, _) = lines[0], lines[1]
            wp, wq = (p1 + p2) * 0.5, (q1 + q2) * 0.5
            _line(page, wp, wq, RED, MASONRY_WALL_W, "Masonry Wall", f"{content} - MASONRY WALL")
            m.segments.append((wp, wq))
            m.masonry_lines.append((wp, wq, e.tag.strip().upper()))
        if e.tag:
            m.label_requests.append(("line", (a, b), e.tag, TAG_FS, colour, "Member Tag"))
    elif e.kind == "member" and _prefix(e.tag) == "S" and abs(b - a) > 20:
        _slab_line(page, e, a, b, colour, m)
    elif e.kind == "member":
        # Slab diagonal (S): a fine line, as the engineers draw it.
        width = LW_FINE if _prefix(e.tag) == "S" else LW_MEMBER
        _line(page, a, b, colour, width, f"Member {_prefix(e.tag) or ''}".strip(), content)
        m.segments.append((a, b))
        if e.tag:
            m.label_requests.append(("line", (a, b), e.tag, TAG_FS, colour, "Member Tag"))
    elif e.kind == "span":
        _arrow(page, a, b, colour, LW_FINE, "Span", content)
        m.segments.append((a, b))
        if e.tag:
            m.label_requests.append(("line", (a, b), e.tag, TAG_FS, colour, "Member Tag"))
    elif e.kind == "bracing":
        dashed = e.tag.strip().lower().startswith("d")
        _line(page, a, b, TEAL, LW_HEAVY, "Bracing", content, dashes=[3, 3] if dashed else None)
        m.segments.append((a, b))
        if e.tag:
            m.label_requests.append(("line", (a, b), e.tag, TAG_FS, TEAL, "Bracing Tag"))
    elif e.kind == "pier" and _prefix(e.tag) == "EP":
        _engaged_pier(page, e, a, m)
    elif e.kind == "pier":
        dia, side = _sizes(f"{e.text} {m.spec(e.tag)}")
        if dia is None:  # 'BP1 230x230 BRICK PIER ON P1': the hole is P1's (600 dia on rock jobs)
            on_ = _ON_PIER.search(f"{e.text} {m.spec(e.tag)}")
            if on_ and on_.group(1).upper() != e.tag.strip().upper():
                dia = _sizes(m.spec(on_.group(1).upper()))[0]
        r = _scaled(m, (dia or PIER_DEFAULT_MM) / 2, 6.0, 2.5, 16.0)
        _circle = page.add_circle_annot(pymupdf.Rect(a.x - r, a.y - r, a.x + r, a.y + r))
        _circle.set_border(width=LW_OUTLINE, dashes=[2, 2])
        _circle.set_colors(stroke=RED)
        _info(_circle, "Pier", content)
        _circle.update()
        if side and m.mm_pt:  # brick / block pier on the bored pier, drawn to its size
            h = _scaled(m, side / 2, 2.0, 1.2, 12.0)
            _rect(page, pymupdf.Rect(a.x - h, a.y - h, a.x + h, a.y + h), RED, LW_OUTLINE, "Pier")
        m.boxes.append(pymupdf.Rect(a.x - r, a.y - r, a.x + r, a.y + r))
        if e.tag:
            m.label_requests.append(("point", (a, r), e.tag, TAG_FS, RED, "Pier Tag"))
    elif e.kind == "column":
        _, side = _sizes(f"{e.text} {m.spec(e.tag)}")
        h = _scaled(m, (side or 90.0) / 2, 2.5, 1.5, 8.0)
        _rect(page, pymupdf.Rect(a.x - h, a.y - h, a.x + h, a.y + h), colour, 0.5, "Column", fill=colour)
        m.boxes.append(pymupdf.Rect(a.x - h, a.y - h, a.x + h, a.y + h))
        if e.tag:
            m.label_requests.append(("point", (a, h), e.tag, TAG_FS, colour, "Column Tag"))
    elif e.kind == "cloud":
        r = pymupdf.Rect(a, b).normalize()
        if r.width < 8 or r.height < 8:
            r = pymupdf.Rect(a.x - 12, a.y - 12, a.x + 12, a.y + 12)
        _rect(page, r, RED, LW_BOLD, "Cloud", clouds=2)
        # The cloud's scallops sit on its edge: keep tags clear of the edge, not the inside.
        for p, q in ((r.tl, r.tr), (r.tr, r.br), (r.br, r.bl), (r.bl, r.tl)):
            m.segments.append((p, q))
        if e.tag or e.text:
            m.label_requests.append(("box", r, e.text or e.tag, TAG_FS, RED, "Cloud Tag"))
    elif e.kind == "tag":
        m.label_requests.append(("point", (a, 0.0), e.text or e.tag, TAG_FS, colour, "Tag"))


# ---------------------------------------------------------------------------
# Callouts: boxed notes in the margins with arrow leaders, like the examples
# ---------------------------------------------------------------------------

CALLOUT_FS = 8.0  # the Arete drawings' note size
CALLOUT_W = 185.0
CALLOUT_MIN_W = 80.0


def _callout_attach(a: pymupdf.Point, box: pymupdf.Rect, horizontal: bool) -> pymupdf.Point:
    """Where a leader leaves its box: the face towards the plan, nearest the anchor."""
    if horizontal:
        return pymupdf.Point(min(max(a.x, box.x0 + 4), box.x1 - 4), box.y1 if a.y > box.y1 else box.y0)
    return pymupdf.Point(box.x0 if a.x < box.x0 else box.x1, min(max(a.y, box.y0 + 3), box.y1 - 3))


def _legs_cross(p1, p2, p3, p4) -> bool:
    def side(a, b, c):
        return (c.x - a.x) * (b.y - a.y) - (c.y - a.y) * (b.x - a.x)
    return side(p3, p4, p1) * side(p3, p4, p2) < 0 and side(p1, p2, p3) * side(p1, p2, p4) < 0


def _callout_line(items: list, rect: pymupdf.Rect, horizontal: bool) -> list | None:
    """Callouts in ONE row (top / bottom margin) or ONE column (right margin), each box as
    near its anchor as the line allows and in the order of the anchors, so no leader runs
    through another box; neighbours whose leaders still cross (a deep anchor beside a
    shallow one) swap places until none do. Returns [(item, box, lines)] or None if they
    don't fit."""
    order = sorted(items, key=lambda t: t[0].x if horizontal else t[0].y)
    row = None
    for _ in range(len(order) ** 2 + 1):
        row = _callout_line_once(order, rect, horizontal)
        if not row:
            return row
        legs = [(it[0], _callout_attach(it[0], box, horizontal)) for it, box, _ in row]
        swap = next((i for i in range(len(row) - 1) if _legs_cross(*legs[i], *legs[i + 1])), None)
        if swap is None:
            return row
        order = [it for it, _, _ in row]
        order[swap], order[swap + 1] = order[swap + 1], order[swap]
    return row


def _callout_line_once(items: list, rect: pymupdf.Rect, horizontal: bool) -> list | None:
    if not items:
        return []
    sized = []
    if horizontal:  # boxes go narrower (and taller) to fit the row
        room = rect.width - ROW_GAP * (len(items) - 1)
        widths = [t[3] for t in items]
        cap = max(widths)
        while cap > CALLOUT_MIN_W and sum(min(w, cap) for w in widths) > room:
            cap -= 2
        if sum(min(w, cap) for w in widths) > room:
            return None
        for (a, text, lines, w, h) in items:
            if w > cap:
                lines = _wrap(text, cap - 8, CALLOUT_FS)
                w = min(cap, max(_text_width(ln, CALLOUT_FS) for ln in lines) + 10)
                h = _text_height(len(lines), CALLOUT_FS)
            if h > rect.height:
                return None
            sized.append((a, lines, w, h))
    else:
        sized = [(a, lines, min(w, rect.width), h) for a, text, lines, w, h in items]
        if sum(t[3] for t in sized) + 5 * (len(sized) - 1) > rect.height:
            return None
    lo_edge, hi_edge, gap = (rect.x0, rect.x1, ROW_GAP) if horizontal else (rect.y0, rect.y1, 5)
    size = [t[2] if horizontal else t[3] for t in sized]
    pos = [(t[0].x if horizontal else t[0].y) - sz / 2 for t, sz in zip(sized, size)]
    for i in range(len(pos)):  # forward: no overlaps, inside the band
        pos[i] = max(pos[i], lo_edge if i == 0 else pos[i - 1] + size[i - 1] + gap)
    for i in range(len(pos) - 1, -1, -1):  # backward
        pos[i] = min(pos[i], (hi_edge if i == len(pos) - 1 else pos[i + 1] - gap) - size[i])
    if pos[0] < lo_edge - 0.5:
        return None
    out = []
    for item, (a, lines, w, h), p in zip(items, sized, pos):
        if horizontal:  # on the face of the band nearest the plan
            y = rect.y1 - h if rect.y1 < a.y else rect.y0
            box = pymupdf.Rect(p, y, p + w, y + h)
        else:
            box = pymupdf.Rect(rect.x0, p, rect.x0 + w, p + h)
        out.append((item, box, lines))
    return out


def _draw_callouts(page: pymupdf.Page, callouts: list[Element], m: PlanMap, bottom_band=BAND_BOTTOM) -> list[str]:
    """Boxed notes in the margins with arrow leaders: one row along the top, one column down
    the right and one row along the bottom, each in the order of its anchors, so callouts
    and their leaders don't overlap one another. What doesn't fit goes to the notes."""
    centre_y = (m.placed.y0 + m.placed.y1) / 2
    right_x = m.placed.x1 - m.placed.width * 0.25
    groups: dict[int, list] = {0: [], 1: [], 2: []}
    for e in callouts:
        a = m(e.start)
        text = (e.text or e.tag).upper()
        lines = _wrap(text, CALLOUT_W - 8, CALLOUT_FS)
        h = _text_height(len(lines), CALLOUT_FS)
        w = min(CALLOUT_W, max(_text_width(ln, CALLOUT_FS) for ln in lines) + 10)
        side = 1 if a.x > right_x else (0 if a.y < centre_y else 2)
        groups[side].append((a, text, lines, w, h))
    bands = {0: (BAND_TOP, True), 1: (BAND_RIGHT, False), 2: (bottom_band, True)}

    def fits(b, items):
        return _callout_line(items, *bands[b]) is not None

    unplaced: list[str] = []
    for b in (0, 2, 1):
        while not fits(b, groups[b]):
            # Give up the callout nearest another band: the right-most for a row, the one
            # nearest the top / bottom for the column.
            if b == 1:
                out = max(groups[1], key=lambda t: abs(t[0].y - centre_y))
                others = [0, 2] if out[0].y < centre_y else [2, 0]
            else:
                out = max(groups[b], key=lambda t: t[0].x)
                others = [1, 2 - b]
            groups[b].remove(out)
            dest = next((o for o in others if o != b and fits(o, groups[o] + [out])), None)
            if dest is None:
                unplaced.append(out[1])
            else:
                groups[dest].append(out)

    def layout():
        return {b: _callout_line(groups[b], *bands[b]) for b in (0, 1, 2)}

    def crossings(lay):
        legs = [(it[0], _callout_attach(it[0], box, bands[b][1]), id(it)) for b in lay for it, box, _ in lay[b]]
        return [(x[2], y[2]) for i, x in enumerate(legs) for y in legs[i + 1:] if _legs_cross(x[0], x[1], y[0], y[1])]

    # Leaders from different bands that cross: move one of the pair into the other's band
    # where that leaves fewer crossings.
    lay = layout()
    for _ in range(3 * len(callouts)):
        bad = crossings(lay)
        if not bad:
            break
        best = None
        for ida, idb in bad:
            ba = next(b for b in groups if any(id(t) == ida for t in groups[b]))
            bb = next(b for b in groups if any(id(t) == idb for t in groups[b]))
            if ba == bb:
                continue
            for it_id, src, dst in ((ida, ba, bb), (idb, bb, ba)):
                it = next(t for t in groups[src] if id(t) == it_id)
                if not fits(dst, groups[dst] + [it]):
                    continue
                groups[src].remove(it)
                groups[dst].append(it)
                n = len(crossings(layout()))
                groups[dst].remove(it)
                groups[src].append(it)
                if n < len(bad) and (best is None or n < best[0]):
                    best = (n, it, src, dst)
        if best is None:
            break
        _, it, src, dst = best
        groups[src].remove(it)
        groups[dst].append(it)
        lay = layout()
    for b in (0, 1, 2):
        row = sorted(lay[b], key=lambda t: t[1].x0)
        sides = [t[0][0].x < t[1].x0 or (t[0][0].x <= t[1].x1 and t[0][0].x <= (t[1].x0 + t[1].x1) / 2) for t in row]
        if bands[b][1]:  # a row of notes: the shoulders stay inside the row (not out into the side column)
            band = bands[b][0]
            for k, t in enumerate(row):
                if t[1].x1 + SHOULDER + 2 > band.x1:
                    sides[k] = True
                elif t[1].x0 - SHOULDER - 2 < band.x0:
                    sides[k] = False
        for (item, box, lines), left in zip(row, sides):
            a = item[0]
            note = _text(page, box, "\n".join(lines), CALLOUT_FS, RED, "Call-out", align=0 if left else 2)
            knee, attach = _leader(page, note, a, box, left, RED, len(lines), row=bands[b][1])
            m.boxes.append(box)
            m.segments += [(a, knee), (knee, attach)]
    return unplaced


SHOULDER = 6.0  # pt: the leader's horizontal shoulder at the note (Arete drawings)
ROW_GAP = 2 * SHOULDER + 6  # pt between notes in a row: room for a shoulder from either side
LEADER_HEAD = (4.0, 1.1)  # pt: filled arrowhead length, half width


def _leader(page, note, a: pymupdf.Point, box: pymupdf.Rect, left: bool, colour, n_lines: int = 1,
            row: bool = False):
    """An Arete leader: from a short horizontal shoulder level with the note's line nearest the
    point (the first line, or the last for a note above it), a fine straight line to the point,
    ending in a small filled arrowhead. Grouped with the note (one item to move in Bluebeam /
    Acrobat). Returns (knee, attach)."""
    mids = [box.y0 + 2 + CALLOUT_FS * 0.62 + i * CALLOUT_FS * 1.18 for i in range(max(1, n_lines))]
    y = min(mids, key=lambda m_: abs(m_ - a.y))
    if row:  # a note in the row above / below the plan: the shoulder on its edge nearest the point,
        y = box.y1 - 0.5 if a.y > box.y1 else box.y0 + 0.5  # so the leader never runs back over the text
    attach = pymupdf.Point(box.x0 - 1 if left else box.x1 + 1, y)
    knee = attach + pymupdf.Point(-SHOULDER if left else SHOULDER, 0)
    d = a - knee
    n = abs(d)
    parts = []
    line = page.add_polyline_annot([a, knee, attach])
    line.set_border(width=LW_LEADER)
    line.set_colors(stroke=colour)
    _info(line, "Call-out Leader")
    line.update()
    parts.append(line)
    if n > LEADER_HEAD[0] * 1.5:
        u = d / n
        v = pymupdf.Point(-u.y, u.x)
        base = a - u * LEADER_HEAD[0]
        head = page.add_polygon_annot([a, base + v * LEADER_HEAD[1], base - v * LEADER_HEAD[1]])
        head.set_border(width=LW_LEADER)
        head.set_colors(stroke=colour, fill=colour)
        _info(head, "Call-out Leader")
        head.update()
        parts.append(head)
    if note is not None:  # grouped with the note: moved and deleted together
        doc = page.parent
        for x in parts:
            try:
                doc.xref_set_key(x.xref, "IRT", f"{note.xref} 0 R")
                doc.xref_set_key(x.xref, "RT", "/Group")
            except Exception:
                pass
    return knee, attach


# ---------------------------------------------------------------------------
# Sheets
# ---------------------------------------------------------------------------


@dataclass
class SheetMeta:
    project: str
    job_no: str
    rev: str
    made_by: str
    date: str
    masonry: bool = False  # brick veneer / masonry walls: wall sheet gets the masonry lintel schedule
    storeys: int = 1  # from the drawing review (NCC 5.2.6 engaged piers: single storey only)
    # From the drawing review, for the NCC 5.2.2 / 5.2.5 checks on the articulation sheet: the AS 2870
    # site class used, whether the masonry is rendered / painted, and the wall height stated.
    site_class: str = ""
    rendered: bool = False
    wall_height: str = ""
    cavity: bool = False  # cavity / double brick walls (AS 4773.1 Cl 13.3(f): joints min 470 from corners)
    wall_type: str = ""  # NCC 4.2 construction type (office_checks.ncc_wall_type), for the Table 4.2.15 check
    # For the AS 4773.1 / NCC Vol Two scope checks: wind class, tiled roof (lintel load type B),
    # roof pitch, and the masonry material (clay / concrete, for expansion vs contraction joints).
    wind: str = ""
    tiled_roof: bool = False
    roof_pitch: str = ""
    material: str = ""
    reinforced: bool = False
    arete: bool = False  # sheets on the office Arete A3 title block (app/assets/title_block_a3.pdf)
    client: str = ""
    # Title block / structural notes field values typed in the tool (base field name -> value,
    # e.g. 'ADDRESS', 'CHECKED BY', 'ISSUE DESCRIPTION - 2'); a value given here wins.
    fields: dict = dataclasses.field(default_factory=dict)
    # Every sheet made (drawing number, title), for the cover sheet's drawing register.
    register: list = dataclasses.field(default_factory=list)
    # Column positions from the master sheet (footings first), put on every other sheet drawn
    # on the same page: (page index, [column elements], master sheet title) or None.
    columns: object = None
    # Columns / double studs the master sheet does not show, shared by the wall and roof sheets
    # (the union of both, the wall sheet's position kept where they agree): same form as columns.
    wall_columns: object = None
    presnapped: set = dataclasses.field(default_factory=set)  # sheet kinds already snapped
    # The separate footing sheet's strip footings / edge beams (snapped), for the separate floor
    # sheet's bearer check: (page index, [elements]) or None.
    footings: object = None
    # The wall sheet's opening jambs (lintel ends) and wall point loads (double studs / columns),
    # for engaged piers under them on the footing sheet (NCC 5.2.6): (page index, [Point]) or None.
    wall_points: object = None
    # Beam spans used in the calculations: tag -> span in mm ('DECK BEAM VB1 ... SPAN 2.8 m').
    calc_spans: dict = dataclasses.field(default_factory=dict)
    # One plan crop for every plan sheet drawn on the same page: page index -> (x1, y1, x2, y2), the
    # union of their tightened crops - the whole building shows on each and the sheets line up.
    page_crops: dict = dataclasses.field(default_factory=dict)
    # Racking note for the wall sheet from the bracing check (calculation sheet on):
    # notes(sheet, page aspect) -> the sheet's notes with it. None: leave Claude's notes.
    racking_notes: object = None


# Office masonry lintel schedule (office_rules.md): steel lintels for the outer brick skin.
MASONRY_LINTELS = [("UP TO 900", "100x10 FL"), ("900 - 1500", "100x75x8 UA"), ("1500 - 3300", "150x100x10 UA")]
MASONRY_LINTEL_NOTE = ("ALL MASONRY LINTELS TO BEAR MIN 150 INTO BRICKWORK EACH END, LONG LEG VERTICAL, MIN 3 COURSES "
                       "OVER, MAX 3 m MASONRY OVER (NCC 5.6.7). OVER 3300 BY ENGINEER.")


def _is_masonry(design) -> bool:
    if design is None:
        return False
    if getattr(design, "masonry_walls", None):  # masonry on part of the new work (e.g. a brick link wall)
        return True
    text = " ".join(str(getattr(design, k, "") or "") for k in ("external_wall_type", "framing_material", "governing_standard"))
    return re.search(r"brick|masonry|block|veneer|AS ?3700|AS ?4773", text, re.I) is not None


ARETE_TB = Path(__file__).parent / "assets" / "title_block_a3.pdf"


def _fit_fs(text: str, width: float, fs: float, smallest: float = 5.0) -> float:
    """Font size that fits text across a field's width (the template's size if it fits)."""
    while fs > smallest and _text_width(text, fs) > width - 3:
        fs -= 0.5
    return fs


def _tb_field(page: pymupdf.Page, name: str, rect: pymupdf.Rect, value: str, fontsize: float) -> None:
    """A fillable text field (as in the office title block template), holding the job value."""
    fontsize = _fit_fs(value, rect.width, fontsize) if value else fontsize
    w = pymupdf.Widget()
    w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    w.field_name = name
    w.rect = rect
    w.field_value = value
    w.text_font = "Helv"
    w.text_fontsize = fontsize
    w.text_color = BLACK
    w.border_width = 0
    page.add_widget(w)


def _arete_title_block(page: pymupdf.Page, meta: "SheetMeta", title: str, dwg_no: str) -> None:
    """The office Arete A3 title block under the sheet (border, logo, company details) with the
    template's fillable fields, filled with the job values (blank where there is none). Field
    names carry the drawing number ('CLIENT (S10-01)') so every sheet's fields are its own."""
    with pymupdf.open(ARETE_TB) as tpl:
        page.show_pdf_page(page.rect, tpl, 0, overlay=False)
        fields = [(w.field_name, pymupdf.Rect(w.rect), w.text_fontsize) for w in tpl[0].widgets()]
    values = {**_title_block_values(meta), "DRAWING TITLE 1": title, "DRAWING TITLE 2": "", "SHEET NUMBER": dwg_no}
    widths = {name: r.width for name, r, _ in fields}
    values = _tb_wrap(values, widths, "PROJECT TITLE", "ADDRESS")
    values = _tb_wrap(values, widths, "DRAWING TITLE 1", "DRAWING TITLE 2")
    for name, r, _ in fields:
        _tb_field(page, f"{name} ({dwg_no})", r, str(values.get(name, "") or "").upper(), TB_FS)


# Every title block value in one font and size - the template's own label size.
TB_FS = 8.0


def _tb_wrap(values: dict, widths: dict, first: str, second: str) -> dict:
    """A value too long for its field at TB_FS goes on to the empty field under it (the project
    title onto the address line, the drawing title onto its second line), split at a comma or
    a space, so the size stays the same as every other field."""
    v = str(values.get(first, "") or "").upper()
    w = widths.get(first)
    if not v or w is None or second not in widths or str(values.get(second, "") or "").strip() \
            or _text_width(v, TB_FS) <= w - 3:
        return values
    words = v.split()
    cuts = [k for k in range(len(words) - 1, 0, -1) if words[k - 1].endswith(",")]  # at a comma first,
    cuts += [k for k in range(len(words) - 1, 0, -1) if words[k - 1] == "-" and k not in cuts]  # then ' - '
    cuts += [k for k in range(len(words) - 1, 0, -1) if k not in cuts]
    for k in cuts:
        a, b = " ".join(words[:k]), " ".join(words[k:])
        if _text_width(a, TB_FS) <= w - 3:
            return {**values, first: a, second: b}
    return values


STRUCT_NOTES = Path(__file__).parent / "assets" / "structural_notes_n2.pdf"


def _title_block_values(meta: "SheetMeta") -> dict[str, str]:
    """Job values for the Arete title block fields (by base field name)."""
    return {
        "PROJECT NUMBER": meta.job_no, "PROJECT TITLE": (meta.project or "").upper(), "ADDRESS": "",
        "CLIENT": meta.client, "SHEET REVISION": meta.rev, "SHEET DATE": meta.date,
        "DRAWING STATUS": "PRELIMINARY", "DESIGNED BY": meta.made_by, "DRAWN BY": meta.made_by,
        "APPROVED BY": "", "CHECKED BY": "",
        "ISSUE REVISION - 1": meta.rev, "ISSUE DESCRIPTION - 1": "PRELIMINARY MARK-UP", "ISSUE DATE - 1": meta.date,
    } | {k: str(v).strip() for k, v in (meta.fields or {}).items()
         if k in TB_FIELDS and str(v or "").strip()}  # typed in the tool: these win


# Every fillable field on the title block and structural notes (base names; the sheet's
# DRAWING TITLE / SHEET NUMBER are set per sheet, so they are not typed in).
TB_FIELDS = ["CLIENT", "PROJECT NUMBER", "PROJECT TITLE", "ADDRESS", "SHEET REVISION", "SHEET DATE",
             "DRAWING STATUS", "DESIGNED BY", "DRAWN BY", "CHECKED BY", "APPROVED BY"] + [
    f"ISSUE {c} - {i}" for i in range(1, 8) for c in ("REVISION", "DESCRIPTION", "DATE")]


def structural_notes_register() -> list[tuple[str, str]]:
    """(drawing number, title) of the office structural notes sheets, from their own text:
    'GENERAL NOTES - SHEET 1' ... 'WHS NOTES - SHEET 2', as on the Arete cover sheets."""
    out: list[tuple[str, str]] = []
    count: dict[str, int] = {}
    with pymupdf.open(STRUCT_NOTES) as doc:
        for i, page in enumerate(doc):
            t = page.get_text()
            no = re.search(r"\bS01-\d\d\b", t)
            kind = "WHS NOTES" if "WHS NOTES" in t else "GENERAL NOTES"
            count[kind] = count.get(kind, 0) + 1
            out.append((no.group(0) if no else dwg_no(NOTES_SERIES, i + 1), f"{kind} - SHEET {count[kind]}"))
    return out


def _cover_sheet(meta: "SheetMeta", register: list[tuple[str, str]]) -> pymupdf.Document:
    """The Arete cover sheet (S00-01) on the title block: STRUCTURAL DRAWINGS, the project and
    address, and the drawing register (drawing no., title, revision, date) of the whole set."""
    doc = pymupdf.open()
    meta.register.append(("S00-01", "COVER SHEET"))
    page = _new_sheet(doc, meta, "COVER SHEET", dwg_no(0))
    values = _title_block_values(meta)
    project = (values.get("PROJECT TITLE") or meta.project or "").upper().strip()
    address = (values.get("ADDRESS") or "").upper().strip()
    if not address and "," in project:
        project, address = (x.strip() for x in project.split(",", 1))
    cx = (28 + 1162) / 2
    y = 56.0
    for text, fs in [("STRUCTURAL DRAWINGS", 30)] + [(project, 30)] * bool(project) + [
            (ln.strip(), 22) for ln in address.split(",") if ln.strip()]:
        while fs > 12 and _text_width(text, fs) > 1000:
            fs -= 1
        _text(page, pymupdf.Rect(cx - 520, y, cx + 520, y + fs * 1.35), text, fs, BLACK, "Cover", align=1)
        y += fs * 1.55
    rev, date = values.get("SHEET REVISION", meta.rev), values.get("SHEET DATE", meta.date)
    cols = [(cx - 230, cx - 110, "DRAWING NO."), (cx - 110, cx + 110, "DRAWING TITLE"),
            (cx + 110, cx + 160, "REV"), (cx + 160, cx + 240, "DATE")]
    y = max(y + 60, 310)
    for x0, x1, h in cols:
        _text(page, pymupdf.Rect(x0, y, x1, y + 21), h, 15, BLACK, "Cover Register", align=1)
    y += 26
    rows = [("S00-01", "COVER SHEET")] + sorted(dict(register).items())
    for no, title in rows:
        for (x0, x1, _), v in zip(cols, (no, title, rev, date)):
            _text(page, pymupdf.Rect(x0, y, x1, y + 13), str(v or "").upper(), 8.5, BLACK, "Cover Register", align=1)
        y += 15.6
        if y > 700:
            break
    return doc


def structural_notes(meta: "SheetMeta") -> pymupdf.Document:
    """The office structural notes sheets (S01-01 to S01-05, N2) with their title block form
    fields kept fillable and filled with the job values (the template's placeholder text is
    cleared where the job has no value)."""
    doc = pymupdf.open(STRUCT_NOTES)
    values = _title_block_values(meta)
    if doc.page_count:
        widths = {re.sub(r"\s*\(\d+\)\s*$", "", w.field_name or ""): w.rect.width for w in doc[0].widgets()}
        values = _tb_wrap(values, widths, "PROJECT TITLE", "ADDRESS")
    for page in doc:
        wanted = {}
        for w in page.widgets():
            base = re.sub(r"\s*\(\d+\)\s*$", "", w.field_name or "")  # 'ISSUE DATE - 2 (1)' -> 'ISSUE DATE - 2'
            base = re.sub(r"(ISSUE \w+ - \d)\(\d+\)$", r"\1", base)  # 'ISSUE DATE - 1(2)'
            wanted[w.xref] = str(values.get(base, "") or "").upper()
        # An empty value clears the template's placeholder: PyMuPDF ignores '', so /V is emptied
        # directly (on the field and any parent) before the appearance is rebuilt.
        for xref, value in wanted.items():
            if not value:
                doc.xref_set_key(xref, "V", "()")
                parent = doc.xref_get_key(xref, "Parent")
                if parent[0] == "xref":
                    doc.xref_set_key(int(parent[1].split()[0]), "V", "()")
        for w in page.widgets():  # fresh widget objects: they read the cleared values
            if wanted.get(w.xref):
                fs = _fit_fs(wanted[w.xref], w.rect.width, TB_FS)  # one size; smaller only if it can't fit
                if fs != w.text_fontsize:  # the DA string holds the size
                    doc.xref_set_key(w.xref, "DA", f"(0 0 0 rg /Helv {fs:g} Tf)")
                    w = next(x for x in page.widgets() if x.xref == w.xref)
                w.field_value = wanted[w.xref]
            w.update()
    return doc


def _new_sheet(out: pymupdf.Document, meta: SheetMeta, title: str, dwg_no: str) -> pymupdf.Page:
    page = out.new_page(width=A3.width, height=A3.height)
    if meta.arete:  # drawings on the title block go in the cover sheet's register (never the calculation sheet)
        meta.register.append((dwg_no, title))
    if meta.arete and ARETE_TB.exists():
        # The title block names the project and the drawing: no heading on the sheet itself.
        _arete_title_block(page, meta, title, dwg_no)
    else:
        _title(page, meta.project, title)
    return page


def _is_lintel(e: Element) -> bool:
    return e.kind == "member" and _prefix(e.tag) == "L"


def _lintel_from_codes(p: pymupdf.Point, q: pymupdf.Point, coded) -> tuple[pymupdf.Point, pymupdf.Point] | None:
    """Lintel snap: onto the architect's coded opening (A1812 ...) it sits over - same
    wall direction, within reach across, overlapping it or within about an opening
    width along (the nearest wins). Bearing ~10% of the span (max 3 pt) each side."""
    horiz = abs(q.x - p.x) >= abs(q.y - p.y)
    lo, hi = sorted((p.x, q.x) if horiz else (p.y, q.y))
    c0 = (p.y + q.y) / 2 if horiz else (p.x + q.x) / 2
    best = None
    for o in coded:
        if o.horizontal != horiz or abs(o.c - c0) > 12:
            continue
        width = o.a1 - o.a0
        overlap = min(hi, o.a1) - max(lo, o.a0)
        # Overlapping it, or just off it (Claude's placement can be a window-width out).
        if overlap < 0.3 * width and abs((lo + hi) / 2 - (o.a0 + o.a1) / 2) > width + 6:
            continue
        score = abs((lo + hi) / 2 - (o.a0 + o.a1) / 2) + abs(o.c - c0)
        if best is None or score < best[0]:
            best = (score, o)
    if best is None:
        return None
    o = best[1]
    bear = min(3.0, 0.1 * (o.a1 - o.a0))
    s, e = o.a0 - bear, o.a1 + bear
    return (pymupdf.Point(s, o.c), pymupdf.Point(e, o.c)) if horiz else (pymupdf.Point(o.c, s), pymupdf.Point(o.c, e))


def _align_engaged_piers(sheet: MarkupSheet, rect: pymupdf.Rect) -> int:
    """Engaged piers (EP) sit where each bearer ends on a base wall. Snapping moves bearers onto
    the walls and piers onto nearby corners separately, so after snapping each EP is put back on
    the end of its bearer (as finally placed), on the wall's centreline. Returns how many moved."""
    w, h = rect.width, rect.height

    def P(pt):
        return pymupdf.Point(pt.x * w, pt.y * h)

    walls = [(P(e.start), P(e.end)) for e in sheet.elements
             if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]
    ends = [P(pt) for e in sheet.elements if e.kind == "member" and re.fullmatch(r"B\d+", e.tag.strip().upper())
            for pt in (e.start, e.end)]
    if not walls or not ends:
        return 0

    def on_wall(pt):
        best = None
        for a, b in walls:
            d = b - a
            L2 = d.x * d.x + d.y * d.y
            t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((pt - a).x * d.x + (pt - a).y * d.y) / L2))
            f = a + d * t
            if best is None or abs(pt - f) < abs(pt - best):
                best = f
        return best

    targets = [(end, on_wall(end)) for end in ends]
    targets = [(e, f) for e, f in targets if f is not None and abs(e - f) <= 14]  # bearer ends on a wall
    moved, used = 0, set()
    for i, e in enumerate(sheet.elements):
        if e.kind != "pier" or not e.tag.strip().upper().startswith("EP"):
            continue
        at = P(e.start)
        cand = [(abs(at - end), k, f) for k, (end, f) in enumerate(targets) if k not in used and abs(at - end) <= 30]
        if not cand:
            continue
        _, k, f = min(cand)
        used.add(k)
        pt = Point(x=f.x / w, y=f.y / h)
        sheet.elements[i] = e.model_copy(update={"start": pt, "end": pt})
        moved += 1
    return moved


BEARER_GRID_TOL = 1.1  # a bay may come out this much over the scheduled bearer centres


def _bearer_grid(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Bearers at their scheduled centres (office practice: 'B1 ... AT 1800 CTRS', so the engaged
    piers they land on are 1800 apart): the bearers running one way are set out from the perimeter
    wall on one side at exactly the scheduled centres, the last bay taking the remainder. Each
    bearer moves to the nearest set-out line (two on one line become one, over both lengths) and
    the piers on it go with it. Left as drawn when that would leave a bay over the centres or move
    a bearer by most of a bay."""
    if not scale:
        return []
    w, h = page.rect.width, page.rect.height
    per_mm = mm_to_pt(1, scale)
    specs = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    out = []
    # only bearers with scheduled centres (B1 'AT MAX 1800 CTRS'), not a deck / landing bearer (B2)
    spaced = {t for t, x in specs.items() if re.fullmatch(r"B\d+", t) and _CTRS.search(x)}
    for horiz in (True, False):
        rows = []
        for k, e in enumerate(sheet.elements):
            if e.kind != "member" or e.tag.strip().upper() not in spaced:
                continue
            a, b = pts_of(e, w, h)
            if (abs(b.x - a.x) >= abs(b.y - a.y)) != horiz:
                continue
            c = (a.y + b.y) / 2 if horiz else (a.x + b.x) / 2
            lo, hi = sorted((a.x, b.x) if horiz else (a.y, b.y))
            rows.append([c, lo, hi, k])
        if len(rows) < 2:
            continue
        ctrs = [float(m.group(1)) for k in {r[3] for r in rows}
                for m in [_CTRS.search(specs.get(sheet.elements[k].tag.strip().upper(), "")
                                       or sheet.elements[k].text)] if m]
        if not ctrs:
            continue
        step = min(ctrs) * per_mm
        walls = []
        for e in sheet.elements:
            if e.kind == "member" and _prefix(e.tag) in ("SF", "EB"):
                a, b = pts_of(e, w, h)
                if (abs(b.x - a.x) >= abs(b.y - a.y)) == horiz:
                    lo, hi = sorted((a.x, b.x) if horiz else (a.y, b.y))
                    walls.append(((a.y + b.y) / 2 if horiz else (a.x + b.x) / 2, lo, hi))
        rows.sort()

        def overlap(lo, hi, lo2, hi2):
            return min(hi, hi2) - max(lo, lo2) > 0.5 * min(hi - lo, hi2 - lo2)

        first, last = rows[0], rows[-1]
        before = [c for c, lo, hi in walls if c < first[0] - 2 and overlap(first[1], first[2], lo, hi)]
        after = [c for c, lo, hi in walls if c > last[0] + 2 and overlap(last[1], last[2], lo, hi)]
        if not before or not after:
            continue
        for start, far, sign in ((max(before), min(after), 1), (min(after), max(before), -1)):
            targets, t = [], start + sign * step
            while (far - t) * sign > 300 * per_mm:
                targets.append(t)
                t += sign * step
            if not targets:
                break
            assign: dict[int, list] = {}
            for r in rows:
                j = min(range(len(targets)), key=lambda j: abs(targets[j] - r[0]))
                assign.setdefault(j, []).append(r)
            if len(assign) < len(targets) or any(abs(targets[j] - r[0]) > 0.9 * step
                                                for j, rs in assign.items() for r in rs):
                continue
            new = [(targets[j], min(r[1] for r in rs), max(r[2] for r in rs), rs) for j, rs in assign.items()]
            lines = [(c, lo, hi) for c, lo, hi, _ in new] + walls
            ok = True
            for c, lo, hi, _ in new:
                for side in (-1, 1):
                    near = [abs(c2 - c) for c2, lo2, hi2 in lines
                            if (c2 - c) * side > 2 and overlap(lo, hi, lo2, hi2)]
                    if near and min(near) > step * BEARER_GRID_TOL:
                        ok = False
            if not ok:
                continue
            if all(len(rs) == 1 and abs(c - rs[0][0]) < 0.05 * step for c, _, _, rs in new):
                break  # already at the centres
            drop, moved = set(), 0
            for c, lo, hi, rs in new:
                keep = rs[0][3]
                for r in rs:
                    old = r[0]
                    for i, e in enumerate(sheet.elements):  # the piers on this bearer go with it
                        if e.kind != "pier" or _prefix(e.tag) not in ("P", "BP"):
                            continue
                        p = pymupdf.Point(e.start.x * w, e.start.y * h)
                        along, across = (p.x, p.y) if horiz else (p.y, p.x)
                        if abs(across - old) <= 3 and r[1] - 3 <= along <= r[2] + 3:
                            q = pymupdf.Point(p.x, c) if horiz else pymupdf.Point(c, p.y)
                            sheet.elements[i] = e.model_copy(update={"start": Point(x=q.x / w, y=q.y / h),
                                                                     "end": Point(x=q.x / w, y=q.y / h)})
                    if r[3] != keep:
                        drop.add(r[3])
                a, b = (pymupdf.Point(lo, c), pymupdf.Point(hi, c)) if horiz else (pymupdf.Point(c, lo), pymupdf.Point(c, hi))
                if abs(c - rs[0][0]) > 0.5 or len(rs) > 1:
                    moved += 1
                sheet.elements[keep] = sheet.elements[keep].model_copy(update={
                    "start": Point(x=a.x / w, y=a.y / h), "end": Point(x=b.x / w, y=b.y / h)})
            if drop:
                sheet.elements = [e for i, e in enumerate(sheet.elements) if i not in drop]
            out.append(f"{title}: bearers set out at {min(ctrs):.0f} ctrs from the perimeter wall ({moved} moved"
                       f"{f', {len(drop)} merged into the bearer beside them' if drop else ''}) so the engaged "
                       f"piers they land on are {min(ctrs):.0f} apart - check")
            break
    return out


def _engaged_piers_at_bearer_ends(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Office practice: an engaged pier is drawn where a bearer lands on the base wall; the rest
    along the wall (max 1800 centres, opening sides) are the typical base-wall note. Engaged
    piers Claude drew along a wall with no bearer end at them are removed (those under point
    loads from the wall sheet are added back after)."""
    w, h = page.rect.width, page.rect.height
    reach = mm_to_pt(300, scale) if scale else 8.0
    ends = [p for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("B", "DB")
            for p in pts_of(e, w, h)]
    cols = [pymupdf.Point(e.start.x * w, e.start.y * h) for e in sheet.elements if e.kind == "column"]
    if not ends:
        return []
    eps = [(i, pymupdf.Point(e.start.x * w, e.start.y * h)) for i, e in enumerate(sheet.elements)
           if e.kind == "pier" and _prefix(e.tag) == "EP"]
    keep = set()
    for q in ends + cols:  # one engaged pier per bearer end / column: the nearest
        near = [(abs(p - q), i) for i, p in eps if abs(p - q) <= reach]
        if near:
            keep.add(min(near)[1])
    drop = [i for i, _ in eps if i not in keep]
    if not drop:
        return []
    sheet.elements = [e for i, e in enumerate(sheet.elements) if i not in set(drop)]
    return [f"{title}: {len(drop)} engaged pier(s) with no bearer landing on them (or a second one at a bearer end) removed - engaged piers are "
            "drawn at the bearer ends; the rest along the base wall are the typical base-wall note"]


def _snap_to_drawing(src_page: pymupdf.Page, sheet: MarkupSheet, title: str) -> list[str]:
    """Move members onto the real geometry of a vector drawing (see snap.py):
    lintels onto their openings; footings, bearers and beams onto the walls they run
    along; bracing panels onto their walls at their scaled length, off openings;
    joist / rafter ends onto the walls, bearers and beams they bear on; piers and
    columns onto the member or wall they support (a member end / crossing if close).
    Returns warnings naming anything that should have snapped but didn't."""
    lintels = [i for i, e in enumerate(sheet.elements) if _is_lintel(e)]
    walled = [i for i, e in enumerate(sheet.elements)
              if e.kind == "member" and _prefix(e.tag) in FOOTING_TAGS | BEAM_TAGS]
    bracing = [i for i, e in enumerate(sheet.elements) if e.kind == "bracing"]
    spans = [i for i, e in enumerate(sheet.elements)
             if (e.kind in ("span", "member") and _prefix(e.tag) in SPAN_TAGS)
             or (e.kind == "span" and not _prefix(e.tag))]
    points = [i for i, e in enumerate(sheet.elements) if e.kind in ("pier", "column")]
    if not lintels and not walled and not bracing and not spans and not points:
        return []
    try:
        geo = Geometry(src_page)
    except Exception:
        geo = None
    if geo is None or not geo.usable:
        return [f"{title}: drawing has no vector line work (scanned?) - members are placed from "
                "Claude's reading of the image; check lintels, bearers, beams and bracing line up"]
    w, h = src_page.rect.width, src_page.rect.height

    def pts(e: Element) -> tuple[pymupdf.Point, pymupdf.Point]:
        return pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)

    def put(i: int, r) -> None:
        sheet.elements[i] = sheet.elements[i].model_copy(update={
            "start": Point(x=r[0].x / w, y=r[0].y / h),
            "end": Point(x=r[1].x / w, y=r[1].y / h),
        })

    warnings: list[str] = []
    missed: list[str] = []
    # The architect's coded openings (A1812 = 1800 high x 1200 wide ...) on this page.
    coded = []
    if lintels:
        scale, _ = drawing_scale(src_page, geo)
        if scale:
            try:
                coded = find_openings(src_page, geo, scale)
            except Exception:
                coded = []
    specs = {s.tag.strip().upper(): s.text.upper() for s in sheet.schedule}
    for i in lintels:
        e = sheet.elements[i]
        if any(w in f"{specs.get(e.tag.strip().upper(), '')} {e.text}".upper() for w in ("CONTINUOUS", "CONTINOUS", "LEDGER")):
            # A continuous lintel / ledger runs over several openings: keep its length and
            # only bring it onto its wall (snapping it to one opening would cut it short).
            r = snap_to_wall(geo, *pts(e))
            if r is not None:
                put(i, r)
            continue
        # The architect's code picks WHICH opening; its jamb lines then give the exact edges.
        rc = _lintel_from_codes(*pts(sheet.elements[i]), coded)
        if rc is not None:
            r = snap_span(geo, *rc) or rc
        else:
            r = snap_span(geo, *pts(sheet.elements[i]))
        if r is None:
            missed.append(sheet.elements[i].tag)
        else:
            put(i, r)
    if missed:
        warnings.append(f"{title}: {len(lintels) - len(missed)} of {len(lintels)} lintels snapped to openings in the "
                        f"drawing; left as placed by Claude, check: {', '.join(missed)}")

    if walled:
        piers_cols = [pts(e)[0] for e in sheet.elements if e.kind in ("pier", "column")]
        results = snap_members(geo, [(_prefix(sheet.elements[i].tag), *pts(sheet.elements[i])) for i in walled],
                               piers_cols)
        off_wall_footings = []
        for i, r in zip(walled, results):
            if r is not None:
                put(i, r)
            elif _prefix(sheet.elements[i].tag) in FOOTING_TAGS:
                off_wall_footings.append(sheet.elements[i].tag)
        if off_wall_footings:
            # Bearers / beams can legitimately span mid-room; footings normally sit under walls.
            warnings.append(f"{title}: footing line(s) not on a wall in the drawing, left as placed by Claude, "
                            f"check: {', '.join(off_wall_footings)}")
    if bracing:
        scale, how = drawing_scale(src_page, geo)
        if scale is None:
            warnings.append(f"{title}: drawing scale not found, so bracing panels keep the lengths Claude "
                            "drew; check them against their tags")
        not_on_wall, problems = [], []
        try:
            fp_b = Footprint(geo)
            in_b = (lambda pt: fp_b.contains(pt, tol=0)) if fp_b.ok else None
        except Exception:
            in_b = None
        for i in bracing:
            e = sheet.elements[i]
            mm = bracing_length_mm(e.tag)
            r = snap_bracing(geo, *pts(e), mm_to_pt(mm, scale) if mm and scale else None, in_b)
            if r is None:
                not_on_wall.append(e.tag or "bracing")
                continue
            put(i, r[:2])
            if r[2] and not r[2].startswith("moved"):
                problems.append(f"{e.tag} ({r[2]})")
        if not_on_wall:
            warnings.append(f"{title}: bracing not on a wall in the drawing, left as placed by Claude, check: "
                            f"{', '.join(not_on_wall)}")
        if problems:
            warnings.append(f"{title}: bracing that may be over an opening, check: {'; '.join(problems)}")
    if lintels or bracing:
        warnings += _contain(geo, sheet, lintels, bracing, pts, put, title, src_page)
        lintels = [i for i, e in enumerate(sheet.elements) if _is_lintel(e)]
        spans = [i for i, e in enumerate(sheet.elements)
                 if (e.kind in ("span", "member") and _prefix(e.tag) in SPAN_TAGS)
                 or (e.kind == "span" and not _prefix(e.tag))]
        points = [i for i, e in enumerate(sheet.elements) if e.kind in ("pier", "column")]
    _turn_span_arrows(sheet, pts, put)
    joist_fp = None
    if any(_prefix(e.tag) == "J" for e in sheet.elements):
        try:
            joist_fp = Footprint(geo)
        except Exception:
            joist_fp = None
    if spans:
        # Supports: walls in the drawing plus this sheet's (already snapped) bearers,
        # beams, ledgers, lintels and footings.
        supports = []
        for e in sheet.elements:
            if e.kind == "member" and (_prefix(e.tag) in BEAM_TAGS | FOOTING_TAGS or _prefix(e.tag) == "L"):
                a, b = pts(e)
                horiz = abs(b.x - a.x) >= abs(b.y - a.y)
                lo, hi = sorted((a.x, b.x) if horiz else (a.y, b.y))
                supports.append((horiz, (a.y + b.y) / 2 if horiz else (a.x + b.x) / 2, lo, hi))
        for i in spans:
            r = snap_span_ends(geo, *pts(sheet.elements[i]), supports)
            if r is not None and r[2]:
                put(i, r[:2])
    perimeter = []
    for e in sheet.elements:  # perimeter footings (already snapped onto the walls)
        if e.kind == "member" and _prefix(e.tag) in ("SF", "EB"):
            a, b = pts(e)
            h_ = abs(b.x - a.x) >= abs(b.y - a.y)
            lo, hi = sorted((a.x, b.x) if h_ else (a.y, b.y))
            perimeter.append((h_, (a.y + b.y) / 2 if h_ else (a.x + b.x) / 2, lo, hi))
    if perimeter or (joist_fp is not None and joist_fp.ok):
        # Floor joists wall to wall; their arrows across them, ending at the walls. Not the
        # wet-area joists (J3 at 350 under bathrooms / laundries): they cover only the wet rooms,
        # so they keep the extent Claude drew (ends already snapped to their supports).
        wet = _wet_joist_tags(sheet)
        for i, e in enumerate(sheet.elements):
            if _prefix(e.tag) == "J" and e.kind in ("member", "span") and e.tag.strip().upper() not in wet:
                r = _wall_to_wall(geo, joist_fp if joist_fp is not None and joist_fp.ok else None,
                                  *pts(e), perimeter=perimeter or None)
                if r is not None:
                    put(i, r)
    if points:
        # Lines a pier / column can sit on: this sheet's (snapped) members and the walls.
        members = []
        for e in sheet.elements:
            if e.kind == "member" and _prefix(e.tag) not in SPAN_TAGS:
                a, b = pts(e)
                horiz = abs(b.x - a.x) >= abs(b.y - a.y)
                lo, hi = sorted((a.x, b.x) if horiz else (a.y, b.y))
                members.append((horiz, (a.y + b.y) / 2 if horiz else (a.x + b.x) / 2, lo, hi))
        lines = members + [(True, c, lo, hi) for c, lo, hi, _ in _wall_runs(geo, True)] \
            + [(False, c, lo, hi) for c, lo, hi, _ in _wall_runs(geo, False)]
        targets = point_targets(lines, members)
        for i in points:
            e = sheet.elements[i]
            r = snap_point(pts(e)[0], lines, targets)
            if r is not None:
                put(i, (r, r))
    try:
        _follow_skewed_walls(geo, sheet, pts, put)
    except Exception as e:  # never lose the sheet over it
        warnings.append(f"{title}: out-of-square wall not followed ({e})")
    try:
        warnings += _footings_off_existing_walls(src_page, sheet, pts, title, geo=geo)
    except Exception as e:
        warnings.append(f"{title}: existing wall check skipped ({e})")
    try:
        warnings += _lintels_off_existing(src_page, sheet, pts, title)
    except Exception as e:
        warnings.append(f"{title}: existing building lintel check skipped ({e})")
    try:
        warnings += _bearers_off_base_walls(sheet, pts, put, title)
    except Exception as e:
        warnings.append(f"{title}: bearer / footing check skipped ({e})")
    try:
        try:
            lint_scale = drawing_scale(src_page, geo)[0]
        except Exception:
            lint_scale = None
        warnings += _lintel_checks(geo, sheet, pts, title, lint_scale)
    except Exception as e:
        warnings.append(f"{title}: lintel checks skipped ({e})")
    try:
        warnings += _bracing_off_lintels(geo, sheet, pts, put, title)
    except Exception as e:
        warnings.append(f"{title}: bracing / lintel check skipped ({e})")
    return warnings


def _bracing_off_lintels(geo: Geometry, sheet: MarkupSheet, pts, put, title: str) -> list[str]:
    """A bracing panel drawn over a lintel (so over an opening): moved along its wall to just
    clear of the lintel, on whichever side has solid wall for its full length (nearest first);
    named when neither side has room."""
    def line(e):
        a, b = pts(e)
        hz = abs(b.x - a.x) >= abs(b.y - a.y)
        lo, hi = sorted((a.x, b.x) if hz else (a.y, b.y))
        return hz, (a.y + b.y) / 2 if hz else (a.x + b.x) / 2, lo, hi

    lintels = [line(e) for e in sheet.elements if _is_lintel(e)]
    moved, stuck = [], []
    for i, e in enumerate(sheet.elements):
        if e.kind != "bracing":
            continue
        hz, c, lo, hi = line(e)
        over = [l for l in lintels if l[0] == hz and abs(l[1] - c) <= 6 and min(hi, l[3]) - max(lo, l[2]) > 2]
        if not over:
            continue
        L = hi - lo
        o_lo, o_hi = min(l[2] for l in over), max(l[3] for l in over)
        near = [wc for wc, wlo, whi, _ in (geo.walls[0] if hz else geo.walls[1])
                if abs(wc - c) <= 6 and wlo <= hi + L and whi >= lo - L]
        centres = sorted(set(round(v, 1) for v in near), key=lambda v: abs(v - c)) or [c]
        options = []
        for start in (o_hi + 1.0, o_lo - 1.0 - L):  # just past the lintel, either side
            end = start + L
            clash = any(l[0] == hz and abs(l[1] - c) <= 6 and min(end, l[3]) - max(start, l[2]) > 0 for l in lintels)
            if clash:
                continue
            for wc in centres:  # any wall face / centreline here with solid wall for the full panel
                run = _run(geo, hz, wc, (start + end) / 2)
                if run and run[0] - 1 <= start and end <= run[1] + 1:
                    options.append((abs(start - lo), start, end))
                    break
        if not options:
            stuck.append(e.tag or "bracing")
            continue
        _, s0, s1 = min(options)
        a, b = pts(e)
        if hz:
            na, nb = pymupdf.Point(s0, a.y), pymupdf.Point(s1, b.y)
        else:
            na, nb = pymupdf.Point(a.x, s0), pymupdf.Point(b.x, s1)
        put(i, (na, nb) if ((b.x - a.x) if hz else (b.y - a.y)) >= 0 else (nb, na))
        moved.append(e.tag or "bracing")
    out = []
    if moved:
        out.append(f"{title}: bracing {', '.join(moved)} moved clear of a lintel (it was over an opening)")
    if stuck:
        out.append(f"{title}: bracing over an opening (drawn over a lintel) with no solid wall beside it - "
                   f"re-place it: {', '.join(stuck)}")
    return out


_WET = re.compile(r"\b(WET|TILED|TILE|BATH(ROOM)?S?|ENSUITES?|WCS?|LAUNDR(Y|IES)|SHOWERS?)\b", re.I)


def _wet_joist_tags(sheet: MarkupSheet) -> set[str]:
    """Joist tags scheduled for wet / tiled areas only ('J3: ... AT 350 CTRS UNDER WET / TILED
    AREAS'), or at closer centres than the sheet's other joists while naming a wet room."""
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule if _prefix(s.tag) == "J"}
    return {t for t, text in spec.items() if _WET.search(text)} if len(spec) > 1 else set()


def _existing_wall_fills(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Existing walls as architects usually draw them: neutral mid-grey filled wall pieces
    (thin filled shapes), in displayed page coordinates."""
    m = page.rotation_matrix
    out = []
    for g in page.get_drawings():
        f = g.get("fill")
        if not f or max(f) - min(f) > 0.08 or not 0.5 <= sum(f) / 3 <= 0.9:
            continue
        r = g["rect"] * m
        if min(r.width, r.height) <= 20 and max(r.width, r.height) >= 2:
            out.append(r)
    return out


def _footings_off_existing_walls(page: pymupdf.Page, sheet: MarkupSheet, pts, title: str, put=None,
                                 geo: Geometry | None = None) -> list[str]:
    """A new strip footing / edge beam along an existing (grey-filled) wall belongs right beside
    it: PARALLEL to the existing wall on the new side, its face at the existing wall's face -
    never under it (markup 48) and not set back from it (markup 53). A footing drawn under or
    within about 1.5 m of an existing wall running along it is moved there; where the existing
    wall steps out (a chimney breast) the footing steps round it. The footings meeting it and
    its engaged piers follow. Skipped where most footings qualify (every wall drawn grey)."""
    foots = [i for i, e in enumerate(sheet.elements) if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]
    if len(foots) < 2:
        return []
    fills = _existing_wall_fills(page)
    if not fills:
        return []
    try:  # with the wall geometry: CAD sets often carry no printed scale
        scale = drawing_scale(page, geo if geo is not None else Geometry(page))[0]
    except Exception:
        scale = None
    D = mm_to_pt(1500, scale) if scale else 45.0  # how far out an existing wall is looked for
    spec = {s_.tag.strip().upper(): s_.text for s_ in sheet.schedule}
    allp = [pts(sheet.elements[i]) for i in foots]
    cx = sum(p.x + q.x for p, q in allp) / (2 * len(allp))
    cy = sum(p.y + q.y for p, q in allp) / (2 * len(allp))
    W, H = page.rect.width, page.rect.height

    def side(a, u):
        n = pymupdf.Point(-u.y, u.x)
        mid = a
        return n if (cx - mid.x) * n.x + (cy - mid.y) * n.y >= 0 else n * -1

    def cover(a, b) -> float:  # share of a footing's length with an existing wall beside / under it
        L = abs(b - a)
        u = (b - a) / L
        n = side((a + b) * 0.5, u)
        hits = 0
        k_n = max(2, int(L / 2))
        for k in range(k_n + 1):
            t = L * k / k_n
            for r in fills:
                cs = [r.tl, r.tr, r.bl, r.br]
                al = [(c - a).x * u.x + (c - a).y * u.y for c in cs]
                ac = [(c - a).x * n.x + (c - a).y * n.y for c in cs]
                if min(al) - 0.5 <= t <= max(al) + 0.5 and max(ac) >= -D and min(ac) <= 1.0:
                    hits += 1
                    break
        return hits / (k_n + 1)

    # Claude often draws the footing beside the existing wall in pieces (a run, a short run by a
    # chimney, a jog between them). Merge every piece along one existing wall into a single
    # straight run first, so it is placed as one footing (pieces placed one by one come out wrong).
    pieces = []
    for i in foots:
        a, b = pts(sheet.elements[i])
        if abs(b - a) >= 8 and cover(a, b) >= 0.6:
            pieces.append(i)
    groups: list[list[int]] = []
    for i in sorted(pieces, key=lambda k: -abs(pts(sheet.elements[k])[1] - pts(sheet.elements[k])[0])):
        a, b = pts(sheet.elements[i])
        u = (b - a) / abs(b - a)
        for g in groups:
            ga, gb = pts(sheet.elements[g[0]])
            gu = (gb - ga) / abs(gb - ga)
            gn = pymupdf.Point(-gu.y, gu.x)
            if abs(u.x * gu.y - u.y * gu.x) < 0.17 and \
                    abs(((a + b) * 0.5 - ga).x * gn.x + ((a + b) * 0.5 - ga).y * gn.y) <= D:
                g.append(i)
                break
        else:
            groups.append([i])
    if groups and len(sum(groups, [])) <= len(foots) / 2:
        drop, add = set(), []
        for g in groups:
            if len(g) < 2:
                continue
            ga, gb = pts(sheet.elements[g[0]])
            gu = (gb - ga) / abs(gb - ga)
            gn = pymupdf.Point(-gu.y, gu.x)
            ts, acs, wts = [], [], []
            for i in g:
                a, b = pts(sheet.elements[i])
                ts += [(a - ga).x * gu.x + (a - ga).y * gu.y, (b - ga).x * gu.x + (b - ga).y * gu.y]
                acs.append(((a + b) * 0.5 - ga).x * gn.x + ((a + b) * 0.5 - ga).y * gn.y)
                wts.append(abs(b - a))
            t0, t1 = min(ts), max(ts)
            ac = sum(x * wt for x, wt in zip(acs, wts)) / sum(wts)
            lo_ac, hi_ac = min(acs) - 2, max(acs) + 2
            # the jogs and stubs between / at the ends of the pieces (short footings - a few
            # footing widths - in the zone beside the wall) go too
            jog = 3 * (mm_to_pt(225, scale) if scale else 6.0)
            for k in foots:
                if k in g:
                    continue
                a, b = pts(sheet.elements[k])
                if abs(b - a) > jog:
                    continue
                inside = all(t0 - jog <= (p - ga).x * gu.x + (p - ga).y * gu.y <= t1 + jog and
                             min(lo_ac, -D) - 3 <= (p - ga).x * gn.x + (p - ga).y * gn.y <= max(hi_ac, D) + 3
                             for p in (a, b))
                if inside:
                    drop.add(k)
            na, nb = ga + gu * t0 + gn * ac, ga + gu * t1 + gn * ac
            e = sheet.elements[g[0]]
            add.append(e.model_copy(update={"start": Point(x=na.x / W, y=na.y / H), "end": Point(x=nb.x / W, y=nb.y / H)}))
            drop.update(g)
        if add:
            sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop] + add
            foots = [i for i, e in enumerate(sheet.elements) if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]

    plans = {}  # footing index -> (a, u, n, [(t0, t1, offset)])
    for i in foots:
        e = sheet.elements[i]
        a, b = pts(e)
        L = abs(b - a)
        if L < 40:
            continue  # short jogs / steps follow the long runs they join
        u = (b - a) / L
        n = pymupdf.Point(-u.y, u.x)
        mid = (a + b) * 0.5
        if (cx - mid.x) * n.x + (cy - mid.y) * n.y < 0:
            n = n * -1  # towards the new work
        boxes = []  # (along lo, along hi, face across) of the existing wall pieces beside / under it
        for r in fills:
            cs = [r.tl, r.tr, r.bl, r.br]
            al = [(c - a).x * u.x + (c - a).y * u.y for c in cs]
            ac = [(c - a).x * n.x + (c - a).y * n.y for c in cs]
            if max(al) < 0 or min(al) > L or max(ac) < -D or min(ac) > 1.0:
                continue  # off its length, too far out, or on the new side
            boxes.append((min(al), max(al), max(ac)))
        if not boxes:
            continue
        step = 2.0
        ts = [min(L, k * step) for k in range(int(L / step) + 2)]
        face = [max((f for lo, hi, f in boxes if lo - 0.5 <= t <= hi + 0.5), default=None) for t in ts]
        covered = sum(f is not None for f in face) / len(face)
        if covered < 0.6:
            continue  # not running along an existing wall
        for k in range(len(face)):  # openings in the existing wall: carry the face across
            if face[k] is None:
                near = [face[j] for j in range(len(face)) if face[j] is not None]
                left = next((face[j] for j in range(k, -1, -1) if face[j] is not None), None)
                right = next((face[j] for j in range(k, len(face)) if face[j] is not None), None)
                face[k] = max(v for v in (left, right) if v is not None) if (left or right) is not None else max(near)
        # A projection drawn as an outline (a chimney breast's two faces, hollow between): the
        # footing goes round the whole of it, not back in between its faces.
        win = int(30 / step)
        face = [max(face[k], min(max(face[max(0, k - win):k + 1]), max(face[k:k + win + 1])))
                for k in range(len(face))]
        m_ = _WIDTH.search(f"{e.text} {spec.get(e.tag.strip().upper(), '')}")
        half = mm_to_pt((float(m_.group(1)) if m_ else 450.0) / 2, scale) if scale else 6.0
        offs = [round(f + half, 1) for f in face]
        runs = [[ts[0], ts[0], offs[0]]]
        for t, o in zip(ts[1:], offs[1:]):
            if abs(o - runs[-1][2]) <= 0.6:
                runs[-1][1] = t
            else:
                runs.append([t, t, o])
        # Short runs (a sliver of a fill) take the larger (further-in) neighbour.
        merged = []
        for r in runs:
            if merged and r[1] - r[0] < 6:
                merged[-1][1] = r[1]
                merged[-1][2] = max(merged[-1][2], r[2])
            else:
                merged.append(r)
        merged[0][0], merged[-1][1] = 0.0, L
        for k in range(1, len(merged)):
            merged[k][0] = merged[k - 1][1]
        if all(abs(r[2]) <= 0.5 for r in merged):
            continue  # already right beside the wall
        plans[i] = (a, u, n, merged)
    if not plans or len(plans) > len(foots) / 2:
        return []

    W, H = page.rect.width, page.rect.height

    def P_(p):
        return Point(x=p.x / W, y=p.y / H)

    ends = {}  # old end point -> new end point (for the footings meeting a moved one)
    new_elems = []
    for i, (a, u, n, runs) in plans.items():
        e = sheet.elements[i]
        b = a + u * runs[-1][1]
        ends[(round(a.x, 1), round(a.y, 1))] = a + n * runs[0][2]
        ends[(round(b.x, 1), round(b.y, 1))] = b + n * runs[-1][2]
        prev = None
        for t0, t1, o in runs:
            s0, s1 = a + u * t0 + n * o, a + u * t1 + n * o
            if prev is not None and abs(prev - s0) > 0.3:  # the step round a projection
                new_elems.append(e.model_copy(update={"start": P_(prev), "end": P_(s0)}))
            new_elems.append(e.model_copy(update={"start": P_(s0), "end": P_(s1)}))
            prev = s1

    def offset_at(p):
        for i, (a, u, n, runs) in plans.items():
            t = (p - a).x * u.x + (p - a).y * u.y
            if -6 <= t <= runs[-1][1] + 6 and abs(p - (a + u * t)) <= 6:
                o = next((r[2] for r in runs if r[0] - 0.01 <= min(max(t, 0), runs[-1][1]) <= r[1] + 0.01), runs[-1][2])
                return a + u * t + n * o
        return None

    def meet(end, other):
        """A footing ending at / near a moved one (at right angles to it): its end goes onto the
        moved footing's new line, where that line now runs at this position."""
        d = end - other
        if abs(d) < 1e-6:
            return end
        v = d / abs(d)
        for i, (a, u, n, runs) in plans.items():
            if abs(v.x * u.x + v.y * u.y) > 0.3:
                continue  # not at right angles to it
            t = (end - a).x * u.x + (end - a).y * u.y
            if not -6 <= t <= runs[-1][1] + 6:
                continue
            across = (end - a).x * n.x + (end - a).y * n.y
            o = next((r[2] for r in runs if r[0] - 0.01 <= min(max(t, 0), runs[-1][1]) <= r[1] + 0.01), runs[-1][2])
            if abs(across - o) <= 3 or abs(across) <= max(D, 20):  # at / near the old or new line
                denom = v.x * n.x + v.y * n.y
                if abs(denom) < 1e-6:
                    continue
                k = (o - ((other - a).x * n.x + (other - a).y * n.y)) / denom
                return other + v * k
        return end

    out_elems = []
    for k, e in enumerate(sheet.elements):
        if k in plans:
            continue
        if e.kind == "member" and _prefix(e.tag) in ("SF", "EB"):
            p, q = pts(e)
            for old, new in ends.items():
                o = pymupdf.Point(*old)
                if abs(p - o) <= 3:
                    p = new
                if abs(q - o) <= 3:
                    q = new
            p, q = meet(p, q), meet(q, p)
            e = e.model_copy(update={"start": P_(p), "end": P_(q)})
        elif e.kind == "pier" and _prefix(e.tag) == "EP":
            np_ = offset_at(pts(e)[0])
            if np_ is not None:
                e = e.model_copy(update={"start": P_(np_), "end": P_(np_)})
        out_elems.append(e)
    sheet.elements = [e for e in out_elems + new_elems  # a step / jog collapsed by the move goes
                      if not (e.kind == "member" and _prefix(e.tag) in ("SF", "EB")
                              and abs(pts(e)[1] - pts(e)[0]) < 0.5)]
    tags = sorted({e.tag for e in new_elems})
    return [f"{title}: {', '.join(tags)} along the existing wall moved to run parallel right beside it on the new "
            "side (never under it, not set back from it), stepping round any projection. Confirm the existing "
            "footing position on site"]


def _lintels_off_existing(page: pymupdf.Page, sheet: MarkupSheet, pts, title: str, reach: float = 30.0) -> list[str]:
    """Lintels drawn inside the existing building: on an existing (grey-filled) wall and away
    from all the new work (more than `reach` pt from every new member / bracing panel) - there
    is no new opening there, so they are removed. A lintel at the existing wall the new work
    joins (a formed / widened opening beside the new work) is kept."""
    lint = [i for i, e in enumerate(sheet.elements) if _is_lintel(e)]
    if not lint:
        return []
    fills = _existing_wall_fills(page)
    if not fills:
        return []
    grown = [pymupdf.Rect(r.x0 - 5, r.y0 - 5, r.x1 + 5, r.y1 + 5) for r in fills]

    def in_existing_wall(i: int) -> bool:  # spans an opening in a grey wall: both ends bear on it
        a, b = pts(sheet.elements[i])
        return all(any(r.contains(p) for r in grown) for p in (a, b))

    on_existing = [i for i in lint if in_existing_wall(i)]
    if not on_existing:
        return []
    new = [pts(e) for k, e in enumerate(sheet.elements)
           if k not in on_existing and e.kind in ("member", "bracing") and not _is_lintel(e)]
    new += [pts(sheet.elements[k]) for k in lint if k not in on_existing]
    if not new or len(on_existing) == len(lint):
        return []  # every lintel in a grey wall (the architect fills every wall grey), or nothing new to measure from

    def dist(p, a, b):
        d = b - a
        L2 = d.x * d.x + d.y * d.y
        t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((p - a).x * d.x + (p - a).y * d.y) / L2))
        return abs(p - (a + d * t))

    drop = []
    for i in on_existing:
        a, b = pts(sheet.elements[i])
        if min(min(dist(p, na, nb) for na, nb in new) for p in (a, b, (a + b) * 0.5)) > reach:
            drop.append(i)
    if not drop:
        return []
    tags = [sheet.elements[i].tag for i in drop]
    sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in set(drop)]
    return [f"{title}: lintel(s) {', '.join(tags)} removed - drawn in the existing building, away from the new work "
            "(no new opening there)"]


def _bearers_off_base_walls(sheet: MarkupSheet, pts, put, title: str, reach: float = 10.0) -> list[str]:
    """A bearer (B) drawn along a perimeter strip footing / edge beam (SF / EB): the base wall
    on that footing carries the joists there, so the bearer is redundant. Mostly along one
    (80%+): removed. Partly along one with one clear stretch left (e.g. on past the footing
    under an internal wall): trimmed to that stretch, ending on the footing line."""
    foots = []
    for e in sheet.elements:
        if e.kind == "member" and _prefix(e.tag) in ("SF", "EB"):
            a, b = pts(e)
            if abs(b - a) > 1:
                foots.append((a, b))
    if not foots:
        return []
    removed, trimmed, drop = [], [], set()
    for i, e in enumerate(sheet.elements):
        if e.kind != "member" or not re.fullmatch(r"B\d+", e.tag.strip().upper()):
            continue
        a, b = pts(e)
        L = abs(b - a)
        if L < 4:
            continue
        u = (b - a) / L
        n = pymupdf.Point(-u.y, u.x)
        cover = []
        for fa, fb in foots:
            fu = (fb - fa) / abs(fb - fa)
            if abs(u.x * fu.y - u.y * fu.x) > 0.09:  # not parallel (about 5 degrees)
                continue
            if max(abs((fa - a).x * n.x + (fa - a).y * n.y), abs((fb - a).x * n.x + (fb - a).y * n.y)) > reach:
                continue
            t0, t1 = sorted(((fa - a).x * u.x + (fa - a).y * u.y, (fb - a).x * u.x + (fb - a).y * u.y))
            t0, t1 = max(t0, 0.0), min(t1, L)
            if t1 > t0:
                cover.append((t0, t1))
        if not cover:
            continue
        cover.sort()
        merged = [list(cover[0])]
        for t0, t1 in cover[1:]:
            if t0 <= merged[-1][1] + 2:
                merged[-1][1] = max(merged[-1][1], t1)
            else:
                merged.append([t0, t1])
        covered = sum(t1 - t0 for t0, t1 in merged)
        if covered >= 0.8 * L:
            drop.add(i)
            removed.append(e.tag)
            continue
        gaps, last = [], 0.0  # clear stretches (stubs past a footing corner don't count)
        for t0, t1 in merged:
            if t0 - last > reach:
                gaps.append((last, t0))
            last = max(last, t1)
        if L - last > reach:
            gaps.append((last, L))
        if covered >= 0.3 * L and len(gaps) == 1 and gaps[0][1] - gaps[0][0] >= 0.15 * L:
            g0, g1 = gaps[0]
            put(i, (a + u * g0, a + u * g1))
            trimmed.append(e.tag)
    if drop:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop]
    out = []
    if removed:
        out.append(f"{title}: bearer(s) {', '.join(removed)} removed - drawn along a perimeter strip footing / "
                   "base wall, which carries the joists there")
    if trimmed:
        out.append(f"{title}: bearer(s) {', '.join(trimmed)} trimmed to end at the perimeter footing - the part "
                   "along the base wall is carried by the wall")
    return out


def _post_symbols(page: pymupdf.Page, scale: int | None) -> list[pymupdf.Point]:
    """The architect's posts on the plan: small squares about 75-130 mm across (a 90x90 post /
    89 SHS), centres in displayed page coordinates."""
    if not scale:
        return []
    lo, hi = mm_to_pt(75, scale), mm_to_pt(130, scale)
    m = page.rotation_matrix
    out = []
    for g in page.get_drawings():
        r = g["rect"] * m
        if lo <= r.width <= hi and lo <= r.height <= hi and abs(r.width - r.height) <= 0.25 * max(r.width, r.height):
            c = pymupdf.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
            if all(abs(c - q) > 0.5 for q in out):
                out.append(c)
    return out


def _columns_to_posts(sheet: MarkupSheet, page: pymupdf.Page, title: str) -> list[str]:
    """Columns where the architect draws the posts: each column moves onto the post symbol within
    about 600 mm of it; a post on a deck bearer / verandah beam line (within its length) with no
    column near it gets one. Run on the master sheet, before the columns are lined up and copied."""
    try:
        scale = drawing_scale(page, Geometry(page))[0]
    except Exception:
        scale = None
    posts = _post_symbols(page, scale)
    cols = [k for k, e in enumerate(sheet.elements) if e.kind == "column"]
    if not posts or not cols:
        return []
    w, h = page.rect.width, page.rect.height
    reach = mm_to_pt(600, scale)

    def P_(e):
        return pymupdf.Point(e.start.x * w, e.start.y * h)

    used, moved = set(), 0
    for k in sorted(cols, key=lambda k: min(abs(P_(sheet.elements[k]) - q) for q in posts)):
        c = P_(sheet.elements[k])
        cand = [(abs(c - q), j) for j, q in enumerate(posts) if j not in used and abs(c - q) <= reach]
        if not cand:
            continue
        d, j = min(cand)
        used.add(j)
        if d > 0.3:
            q = posts[j]
            sheet.elements[k] = sheet.elements[k].model_copy(
                update={"start": Point(x=q.x / w, y=q.y / h), "end": Point(x=q.x / w, y=q.y / h)})
            moved += 1
    # Posts on a deck bearer / verandah beam line with no column: add one (same tag as the row's).
    tag = next((sheet.elements[k].tag for k in cols if sheet.elements[k].tag), "C1")
    beams = [pts_of(e, w, h) for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("VB", "DB", "RB")]
    added = 0
    for j, q in enumerate(posts):
        if j in used or any(abs(q - P_(e)) <= reach for e in sheet.elements if e.kind == "column"):
            continue
        for a, b in beams:
            d = b - a
            L2 = d.x * d.x + d.y * d.y
            if L2 < 1:
                continue
            t = ((q - a).x * d.x + (q - a).y * d.y) / L2
            if -0.02 <= t <= 1.02 and abs(q - (a + d * t)) <= mm_to_pt(75, scale):  # ON the line
                sheet.elements.append(Element(kind="column", tag=tag, start=Point(x=q.x / w, y=q.y / h),
                                              end=Point(x=q.x / w, y=q.y / h), text=""))
                added += 1
                break
    if not (moved or added):
        return []
    return [f"{title}: columns set on the architect's posts ({moved} moved{f', {added} added at posts on the beam / bearer lines' if added else ''}) - check"]


def _columns_and_pads(sheet: MarkupSheet, page: pymupdf.Page, title: str, reach: float = 9.0,
                      move_columns: bool = True) -> list[str]:
    """Columns as the engineers set them out: a row of columns (deck / verandah posts) on ONE line,
    the deck bearer / verandah beam it carries or is bolted to on that same line, and a pad pier
    under every column (footing sheets). Columns within `reach` pt of a common line are put on it
    (on the beam's line when a beam runs along them); a deck bearer / verandah beam running parallel
    within `reach` of the line is moved onto it; a pier near a column is moved under it, else a P1
    is added. Returns warnings."""
    w, h = page.rect.width, page.rect.height

    def P_(e):
        return pymupdf.Point(e.start.x * w, e.start.y * h)

    def put_pt(k, p):
        sheet.elements[k] = sheet.elements[k].model_copy(
            update={"start": Point(x=p.x / w, y=p.y / h), "end": Point(x=p.x / w, y=p.y / h)})

    cols = [k for k, e in enumerate(sheet.elements) if e.kind == "column"]
    if not cols:
        return []
    beams = [k for k, e in enumerate(sheet.elements) if e.kind == "member" and _prefix(e.tag) in ("VB", "DB", "RB")]
    moved_cols = moved_beams = 0
    for vertical in (True, False):
        key = (lambda p: p.x) if vertical else (lambda p: p.y)
        along = (lambda p: p.y) if vertical else (lambda p: p.x)
        pts = sorted(cols, key=lambda k: key(P_(sheet.elements[k])))
        groups: list[list[int]] = []
        for k in pts:
            if groups and abs(key(P_(sheet.elements[k])) - key(P_(sheet.elements[groups[-1][0]]))) <= reach:
                groups[-1].append(k)
            else:
                groups.append([k])
        for g in groups:
            if len(g) < 2:
                continue
            cs = [key(P_(sheet.elements[k])) for k in g]
            lo, hi = min(along(P_(sheet.elements[k])) for k in g), max(along(P_(sheet.elements[k])) for k in g)
            # a beam running along this row decides the line
            line = None
            for b in beams:
                a, bb = pts_of(sheet.elements[b], w, h)
                if vertical != (abs(bb.y - a.y) > abs(bb.x - a.x)):
                    continue
                c = (a.x + bb.x) / 2 if vertical else (a.y + bb.y) / 2
                b_lo, b_hi = sorted((along(a), along(bb)))
                if abs(c - sum(cs) / len(cs)) <= reach and min(b_hi, hi) - max(b_lo, lo) > 0:
                    line = c if line is None else line
            if line is None or not move_columns:
                line = sorted(cs)[len(cs) // 2]  # (columns copied from the master sheet stay put)
            for k in g:
                p = P_(sheet.elements[k])
                q = pymupdf.Point(line, p.y) if vertical else pymupdf.Point(p.x, line)
                if abs(q - p) > 0.2:
                    put_pt(k, q)
                    moved_cols += 1
            for b in beams:
                e = sheet.elements[b]
                a, bb = pts_of(e, w, h)
                if vertical != (abs(bb.y - a.y) > abs(bb.x - a.x)):
                    continue
                c = (a.x + bb.x) / 2 if vertical else (a.y + bb.y) / 2
                b_lo, b_hi = sorted((along(a), along(bb)))
                if 0.2 < abs(c - line) <= reach and min(b_hi, hi + reach) - max(b_lo, lo - reach) > 0:
                    if vertical:
                        na, nb = pymupdf.Point(line, a.y), pymupdf.Point(line, bb.y)
                    else:
                        na, nb = pymupdf.Point(a.x, line), pymupdf.Point(bb.x, line)
                    sheet.elements[b] = e.model_copy(update={"start": Point(x=na.x / w, y=na.y / h),
                                                             "end": Point(x=nb.x / w, y=nb.y / h)})
                    moved_beams += 1
    # A beam ending at a column (a verandah outrigger, a bearer onto a post) runs through the column
    # and ends exactly at it - moved sideways onto it if it is a little off.
    colpts = [P_(sheet.elements[k]) for k in cols]
    for b in beams:
        e = sheet.elements[b]
        a, bb = pts_of(e, w, h)
        u = bb - a
        L = abs(u)
        if L < 1:
            continue
        u = u / L
        n = pymupdf.Point(-u.y, u.x)
        shift = None
        for i in (0, 1):
            for c in colpts:
                t = (c - a).x * u.x + (c - a).y * u.y
                off = (c - a).x * n.x + (c - a).y * n.y
                if abs(off) <= reach and abs(t - (0 if i == 0 else L)) <= reach:
                    shift = n * off if shift is None else shift
                    break
        if shift is not None and abs(shift) > 0.2:
            a, bb = a + shift, bb + shift
            moved_beams += 1
        ends = [a, bb]
        for i in (0, 1):
            for c in colpts:
                t = (c - a).x * u.x + (c - a).y * u.y
                off = abs(c - (a + u * t))
                if off <= 1.5 and abs(t - (0 if i == 0 else L)) <= reach and abs(ends[i] - c) > 0.2:
                    ends[i] = a + u * t
                    moved_beams += 1
                    break
        if shift is not None and abs(shift) > 0.2 and ends == [a, bb]:
            sheet.elements[b] = e.model_copy(update={"start": Point(x=a.x / w, y=a.y / h),
                                                     "end": Point(x=bb.x / w, y=bb.y / h)})
            continue
        if ends[0] != a or ends[1] != bb:
            sheet.elements[b] = e.model_copy(update={"start": Point(x=ends[0].x / w, y=ends[0].y / h),
                                                     "end": Point(x=ends[1].x / w, y=ends[1].y / h)})
    out = []
    if moved_cols or moved_beams:
        out.append(f"{title}: columns lined up ({moved_cols} moved{f', {moved_beams} beam / bearer line(s) moved onto them' if moved_beams else ''})")
    # Pad piers under the columns (sheets that draw piers - the footing / floor sheets).
    if not any(e.kind == "pier" for e in sheet.elements):
        return out
    sched = [s.tag.strip().upper() for s in sheet.schedule]
    pad_tag = next((t for t in sched if _prefix(t) == "P"), "P1")
    used, added, shifted = set(), 0, 0
    for k in [k for k, e in enumerate(sheet.elements) if e.kind == "column"]:
        c = P_(sheet.elements[k])
        cand = [(abs(P_(e) - c), j) for j, e in enumerate(sheet.elements)
                if e.kind == "pier" and _prefix(e.tag) == "P" and j not in used and abs(P_(e) - c) <= 2.5 * reach]
        if cand:
            d, j = min(cand)
            used.add(j)
            if d > 0.2:
                put_pt(j, c)
                shifted += 1
            continue
        sheet.elements.append(Element(kind="pier", tag=pad_tag, start=sheet.elements[k].start,
                                      end=sheet.elements[k].start, text=""))
        used.add(len(sheet.elements) - 1)
        added += 1
    if added or shifted:
        out.append(f"{title}: pad piers under the columns ({shifted} moved under their column, {added} added)")
    return out


PIER_CLEAR_MM = float(os.environ.get("PIER_CLEAR_MM", "600"))  # 450 dia piers closer than this overlap / clash
PIER_PAIR_MM = 600.0  # piers under parallel stringers / bearers this close along are set in pairs


def _pier_rank(e: Element, cols: list[pymupdf.Point], p: pymupdf.Point) -> int:
    """Which of two clashing piers to keep: a column's pad, then a bored pier (P), then a brick pier."""
    if any(abs(p - c) <= 1.0 for c in cols):
        return 0
    return 1 if _prefix(e.tag) == "P" else 2


def _pier_clashes(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Piers as one consistent set (footing sheets): two piers closer than PIER_CLEAR_MM (450 dia
    holes overlapping) under the same member - a brick pier beside a column's pad, a bearer pier
    beside the column it is bolted to - become one (the column's pad, else the bored pier, is kept
    and the member bears on it); piers under two parallel stringers / deck bearers are set in
    pairs across them (the joists span between); clashing piers under different members are named."""
    if not scale:
        return []
    w, h = page.rect.width, page.rect.height
    per_mm = 72 / 25.4 / scale
    clear, pair = PIER_CLEAR_MM * per_mm, PIER_PAIR_MM * per_mm

    def P_(e):
        return pymupdf.Point(e.start.x * w, e.start.y * h)

    cols = [P_(e) for e in sheet.elements if e.kind == "column"]
    members = [(pts_of(e, w, h), e) for e in sheet.elements
               if e.kind == "member" and _prefix(e.tag) in ("B", "DB", "ST", "VB", "SF", "EB", "IB", "LD")]

    def on(p, seg, tol=3.0):
        a, b = seg
        u = b - a
        L2 = u.x * u.x + u.y * u.y
        if L2 < 1:
            return False
        t = max(0.0, min(1.0, ((p - a).x * u.x + (p - a).y * u.y) / L2))
        return abs(p - (a + u * t)) <= tol

    def carriers(p):
        return {id(e) for seg, e in members if on(p, seg)}

    strip_ids = {id(e) for _, e in members if _prefix(e.tag) in ("SF", "EB")}

    # Piers in pairs across parallel stringers / deck bearers (the ramp / deck joists span between them).
    lines = [(seg, e) for seg, e in members if _prefix(e.tag) in ("ST", "DB")]
    paired = 0
    for a in range(len(lines)):
        for b in range(a + 1, len(lines)):
            (a0, a1), _ = lines[a]
            (b0, b1), _ = lines[b]
            ua, ub = a1 - a0, b1 - b0
            if abs(ua) < 1 or abs(ub) < 1:
                continue
            ua, ub = ua / abs(ua), ub / abs(ub)
            if abs(abs(ua.x * ub.x + ua.y * ub.y) - 1) > 0.02:
                continue  # not parallel
            gap = abs((b0 - a0).x * -ua.y + (b0 - a0).y * ua.x)
            if gap > 3000 * per_mm or gap < 100 * per_mm:
                continue
            along = (lambda p: p.x) if abs(ua.x) > abs(ua.y) else (lambda p: p.y)
            on_a = [k for k, e in enumerate(sheet.elements) if e.kind == "pier" and on(P_(e), (a0, a1))]
            on_b = [k for k, e in enumerate(sheet.elements) if e.kind == "pier" and on(P_(e), (b0, b1))]
            for ka in on_a:
                pa = P_(sheet.elements[ka])
                near = [(abs(along(P_(sheet.elements[kb])) - along(pa)), kb) for kb in on_b]
                near = [x for x in near if 0.5 < x[0] <= pair]
                if not near:
                    continue
                _, kb = min(near)
                pb = P_(sheet.elements[kb])
                ra, rb = _pier_rank(sheet.elements[ka], cols, pa), _pier_rank(sheet.elements[kb], cols, pb)
                if ra == 0 and rb == 0:
                    continue  # two columns: both stay
                fixed, move = (pa, kb) if ra <= rb else (pb, ka)
                q = P_(sheet.elements[move])
                q = pymupdf.Point(along(fixed), q.y) if abs(ua.x) > abs(ua.y) else pymupdf.Point(q.x, along(fixed))
                sheet.elements[move] = sheet.elements[move].model_copy(
                    update={"start": Point(x=q.x / w, y=q.y / h), "end": Point(x=q.x / w, y=q.y / h)})
                paired += 1
    piers = [k for k, e in enumerate(sheet.elements) if e.kind == "pier" and _prefix(e.tag) in ("P", "BP")]
    drop, merged, clash = set(), [], []
    for i, k in enumerate(piers):
        for j in piers[i + 1:]:
            if k in drop or j in drop:
                continue
            ek, ej = sheet.elements[k], sheet.elements[j]
            pk, pj = P_(ek), P_(ej)
            d = abs(pk - pj)
            if d >= clear:
                continue
            keep, lose = (k, j) if _pier_rank(ek, cols, pk) <= _pier_rank(ej, cols, pj) else (j, k)
            ck, cl = carriers(P_(sheet.elements[keep])), carriers(P_(sheet.elements[lose]))
            # a strip footing's pier (a corner / step) stays unless the one kept is on that footing too
            strip_lost = {k_ for k_ in cl if k_ in strip_ids} - ck
            if d > 1.0 and strip_lost:
                clash.append(f"{ek.tag.strip()} / {ej.tag.strip()} {d / per_mm:.0f} mm apart")
            elif d <= 1.0 or (cl and cl & ck) or (not cl):
                drop.add(lose)
                merged.append(f"{sheet.elements[lose].tag.strip()} {d / per_mm:.0f} mm from "
                              f"{sheet.elements[keep].tag.strip()}")
            else:
                clash.append(f"{ek.tag.strip()} / {ej.tag.strip()} {d / per_mm:.0f} mm apart")
    if drop:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop]
    # A pier beside a strip footing it does not sit on (a stringer / bearer pier next to the base
    # wall): its hole cuts into the footing.
    specs = {s_.tag.strip().upper(): s_.text for s_ in sheet.schedule}

    def dia_mm(e):
        t = f"{e.text} {specs.get(e.tag.strip().upper(), '')}"
        d_ = _sizes(t)[0]
        on_ = _ON_PIER.search(t)
        if d_ is None and on_:
            d_ = _sizes(specs.get(on_.group(1).upper(), ""))[0]
        return d_ or PIER_DEFAULT_MM

    strips = []
    for seg, e in members:
        if _prefix(e.tag) in ("SF", "EB"):
            m_ = _WIDTH.search(f"{e.text} {specs.get(e.tag.strip().upper(), '')}")
            strips.append((seg, e.tag.strip(), float(m_.group(1)) if m_ else 450.0))
    cut = []
    for e in sheet.elements:
        if e.kind != "pier" or _prefix(e.tag) not in ("P", "BP"):
            continue
        p = P_(e)
        if any(on(p, seg) for seg, _, _ in strips):
            continue
        for (a, b), tag, width in strips:
            u = b - a
            L2 = u.x * u.x + u.y * u.y
            if L2 < 1:
                continue
            t = max(0.0, min(1.0, ((p - a).x * u.x + (p - a).y * u.y) / L2))
            d = abs(p - (a + u * t)) / per_mm
            if d < dia_mm(e) / 2 + width / 2:
                cut.append(f"{e.tag.strip()} {d:.0f} mm from {tag}")
                break
    out = []
    if cut:
        out.append(f"{title}: pier hole(s) cut into the strip footing beside them ({len(cut)}): {', '.join(cut[:8])} "
                   "- sit the member on the base wall / strip footing (pier dropped) or move the pier clear, check")
    if merged:
        out.append(f"{title}: overlapping piers merged ({len(merged)}): {', '.join(merged[:8])} - the member "
                   "bears on the pier kept (a column's pad first)")
    if paired:
        out.append(f"{title}: {paired} pier(s) moved to pair up across parallel stringers / deck bearers")
    if clash:
        out.append(f"{title}: piers closer than {PIER_CLEAR_MM:.0f} under different members (450 dia holes "
                   f"clash): {', '.join(clash[:8])} - combine into one pad or move one, check")
    return out


def _outside_eaves(sheet: MarkupSheet, page: pymupdf.Page, title: str) -> list[str]:
    """Verandah beams and posts the architect's roof does not cover: outside the dashed eaves
    outline on the plan (e.g. a deck beam set on the deck edge past the eaves)."""
    r = roof_lines(page)
    if not r["hips"] or len(r["eaves"]) < 3:
        return []
    w, h = page.rect.width, page.rect.height
    bad = []
    for e in sheet.elements:
        if e.kind == "column" and _prefix(e.tag) == "C":
            pts = [pymupdf.Point(e.start.x * w, e.start.y * h)]
        elif e.kind == "member" and _prefix(e.tag) == "VB":
            a, b = pts_of(e, w, h)
            pts = [a, b, (a + b) / 2]
        else:
            continue
        if not all(under_roof(p, r["eaves"]) for p in pts):
            bad.append(e.tag.strip())
    if not bad:
        return []
    names = sorted(set(bad))
    return [f"{title}: {', '.join(names)} ({len(bad)}) outside the architect's roof (the dashed eaves outline on the "
            "plan) - under the roof the verandah beams / posts go on the line of the external walls, set in "
            "from the eaves; check against the architectural roof plan"]


def pts_of(e: Element, w: float, h: float) -> tuple[pymupdf.Point, pymupdf.Point]:
    return pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)


def _engaged_piers_at_openings(sheet: MarkupSheet, page: pymupdf.Page, idx: int, wall_points, title: str) -> list[str]:
    """NCC 5.2.6: engaged piers under concentrated roof loads. Each column on the wall sheet (same
    page) that sits on a brick base wall gets a drawn engaged pier, unless one is within EP_MERGE_MM
    (300). It takes the tag of the nearest engaged pier on that wall (EP2 on a base wall over 1.2 m
    high). Opening sides are covered by the base-wall note (office practice: not drawn)."""
    if not wall_points or wall_points[0] != idx or not wall_points[1]:
        return []
    from .pipeline import EP_TEXT, non_bearing_footings, on_slab_edge, slab_boxes
    w, h = page.rect.width, page.rect.height
    try:
        scale = drawing_scale(page, Geometry(page))[0]
    except Exception:
        scale = None
    reach = mm_to_pt(300, scale) if scale else 8.0
    twin = mm_to_pt(EP_MERGE_MM, scale) if scale else EP_MERGE_MM / 35.0
    skip, boxes = non_bearing_footings(sheet), slab_boxes(sheet)
    walls = [pts_of(e, w, h) for e in sheet.elements if e.kind == "member" and _prefix(e.tag) == "SF"
             and e.tag.strip().upper() not in skip and not on_slab_edge(e.start, e.end, boxes)]
    if not walls:
        return []
    eps = [pymupdf.Point(e.start.x * w, e.start.y * h) for e in sheet.elements
           if e.kind == "pier" and _prefix(e.tag) == "EP"]
    ep_tags = [(pymupdf.Point(e.start.x * w, e.start.y * h), e.tag.strip().upper() or "EP1") for e in sheet.elements
               if e.kind == "pier" and _prefix(e.tag) == "EP"]
    added, tags_added = 0, set()
    for pt in wall_points[1]:
        p = pymupdf.Point(pt.x * w, pt.y * h)
        best = None
        for a, b in walls:
            d = b - a
            L2 = d.x * d.x + d.y * d.y
            if L2 < 1:
                continue
            t = max(0.0, min(1.0, ((p - a).x * d.x + (p - a).y * d.y) / L2))
            f = a + d * t
            if abs(p - f) <= reach and (best is None or abs(p - f) < abs(p - best)):
                best = f
        if best is None or any(abs(best - q) <= twin for q in eps):
            continue
        eps.append(best)
        same = [(abs(best - q), t) for q, t in ep_tags if abs(best.x - q.x) <= 6 or abs(best.y - q.y) <= 6]
        tag = min(same)[1] if same else "EP1"
        sheet.elements.append(Element(kind="pier", tag=tag, start=Point(x=best.x / w, y=best.y / h),
                                      end=Point(x=best.x / w, y=best.y / h), text=""))
        tags_added.add(tag)
        added += 1
    if not added:
        return []
    if "EP1" in tags_added and not any(s.tag.strip().upper() == "EP1" for s in sheet.schedule):
        sheet.schedule.append(ScheduleItem(tag="EP1", text=EP_TEXT))
    return [f"{title}: {added} engaged pier(s) added under the point loads on the walls above (NCC 5.2.6)"]


def _piers_to_engaged(sheet: MarkupSheet, page: pymupdf.Page, title: str) -> list[str]:
    """Engaged piers merged (two at one spot, or a point-load pier just off a bearer-end pier), then
    bored piers on a perimeter footing next to an engaged pier. An engaged pier needs no P1 of its
    own but may sit on one (office practice): a P1 right under it stays; a P1 within about 900 mm
    of it is moved under it (lined up with the bearer) while the footing's P1s stay within 3000,
    or removed when one is already under it and the spacing allows. Corner piers stay."""
    w, h = page.rect.width, page.rect.height

    def P_(e):
        return pymupdf.Point(e.start.x * w, e.start.y * h)

    if not any(e.kind == "pier" and _prefix(e.tag) == "EP" for e in sheet.elements):
        return []
    try:
        scale = drawing_scale(page, Geometry(page))[0]
    except Exception:
        scale = None
    foots0 = [(pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h))
              for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]

    def off_wall(p):
        best = 1e9
        for a, b in foots0:
            d = b - a
            L2 = d.x * d.x + d.y * d.y
            t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((p - a).x * d.x + (p - a).y * d.y) / L2))
            best = min(best, abs(p - (a + d * t)))
        return best

    # Two engaged piers at one spot (one lined up on the bearer end, one left where Claude put it),
    # or a jamb / point-load pier just off a bearer-end pier on the same wall (markup 67: 52 engaged
    # piers, most in pairs 400-800 apart): one engaged pier. The bearer-end pier is kept - it already
    # sits under the opening side (NCC 5.2.6) - then the one on the wall line.
    twin = mm_to_pt(400, scale) if scale else 8.0
    near_ep = mm_to_pt(EP_MERGE_MM, scale) if scale else EP_MERGE_MM / 35.0
    at_end = mm_to_pt(150, scale) if scale else 4.0
    b_ends = [p for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("B", "DB")
              for p in (P_(e), pymupdf.Point(e.end.x * w, e.end.y * h))]

    def bearer_end(p):
        return min((abs(p - q) for q in b_ends), default=1e9) <= at_end

    def same_wall(p, q):
        return abs(p.x - q.x) <= 6 or abs(p.y - q.y) <= 6

    ep_idx = sorted((k for k, e in enumerate(sheet.elements) if e.kind == "pier" and _prefix(e.tag) == "EP"),
                    key=lambda k: (not bearer_end(P_(sheet.elements[k])), off_wall(P_(sheet.elements[k]))))
    kept, dup = [], set()
    for k in ep_idx:
        p = P_(sheet.elements[k])
        if any(abs(p - q) <= twin for q in kept) or (
                not bearer_end(p) and any(abs(p - q) <= near_ep and same_wall(p, q) for q in kept)):
            dup.add(k)
        else:
            kept.append(p)
    out_dup = []
    if dup:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in dup]
        out_dup = [f"{title}: {len(dup)} engaged pier(s) merged into the engaged pier beside them (within "
                   f"{EP_MERGE_MM:.0f} on the same wall - the bearer-end pier also carries the opening side)"]
    eps = [P_(e) for e in sheet.elements if e.kind == "pier" and _prefix(e.tag) == "EP"]
    near = mm_to_pt(900, scale) if scale else 25.0
    gap_max = mm_to_pt(3000, scale) if scale else 85.0
    foots = [(pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h))
             for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]
    ends = [p for a, b in foots for p in (a, b)]

    def on_line(p, a, b, tol=4.0):
        d = b - a
        L2 = d.x * d.x + d.y * d.y
        if L2 < 1e-6:
            return None
        t = ((p - a).x * d.x + (p - a).y * d.y) / L2
        if -0.02 <= t <= 1.02 and abs(p - (a + d * t)) <= tol:
            return t * (L2 ** 0.5)
        return None

    drop, moved = set(), 0
    under = mm_to_pt(200, scale) if scale else 5.0
    for k, e in enumerate(sheet.elements):
        if e.kind != "pier" or _prefix(e.tag) != "P":
            continue
        p = P_(e)
        if any(abs(p - c) <= 6 for c in ends):
            continue  # a corner / step pier
        for a, b in foots:
            t = on_line(p, a, b)
            if t is None:
                continue
            here = [on_line(q, a, b) for q in eps]
            here = [(x, q) for x, q in zip(here, eps) if x is not None]
            if not here:
                break
            x_ep, q_ep = min(here, key=lambda xq: abs(xq[0] - t))
            if abs(x_ep - t) <= under or abs(x_ep - t) > near:
                break  # under its engaged pier already, or clear of them
            # the footing's own P1s still standing (engaged piers are not P1s)
            others = [on_line(P_(o), a, b) for j, o in enumerate(sheet.elements)
                      if j != k and j not in drop and o.kind == "pier" and _prefix(o.tag) == "P"]
            others = [x for x in others if x is not None]
            stops = sorted([0.0, abs(b - a)] + others)
            if any(abs(x - x_ep) <= under for x in others):
                # a P1 already under that engaged pier: this one goes if the spacing allows
                lo = max([s for s in stops if s <= t], default=0.0)
                hi = min([s for s in stops if s >= t], default=abs(b - a))
                if hi - lo <= gap_max:
                    drop.add(k)
                break
            lo = max([s for s in stops if s <= x_ep], default=0.0)
            hi = min([s for s in stops if s >= x_ep], default=abs(b - a))
            if hi - lo <= gap_max:
                put = Point(x=q_ep.x / w, y=q_ep.y / h)
                sheet.elements[k] = e.model_copy(update={"start": put, "end": put})
                moved += 1
            break
    if drop:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop]
    out = list(out_dup)
    if moved:
        out.append(f"{title}: {moved} bored pier(s) beside engaged piers moved under them, in line with the bearers")
    if drop:
        out.append(f"{title}: {len(drop)} bored pier(s) beside engaged piers removed - one is already under the "
                   "engaged pier and the footing's P1s stay within 3000")
    return out


def _floor_bearers_vs_footings(sheet: MarkupSheet, page: pymupdf.Page, idx: int, footings, title: str) -> list[str]:
    """A floor sheet without its own strip footings (separate footing sheet, same page): its
    bearers are checked against the footing sheet's strip footings / edge beams."""
    if not footings or footings[0] != idx or not footings[1]:
        return []
    if any(e.kind == "member" and _prefix(e.tag) in ("SF", "EB") for e in sheet.elements):
        return []  # checked with its own footings during snapping
    w, h = page.rect.width, page.rect.height
    sheet.elements = list(sheet.elements) + [e.model_copy(deep=True) for e in footings[1]]

    def pts(e):
        return pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)

    def put(i, r):
        sheet.elements[i] = sheet.elements[i].model_copy(update={
            "start": Point(x=r[0].x / w, y=r[0].y / h), "end": Point(x=r[1].x / w, y=r[1].y / h)})
    try:
        out = _bearers_off_base_walls(sheet, pts, put, title)
    finally:  # the borrowed footings are not drawn on the floor sheet
        kept = len(sheet.elements) - len(footings[1])
        sheet.elements = sheet.elements[:kept]
    return [o.replace("perimeter strip footing", "perimeter strip footing (footing sheet)") for o in out]


_STEEL = re.compile(r"\b(UA|EA|FL|PFC|UB|UC|SHS|RHS|CHS|STEEL)\b", re.I)


def _lintel_checks(geo: Geometry, sheet: MarkupSheet, pts, title: str, scale: int | None = None) -> list[str]:
    """Lintels after snapping: two on the same opening (one tag per member). A timber lintel
    drawn exactly over a steel one is dropped; other overlaps are named."""
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}

    def line(e):
        a, b = pts(e)
        hz = abs(b.x - a.x) >= abs(b.y - a.y)
        lo, hi = sorted((a.x, b.x) if hz else (a.y, b.y))
        return hz, (a.y + b.y) / 2 if hz else (a.x + b.x) / 2, lo, hi

    def steel(e):
        return bool(_STEEL.search(f"{spec.get(e.tag.strip().upper(), '')} {e.text}"))

    # The same opening: on one wall line, or in two leaves side by side (a new stud wall built
    # against an existing brick wall at a widened opening - markup 62's L2 beside L6).
    reach = max(8.0, mm_to_pt(400, scale)) if scale else 12.0
    out, drop = [], set()
    idx = [i for i, e in enumerate(sheet.elements) if _is_lintel(e)]
    for n, i in enumerate(idx):
        for j in idx[n + 1:]:
            if i in drop or j in drop:
                continue
            (h1, c1, l1, r1), (h2, c2, l2, r2) = line(sheet.elements[i]), line(sheet.elements[j])
            ov = min(r1, r2) - max(l1, l2)
            if h1 != h2 or abs(c1 - c2) > reach or ov <= 0.5 * min(r1 - l1, r2 - l2):
                continue
            ei, ej = sheet.elements[i], sheet.elements[j]
            if steel(ei) != steel(ej) and ov >= 0.8 * max(r1 - l1, r2 - l2):
                timber = j if steel(ei) else i
                drop.add(timber)
                out.append(f"{title}: {sheet.elements[timber].tag} removed - drawn over the steel lintel "
                           f"{(ej if timber == i else ei).tag} on the same opening (one tag per member)")
            else:
                out.append(f"{title}: lintels {ei.tag} and {ej.tag} overlap on the same wall - one opening "
                           "should have one lintel, check")
    if drop:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop]
    return out


def _follow_skewed_walls(geo: Geometry, sheet: MarkupSheet, pts, put) -> int:
    """Walls drawn a little off square (e.g. a rear wall at 1.3 degrees): the snapping above
    works square, so members along such a wall end up square to the page and drift off it.
    Members and bracing running along one are put on its centreline at its angle; joist /
    rafter / bearer ends at it (and at members now on it) are moved onto it along their own
    line; piers and columns beside it go onto it. Returns how many elements moved."""
    walls = skew_walls(geo)
    if not walls:
        return 0

    def dot(a, b):
        return a.x * b.x + a.y * b.y

    def unit(a, b):
        return (b - a) / abs(b - a)

    def foot(pt, a, b):  # pt projected onto the (infinite) line a-b
        u = unit(a, b)
        return a + u * dot(pt - a, u)

    def parallel(u, v, deg=12.0):
        return abs(u.x * v.y - u.y * v.x) <= math.sin(math.radians(deg))

    moved = 0
    skewed = list(walls)  # lines now off square: the walls, then members put on them
    for i, e in enumerate(sheet.elements):
        if e.kind not in ("member", "bracing"):
            continue
        a, b = pts(e)
        L = abs(b - a)
        if L < 4:
            continue
        u = unit(a, b)
        best = None
        for wa, wb in walls:
            wu = unit(wa, wb)
            if not parallel(u, wu):
                continue
            n = pymupdf.Point(-wu.y, wu.x)
            d = abs(dot((a + b) * 0.5 - wa, n))
            lo, hi = sorted((dot(a - wa, wu), dot(b - wa, wu)))
            overlap = min(hi, abs(wb - wa)) - max(lo, 0.0)
            # The wall must run along most of the member (short off-square bits - window
            # symbols, fittings - never pull a long member).
            if d <= 10 and overlap >= 0.6 * L and (best is None or d < best[0]):
                best = (d, wa, wb)
        if best is None:
            continue
        _, wa, wb = best
        na, nb = foot(a, wa, wb), foot(b, wa, wb)
        if abs(na - a) > 0.2 or abs(nb - b) > 0.2:
            put(i, (na, nb))
            moved += 1
        skewed.append((na, nb))
    for i, e in enumerate(sheet.elements):
        if e.kind in ("pier", "column"):
            p = pts(e)[0]
            for wa, wb in skewed:
                f = foot(p, wa, wb)
                along = dot(f - wa, unit(wa, wb))
                if 0.3 < abs(f - p) <= 6 and -6 <= along <= abs(wb - wa) + 6:
                    put(i, (f, f))
                    moved += 1
                    break
            continue
        if e.kind not in ("member", "span"):
            continue
        a, b = pts(e)
        if abs(b - a) < 4:
            continue
        u = unit(a, b)
        ends = [a, b]
        for k in (0, 1):
            for wa, wb in skewed:
                wu = unit(wa, wb)
                if parallel(u, wu, 45):  # only members crossing / ending at the wall
                    continue
                n = pymupdf.Point(-wu.y, wu.x)
                denom = dot(u, n)
                if abs(denom) < 1e-6:
                    continue
                t = dot(wa - ends[k], n) / denom  # along the member to the wall line
                x = ends[k] + u * t
                along = dot(x - wa, wu)
                if 0.2 < abs(t) <= 10 and -10 <= along <= abs(wb - wa) + 10:
                    ends[k] = x
                    break
        if ends[0] != a or ends[1] != b:
            put(i, (ends[0], ends[1]))
            moved += 1
    return moved


_CTRS = re.compile(r"(\d{3,4})\s*(?:MM\s*)?(?:MAX\.?\s*)?(?:CTRS|CENTRES|CENTERS|CRS|C/C)\b", re.I)


def _sync_columns(sheet: MarkupSheet, idx: int, master, title: str) -> list[str]:
    """Columns in the same place on every sheet: a column tag this sheet shares with the master
    sheet (footings first) takes the master's positions - drawn on the same page only (other
    pages have other coordinates). Returns a warning naming what changed."""
    if not master:
        return []
    m_idx, m_cols, m_title = master
    if m_idx != idx or m_title == title:
        return []
    by_tag: dict[str, list[Element]] = {}
    for c in m_cols:
        by_tag.setdefault(c.tag.strip().upper(), []).append(c)
    mine = {e.tag.strip().upper() for e in sheet.elements if e.kind == "column"}
    changed = []
    for tag in sorted(mine & set(by_tag)):
        old = sorted((round(e.start.x, 3), round(e.start.y, 3)) for e in sheet.elements
                     if e.kind == "column" and e.tag.strip().upper() == tag)
        new = sorted((round(e.start.x, 3), round(e.start.y, 3)) for e in by_tag[tag])
        if len(old) == len(new) and all(abs(a[0] - b[0]) < 0.0002 and abs(a[1] - b[1]) < 0.0002
                                        for a, b in zip(old, new)):
            continue
        sheet.elements = [e for e in sheet.elements if not (e.kind == "column" and e.tag.strip().upper() == tag)] \
            + [c.model_copy(deep=True) for c in by_tag[tag]]
        changed.append(f"{tag} ({len(old)} -> {len(new)})" if len(old) != len(new) else tag)
    if not changed:
        return []
    return [f"{title}: column(s) {', '.join(changed)} placed as on the {m_title.lower()} so every sheet "
            "shows them in the same place - check"]


STUD_SAME_MM = 300  # wall / roof sheet columns closer than this are one column


def _union_columns(pairs, page: pymupdf.Page, scale: int | None, skip: set) -> list:
    """One set of columns / double studs for the wall and roof sheets: every column on either
    sheet whose tag is not in `skip` (the master sheet's tags), a roof one dropped when a column
    with the same tag is already within 300 mm on the wall sheet. `pairs` = [(sheet, title)],
    wall sheet first."""
    w, h = page.rect.width, page.rect.height
    tol = STUD_SAME_MM * mm_to_pt(1, scale) if scale else 0.02 * max(w, h)
    out: list = []
    for sheet, _ in pairs:
        for e in sheet.elements:
            if e.kind != "column" or e.tag.strip().upper() in skip:
                continue
            t = e.tag.strip().upper()
            if any(o.tag.strip().upper() == t
                   and math.hypot((o.start.x - e.start.x) * w, (o.start.y - e.start.y) * h) <= tol for o in out):
                continue
            out.append(e)
    return [c.model_copy(deep=True) for c in out]


_CALC_SPAN = re.compile(r"\bSPANS?\s+(?:OF\s+|ABOUT\s+|UP\s+TO\s+)?(\d+(?:\.\d+)?)\s*(M|MM)\b", re.I)


def _calc_spans(design) -> dict[str, float]:
    """The beam spans the calculations were done for: {tag: span mm}, from each calculation
    whose topic names the tag ('DECK BEAM VB1 240x45 ...', basis '... SPAN 2.8 m ...')."""
    out: dict[str, float] = {}
    for c in getattr(design, "calculations", None) or []:
        tags = set(re.findall(r"\b((?:VB|RB|DB|B|SB)\d+)\b", (c.topic or "").upper()))
        if not tags:
            continue
        spans = [float(v) * (1000 if u.upper() == "M" else 1)
                 for v, u in _CALC_SPAN.findall(f"{c.basis} {c.working}")]
        spans = [s for s in spans if 300 <= s <= 20000]
        if spans:
            for t in tags:
                out[t] = max(out.get(t, 0.0), max(spans))
    return out


def _beam_span_check(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                     calc_spans: dict[str, float]) -> list[str]:
    """Beams / bearers drawn with a longer span between supports (columns / piers on them,
    and their ends) than the span their calculation used."""
    if not scale or not calc_spans:
        return []
    w, h = page.rect.width, page.rect.height
    per_mm = mm_to_pt(1, scale)
    supports = [pymupdf.Point(e.start.x * w, e.start.y * h) for e in sheet.elements if e.kind in ("pier", "column")]
    worst: dict[str, float] = {}
    for e in sheet.elements:
        tag = e.tag.strip().upper()
        if e.kind != "member" or tag not in calc_spans:
            continue
        a, b = pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)
        L = abs(b - a)
        if L < 1:
            continue
        u = (b - a) / L
        at = [0.0, L]
        for s in supports:
            t = (s - a).x * u.x + (s - a).y * u.y
            if -2 <= t <= L + 2 and abs(s - (a + u * t)) <= 5:
                at.append(min(max(t, 0.0), L))
        at.sort()
        worst[tag] = max(worst.get(tag, 0.0), max(q - p for p, q in zip(at, at[1:])) / per_mm)
    return [f"{title}: {tag} is drawn spanning up to {v / 1000:.1f} m between supports but its calculation "
            f"uses {calc_spans[tag] / 1000:.1f} m - add a support or re-check it"
            for tag, v in sorted(worst.items()) if v > calc_spans[tag] * 1.1]


def _spacing_check(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Bearers / rafters drawn further apart than their scheduled spacing (e.g. 'AT MAX
    2200 CTRS'), measured at the plan scale. Rafters with a spacing but only one line drawn
    are named too."""
    if not scale:
        return []
    w, h = page.rect.width, page.rect.height
    per_mm = mm_to_pt(1, scale)
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    groups: dict[str, list] = {}
    for e in sheet.elements:
        if e.kind == "member" and _prefix(e.tag) in ("B", "R"):
            groups.setdefault(e.tag.strip().upper(), []).append(e)
    out = []
    for tag, els in groups.items():
        m = _CTRS.search(spec.get(tag, "")) or _CTRS.search(" ".join(e.text for e in els))
        if not m:
            continue
        ctrs = float(m.group(1))
        lines = []
        for e in els:
            p, q = pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)
            horiz = abs(q.x - p.x) >= abs(q.y - p.y)
            lo, hi = sorted((p.x, q.x) if horiz else (p.y, q.y))
            lines.append((horiz, (p.y + q.y) / 2 if horiz else (p.x + q.x) / 2, lo, hi))
        what = "bearers" if _prefix(tag) == "B" else "rafters"
        worst = 0.0
        for horiz in (True, False):
            ls = sorted(l for l in lines if l[0] == horiz)
            for a, b in zip(ls, ls[1:]):
                if min(a[3], b[3]) - max(a[2], b[2]) > 0:  # side by side, not end to end
                    worst = max(worst, (b[1] - a[1]) / per_mm)
        if worst > ctrs * 1.25:
            out.append(f"{title}: {tag} {what} are drawn up to {worst:.0f} mm apart but scheduled at "
                       f"{ctrs:.0f} ctrs - check the layout (a {what[:-1]} may be missing)")
        if _prefix(tag) == "B":
            # End bays: the outermost bearer to the perimeter footing / wall beside it carries
            # the joists the same way, so the same spacing applies.
            walls = []
            for f in sheet.elements:
                if f.kind == "member" and _prefix(f.tag) in ("SF", "EB"):
                    p, q = pymupdf.Point(f.start.x * w, f.start.y * h), pymupdf.Point(f.end.x * w, f.end.y * h)
                    fh = abs(q.x - p.x) >= abs(q.y - p.y)
                    lo, hi = sorted((p.x, q.x) if fh else (p.y, q.y))
                    walls.append((fh, (p.y + q.y) / 2 if fh else (p.x + q.x) / 2, lo, hi))
            end = 0.0
            for horiz, c, lo, hi in lines:
                for side in (-1, 1):
                    near = [abs(o[1] - c) for o in lines + walls
                            if o[0] == horiz and (o[1] - c) * side > 2 and min(hi, o[3]) - max(lo, o[2]) > 0.5 * (hi - lo)]
                    if near and min(near) == min((abs(o[1] - c) for o in walls if o[0] == horiz
                                                  and (o[1] - c) * side > 2
                                                  and min(hi, o[3]) - max(lo, o[2]) > 0.5 * (hi - lo)), default=-1):
                        end = max(end, min(near) / per_mm)
            if end > ctrs * 1.15 and end > worst:
                out.append(f"{title}: the end bay from the outermost {tag} to the perimeter footing is "
                           f"{end:.0f} mm but {tag} is scheduled at {ctrs:.0f} ctrs - add a bearer or check "
                           "the joists for the longer span")
    return out


def _wall_to_wall(geo: Geometry, fp: Footprint | None, p: pymupdf.Point, q: pymupdf.Point,
                  perimeter: list | None = None):
    """Stretch / trim a line inside the building to run from wall to wall: along its own
    line, out from its middle to the external walls on each side. The external walls are
    this sheet's perimeter footing lines (SF / EB) when it has them - they follow recesses
    and decks exactly - otherwise the building outline. Each end goes on that wall's
    centreline. Lines whose middle is outside the building (decks) are left alone."""
    horiz = abs(q.x - p.x) >= abs(q.y - p.y)
    c = (p.y + q.y) / 2 if horiz else (p.x + q.x) / 2
    mid = (p.x + q.x) / 2 if horiz else (p.y + q.y) / 2
    at = (lambda v: pymupdf.Point(v, c)) if horiz else (lambda v: pymupdf.Point(c, v))
    if perimeter:
        cross = [pc for ph, pc, lo, hi in perimeter if ph != horiz and lo - 2 <= c <= hi + 2]
        below, above = [v for v in cross if v < mid - 4], [v for v in cross if v > mid + 4]
        if below and above:
            return at(max(below)), at(min(above))
        return None  # outside the footing outline (e.g. a deck): leave it
    if fp is None or not fp.contains(at(mid), tol=0):
        return None
    ends = []
    for step in (-2.0, 2.0):
        v = mid
        while fp.contains(at(v + step), tol=0) and abs(v - mid) < 1500:
            v += step
        ends.append(v)
    walls = [w for w in _wall_runs(geo, not horiz) if w[1] - w[3] <= c <= w[2] + w[3]]

    def snap(v: float, inward: float) -> float:
        near = [w[0] for w in walls if abs(w[0] - v) <= max(8.0, w[3] * 1.5)]
        return min(near, key=lambda x: abs(x - (v + inward))) if near else v

    a, b = snap(ends[0], 2.0), snap(ends[1], -2.0)
    if b - a < 8:
        return None
    return at(a), at(b)


def _turn_span_arrows(sheet: MarkupSheet, pts, put) -> None:
    """House style: a joist / rafter arrow runs PERPENDICULAR to the members' span (across
    them, showing how far they repeat), and a representative 'member' runs along the span.
    Each arrow is checked against the NEAREST member with its tag (the same tag can be used
    in areas spanning different ways, e.g. two decks), and turned 90 degrees about its
    middle if it was drawn along that member."""
    members: dict[str, list] = {}
    for e in sheet.elements:
        if e.kind == "member" and _prefix(e.tag) in SPAN_TAGS:
            members.setdefault(e.tag.strip().upper(), []).append(pts(e))

    def dist(pt: pymupdf.Point, a: pymupdf.Point, b: pymupdf.Point) -> float:
        d = b - a
        n2 = d.x * d.x + d.y * d.y
        t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((pt - a).x * d.x + (pt - a).y * d.y) / n2))
        return abs(pt - (a + d * t))

    for i, e in enumerate(sheet.elements):
        if e.kind != "span" or _prefix(e.tag) not in ("J", "R"):
            continue  # truss arrows (T) show the truss span direction, so they stay along it
        mine = members.get(e.tag.strip().upper())
        if not mine:
            continue  # no representative member to go by
        a, b = pts(e)
        mid = (a + b) * 0.5
        ma, mb = min(mine, key=lambda m: dist(mid, *m))
        member_horiz = abs(mb.x - ma.x) >= abs(mb.y - ma.y)
        if (abs(b.x - a.x) >= abs(b.y - a.y)) != member_horiz:
            continue  # already across the members
        half = abs(b - a) / 2
        put(i, (pymupdf.Point(mid.x, mid.y - half), pymupdf.Point(mid.x, mid.y + half)) if member_horiz
            else (pymupdf.Point(mid.x - half, mid.y), pymupdf.Point(mid.x + half, mid.y)))

    # Every representative joist / rafter has its own arrow across it: pair each arrow with
    # its nearest member, then add an arrow (through the member's middle, across it) for any
    # member left without one. Floor-joist arrows are then run wall to wall.
    arrows = [(e.tag.strip().upper(), pts(e)) for e in sheet.elements
              if e.kind == "span" and _prefix(e.tag) in ("J", "R")]
    owned: set[tuple] = set()
    for tag, (a, b) in arrows:
        mine = members.get(tag)
        if mine:
            mid = (a + b) * 0.5
            m = min(mine, key=lambda m: dist(mid, *m))
            owned.add((tag, round(m[0].x, 1), round(m[0].y, 1)))
    for e in list(sheet.elements):
        if e.kind != "member" or _prefix(e.tag) not in ("J", "R"):
            continue
        tag = e.tag.strip().upper()
        ma, mb = pts(e)
        if (tag, round(ma.x, 1), round(ma.y, 1)) in owned:
            continue
        mid, half = (ma + mb) * 0.5, max(abs(mb - ma), 40.0) / 2
        horiz = abs(mb.x - ma.x) >= abs(mb.y - ma.y)
        sheet.elements.append(e.model_copy(update={"kind": "span", "text": ""}))
        put(len(sheet.elements) - 1,
            (pymupdf.Point(mid.x, mid.y - half), pymupdf.Point(mid.x, mid.y + half)) if horiz
            else (pymupdf.Point(mid.x - half, mid.y), pymupdf.Point(mid.x + half, mid.y)))
        owned.add((tag, round(ma.x, 1), round(ma.y, 1)))

def _contain(geo: Geometry, sheet: MarkupSheet, lintels: list[int], bracing: list[int], pts, put,
             title: str, src_page: pymupdf.Page) -> list[str]:
    """Firm rule: lintels and bracing are inside the building (its walls and the rooms
    they enclose), never on a deck, verandah, carport or eaves line. One outside is
    moved onto the nearest building wall alongside it (then re-snapped to its opening
    / wall there); one with no building wall nearby is removed. Returns warnings."""
    fp = Footprint(geo)
    if not fp.ok:
        return [f"{title}: building outline not found in the drawing - check every lintel and bracing "
                "panel is on a building wall (not a deck, verandah, carport or eaves)"]
    items = lintels + bracing
    outside = [i for i in items if not fp.line_inside(*pts(sheet.elements[i]), tol=4)]
    if items and len(outside) > 0.5 * len(items):
        # Most of them "outside" means the outline is wrong (e.g. an alteration where the new
        # work is drawn in lighter line work than the existing house): move nothing.
        return [f"{title}: building outline unclear on this drawing ({len(outside)} of {len(items)} lintels / "
                "bracing panels fall outside it), so none were moved or removed - check none is on a deck, "
                "verandah, carport or eaves"]
    scale = None
    moved, removed, drop = [], [], set()
    for i in items:
        e = sheet.elements[i]
        p, q = pts(e)
        if fp.line_inside(p, q, tol=4):
            continue
        name = e.tag or ("bracing" if e.kind == "bracing" else "lintel")
        r = fp.move_inside(p, q)
        if r is None:
            drop.add(i)
            removed.append(name)
            continue
        if e.kind == "bracing":
            if scale is None:
                scale, _ = drawing_scale(src_page, geo)
            mm = bracing_length_mm(e.tag)
            s = snap_bracing(geo, *r, mm_to_pt(mm, scale) if mm and scale else None,
                             lambda pt: fp.contains(pt, tol=0))
        else:
            s = snap_span(geo, *r)
        put(i, s[:2] if s is not None and fp.line_inside(*s[:2], tol=4) else r)
        moved.append(name)
    if drop:
        sheet.elements = [e for k, e in enumerate(sheet.elements) if k not in drop]
    out = []
    if moved:
        out.append(f"{title}: lintel / bracing outside the building (deck, verandah, carport or eaves) "
                   f"moved onto the nearest building wall, check: {', '.join(moved)}")
    if removed:
        out.append(f"{title}: lintel / bracing outside the building with no building wall nearby removed "
                   f"(lintels and bracing must be within the building), re-add if needed: {', '.join(removed)}")
    return out


def _articulation(src_page: pymupdf.Page, sheet: MarkupSheet, plan_page: pymupdf.Page | None,
                  region: pymupdf.Rect, title: str, meta: "SheetMeta | None" = None) -> list[str]:
    """Articulation sheet (on the elevation page): joints vertical and out of every
    window / door seen in the elevations; cross-check the elevation openings with the
    plan's coded openings."""
    geo = Geometry(src_page)
    if not geo.usable:
        return [f"{title}: elevation has no vector line work (scanned?) - check no joint passes through "
                "a window or door"]
    scale, _ = drawing_scale(src_page, geo)
    openings = [r for r in find_elevation_openings(geo, scale) if region.contains(r)]
    w, h = src_page.rect.width, src_page.rect.height
    moved = []
    for i, e in enumerate(sheet.elements):
        if e.kind != "member" or _prefix(e.tag) not in ("AJ", "CJ", "EJ"):
            continue
        p = pymupdf.Point(e.start.x * w, e.start.y * h)
        q = pymupdf.Point(e.end.x * w, e.end.y * h)
        a, b, note = snap_joint_elevation(p, q, openings)
        sheet.elements[i] = e.model_copy(update={"start": Point(x=a.x / w, y=a.y / h), "end": Point(x=b.x / w, y=b.y / h)})
        if note:
            moved.append(e.tag)
    warnings = []
    if meta is not None:  # NCC 5.2.5 (AS 4773.1 Cl 13.3 / Table 13.1) and 5.2.2
        warnings += office_checks.articulation_joints(sheet, src_page, scale, title, openings, meta.site_class,
                                                      meta.rendered, geo=geo, cavity=meta.cavity)
        warnings += office_checks.veneer_height(sheet, src_page, scale, title, meta.wall_height, meta.storeys)
        warnings += office_checks.movement_joints(sheet, src_page, scale, title, openings, geo, meta.material,
                                                  meta.site_class)
    if moved:
        warnings.append(f"{title}: joint(s) ran through a window / door on the elevation and were moved to its "
                        f"jamb, check: {', '.join(moved)}")
    if plan_page is not None and scale:
        try:
            pgeo = Geometry(plan_page)
            pscale, _ = drawing_scale(plan_page, pgeo)
            coded = find_openings(plan_page, pgeo, pscale) if pscale else []
            if coded and openings:
                for msg in cross_check([o.width_mm for o in coded], openings, scale):
                    warnings.append(f"{title}: plan vs elevation line work - {msg} (check; doors without "
                                    "codes, balustrades and openings the drawing reader missed also show here)")
        except Exception:
            pass
    return warnings


def _markup_sheet(out, src, meta: SheetMeta, kind: SheetKind, sheet: MarkupSheet, dwg_no: str,
                  plan_idx: int | None = None, title: str = "") -> tuple[list[str], list[str]]:
    """Draw one sheet. Returns (notes that did not fit, warnings). A wall sheet of a floor above
    the ground floor gets the wall sheet's checks (lintels, bracing); an upper floor framing
    sheet none of the ground floor's footing / pier / slab steps."""
    warnings: list[str] = []
    sheet_title = title or sheet_title
    kind_ = kind  # the sheet itself (the ground floor wall sheet alone carries the racking check)
    if kind in (SheetKind.WALLS_1, SheetKind.WALLS_2):
        kind = SheetKind.WALLS
    page = _new_sheet(out, meta, sheet_title, dwg_no)
    idx = min(max(sheet.source_page_number, 1), src.page_count) - 1
    grown = _fit_region(sheet)
    if grown:
        warnings.append(f"{dwg_no}: {grown} mark-up(s) were placed outside the plan area Claude chose, so the "
                        "plan area was enlarged to show them - check they are on the right drawing")
    if kind != SheetKind.ARTICULATION:  # elevation sheets keep every elevation in view
        _tighten_region(sheet)
        crop = meta.page_crops.get(idx)
        if crop:
            sheet.plan_region = sheet.plan_region.model_copy(
                update={"x1": crop[0], "y1": crop[1], "x2": crop[2], "y2": crop[3]})
    m = PlanMap(src[idx], sheet.plan_region)
    try:  # draw piers / columns roughly to scale
        scale, _ = drawing_scale(src[idx], Geometry(src[idx]))
        if scale:
            m.mm_pt = mm_to_pt(1, scale) * m.scale
    except Exception:
        pass
    m.specs = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR):
        try:
            warnings += _footing_house_style(sheet, src[idx], sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: footing tags not checked ({e})")
    if kind == SheetKind.ARTICULATION:
        try:
            plan_page = src[plan_idx] if plan_idx is not None and 0 <= plan_idx < src.page_count else None
            warnings += _articulation(src[idx], sheet, plan_page, m.clip, sheet_title, meta)
        except Exception as e:
            warnings.append(f"{dwg_no}: articulation joint check skipped ({e})")
    else:
        if kind not in meta.presnapped:
            try:
                warnings += _snap_to_drawing(src[idx], sheet, sheet_title)
            except Exception as e:
                warnings.append(f"{dwg_no}: snapping to the drawing skipped ({e})")
            try:
                _align_engaged_piers(sheet, src[idx].rect)
            except Exception as e:
                warnings.append(f"{dwg_no}: engaged piers not aligned ({e})")
        if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR):
            try:  # bearers at their centres, engaged piers only where they land
                sc = drawing_scale(src[idx])[0]
                warnings += _bearer_grid(sheet, src[idx], sc, sheet_title)
                _align_engaged_piers(sheet, src[idx].rect)
                warnings += _engaged_piers_at_bearer_ends(sheet, src[idx], sc, sheet_title)
            except Exception as e:
                warnings.append(f"{dwg_no}: bearers / engaged piers not set out ({e})")
        try:
            warnings += _floor_bearers_vs_footings(sheet, src[idx], idx, meta.footings, sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: bearers not checked against the footing sheet ({e})")
        if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
            try:
                warnings += _engaged_piers_at_openings(sheet, src[idx], idx, meta.wall_points, sheet_title)
            except Exception as e:
                warnings.append(f"{dwg_no}: engaged piers under the openings not added ({e})")
        try:
            warnings += _piers_to_engaged(sheet, src[idx], sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: bored piers not matched to the engaged piers ({e})")
        try:  # the master sheet's columns first, then this sheet's beams / pads to them
            warnings += _sync_columns(sheet, idx, meta.columns, sheet_title)
            if kind == SheetKind.LOAD_PATHS and meta.wall_columns:  # same positions, nothing added
                warnings += _sync_columns(sheet, idx, (meta.wall_columns[0], meta.wall_columns[1],
                                                       "wall and roof sheets"), sheet_title)
            if kind in (SheetKind.WALLS, SheetKind.ROOF) and meta.wall_columns:
                wi, wc, wt = meta.wall_columns
                warnings += _sync_columns(sheet, idx, (wi, wc, "wall and roof sheets"), sheet_title)
                # a tag only the other sheet has: added here too (union)
                have = {e.tag.strip().upper() for e in sheet.elements if e.kind == "column"}
                extra = [c.model_copy(deep=True) for c in wc if c.tag.strip().upper() not in have]
                if wi == idx and extra:
                    sheet.elements += extra
                    warnings.append(f"{sheet_title}: {', '.join(sorted({c.tag for c in extra}))} added as on "
                                    "the other wall / roof sheet so both show the same columns / double studs - check")
        except Exception as e:
            warnings.append(f"{dwg_no}: columns not matched to the other sheets ({e})")
        try:
            # the master sheet's columns were lined up before they were copied: kept where they are,
            # so every sheet shows them in the same place
            synced = (bool(meta.columns) and meta.columns[0] == idx) \
                or (kind in (SheetKind.WALLS, SheetKind.ROOF, SheetKind.LOAD_PATHS) and bool(meta.wall_columns)
                    and meta.wall_columns[0] == idx)
            warnings += _columns_and_pads(sheet, src[idx], sheet_title, move_columns=not synced)
        except Exception as e:
            warnings.append(f"{dwg_no}: columns / beams not lined up ({e})")
        try:
            warnings += _pier_clashes(sheet, src[idx], drawing_scale(src[idx])[0], sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: overlapping piers not checked ({e})")
    if kind == SheetKind.ROOF:
        try:
            warnings += _outside_eaves(sheet, src[idx], sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: roof beams / posts not checked against the architect's roof ({e})")
    try:
        scale_ = drawing_scale(src[idx])[0]
        warnings += _spacing_check(sheet, src[idx], scale_, sheet_title)
        warnings += _beam_span_check(sheet, src[idx], scale_, sheet_title, meta.calc_spans)
        warnings += office_checks.pier_spacing(sheet, src[idx], scale_, sheet_title)
        warnings += office_checks.schedule_practice(sheet, sheet_title)
        warnings += office_checks.footing_practice(sheet, sheet_title)
        warnings += office_checks.external_slabs(sheet, sheet_title)
        warnings += office_checks.external_slab_cover(sheet, sheet_title)
        if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
            warnings += office_checks.strip_footings_ncc(sheet, sheet_title, meta.site_class, meta.wall_type)
            warnings += office_checks.site_outside_ncc(sheet, sheet_title, meta.site_class)
            warnings += office_checks.subfloor_piers_as4773(sheet, sheet_title, meta.masonry)
            warnings += office_checks.subfloor_columns_not_brick_piers(sheet, sheet_title)
        warnings += office_checks.stringers(sheet, sheet_title)
        warnings += office_checks.base_wall_height(sheet, sheet_title)
        warnings += office_checks.engaged_pier_width(sheet, sheet_title)
        warnings += office_checks.engaged_pier_limits(sheet, src[idx], scale_, sheet_title, meta.storeys)
        warnings += office_checks.roof_piers(sheet, src[idx], scale_, sheet_title)
        if kind == SheetKind.WALLS:
            warnings += office_checks.masonry_lintels(sheet, src[idx], scale_, sheet_title, meta.masonry)
            warnings += office_checks.flat_bar_lintels(sheet, src[idx], scale_, sheet_title)
            warnings += office_checks.masonry_lintels_as4773(sheet, src[idx], scale_, sheet_title, meta.masonry,
                                                             meta.tiled_roof)
            warnings += office_checks.masonry_wind_scope(sheet_title, meta.wind, meta.masonry, meta.reinforced)
            warnings += office_checks.building_limits(sheet_title, meta.roof_pitch, meta.storeys,
                                                      meta.wall_height, meta.masonry)
        warnings += office_checks.parapets(sheet, sheet_title, meta.wind)
    except Exception:
        pass
    if kind == SheetKind.WALLS:
        try:
            geo = Geometry(src[idx])
            scale, _ = drawing_scale(src[idx], geo)
            warnings += check_lintels(src[idx], geo, scale, sheet, sheet_title)
        except Exception as e:
            warnings.append(f"{dwg_no}: lintel check skipped ({e})")
    try:
        m.draw_background(page, src)
    except Exception as e:
        warnings.append(f"{dwg_no}: architectural background not shown ({e})")
    try:
        m.bands = _footing_bands(sheet, m)
        m.masonry = _masonry_tags(sheet) if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS) else set()
    except Exception as e:  # fall back to single footing lines
        warnings.append(f"{dwg_no}: footings drawn as single lines ({e})")
    callouts: list[Element] = []
    off_plan: list[str] = []
    skipped = 0
    slab_tags = {e.tag.strip().upper() for e in sheet.elements if e.kind == "member" and _prefix(e.tag) == "S"}
    # Members (footings, walls) first, so engaged piers can sit on the wall lines drawn.
    ordered = sorted(sheet.elements, key=lambda e: 0 if e.kind == "member" else 1)
    for e in ordered:
        on_plan = m.inside(e.start) and m.inside(e.end)
        if e.kind == "callout" and any(re.match(rf"\s*{re.escape(t)}\b", e.text or "", re.I) for t in slab_tags):
            continue  # the slab callout sits on the slab line itself
        if e.kind == "callout":
            # Only the anchor (the element pointed at) has to be on the plan - the box goes in the
            # margins wherever the layout puts it, so Claude's end point (often out where it pictured
            # the box) doesn't matter. An anchor a little outside the crop is pulled onto its edge.
            anchor = next((p for p in (e.start, e.end) if m.inside(p)), None)
            if anchor is None:
                anchor = m.clamp(e.start)
            if anchor is not None:
                callouts.append(e.model_copy(update={"start": anchor, "end": anchor}))
            else:
                off_plan.append(e.text or e.tag)
        elif on_plan:
            try:
                _draw_element(page, e, m)
            except Exception:
                skipped += 1
    if skipped:
        warnings.append(f"{dwg_no}: {skipped} plan element(s) could not be drawn")
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
        try:
            _engaged_piers_along_walls(page, sheet, m)
        except Exception as e:
            warnings.append(f"{dwg_no}: engaged piers along the walls not drawn ({e})")
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR):
        try:
            n_re = _reentrant_bars(page, sheet, m)
        except Exception as e:
            n_re = 0
            warnings.append(f"{dwg_no}: re-entrant bars not drawn ({e})")
        if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
            try:  # NCC Vol Two H1D4(2): when the Housing Provisions footing rules apply
                warnings += office_checks.housing_provisions_scope(
                    sheet, src[idx], drawing_scale(src[idx])[0], sheet_title, meta.site_class, meta.storeys,
                    meta.wall_height, n_re)
            except Exception:
                pass
        _external_slab_note(sheet)
    # Callouts first, so the tags keep clear of their boxes and leaders.
    try:
        unplaced = _draw_callouts(page, callouts, m, BAND_BOTTOM)
    except Exception as e:
        warnings.append(f"{dwg_no}: callouts moved to notes ({e})")
        unplaced = [(c.text or c.tag).upper() for c in callouts]
    try:
        _thin_tags(m)
        _place_labels(page, m)
    except Exception as e:
        warnings.append(f"{dwg_no}: tags not placed ({e})")
    dropped = sum(1 for e in sheet.elements if e.kind != "callout" and not (m.inside(e.start) and m.inside(e.end)))
    if dropped:
        warnings.append(f"{dwg_no}: {dropped} mark-up(s) fell outside the plan and were not drawn")
    if not any(e.kind != "callout" for e in sheet.elements):
        warnings.append(f"{dwg_no}: Claude returned no members / piers / bracing for this sheet - re-run it")
    unplaced += [t.upper() for t in off_plan if t]
    if kind_ == SheetKind.WALLS and meta.racking_notes:
        try:  # the bracing as finally drawn (after snapping / moves), so it matches the calc sheet
            r = src[idx].rect
            sheet.notes = meta.racking_notes(sheet, r.width / r.height)
        except Exception as e:
            warnings.append(f"{dwg_no}: racking note not updated ({e})")
    # No notes on the mark-up sheet itself (only the schedule / legend): the classification and
    # notes go on the SHEET NOTES pages after the calculation sheet - nothing is dropped.
    notes = [n.strip() for n in sheet.notes if n.strip()] + [f"-{t}" for t in unplaced]
    try:
        _schedule(page, sheet.schedule_title, sheet.schedule, sheet.legend_title, sheet.legend,
                  SCHEDULE,
                  masonry=meta.masonry and kind == SheetKind.WALLS)
    except Exception as e:
        warnings.append(f"{dwg_no}: schedule not drawn ({e})")
    block = [f"{dwg_no} {sheet_title}"]
    if sheet.classification.strip():
        block.append(sheet.classification.strip().upper())
    block += [n if n.lstrip().startswith("-") else f"-{n}" for n in notes]
    return block, warnings


NOTES_COLS = [pymupdf.Rect(15, 95, 395, 832), pymupdf.Rect(405, 95, 785, 832), pymupdf.Rect(795, 95, 1180, 832)]
CALC_COLS = list(NOTES_COLS)  # the calculation sheet never has a title block

# Sheet layout on the office Arete A3 title block: everything inside its border
# (x 28-1162, y 28-716), above the title strip along the bottom.
_ARETE_LAYOUT = {
    "TITLE": pymupdf.Rect(38, 34, 760, 104),
    "NOTES": pymupdf.Rect(38, 190, 335, 708),
    "PLAN": pymupdf.Rect(38, 150, 905, 560),
    "BAND_TOP": pymupdf.Rect(38, 106, 905, 146),
    "BAND_RIGHT": pymupdf.Rect(912, 405, 1154, 708),
    "BAND_BOTTOM": pymupdf.Rect(38, 566, 905, 708),
    "SCHEDULE": pymupdf.Rect(915, 34, 1154, 400),  # top right corner, inside the border
    "NOTES_COLS": [pymupdf.Rect(38, 110, 395, 708), pymupdf.Rect(405, 110, 785, 708), pymupdf.Rect(795, 110, 1154, 708)],
}
_LAYOUT_LOCK = threading.RLock()


@contextlib.contextmanager
def _layout(arete: bool):
    """Build with the Arete title block layout (module regions swapped for the build; builds
    are serialised so two builds never see each other's layout)."""
    with _LAYOUT_LOCK:
        if not arete:
            yield
            return
        g = globals()
        saved = {k: g[k] for k in _ARETE_LAYOUT}
        g.update(_ARETE_LAYOUT)
        try:
            yield
        finally:
            g.update(saved)
CONT_FS = 7.5


def dwg_no(series: int, n: int = 1) -> str:
    """Arete drawing numbers: series then sheet, e.g. S10-01. S00 cover, S01 general notes, S10 upwards the plans in the order they're built (one series each),
    S30 details. The sheet notes and calculations after the details are not drawings: no number."""
    return f"S{series:02d}-{n:02d}"


PLAN_SERIES = 10
NOTES_SERIES = 1  # the general notes, as on the Arete sets
DETAILS_SERIES = 30


def _numbered(notes: list[str], width: float, fs: float) -> list[str]:
    """Notes numbered as on the Arete general notes: '1. TEXT', run-on lines indented under
    the text (hanging indent)."""
    out: list[str] = []
    space = max(_text_width(" ", fs), 0.1)
    for i, n in enumerate(notes, 1):
        lead = f"{i}. "
        indent = " " * max(1, round(_text_width(lead, fs) / space))
        lines = _wrap(n.lstrip(" -").strip(), width - _text_width(lead, fs), fs) or [""]
        out += [lead + lines[0]] + [indent + ln for ln in lines[1:]] + [""]
    return out


def _sheet_notes(out, meta: SheetMeta, blocks: list[list[str]]) -> None:
    """The notes derived from the mark-ups on their own SHEET NOTES pages after the details:
    never on the title block, no drawing number and not in the cover sheet's register (like the
    calculation sheet). For each sheet a heading ('S12-01 WALL FRAMING PLAN'), its
    classification and its notes numbered 1, 2 ..., flowed down three columns."""
    meta = dataclasses.replace(meta, arete=False)
    blocks = [b for b in blocks if len(b) > 1]
    if not blocks:
        return
    cols = NOTES_COLS
    width = min(c.width for c in cols) - 8
    lines: list[str] = []
    for b in blocks:
        if lines:
            lines += [""]
        lines += [b[0], ""]
        notes = b[1:]
        if notes and not notes[0].lstrip().startswith("-"):  # the classification, unnumbered
            lines += _wrap(notes[0], width, CONT_FS) + [""]
            notes = notes[1:]
        lines += _numbered(notes, width, CONT_FS)
    per_line = CONT_FS * 1.18
    pages: list[list[list[str]]] = []
    while lines:
        page_cols = []
        for col in cols:
            if not lines:
                break
            n = max(1, int((col.height - 6) / per_line))
            chunk, lines = lines[:n], lines[n:]
            while chunk and not chunk[0]:
                chunk = chunk[1:]
            page_cols.append(chunk)
        pages.append(page_cols)
    for k, page_cols in enumerate(pages):
        title = "SHEET NOTES" if len(pages) == 1 else f"SHEET NOTES - SHEET {k + 1}"
        page = _new_sheet(out, meta, title, "")
        for col, chunk in zip(cols, page_cols):
            if chunk:
                _text(page, pymupdf.Rect(col.x0, col.y0, col.x1, col.y0 + _text_height(len(chunk), CONT_FS)),
                      "\n".join(chunk), CONT_FS, BLACK, "Notes")


DETAIL_CAPTION_FS = 11.0  # the Arete drawings' detail titles


def _details_sheets(out, meta: "SheetMeta", details: list[tuple[str, bytes, str]], first_no: int) -> list[str]:
    """DETAILS sheet(s): the selected standard details in a grid (up to 4 per sheet), each
    fitted into its cell (images as images, PDF details as their first page, vector) and
    captioned 'DETAIL n - NAME'. Returns warnings."""
    warnings: list[str] = []
    if not details:
        return warnings
    area = PLAN_AREA_DETAILS()
    per = 4
    for start in range(0, len(details), per):
        chunk = details[start:start + per]
        sheet_no = dwg_no(DETAILS_SERIES, 1 + start // per)
        page = _new_sheet(out, meta, "DETAILS" if len(details) <= per else f"DETAILS - SHEET {1 + start // per}",
                          sheet_no)
        cols = 1 if len(chunk) == 1 else 2
        rows = 1 if len(chunk) <= 2 else 2
        gap = 14
        cw = (area.width - gap * (cols - 1)) / cols
        ch = (area.height - gap * (rows - 1)) / rows
        for i, (name, data, kind) in enumerate(chunk):
            r, c = divmod(i, cols)
            cell = pymupdf.Rect(area.x0 + c * (cw + gap), area.y0 + r * (ch + gap),
                                area.x0 + c * (cw + gap) + cw, area.y0 + r * (ch + gap) + ch)
            avail = pymupdf.Rect(cell.x0, cell.y0, cell.x1, cell.y1 - 38)  # room for the title and scale
            try:
                if kind == "pdf":
                    with pymupdf.open(stream=data, filetype="pdf") as d:
                        w0, h0 = d[0].rect.width, d[0].rect.height
                        box = _fit(avail, w0, h0)
                        page.show_pdf_page(box, d, 0)
                else:
                    pix = pymupdf.Pixmap(data)
                    box = _fit(avail, pix.width, pix.height)
                    page.insert_image(box, stream=data)
            except Exception as e:
                warnings.append(f"Detail '{name}' could not be placed ({e})")
                continue
            _detail_title(page, pymupdf.Point(box.x0, box.y1 + 6), start + i + 1, sheet_no,
                          name, cell.x1)
    return warnings


_SCALE_IN_NAME = re.compile(r"\b1\s*:\s*(\d+)\b")


def detail_title_text(name: str) -> tuple[str, str]:
    """(title, scale) for a detail, as on the Arete drawings: 'C1 BASE PLATE DETAIL', '1 : 5'.
    The title ends in DETAIL / SECTION / ELEVATION (DETAIL added when it doesn't); the scale is
    the one in the name, else N.T.S. (a standard detail fitted to the sheet)."""
    m_ = _SCALE_IN_NAME.search(name or "")
    title = _SCALE_IN_NAME.sub("", name or "").strip(" -_,").upper() or "DETAIL"
    if not re.search(r"\b(DETAILS?|SECTIONS?|ELEVATIONS?|PLAN)\b", title):
        title += " DETAIL"
    return title, (f"1 : {m_.group(1)}" if m_ else "N.T.S.")


def _detail_title(page, at: pymupdf.Point, number: int, sheet_no: str, name: str, x_max: float) -> None:
    """The Arete detail title under a detail, from its left edge: the detail bubble (number
    over the sheet number), the title underlined and the scale beneath it."""
    title, scale = detail_title_text(name)
    r = 11.0
    c = pymupdf.Point(at.x + r, at.y + r)
    ring = page.add_circle_annot(pymupdf.Rect(c.x - r, c.y - r, c.x + r, c.y + r))
    ring.set_border(width=LW_OUTLINE)
    ring.set_colors(stroke=BLACK)
    _info(ring, "Detail Bubble", f"{number:02d} / {sheet_no}")
    ring.update()
    _line(page, (c.x - r, c.y), (c.x + r, c.y), BLACK, LW_LEADER, "Detail Bubble")
    _text(page, pymupdf.Rect(c.x - r, c.y - r + 1, c.x + r, c.y), f"{number:02d}", 7, BLACK, "Detail Bubble", align=1)
    _text(page, pymupdf.Rect(c.x - r - 4, c.y, c.x + r + 4, c.y + r), sheet_no, 5.5, BLACK, "Detail Bubble", align=1)
    x0 = c.x + r + 5
    fs = DETAIL_CAPTION_FS
    while fs > 7 and _text_width(title, fs) > x_max - x0 - 6:
        fs -= 0.5
    w = min(_text_width(title, fs), x_max - x0 - 6)
    _text(page, pymupdf.Rect(x0, at.y + 1, x0 + w + 6, at.y + fs * 1.3 + 3), title, fs, BLACK, "Detail Caption")
    _line(page, (x0 + 2, at.y + fs * 1.3 + 2), (x0 + 2 + w, at.y + fs * 1.3 + 2), BLACK, LW_FINE, "Detail Caption")
    _text(page, pymupdf.Rect(x0, at.y + fs * 1.3 + 3, x0 + 80, at.y + fs * 1.3 + 15), scale, 8, BLACK, "Detail Scale")


def _fit(area: pymupdf.Rect, w: float, h: float) -> pymupdf.Rect:
    """The largest w:h rectangle centred across the top of area."""
    s = min(area.width / w, area.height / h)
    rw, rh = w * s, h * s
    x0 = area.x0 + (area.width - rw) / 2
    return pymupdf.Rect(x0, area.y0, x0 + rw, area.y0 + rh)


def PLAN_AREA_DETAILS() -> pymupdf.Rect:
    """Where details go: below the title, inside the border (the title block layout when on)."""
    return pymupdf.Rect(TITLE.x0, TITLE.y1 + 20, BAND_TOP.x1, BAND_BOTTOM.y1)


CALC_FS = 7.0


def _calc_sheet(out, meta: SheetMeta, lines: list[str]) -> None:
    """The calculation sheet: text flowed down three columns, continued on further pages.
    Never on the title block (whatever the drawing sheets have) and not in the cover sheet's
    drawing register, so the text uses the full page."""
    meta = dataclasses.replace(meta, arete=False)
    cols = CALC_COLS
    width = min(c.width for c in cols) - 8
    wrapped: list[str] = []
    for ln in lines:
        wrapped += _wrap(ln, width, CALC_FS) if ln else [""]
    per_line = CALC_FS * 1.25  # a little more than the rendered line height, so nothing is clipped
    n_page = 0
    while wrapped:
        n_page += 1
        page = _new_sheet(out, meta, "CALCULATION SHEET", "")
        for col in cols:
            if not wrapped:
                break
            n = max(1, int((col.height - 6) / per_line))
            chunk, wrapped = wrapped[:n], wrapped[n:]
            while chunk and not chunk[0]:
                chunk = chunk[1:]
            if chunk:
                bottom = min(col.y1, col.y0 + len(chunk) * per_line + 8)
                _text(page, pymupdf.Rect(col.x0, col.y0, col.x1, bottom), "\n".join(chunk), CALC_FS, BLACK,
                      "Calculations")


# The order the sheets go in the set (S10-01, S11-01 ...), as the engineers issue them: from the
# ground up - footings & floor framing, wall framing, then roof framing.
SHEET_ORDER = [SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR, SheetKind.FLOOR_1, SheetKind.FLOOR_2,
               SheetKind.WALLS, SheetKind.WALLS_1, SheetKind.WALLS_2, SheetKind.ARTICULATION,
               SheetKind.ROOF, SheetKind.LOAD_PATHS]


def sheet_numbers(kinds) -> dict[SheetKind, tuple[str, str]]:
    """Drawing number and title of each plan sheet, as on the Arete sets: one series per kind of
    plan from S10 in SHEET_ORDER, the floors of a kind numbered on within its series with the floor
    in the title - S11-01 FLOOR FRAMING PLAN - GROUND FLOOR, S11-02 ... - FIRST FLOOR."""
    present = [k for k in SHEET_ORDER if k in kinds]
    out: dict[SheetKind, tuple[str, str]] = {}
    series: dict[SheetKind, int] = {}
    count: dict[SheetKind, int] = {}
    for k in present:
        key = base_kind(k)
        if key not in series:
            series[key] = PLAN_SERIES + len(series)
        count[key] = count.get(key, 0) + 1
        title = SHEET_TITLES[k]
        if k in (SheetKind.FLOOR, SheetKind.WALLS) and any(u in kinds for u in UPPER_SHEETS if base_kind(u) == k):
            title += f" - {LEVEL_NAMES[0]}"
        out[k] = (dwg_no(series[key], count[key]), title)
    return out


def build_markup_pdf(*args, arete_title_block: bool = False, **kwargs) -> tuple[bytes, list[str]]:
    """See _build_markup_pdf. Every drawing sheet is laid out to fit inside the office Arete A3
    title block's drawing area, whether or not the title block itself is added (so a set can go
    on the title block later and prints the same either way); with arete_title_block the title
    block is drawn under each sheet (the calculation sheet stays without one)."""
    with _layout(True):
        pdf, warnings = _build_markup_pdf(*args, arete_title_block=arete_title_block, **kwargs)
    return pdf, [office_pier_tags(w) for w in warnings]


def _build_markup_pdf(
    arch_pdf: bytes,
    project: str,
    geotech: GeotechReview,
    design: DesignAssessment,
    sheets: dict[SheetKind, MarkupSheet],
    references: list[str] = [],
    job_no: str = "",
    rev: str = "A",
    made_by: str = "",
    calc_sheet: bool = True,
    arete_title_block: bool = False,
    client: str = "",
    details: list[tuple[str, bytes, str]] | None = None,
    notes_sheets: bool = False,
    title_fields: dict | None = None,
) -> tuple[bytes, list[str]]:
    """Mark-up sheets (the review summary stays in the app / review.json), plus the
    calculation sheet. Returns (pdf bytes, warnings). Never fails because of one bad element."""
    src = pymupdf.open(stream=arch_pdf, filetype="pdf")
    # The scale Claude read off each page (CAD text is often line work the app can't read).
    src.scale_hints = {p.page_number - 1: p.scale for p in (getattr(design, "pages", None) or [])
                       if getattr(p, "scale", "")}
    out = pymupdf.open()
    meta = SheetMeta(project, job_no, rev, made_by, dt.date.today().strftime("%d/%m/%Y"),
                     masonry=_is_masonry(design), arete=arete_title_block and ARETE_TB.exists(), client=client,
                     fields=dict(title_fields or {}), storeys=int(getattr(design, "storeys", 1) or 1),
                     site_class=str(getattr(design, "footing_site_class_used", "") or ""),
                     rendered=bool(re.search(r"RENDER|PAINT", str(getattr(design, "external_wall_type", "") or ""), re.I)),
                     wall_height=str(getattr(design, "wall_height", "") or ""),
                     cavity=bool(re.search(r"CAVITY|DOUBLE\s+BRICK", str(getattr(design, "external_wall_type", "") or ""), re.I)),
                     wall_type=office_checks.ncc_wall_type(str(getattr(design, "external_wall_type", "") or ""),
                                                           bool(getattr(design, "articulation_and_control_joints", None))),
                     wind=str(getattr(design, "wind_classification_used", "") or getattr(geotech, "wind_classification", "") or ""),
                     tiled_roof=bool(re.search(r"\bTIL", str(getattr(design, "roof_cladding", "") or ""), re.I)),
                     roof_pitch=str(getattr(design, "roof_pitch", "") or ""),
                     material=office_checks.masonry_material(str(getattr(design, "external_wall_type", "") or ""),
                                                             " ".join(getattr(design, "masonry_walls", None) or [])),
                     reinforced=bool(re.search(r"REINFORCED\s+(?:MASONRY|BLOCK)|CORE.?FILL",
                                               str(getattr(design, "external_wall_type", "") or ""), re.I)))
    if calc_sheet and getattr(design, "racking", None):
        meta.racking_notes = lambda sheet, aspect: calcs.racking_notes(design, sheet, aspect)
    overflow: list[list[str]] = []  # each sheet's notes block, for the SHEET NOTES pages
    warnings: list[str] = []
    meta.calc_spans = _calc_spans(design)
    # One crop per drawing page for the plan sheets on it (each tightened to its own mark-up would
    # cut the building differently on each - e.g. the roof sheet missing a wing).
    for kind_, sh in sheets.items():
        if kind_ == SheetKind.ARTICULATION:
            continue
        try:
            probe = sh.model_copy(deep=True)
            _fit_region(probe)
            _tighten_region(probe)
            r = probe.plan_region
            x1, x2 = sorted((r.x1, r.x2))
            y1, y2 = sorted((r.y1, r.y2))
            pidx = min(max(sh.source_page_number, 1), src.page_count) - 1
            c = meta.page_crops.get(pidx)
            meta.page_crops[pidx] = (x1, y1, x2, y2) if c is None else \
                (min(c[0], x1), min(c[1], y1), max(c[2], x2), max(c[3], y2))
        except Exception as e:
            warnings.append(f"{SHEET_TITLES[kind_]}: shared plan crop not set ({e})")
    # The roof sits on the top floor's walls: on a job of more than one storey it is drawn on that
    # floor's plan and matched with that floor's wall sheet; the ground floor sheets share a page.
    top_walls = next((k for k in (SheetKind.WALLS_2, SheetKind.WALLS_1) if k in sheets), SheetKind.WALLS)
    ground = (SheetKind.WALLS, SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR) + \
        ((SheetKind.ROOF,) if top_walls == SheetKind.WALLS else ())
    plan_pages = {k: sheets[k].source_page_number for k in ground if k in sheets}
    if len(set(plan_pages.values())) > 1:
        warnings.append("Plan sheets drawn on different drawing pages ("
                        + ", ".join(f"{SHEET_TITLES[k].lower()} p{p}" for k, p in plan_pages.items())
                        + ") - they should all be on the floor plan (columns can only be matched on one page); "
                          "re-run the odd one out")
    # One set of column positions for the whole set: the footing sheet's (snapped first).
    for mk in (SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR, SheetKind.WALLS, SheetKind.ROOF):
        ms = sheets.get(mk)
        if ms is None or not any(e.kind == "column" for e in ms.elements):
            continue
        midx = min(max(ms.source_page_number, 1), src.page_count) - 1
        try:
            warnings += _snap_to_drawing(src[midx], ms, SHEET_TITLES[mk])
            _align_engaged_piers(ms, src[midx].rect)
            warnings += _columns_to_posts(ms, src[midx], SHEET_TITLES[mk])
            warnings += _columns_and_pads(ms, src[midx], SHEET_TITLES[mk])
            meta.presnapped.add(mk)
            meta.columns = (midx, [e for e in ms.elements if e.kind == "column"], SHEET_TITLES[mk])
        except Exception as e:
            warnings.append(f"{SHEET_TITLES[mk]}: columns not matched across the sheets ({e})")
        break
    # Columns / double studs the master sheet lacks: one set for the wall and roof sheets (union),
    # each sheet snapped first.
    pair = [(sheets[k], k) for k in (top_walls, SheetKind.ROOF) if k in sheets]
    if len(pair) == 2:
        pidx = {min(max(s.source_page_number, 1), src.page_count) - 1 for s, _ in pair}
        if len(pidx) == 1:
            pi = pidx.pop()
            try:
                for s, k in pair:
                    if k not in meta.presnapped:
                        warnings += _snap_to_drawing(src[pi], s, SHEET_TITLES[k])
                        meta.presnapped.add(k)
                skip = {c.tag.strip().upper() for c in meta.columns[1]} if meta.columns and meta.columns[0] == pi else set()
                u = _union_columns([(s, SHEET_TITLES[k]) for s, k in pair], src[pi], drawing_scale(src[pi])[0], skip)
                if u:
                    meta.wall_columns = (pi, u, "wall and roof sheets")
            except Exception as e:
                warnings.append(f"double studs / columns not matched between the wall and roof sheets ({e})")
    # Openings and point loads on the walls above (NCC 5.2.6: engaged piers under each side of every
    # opening and under concentrated roof loads): the wall sheet snapped first, its lintel ends and
    # double studs / columns kept for the footing sheet on the same page.
    ws = sheets.get(SheetKind.WALLS)
    if ws is not None and (SheetKind.FOUNDATION in sheets or SheetKind.FOOTINGS in sheets):
        widx = min(max(ws.source_page_number, 1), src.page_count) - 1
        try:
            if SheetKind.WALLS not in meta.presnapped:
                warnings += _snap_to_drawing(src[widx], ws, SHEET_TITLES[SheetKind.WALLS])
                meta.presnapped.add(SheetKind.WALLS)
            # Office practice: opening sides are covered by the base-wall note, so only the point
            # loads (columns on the wall) get a drawn engaged pier.
            pts = [e.start for e in ws.elements if e.kind == "column"]
            if meta.wall_columns and meta.wall_columns[0] == widx:  # the roof sheet's double studs too
                pts += [c.start for c in meta.wall_columns[1]
                        if not any(abs(c.start.x - p.x) < 1e-4 and abs(c.start.y - p.y) < 1e-4 for p in pts)]
            meta.wall_points = (widx, pts)
        except Exception as e:
            warnings.append(f"{SHEET_TITLES[SheetKind.WALLS]}: openings not carried to the footing sheet ({e})")
    # Separate footing and floor sheets: the floor sheet's bearers are checked against the footing
    # sheet's strip footings (snapped first), so none is drawn along a base wall.
    fs = sheets.get(SheetKind.FOOTINGS)
    if fs is not None and SheetKind.FLOOR in sheets:
        fidx = min(max(fs.source_page_number, 1), src.page_count) - 1
        try:
            if SheetKind.FOOTINGS not in meta.presnapped:
                warnings += _snap_to_drawing(src[fidx], fs, SHEET_TITLES[SheetKind.FOOTINGS])
                _align_engaged_piers(fs, src[fidx].rect)
                meta.presnapped.add(SheetKind.FOOTINGS)
            meta.footings = (fidx, [e for e in fs.elements if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")])
        except Exception as e:
            warnings.append(f"{SHEET_TITLES[SheetKind.FLOOR]}: bearers not checked against the footing sheet ({e})")
    n = 1
    numbers = sheet_numbers(sheets)
    for kind in SHEET_ORDER:
        if kind not in sheets:
            continue
        sheet_no, sheet_title = numbers[kind]
        before = out.page_count
        try:
            plan_sheet = sheets.get(SheetKind.WALLS) or sheets.get(SheetKind.FOUNDATION) or sheets.get(SheetKind.FLOOR)
            plan_idx = (plan_sheet.source_page_number - 1) if plan_sheet else None
            o, w = _markup_sheet(out, src, meta, kind, sheets[kind], sheet_no, plan_idx, title=sheet_title)
            overflow.append(o)
            warnings += w
        except Exception as e:  # keep the rest of the set
            while out.page_count > before:
                out.delete_page(-1)
            warnings.append(f"{sheet_title} not produced: {e}")
            continue
        n += 1
    if details:
        try:
            warnings += _details_sheets(out, meta, details, n)
        except Exception as e:
            warnings.append(f"Details sheet not produced: {e}")
    try:  # after the details: the sheets' notes, then the calculation sheet - no title block, no number
        _sheet_notes(out, meta, overflow)
    except Exception as e:
        warnings.append(f"Sheet notes not produced: {e}")
    if calc_sheet:
        try:
            walls = sheets.get(SheetKind.WALLS)
            aspect = 1.414
            if walls and 0 < walls.source_page_number <= src.page_count:
                r = src[walls.source_page_number - 1].rect
                aspect = r.width / r.height
            checks = calcs.bracing_check(design, walls, aspect)
            if walls:
                warnings += calcs.warnings(checks)
            for tag, text in calcs.unsized(design, sheets):
                warnings.append(f"Calculation sheet: {tag} ({text}) has no size and no calculation - size it "
                                "before issue")
            mism = calcs.schedule_mismatches(design, sheets)
            for i, pairs in mism.items():
                c = design.calculations[i]
                for tag, text in pairs:
                    warnings.append(f"Calculation sheet: {c.topic} gives '{c.result[:80]}' but the schedule shows "
                                    f"'{text}' - resolve before issue")
            _calc_sheet(out, meta, calcs.lines(geotech, design, checks if walls else [], references, mism))
        except Exception as e:
            warnings.append(f"Calculation sheet not produced: {e}")
    if notes_sheets and STRUCT_NOTES.exists():
        try:  # the structural notes go first, as in an issued set
            out.insert_pdf(structural_notes(meta), start_at=0)
            wind = str(getattr(design, "wind_classification_used", "") or getattr(geotech, "wind_classification", "") or "")
            m = re.search(r"\b([NC]\d)\b", wind.upper())
            if m and m.group(1) != "N2":
                warnings.append(f"Structural notes are the office N2 set, but this job is {m.group(1)} - check the "
                                "wind-dependent notes")
        except Exception as e:
            warnings.append(f"Structural notes not added: {e}")
    if arete_title_block:
        try:  # the cover sheet and drawing register go first, as in an issued Arete set
            register = list(meta.register)
            if notes_sheets and STRUCT_NOTES.exists():
                register += structural_notes_register()
            out.insert_pdf(_cover_sheet(meta, register), start_at=0)
        except Exception as e:
            warnings.append(f"Cover sheet not added: {e}")
    return out.tobytes(garbage=3, deflate=True), warnings
