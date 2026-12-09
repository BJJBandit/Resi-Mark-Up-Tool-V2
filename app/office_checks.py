"""Checks that a sheet follows the office practice in office_rules.md. The rules are
instructions to Claude; these name the places where a sheet departs from them, as
warnings for the engineer (nothing is changed)."""

from __future__ import annotations

import os
import re

import pymupdf

from .schemas import MarkupSheet

PIER_MAX_MM = float(os.environ.get("OFFICE_PIER_SPACING_MM", "3000"))
_ALONG = ("B", "SF", "EB", "IB")  # members piers sit under


def _prefix(tag: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", tag or "")
    return m.group(1).upper() if m else ""


def pier_spacing(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Piers further apart than the office spacing along a bearer / footing line."""
    if not scale:
        return []
    w, h = page.rect.width, page.rect.height
    per_mm = 72 / 25.4 / scale
    piers = [pymupdf.Point(e.start.x * w, e.start.y * h) for e in sheet.elements if e.kind in ("pier", "column")]
    worst: dict[str, float] = {}
    for e in sheet.elements:
        if e.kind != "member" or _prefix(e.tag) not in _ALONG:
            continue
        a, b = pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)
        d = b - a
        length = abs(d)
        if length < 20:
            continue
        u = d / length
        on = sorted(t for p in piers
                    if -6 <= (t := (p - a).x * u.x + (p - a).y * u.y) <= length + 6
                    and abs((p - a).x * -u.y + (p - a).y * u.x) <= 6)
        if len(on) < 2:
            continue  # no row of piers drawn on this line to measure
        gap = max(q - p for p, q in zip(on, on[1:])) / per_mm
        if gap > PIER_MAX_MM * 1.15:
            tag = e.tag.strip().upper()
            worst[tag] = max(worst.get(tag, 0.0), gap)
    out = []
    # Piers scheduled but (almost) none drawn along a long perimeter footing.
    footing = [e for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("SF", "EB")]
    run_mm = sum(abs(pymupdf.Point(e.end.x * w, e.end.y * h) - pymupdf.Point(e.start.x * w, e.start.y * h))
                 for e in footing) / per_mm
    on_footing = 0
    for p in piers:
        for e in footing:
            a, b = pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h)
            d = b - a
            if abs(d) < 1:
                continue
            t = max(0.0, min(1.0, ((p - a).x * d.x + (p - a).y * d.y) / (abs(d) ** 2)))
            if abs(p - (a + d * t)) <= 6:
                on_footing += 1
                break
    scheduled = any(_prefix(s.tag) == "P" for s in sheet.schedule)
    expected = run_mm / PIER_MAX_MM
    if scheduled and footing and expected >= 4 and on_footing < 0.5 * expected:
        out.append(f"{title}: only {on_footing} pier(s) drawn on {run_mm / 1000:.0f} m of perimeter footing - office "
                   f"practice is piers at corners, steps and max {PIER_MAX_MM:.0f} centres unless the footing is "
                   "founded on the bearing stratum (then say so); check")
    if not worst:
        return out
    items = ", ".join(f"{t} (up to {g:.0f} mm)" for t, g in sorted(worst.items()))
    return out + [f"{title}: piers drawn further apart than the office {PIER_MAX_MM:.0f} mm spacing along {items} - "
                  "check a pier isn't missing"]


_STEEL_DECK = re.compile(r"STEEL|FLAME.?SHIELD|\bRHS\b|\bPFC\b|\bUB\b|\bC\d{5}\b|PURLIN|ALUMIN", re.I)


def footing_practice(sheet: MarkupSheet, title: str) -> list[str]:
    """Perimeter footings with less than 4/L11TM top and bottom, and concrete below N25."""
    out, weak, low = [], [], []
    for s in sheet.schedule:
        text, p = s.text.upper(), _prefix(s.tag)
        if p in ("SF", "EB"):
            bars = re.search(r"(\d+)\s*/\s*L(\d{2})\s*TM?", text)
            both = re.search(r"TOP\s*(?:AND|&)\s*BOTTOM|T\s*&\s*B|\bT\s*AND\s*B\b", text)
            if not bars or int(bars.group(1)) < 4 or int(bars.group(2)) < 11 or not both:
                weak.append(s.tag)
        g = re.search(r"\bN(\d{2})\b", text)
        if g and int(g.group(1)) < 25:
            low.append(f"{s.tag} (N{g.group(1)})")
    if weak:
        out.append(f"{title}: perimeter footing(s) without 4/L11TM top and bottom ({', '.join(weak)}) - office "
                   "practice is 450 x min 450 with 4/L11TM top and bottom")
    if low:
        out.append(f"{title}: concrete below N25 ({', '.join(low)}) - office practice is N25 (25 MPa)")
    return out


def schedule_practice(sheet: MarkupSheet, title: str) -> list[str]:
    """Schedule items that depart from office practice: steel deck framing, lintels that
    aren't single F17 / LVL members, more than one deck joist type, a single bracing type."""
    out = []
    steel_deck, bad_lintels, deck_joists = [], [], []
    for s in sheet.schedule:
        text, p = s.text.upper(), _prefix(s.tag)
        if "DECK" in text and p in ("B", "J", "LD", "L") and _STEEL_DECK.search(text):
            steel_deck.append(s.tag)
        if p == "L" and "LINTEL" in text and "DECK" not in text:
            if re.search(r"\b\d/\d{2,3}\s*X", text) or not re.search(r"F17|LVL", text):
                bad_lintels.append(s.tag)
        if p == "J" and "DECK" in text:
            deck_joists.append(s.tag)
    if steel_deck:
        out.append(f"{title}: deck framing in steel ({', '.join(steel_deck)}) - office practice is timber decks, "
                   "including ledgers, unless the engineer directs otherwise")
    if bad_lintels:
        out.append(f"{title}: lintel(s) not a single F17 / LVL member ({', '.join(bad_lintels)}) - office practice "
                   "is single F17 / LVL lintels; confirm")
    if len(deck_joists) > 1:
        out.append(f"{title}: {len(deck_joists)} deck joist types ({', '.join(deck_joists)}) - office practice is one "
                   "size and tag, sized for the longest span")
    kinds = {re.match(r"\s*([a-z])", e.tag.lower()).group(1) for e in sheet.elements
             if e.kind == "bracing" and re.match(r"\s*[a-z]", e.tag.lower())}
    n_bracing = sum(e.kind == "bracing" for e in sheet.elements)
    if n_bracing >= 6 and len(kinds) == 1:
        out.append(f"{title}: all {n_bracing} bracing panels are type {kinds.pop()} - office practice is a mix of "
                   "h(b) ply on external walls, d strap on internal walls and g short panels; confirm")
    return out


_EXTERNAL = re.compile(r"PORCH|PAVING|PATIO|ALFRESCO|TERRACE|ENTRY SLAB|PATH", re.I)


def external_slabs(sheet: MarkupSheet, title: str) -> list[str]:
    """External slabs (porch / paving / patio) drawn wrapped in edge beams or strip footing,
    or scheduled with one - office practice is a separate slab, isolated from the building
    with an expansion joint, no edge beam unless a load needs one. Carports keep theirs."""
    specs = {s.tag.strip().upper(): s.text.upper() for s in sheet.schedule}
    flagged = []
    for s in sheet.schedule:
        if _prefix(s.tag) == "S" and _EXTERNAL.search(s.text) and re.search(r"EDGE BEAM|MONOLITHIC|\bEB\d", s.text, re.I):
            flagged.append(s.tag.strip().upper())
        if _prefix(s.tag) in ("EB", "SF") and _EXTERNAL.search(s.text):
            flagged.append(s.tag.strip().upper())
    beams = [e for e in sheet.elements if e.kind == "member" and _prefix(e.tag) in ("EB", "SF")]
    for e in sheet.elements:
        tag = e.tag.strip().upper()
        if e.kind != "member" or _prefix(tag) != "S" or not _EXTERNAL.search(f"{e.text} {specs.get(tag, '')}"):
            continue
        x0, x1 = sorted((e.start.x, e.end.x))
        y0, y1 = sorted((e.start.y, e.end.y))
        tol = 0.006

        def within(p):
            return x0 - tol <= p.x <= x1 + tol and y0 - tol <= p.y <= y1 + tol

        # Two or more footing runs round the slab: wrapped (one shared side is the house line).
        if sum(within(b.start) and within(b.end) for b in beams) >= 2 and tag not in flagged:
            flagged.append(tag)
    if not flagged:
        return []
    return [f"{title}: external slab drawn or scheduled with an edge beam / footing ({', '.join(flagged)}) - "
            "office practice is a separate slab isolated from the building with a 10 Abelflex expansion joint; confirm"]


_SLOPED = re.compile(r"\b(RAMPS?|WALKWAYS?|STAIRS?|STAIRCASE|STEPS)\b", re.I)


def stringers(sheet: MarkupSheet, title: str) -> list[str]:
    """A footing / floor sheet that frames a ramp, sloping walkway or stair (named in its
    schedule, callouts or notes) but draws no stringer (ST / 'STRINGER') - office practice is
    a sloping stringer each side on its own piers (office_rules.md)."""
    if "FOOT" not in title.upper() and "FLOOR" not in title.upper():
        return []
    texts = [s.text for s in sheet.schedule] + [e.text for e in sheet.elements if e.kind == "callout"] + list(sheet.notes)
    named = sorted({m.group(1).upper().rstrip("S") for t in texts for m in [_SLOPED.search(t or "")] if m})
    if not named:
        return []
    has = any(_prefix(e.tag) == "ST" for e in sheet.elements if e.kind == "member") or any(
        _prefix(s.tag) == "ST" or "STRINGER" in s.text.upper() for s in sheet.schedule)
    if has:
        return []
    return [f"{title}: {' / '.join(n.lower() for n in named)} framed with no stringers - a ramp / sloping walkway / "
            "stair needs a sloping stringer (ST) each side on its own piers, the joists spanning across between "
            "them; it can't be ledgered to the level floor"]


_BASE_WALL = re.compile(r"BASE\s+WALL|FOUNDATION\s+BRICKWORK|SUBFLOOR\s+(?:BRICK|WALL)|BRICK\s+FOUNDATION", re.I)
_HEIGHT = re.compile(r"(\d+(?:\.\d+)?)\s*(M|MM)\b(?:\s+HIGH|\s+TALL|\s+DEEP)?", re.I)
_DOUBLE = re.compile(r"DOUBLE\s+(?:BRICK|SKIN|LEAF)|230\s*(?:MM\s*)?(?:THICK\s+)?BRICK|2\s*/\s*110", re.I)


def _sheet_texts(sheet: MarkupSheet) -> list[str]:
    return [s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements if e.kind == "callout"] \
        + list(sheet.notes)


def base_wall_max_mm(sheet: MarkupSheet) -> float:
    """The highest brick base wall height stated on the sheet (callouts, notes, schedule), mm; 0 if
    none is stated."""
    worst = 0.0
    for t in _sheet_texts(sheet):
        for sent in re.split(r"(?<=\.)\s+|\n", t or ""):
            if not _BASE_WALL.search(sent) or not re.search(r"HIGH|HEIGHT|TALL", sent, re.I):
                continue
            # '(NORTH END, 2543)': a bare height in brackets after the wall's height words
            vals = [(v, u) for v, u in _HEIGHT.findall(sent)] + \
                [(v, "MM") for v in re.findall(r"\(\s*[A-Z ,]*?\b(\d{4})\s*\)", sent, re.I)]
            for v, u in vals:
                mm = float(v) * (1000 if u.upper() == "M" else 1)
                if 300 <= mm <= 6000:
                    worst = max(worst, mm)
    return worst


def base_wall_height(sheet: MarkupSheet, title: str) -> list[str]:
    """Engaged piers carrying subfloor framing are limited to 1.2 m high (NCC 2022 Housing Provisions
    5.2.6); above that, isolated piers (min 190x190, Figure 5.5.6) or an engineered design. The office's
    engineered practice (110 brickwork to 1500, double brick to 2400) is named as the alternative.
    Heights stated on the sheet for a base wall (callouts, notes, schedule) are checked."""
    texts = _sheet_texts(sheet)
    worst = base_wall_max_mm(sheet)
    if worst <= 1200:
        return []
    msg = (f"{title}: brick base wall up to about {worst / 1000:.2f} m high - engaged piers are limited to 1.2 m "
           "(NCC 5.2.6): use isolated piers (min 190x190, NCC Figure 5.5.6) or an engineered design")
    if worst > 3000:
        return [msg + " (over 3000 is by the engineer in any case - outside AS 4773.1 Tables 6.3 / 9.1)"]
    if worst > 2400:
        return [msg + " (office practice 2400 - 3000: 230 double brick with engaged piers reinforced, central N12, "
                "at AS 4773.1 Table 6.3 centres - engineer to confirm)"]
    if worst > 1500 and not any(_DOUBLE.search(t or "") for t in texts):
        return [msg + " (office engineered practice over 1500: double brick (230) - the sheet doesn't say so)"]
    return [msg + " (office engineered practice: 110 brickwork with engaged piers to 1500 - engineer to confirm)"]


_SECTION_DEPTH = re.compile(r"(?:\d+\s*/\s*)?(\d{2,3})\s*[xX]\s*\d{2,3}")


def engaged_pier_width(sheet: MarkupSheet, title: str, pier_width_mm: float = 350.0) -> list[str]:
    """NCC 5.2.6: an engaged pier must be wider than the depth of the timber / steel section it
    supports. The deepest bearer (B / DB) scheduled on a sheet with engaged piers is checked against
    the pier width along the wall."""
    if not any(e.kind == "pier" and re.match(r"EP\d*$", e.tag.strip().upper()) for e in sheet.elements):
        return []
    deepest = 0.0
    for s in sheet.schedule:
        if re.match(r"(B|DB)\d+$", s.tag.strip().upper()):
            m = _SECTION_DEPTH.search(s.text)
            if m:
                deepest = max(deepest, float(m.group(1)))
    if deepest and deepest >= pier_width_mm:
        return [f"{title}: bearers {deepest:.0f} deep on engaged piers {pier_width_mm:.0f} wide - the pier must be "
                "wider than the section it supports (NCC 5.2.6)"]
    return []


ROOF_SPAN_MAX_MM = 12000.0


def engaged_pier_limits(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                        storeys: int | None = None) -> list[str]:
    """NCC 2022 Housing Provisions 5.2.6: engaged piers carrying subfloor framing support no more
    than a single storey with a roof framing span of max 12 m. A footing sheet with engaged piers
    is flagged when the design has more than one storey, or when the brick base walls enclose a
    building wider than 12 m (the short side of the walls' extent - the span the roof framing has
    to cover unless it lands on internal walls)."""
    if not any(e.kind == "pier" and re.match(r"EP\d*$", e.tag.strip().upper()) for e in sheet.elements):
        return []
    out = []
    if storeys and storeys > 1:
        out.append(f"{title}: engaged piers carry the floor of a {storeys} storey building - NCC 5.2.6 limits them "
                   "to a single storey: engineered design needed (engineer to confirm)")
    if scale:
        w, h = page.rect.width, page.rect.height
        per_mm = 72 / 25.4 / scale
        pts = [(p.x * w, p.y * h) for e in sheet.elements
               if e.kind == "member" and _prefix(e.tag) == "SF" for p in (e.start, e.end)]
        if len(pts) >= 4:
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            width = min(max(xs) - min(xs), max(ys) - min(ys)) / per_mm
            if width > ROOF_SPAN_MAX_MM:
                out.append(f"{title}: brick base walls about {width / 1000:.1f} m across - NCC 5.2.6 limits engaged "
                           f"piers to a roof framing span of max {ROOF_SPAN_MAX_MM / 1000:.0f} m: check the roof "
                           "framing lands on internal walls, or engineered design (engineer to confirm)")
    return out


_STEEL_LINTEL = re.compile(r"\b(UA|EA|FL|PFC|UB|UC|SHS|RHS|CHS|GALV\w*|STEEL)\b", re.I)
_MASONRY_WORD = re.compile(r"BRICK|MASONRY|BLOCK|VENEER|OUTER\s+SKIN|STONE", re.I)
MASONRY_LINTEL_MAX_MM = 3300.0  # the office masonry lintel schedule's largest range


def masonry_lintels(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                    masonry: bool = False) -> list[str]:
    """NCC 2022 Housing Provisions 5.2.3: openings in masonry wider than 500 need a steel lintel.
    On a masonry job's wall sheet: a lintel over 500 whose own line (schedule / text) puts it in
    the brickwork but names no steel section is flagged; so is an opening longer than the office
    masonry lintel schedule covers (3300) - by the engineer."""
    if not masonry:
        return []
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    w, h = page.rect.width, page.rect.height
    per_mm = (72 / 25.4 / scale) if scale else None
    timber, long_ = set(), {}
    for e in sheet.elements:
        if e.kind != "member" or _prefix(e.tag) != "L":
            continue
        tag = e.tag.strip().upper()
        text = f"{spec.get(tag, '')} {e.text or ''}"
        span = None
        if per_mm:
            span = abs(pymupdf.Point(e.end.x * w, e.end.y * h) - pymupdf.Point(e.start.x * w, e.start.y * h)) / per_mm
        if span is not None and span <= 500:
            continue
        if _MASONRY_WORD.search(text) and not _STEEL_LINTEL.search(text):
            timber.add(tag)
        if span and span > MASONRY_LINTEL_MAX_MM * 1.05 and (_MASONRY_WORD.search(text) or _STEEL_LINTEL.search(text)):
            long_[tag] = max(long_.get(tag, 0.0), span)
    out = []
    if timber:
        out.append(f"{title}: {', '.join(sorted(timber))} in the brickwork over an opening wider than 500 with no steel "
                   "section named - NCC 5.2.3 needs a steel lintel (office masonry lintel schedule)")
    if long_:
        items = ", ".join(f"{t} (about {s:.0f} mm)" for t, s in sorted(long_.items()))
        out.append(f"{title}: masonry opening longer than the office lintel schedule's {MASONRY_LINTEL_MAX_MM:.0f}: "
                   f"{items} - steel lintel by the engineer (NCC 5.2.3)")
    return out


# AS 4773.1:2015 Table 13.1 - articulation joint spacing (m) for unreinforced masonry walls: per site
# class, (face finish, rendered / painted) for walls up to 4 m high with 10 mm joints, 4 - 8.5 m with
# 10 mm joints, and 4 - 8.5 m with 15 mm joints. Classes A and S need none (Cl 13.3); E and P are
# outside the table (by the engineer).
AJ_TABLE_13_1 = {
    "M": ((6.0, 5.5), (4.2, 3.9), (6.0, 5.5)),
    "H1": ((5.5, 5.0), (3.9, 3.5), (5.5, 5.0)),
    "H2": ((5.0, 4.5), (3.5, 3.2), (5.0, 4.5)),
}
AJ_NCC_MAX_MM = 6000.0  # NCC 5.6.8(2)(a): walls without openings over 900 x 900 - max 6 m centres
AJ_OPENING_MAX_MM = 5000.0  # 5.6.8(2)(b) / AS 4773.1 Cl 13.3(c): openings over 900 x 900 - max 5 m centres ...
AJ_OPENING_REACH_MM = 1200.0  # ... and not more than 1.2 m from the openings (NCC 5.6.8(2)(b))
VENEER_MAX_MM = 8500.0  # NCC 5.2.2
_SITE_CLASS = re.compile(r"(?:CLASS(?:IFICATION)?|SITE)\s*[:\-]?\s*(A|S|M|H1|H2|E|P)(?:-D)?\b", re.I)


def site_class(*texts: str) -> str:
    """The AS 2870 site class named in any of the texts ('AS2870 SITE CLASSIFICATION: M' -> 'M')."""
    for t in texts:
        m = _SITE_CLASS.search(t or "")
        if m:
            return m.group(1).upper()
        m = re.match(r"\s*(A|S|M|H1|H2|E|P)(?:-D)?\b", t or "", re.I)
        if m:
            return m.group(1).upper()
    return ""


def _joints(sheet: MarkupSheet, w: float, h: float) -> list[tuple[str, float, float, float]]:
    """Articulation / control joints on the elevations: (tag, x, top, bottom) in page pt."""
    out = []
    for e in sheet.elements:
        if e.kind == "member" and _prefix(e.tag) in ("AJ", "CJ", "EJ"):
            x = (e.start.x + e.end.x) / 2 * w
            y0, y1 = sorted((e.start.y * h, e.end.y * h))
            out.append((e.tag.strip().upper(), x, y0, y1))
    return out


def _elevation_rows(joints):
    """Joints grouped by the elevation they are drawn on: vertical extents overlapping by at least
    half the shorter one."""
    rows: list[list] = []
    for j in sorted(joints, key=lambda j: (j[2], j[1])):
        for row in rows:
            r0, r1 = min(k[2] for k in row), max(k[3] for k in row)
            if min(r1, j[3]) - max(r0, j[2]) >= 0.5 * min(r1 - r0, j[3] - j[2]):
                row.append(j)
                break
        else:
            rows.append([j])
    return rows


AJ_CORNER_MAX_MM = 4500.0  # NCC 5.6.8(2)(a): a joint within 4.5 m of all corners ...
AJ_CORNER_MIN_MM = 470.0  # ... but not closer than 470 mm (AS 4773.1 Cl 13.3(f) allows 230 for veneer)


def _masonry_runs(geo, top: float, bot: float, bridge_pt: float, min_pt: float = 17.0, courses: int = 5):
    """Where the masonry is along x between top and bottom: x positions crossed by horizontal line
    work at `courses` or more different heights (brick / block coursing; a deck balustrade usually
    has fewer), merged across gaps up to bridge_pt (a door). A single datum, eaves or ground line - which can
    run from one elevation to the next - is not enough. Returns [[x0, x1]]."""
    by_y: dict[float, list[tuple[float, float]]] = {}
    for sg in geo.h:
        if top - 1 <= sg.c <= bot + 1 and sg.b - sg.a >= 0.5:
            by_y.setdefault(round(sg.c * 2) / 2, []).append((sg.a, sg.b))
    n = int(max((b for v in by_y.values() for _, b in v), default=0)) + 3
    diff = [0] * (n + 1)
    for spans in by_y.values():
        merged: list[list[float]] = []
        for a, b in sorted(spans):
            if merged and a <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        for a, b in merged:
            diff[max(0, int(a))] += 1
            diff[min(n, int(b) + 1)] -= 1
    raw: list[list[float]] = []
    c = 0
    for x in range(n):
        c += diff[x]
        if c >= courses:
            if raw and x <= raw[-1][1] + 2:
                raw[-1][1] = x
            else:
                raw.append([x, x])
    # Short islands (a symbol, a tag, a level marker in the space between two elevations) are not
    # walls: dropped before the walls are joined across their doors.
    runs: list[list[float]] = []
    for a, b in raw:
        if b - a < min_pt:
            continue
        if runs and a <= runs[-1][1] + bridge_pt:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    return runs


def _split_elevations(row, geo, per_mm: float, bridge_mm: float = 2500.0):
    """The joints of one row of elevations split by elevation (north beside east are separate
    walls), each with its masonry extent - the outer wall corners, not the eaves beyond them - from
    the coursing in the line work. Returns [(x0, x1, joints)]; x0 / x1 None where the line work
    doesn't show the masonry (then no corner check)."""
    if geo is None:
        return [(None, None, row)]
    top, bot = min(j[2] for j in row), max(j[3] for j in row)
    out = []
    for x0, x1 in _masonry_runs(geo, top, bot, bridge_mm * per_mm, 600 * per_mm):
        js = [j for j in row if x0 - 2 <= j[1] <= x1 + 2]
        if js and x1 - x0 >= 20:
            out.append((float(x0), float(x1), js))
    left = [j for j in row if not any(j in g[2] for g in out)]
    return out + ([(None, None, left)] if left else [])


def _inner_corners(geo, x0: float, x1: float, js, per_mm: float, openings=None) -> list[float]:
    """Internal corners / steps in the wall face on an elevation (a setback, a return, a change of
    height): vertical lines inside the masonry extent running from near the top of the masonry most
    of the way down, where the coursing stops. Window / door jambs (the openings' sides), a
    downpipe (two lines 50 - 150 apart with no coursing between) and the masonry's outer ends are
    left out. Returns x positions (page pt)."""
    if geo is None or x0 is None:
        return []
    top = sorted(j[2] for j in js)[len(js) // 2]
    length = sorted(j[3] - j[2] for j in js)[len(js) // 2]
    tol = max(3.0, 0.12 * length)
    edge = 300 * per_mm  # clear of the outer ends
    bot = sorted(j[3] for j in js)[len(js) // 2]
    cands = [sg.c for sg in geo.v if x0 + edge < sg.c < x1 - edge
             and sg.a <= top + tol and sg.b >= bot - tol]  # top of the masonry down to the ground
    hs = [sg for sg in geo.h if top - 1 <= sg.c <= top + length + 1 and sg.b - sg.a >= 1.5]

    def stops(x):  # coursing lines ending at x (either side)
        return len({round(sg.c) for sg in hs if abs(sg.a - x) <= 1.5 or abs(sg.b - x) <= 1.5})

    def coursed(a, b):  # coursing running across between a and b
        return len({round(sg.c) for sg in hs if sg.a <= a + 0.3 and sg.b >= b - 0.3})

    jambs = [x for r in (openings or []) if r.y1 > top and r.y0 < top + length for x in (r.x0, r.x1)]
    near = 250 * per_mm  # an opening's frame / reveal lines
    cands = sorted(x for x in cands if stops(x) >= 3 and not any(abs(x - j) <= near for j in jambs))
    groups: list[list[float]] = []
    for x in cands:
        if groups and x - groups[-1][-1] <= 200 * per_mm:
            groups[-1].append(x)
        else:
            groups.append([x])
    out = []
    for g in groups:
        a, b = g[0], g[-1]
        if 50 * per_mm <= b - a <= 150 * per_mm and coursed(a, b) < 3:
            continue  # a downpipe
        out.append((a + b) / 2)
    return out


def articulation_joints(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                        openings: list | None = None, site: str = "", rendered: bool = False,
                        geo=None, cavity: bool = False) -> list[str]:
    """NCC 2022 Housing Provisions 5.2.5 -> 5.6.8 (vertical articulation joints) on the articulation
    sheet: joints in masonry walls on every site class except A and S (5.6.8(1)); at max 6 m centres
    in walls without openings over 900 x 900 (5.6.8(2)(a)), max 5 m and not more than 1.2 m from the
    openings where there are (2)(b); within 4.5 m of every corner but not closer than 470 (2)(a) -
    outer corners and internal corners / steps (a joint right at a step is at the change of height,
    (2)(c)); width min 10 mm, filled with flexible sealant on a backer rod / compressible filler (2), (4).
    AS 4773.1:2015 Table 13.1 (tighter for H1 / H2, rendered or tall walls) and Cl 13.3 (no joint
    over a garage door) are named as well. With the elevation's line work (geo), elevations side by
    side are measured separately and their corners found from the extent of the coursing."""
    site = site_class(sheet.classification, site)
    w, h = page.rect.width, page.rect.height
    joints = _joints(sheet, w, h)
    if site in ("A", "S"):
        return []
    if not joints:
        if not site:
            return []
        return [f"{title}: no articulation joints drawn on a class {site} site - NCC 5.6.8(1) (via 5.2.5) needs them "
                "in masonry walls on every site class except A and S"]
    out = []
    aj_texts = [x.text for x in sheet.schedule if _prefix(x.tag) in ("AJ", "CJ", "EJ")] + \
        [e.text or "" for e in sheet.elements if e.kind == "callout" and re.search(r"\bAJ\b|ARTICULATION", e.text or "", re.I)]
    widths = [float(v) for t in aj_texts for v in re.findall(r"(\d+(?:\.\d+)?)\s*(?:MM\s*)?(?:WIDE|WIDTH)", t, re.I)]
    if widths and min(widths) < 10:
        out.append(f"{title}: articulation joints {min(widths):.0f} mm wide - NCC 5.6.8(2) needs min 10 mm")
    if aj_texts and not any(re.search(r"SEALANT", t, re.I) for t in aj_texts):
        out.append(f"{title}: the articulation joint schedule / callout doesn't name the sealant - NCC 5.6.8(4): flexible "
                   "sealant supported by a backer rod or compressible foam / polystyrene filler")
    if not scale:
        return out
    per_mm = 72 / 25.4 / scale
    texts = " ".join([x.text for x in sheet.schedule] + [e.text or "" for e in sheet.elements])
    wide = bool(re.search(r"\b15\s*(?:MM)?\s*(?:WIDE|JOINT)", texts, re.I))
    over, as_over, far, garage, corner = [], [], [], [], []
    rows = [g for row in _elevation_rows(joints) for g in _split_elevations(row, geo, per_mm)]
    lo_mm = AJ_CORNER_MIN_MM
    for x0, x1, row in rows:
        tall = max(j[3] - j[2] for j in row) / per_mm > 4000
        col = (2 if wide else 1) if tall else 0
        as_limit = AJ_TABLE_13_1[site][col][1 if rendered else 0] * 1000 if site in AJ_TABLE_13_1 else None
        top, bot = min(j[2] for j in row), max(j[3] for j in row)
        band = [r for r in (openings or []) if r.y0 < bot + 3 and r.y1 > top]
        big = [r for r in band if r.width / per_mm > 900 and r.height / per_mm > 900
               and (x0 is None or (x0 - 2 <= (r.x0 + r.x1) / 2 <= x1 + 2))]
        xs = sorted(j[1] for j in row)
        for a, b in zip(xs, xs[1:]):
            gap = (b - a) / per_mm
            cap = AJ_OPENING_MAX_MM if big else AJ_NCC_MAX_MM
            if gap > cap * 1.05:
                over.append(f"{gap / 1000:.1f} m (max {cap / 1000:.0f} m{' - openings over 900 x 900' if big else ''})")
            elif as_limit and gap > min(cap, as_limit) * 1.05:
                as_over.append(f"{gap / 1000:.1f} m (max {min(cap, as_limit) / 1000:.1f} m)")
        if big:
            for tag, x, _, _ in row:
                d = min(0.0 if r.x0 <= x <= r.x1 else min(abs(x - r.x0), abs(x - r.x1)) for r in big) / per_mm
                if d > AJ_OPENING_REACH_MM * 1.05:
                    far.append(f"{tag} {d / 1000:.1f} m")
        for tag, x, y0, y1 in row:
            for r in band:
                if r.x0 + 1 < x < r.x1 - 1 and r.width / per_mm >= 2100 and y1 <= r.y0 + 2:
                    garage.append(tag)
        if x0 is not None:
            first, last = min(row, key=lambda j: j[1]), max(row, key=lambda j: j[1])
            for (tag, x, _, _), c in ((first, x0), (last, x1)):
                d = abs(x - c) / per_mm
                if d > AJ_CORNER_MAX_MM * 1.05:
                    corner.append(f"{tag} {d / 1000:.1f} m from the corner (max {AJ_CORNER_MAX_MM / 1000:.1f} m)")
                elif d < lo_mm * 0.9:
                    corner.append(f"{tag} {d:.0f} mm from the corner (min {lo_mm:.0f})")
            for c in _inner_corners(geo, x0, x1, row, per_mm, band):
                tag, x, _, _ = min(row, key=lambda j: abs(j[1] - c))
                d = abs(x - c) / per_mm
                at = f"internal corner / step {abs(c - x0) / per_mm / 1000:.1f} m from the elevation's left end"
                if d > AJ_CORNER_MAX_MM * 1.05:
                    corner.append(f"no joint within {AJ_CORNER_MAX_MM / 1000:.1f} m of the {at} (nearest {tag} "
                                  f"{d / 1000:.1f} m)")
                elif 20 < d < lo_mm * 0.9:  # a joint right at a step is at the change of height, 5.6.8(2)(c)
                    corner.append(f"{tag} {d:.0f} mm from the {at} (min {lo_mm:.0f})")
    if over:
        out.append(f"{title}: articulation joints further apart than NCC 5.6.8(2) allows: {', '.join(over[:6])}")
    if as_over:
        out.append(f"{title}: articulation joints within the NCC but further apart than AS 4773.1 Table 13.1 for class "
                   f"{site} ({'rendered / painted' if rendered else 'face'} masonry): {', '.join(as_over[:6])} - only "
                   "where the masonry is designed to AS 4773.1")
    if far:
        out.append(f"{title}: articulation joints in walls with openings over 900 x 900 more than "
                   f"{AJ_OPENING_REACH_MM / 1000:.1f} m from the openings: {', '.join(far[:6])} (NCC 5.6.8(2)(b))")
    if corner:
        out.append(f"{title}: articulation joints vs the wall corners on the elevations - {'; '.join(corner[:6])} "
                   f"(NCC 5.6.8(2)(a): within {AJ_CORNER_MAX_MM:.0f} of all corners but not closer than {lo_mm:.0f}) - "
                   "corners read from the coursing on the elevation: a deck or stair drawn against the wall can "
                   "stretch it, check")
    if garage:
        out.append(f"{title}: articulation joint(s) {', '.join(sorted(set(garage)))} above a door opening 2.1 m or wider "
                   "(a garage door?) - not over a garage door (AS 4773.1 Cl 13.3): move to the side of the opening")
    if site in ("E", "P"):
        out.append(f"{title}: class {site} site - NCC 5.6.8 spacing applied; AS 4773.1 Table 13.1 doesn't cover it "
                   "(engineer to confirm)")
    return out


_HEIGHT_MM = re.compile(r"(\d+(?:\.\d+)?)\s*(M|MM)\b", re.I)


def veneer_height(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                  wall_height: str = "", storeys: int | None = None) -> list[str]:
    """NCC 2022 Housing Provisions 5.2.2: masonry veneer max 8.5 m high above the adjacent finished
    ground. On the articulation sheet the joints run the full height of the masonry, so the
    tallest one is the veneer height; the design's stated wall height and a building of three or
    more storeys are checked too."""
    worst, why = 0.0, ""
    if scale:
        per_mm = 72 / 25.4 / scale
        w, h = page.rect.width, page.rect.height
        for tag, _, y0, y1 in _joints(sheet, w, h):
            if (y1 - y0) / per_mm > worst:
                worst, why = (y1 - y0) / per_mm, f"joint {tag} on the elevation"
    for v, u in _HEIGHT_MM.findall(wall_height or ""):
        mm = float(v) * (1000 if u.upper() == "M" else 1)
        if mm > worst and mm <= 30000:
            worst, why = mm, "the stated wall height"
    out = []
    if worst > VENEER_MAX_MM:
        out.append(f"{title}: masonry about {worst / 1000:.1f} m high ({why}) - NCC 5.2.2 limits masonry veneer to "
                   f"{VENEER_MAX_MM / 1000:.1f} m above the finished ground: engineered design (engineer to confirm)")
    elif storeys and storeys >= 3:
        out.append(f"{title}: {storeys} storey building in masonry - check the veneer is within the "
                   f"{VENEER_MAX_MM / 1000:.1f} m of NCC 5.2.2 above the finished ground")
    return out


# NCC 2022 Housing Provisions 5.5.2: isolated masonry piers supporting carports, verandahs, porches and
# similar roof structures, or vehicle access door openings, forming part of the main roof or attached
# to the house - min 290 x 290 section, max 2.7 m high, max 3 m centres, min 150 bearing.
ROOF_PIER_MIN_MM, ROOF_PIER_MAX_H_MM, ROOF_PIER_MAX_CTRS_MM, ROOF_PIER_BEARING_MM = 290.0, 2700.0, 3000.0, 150.0
_ROOF_LOAD = re.compile(r"ROOF|VERANDAH|CARPORT|PORCH|PATIO|PORTICO|GARAGE\s+DOOR|ROLLER\s+DOOR|VEHICLE", re.I)
_MASONRY_PIER = re.compile(r"(BRICK|BLOCK|MASONRY|STONE)\w*\s+(?:\w+\s+){0,3}?(PIER|PILLAR|COLUMN)", re.I)
_SECTION = re.compile(r"(\d{3})\s*[xX]\s*(\d{3})(?!\s*[xX]\s*\d)")
_PIER_HEIGHT = re.compile(r"(\d+(?:\.\d+)?)\s*(M|MM)?\s*(?:HIGH|TALL)|HEIGHT\s*(?:OF\s*)?(\d+(?:\.\d+)?)\s*(M|MM)?", re.I)
_CTRS = re.compile(r"(\d{3,4})\s*(?:MM\s*)?(?:CTRS|CENTRES|CRS)", re.I)
_BEARING = re.compile(r"(\d{2,3})\s*(?:MM\s*)?(?:MIN(?:IMUM)?\s*)?BEARING|BEARING\s*(?:OF\s*|MIN(?:IMUM)?\s*)?(\d{2,3})", re.I)


def _mm(v: str, unit: str | None) -> float:
    x = float(v)
    return x * 1000 if (unit or "").upper() == "M" or (not unit and x < 20) else x


def roof_piers(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """NCC 5.5.2 on any sheet: a brick / block pier described (schedule, callout or element text) as
    carrying a roof, verandah, carport, porch or garage door opening is checked for its section
    (min 290 x 290), stated height (max 2.7 m), stated centres (max 3 m) and stated bearing (min 150);
    and those drawn (pier / column tags with such a description) for their spacing along a line."""
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    texts = [(s.tag.strip().upper(), s.text) for s in sheet.schedule] + \
        [(e.tag.strip().upper(), e.text or "") for e in sheet.elements if e.text]
    bad: dict[str, list[str]] = {}
    tags = set()
    for tag, text in texts:
        for sent in re.split(r"(?<=\.)\s+|;|\n", text or ""):
            if not (_MASONRY_PIER.search(sent) and _ROOF_LOAD.search(sent)):
                continue
            if tag:
                tags.add(tag)
            name = tag or (sent.strip()[:40] + "...")
            found = bad.setdefault(name, [])
            for m in _SECTION.finditer(sent):  # the pier's own size: next to the word pier / column
                a, b = m.groups()
                after, before = sent[m.end():m.end() + 40], sent[max(0, m.start() - 20):m.start()]
                if not (re.match(r"[^\d]*?\b(PIER|PILLAR|COLUMN)", after, re.I)
                        or re.search(r"(PIER|PILLAR|COLUMN)\W*$", before, re.I)):
                    continue
                if min(float(a), float(b)) < ROOF_PIER_MIN_MM:
                    found.append(f"{a}x{b} (min {ROOF_PIER_MIN_MM:.0f}x{ROOF_PIER_MIN_MM:.0f})")
            for v, u, v2, u2 in _PIER_HEIGHT.findall(sent):
                hmm = _mm(v or v2, u or u2)
                if hmm > ROOF_PIER_MAX_H_MM:
                    found.append(f"{hmm / 1000:.1f} m high (max {ROOF_PIER_MAX_H_MM / 1000:.1f} m)")
            for v in _CTRS.findall(sent):
                if float(v) > ROOF_PIER_MAX_CTRS_MM:
                    found.append(f"at {v} centres (max {ROOF_PIER_MAX_CTRS_MM:.0f})")
            for v, v2 in _BEARING.findall(sent):
                if float(v or v2) < ROOF_PIER_BEARING_MM:
                    found.append(f"{v or v2} bearing (min {ROOF_PIER_BEARING_MM:.0f})")
    out = [f"{title}: {name} - masonry pier carrying a roof / verandah / carport / garage door opening: "
           f"{', '.join(dict.fromkeys(f))} - NCC 5.5.2" for name, f in bad.items() if f]
    if scale and tags:
        w, h = page.rect.width, page.rect.height
        per_mm = 72 / 25.4 / scale
        pts = [pymupdf.Point(e.start.x * w, e.start.y * h) for e in sheet.elements
               if e.kind in ("pier", "column") and e.tag.strip().upper() in tags]
        worst = 0.0
        for i, p in enumerate(pts):  # nearest neighbour in line (same x or y) - the next pier along
            near = [abs(q - p) for j, q in enumerate(pts) if j != i and (abs(q.x - p.x) <= 4 or abs(q.y - p.y) <= 4)]
            if near:
                worst = max(worst, min(near) / per_mm)
        if worst > ROOF_PIER_MAX_CTRS_MM * 1.05:
            out.append(f"{title}: masonry piers carrying the roof ({', '.join(sorted(tags))}) drawn up to "
                       f"{worst / 1000:.1f} m apart - NCC 5.5.2 max {ROOF_PIER_MAX_CTRS_MM / 1000:.0f} m centres")
    return out


# ---------------------------------------------------------------------------
# NCC 2022 Housing Provisions Part 4.2 (footings and slabs) and 5.6.7 (steel lintels)

_COVER = re.compile(r"(\d{2})\s*(?:MM\s*)?(?:MIN(?:IMUM)?\s*)?COVER|COVER\s*(?:OF\s*|MIN(?:IMUM)?\s*|[:=]\s*)?(\d{2})\b", re.I)
_EXTERNAL_SLAB = re.compile(_EXTERNAL.pattern + r"|CARPORT|DECK.?LEVEL", re.I)
EXTERNAL_COVER_MM = 40  # NCC 4.2.11(5): 40 to unprotected ground and to external exposure


def external_slab_cover(sheet: MarkupSheet, title: str) -> list[str]:
    """External slabs (porch, paving, patio, carport) with less than 40 cover: NCC 4.2.11(5) needs
    40 to unprotected ground / external exposure (30 is only to a membrane-protected face)."""
    low = []
    for s in sheet.schedule:
        if not _EXTERNAL_SLAB.search(s.text) or not re.search(r"SLAB|PAVING|MESH|SL\d{2}", s.text, re.I):
            continue
        for m in _COVER.finditer(s.text):
            v = int(m.group(1) or m.group(2))
            if v < EXTERNAL_COVER_MM:
                low.append(f"{s.tag.strip()} ({v} cover)")
                break
    if not low:
        return []
    return [f"{title}: external slab(s) with less than {EXTERNAL_COVER_MM} cover ({', '.join(low)}) - NCC 2022 "
            f"Housing Provisions 4.2.11(5) needs {EXTERNAL_COVER_MM} to unprotected ground and external exposure"]


# NCC Tables 4.2.15a-c: strip footings - (min depth D, min width B, bars top and bottom, bar) by site
# class and external wall construction.
STRIP_FOOTING_TABLE = {
    "A": {"frame": (300, 300, 3, "L8"), "articulated veneer": (300, 300, 3, "L8"), "veneer": (300, 300, 3, "L8"),
          "articulated full": (300, 400, 4, "L8"), "full": (300, 400, 4, "L8")},
    "S": {"frame": (400, 300, 3, "L8"), "articulated veneer": (400, 300, 3, "L8"), "veneer": (400, 300, 3, "L8"),
          "articulated full": (400, 400, 4, "L11"), "full": (500, 400, 4, "L11")},
    "M": {"frame": (400, 300, 3, "L11"), "articulated veneer": (450, 300, 3, "L11"), "veneer": (500, 300, 3, "L12"),
          "articulated full": (600, 400, 4, "L12"), "full": (900, 400, 4, "L12")},
}
WALL_NAMES = {"frame": "clad frame", "articulated veneer": "articulated masonry veneer", "veneer": "masonry veneer",
              "articulated full": "articulated full masonry", "full": "full masonry"}
BAR_AREA = {"L8": 45.0, "L11": 90.0, "L12": 111.0, "N10": 78.0, "N12": 113.0, "N16": 201.0, "N20": 314.0}
_DIMS = re.compile(r"(\d{3,4})\s*(?:MM\s*)?(W(?:IDE)?|D(?:EEP)?)?\s*[xX]\s*(?:MIN\.?\s*)?(\d{3,4})\s*(?:MM\s*)?"
                   r"(W(?:IDE)?|D(?:EEP)?)?", re.I)
_BARS = re.compile(r"(\d+)\s*[/\-]?\s*(L8|L11|L12|N10|N12|N16|N20)\s*(?:TM)?\b", re.I)


def ncc_wall_type(external_wall_type: str, articulated: bool = False) -> str:
    """The NCC 4.2 'type of construction' for the external walls: frame, veneer or full masonry,
    articulated where the design has articulation joints."""
    t = (external_wall_type or "").upper()
    if not t.strip():
        return ""
    if re.search(r"DOUBLE\s+(?:BRICK|SKIN|LEAF)|CAVITY|FULL\s+MASONRY|SOLID\s+(?:BRICK|MASONRY)|BLOCK|"
                 r"LOAD.?BEARING\s+(?:BRICK|MASONRY)", t):
        base = "full"
    elif re.search(r"VENEER|BRICK|MASONRY|STONE", t):
        base = "veneer"
    else:
        base = "frame"
    return f"articulated {base}" if articulated and base != "frame" else base


def _site_full(site: str) -> str:
    """'M-D', 'H1', 'P' ... from the design's site class text ('' if none named)."""
    t = (site or "").upper()
    m = re.search(r"(?:CLASS(?:IFICATION)?|SITE)\s*[:\-]?\s*(A|S|M|H1|H2|E|P)(-D)?\b", t) or \
        re.search(r"^\s*(A|S|M|H1|H2|E|P)(-D)?\b", t) or re.search(r"\b(H1|H2|E|P|M)(-D)\b", t)
    return (m.group(1) + (m.group(2) or "")) if m else ""


def strip_footings_ncc(sheet: MarkupSheet, title: str, site: str, wall_type: str) -> list[str]:
    """Strip footings (SF) smaller than NCC Tables 4.2.15a-c for the site class (A / S / M) and
    the external wall construction: depth, width and bars top and bottom (bar area, so 4/L11TM
    counts for 3-L12TM)."""
    cls = _site_full(site)
    req = STRIP_FOOTING_TABLE.get(cls, {}).get(wall_type)
    if not req:
        return []
    d_min, b_min, n, bar = req
    need = n * BAR_AREA[bar]
    out = []
    for s in sheet.schedule:
        text = s.text.upper()
        if _prefix(s.tag) != "SF" or "PAD" in text:
            continue
        short = []
        m = _DIMS.search(text)
        if m:
            a, la, b, lb = int(m.group(1)), (m.group(2) or "")[:1], int(m.group(3)), (m.group(4) or "")[:1]
            width, depth = (b, a) if la == "D" or lb == "W" else (a, b)  # office writes width x depth
            if depth < d_min:
                short.append(f"{depth} deep")
            if width < b_min:
                short.append(f"{width} wide")
        bars = _BARS.search(text)
        if bars:
            area = int(bars.group(1)) * BAR_AREA[bars.group(2).upper()]
            if area < need * 0.97:
                short.append(f"{bars.group(1)}/{bars.group(2).upper()}TM")
        if short:
            out.append(f"{title}: {s.tag.strip()} ({', '.join(short)}) is under NCC 2022 Housing Provisions Table "
                       f"4.2.15{'c' if cls == 'M' else 'a/b'} for class {cls}, {WALL_NAMES[wall_type]}: min {d_min} deep "
                       f"x {b_min} wide with {n}-{bar}TM top and bottom - enlarge it or design it to AS 2870")
    return out


def site_outside_ncc(sheet: MarkupSheet, title: str, site: str) -> list[str]:
    """NCC 4.2.2: the Housing Provisions footings cover class A, S and M sites only - H1, H2, E, P
    and deep-seated (-D) sites need footings designed to AS 2870 (engineer)."""
    cls = _site_full(site)
    if not cls or cls in ("A", "S", "M"):
        return []
    if not any(_prefix(s.tag) in ("SF", "EB", "IB", "S", "P", "PF") for s in sheet.schedule) and \
            not any(e.kind in ("pier", "member") for e in sheet.elements):
        return []
    return [f"{title}: site class {cls} is outside the NCC 2022 Housing Provisions footing tables (4.2.2 - class A, "
            "S and M only) - footings and slab to be designed to AS 2870 by the engineer"]


# NCC Table 5.6.7a: flat bar lintels - max clear span (mm) by width.
FLAT_BAR_MAX_MM = {75: 700.0, 100: 900.0}
_FLAT = re.compile(r"\b(\d{2,3})\s*[xX]\s*(\d{1,2})\s*(?:MM\s*)?(?:FL|FLAT)\b", re.I)


def flat_bar_lintels(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str) -> list[str]:
    """Flat bar masonry lintels longer than NCC Table 5.6.7a allows (75x8 to 700, 100x10 to 900),
    from the lintel's own schedule line / callout and its drawn length."""
    if not scale:
        return []
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    w, h = page.rect.width, page.rect.height
    per_mm = 72 / 25.4 / scale
    long_ = {}
    for e in sheet.elements:
        if e.kind != "member" or _prefix(e.tag) != "L":
            continue
        tag = e.tag.strip().upper()
        m = _FLAT.search(f"{spec.get(tag, '')} {e.text or ''}")
        if not m:
            continue
        width, thick = int(m.group(1)), int(m.group(2))
        limit = 900.0 if width >= 100 and thick >= 10 else 700.0 if width >= 75 and thick >= 8 else 0.0
        span = abs(pymupdf.Point(e.end.x * w, e.end.y * h) - pymupdf.Point(e.start.x * w, e.start.y * h)) / per_mm
        if span > limit * 1.05:
            long_[tag] = (m.group(0).upper(), span, limit)
    return [f"{title}: {t} {fl} over about {s:.0f} mm - NCC 2022 Housing Provisions Table 5.6.7a allows flat bar "
            f"{'to ' + format(lim, '.0f') if lim else 'of 75x8 / 100x10 only'} (75x8 to 700, 100x10 to 900); use the "
            "size from the masonry lintel schedule" for t, (fl, s, lim) in sorted(long_.items())]


# ---------------------------------------------------------------------------
# AS 4773.1:2015 (masonry in small buildings) and NCC 2022 Volume Two H1D4 / H1D5 scope

def wind_rank(wind: str) -> tuple[str, int]:
    """('N', 3) from 'N3' / 'WIND CLASS C2' ...; ('', 0) if none named."""
    m = re.search(r"\b([NC])([1-6])\b", (wind or "").upper())
    return (m.group(1), int(m.group(2))) if m else ("", 0)


def masonry_material(*texts: str) -> str:
    """'concrete' for concrete block / calcium silicate masonry, 'clay' for brick, '' otherwise."""
    t = " ".join(x or "" for x in texts).upper()
    if re.search(r"\bBLOCK|CONCRETE\s+MASONRY|CALCIUM\s+SILICATE|BESSER|\bCMU\b", t):
        return "concrete"
    if re.search(r"BRICK|MASONRY|VENEER|CLAY", t):
        return "clay"
    return ""


EXPANSION_WALL_MM = 12000.0  # AS 4773.1 Cl 13.5: clay masonry walls of continuous length 12 m or more ...
EXPANSION_MAX_MM = {10: 8000.0, 15: 12000.0}  # ... joints at max 8 m (10 mm joints) / 12 m (15 mm), Table 13.3
CONTRACTION_MAX_MM = 7000.0  # Cl 13.4 / Table 13.2: external concrete / calcium silicate masonry ...
CONTRACTION_OPENING_MM = 5000.0  # ... 5 m with openings more than 900 high
MOVEMENT_CORNER_MM = 4500.0  # within 4.5 m of all corners (Cl 13.4(g), 13.5(e))


def _opening_bands(openings):
    """Elevation rows from the openings alone (vertical overlap), as (top, bottom)."""
    bands: list[list[float]] = []
    for r in sorted(openings or [], key=lambda r: r.y0):
        for b in bands:
            if min(b[1], r.y1) - max(b[0], r.y0) > 0:
                b[0], b[1] = min(b[0], r.y0), max(b[1], r.y1)
                break
        else:
            bands.append([r.y0, r.y1])
    return [tuple(b) for b in bands]


def movement_joints(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                    openings: list | None = None, geo=None, material: str = "", site: str = "") -> list[str]:
    """AS 4773.1 Cl 13.4 / 13.5 on the articulation sheet, on every site class (articulation joints,
    Cl 13.3, are only needed off class A / S): clay brick walls 12 m or longer need expansion joints
    at max 8 m centres (12 m for 15 mm joints); concrete block / calcium silicate walls need
    contraction joints at max 7 m (5 m with openings over 900 high); both within 4.5 m of the
    corners. Any drawn AJ / CJ / EJ counts. Wall lengths are read from the coursing on the
    elevations (rows found from the joints, or from the openings where none are drawn). On M / H
    sites the articulation check's tighter spacing already governs where joints are drawn."""
    if not scale or geo is None or material not in ("clay", "concrete"):
        return []
    site = site_class(sheet.classification, site)
    per_mm = 72 / 25.4 / scale
    w, h = page.rect.width, page.rect.height
    joints = _joints(sheet, w, h)
    if joints and site not in ("A", "S", ""):
        return []  # articulation_joints (6 m / 5 m) governs
    texts = " ".join([x.text for x in sheet.schedule] + [e.text or "" for e in sheet.elements])
    wide = bool(re.search(r"\b15\s*(?:MM)?\s*(?:WIDE|JOINT)", texts, re.I))
    bands = [(min(j[2] for j in row), max(j[3] for j in row)) for row in _elevation_rows(joints)]
    for top, bot in _opening_bands(openings):
        if not any(min(b, bot) - max(t, top) > 0 for t, b in bands):
            pad = (bot - top) / 2  # the wall above and below the openings, for its coursing
            bands.append((top - pad, bot + pad))
    found = []
    for top, bot in bands:
        band_open = [r for r in (openings or []) if r.y0 < bot + 3 and r.y1 > top - 3]
        for x0, x1 in _masonry_runs(geo, top, bot, 2500 * per_mm, 600 * per_mm):
            length = (x1 - x0) / per_mm
            xs = sorted(j[1] for j in joints if x0 - 2 <= j[1] <= x1 + 2 and j[2] < bot + 3 and j[3] > top - 3)
            if material == "clay":
                if length < EXPANSION_WALL_MM * 0.97:
                    continue
                cap, kind = EXPANSION_MAX_MM[15 if wide else 10], "expansion"
            else:
                tall = any(x0 <= (r.x0 + r.x1) / 2 <= x1 and r.height / per_mm > 900 for r in band_open)
                cap, kind = (CONTRACTION_OPENING_MM if tall else CONTRACTION_MAX_MM), "contraction"
                if length <= cap * 1.05:
                    continue
            gaps = [(b - a) / per_mm for a, b in zip(xs, xs[1:])]
            ends = [(xs[0] - x0) / per_mm, (x1 - xs[-1]) / per_mm] if xs else []
            if not xs:
                found.append(f"a {length / 1000:.1f} m wall with no {kind} joint drawn")
                continue
            bad = [f"{g / 1000:.1f} m apart" for g in gaps if g > cap * 1.05] + \
                [f"{e / 1000:.1f} m from a corner" for e in ends if e > MOVEMENT_CORNER_MM * 1.05]
            if bad:
                found.append(f"{length / 1000:.1f} m wall: {', '.join(bad)}")
    if not found:
        return []
    if material == "clay":
        rule = (f"AS 4773.1 Cl 13.5: clay masonry walls 12 m or longer need expansion joints at max "
                f"{EXPANSION_MAX_MM[15 if wide else 10] / 1000:.0f} m centres ({'15' if wide else '10'} mm joints) "
                "and within 4.5 m of the corners")
    else:
        rule = ("AS 4773.1 Cl 13.4: concrete / calcium silicate masonry needs contraction joints at max 7 m centres "
                "(5 m with openings over 900 high) and within 4.5 m of the corners")
    return [f"{title}: {'; '.join(found[:6])} - {rule}, on every site class (wall lengths read from the coursing "
            "on the elevations, check)"]


def building_limits(title: str, roof_pitch: str = "", storeys: int = 1, wall_height: str = "",
                    masonry: bool = False) -> list[str]:
    """AS 4773.1 Cl 1.2.2 (and NCC Vol Two H1D6(7) for structural software): roof pitch max 35
    degrees, storey height (floor to ceiling) max 3.0 m, top of roof max 8.5 m. Only for masonry."""
    if not masonry:
        return []
    out = []
    pitch = [float(v) for v in re.findall(r"(\d+(?:\.\d+)?)\s*(?:°|DEG)", roof_pitch or "", re.I)]
    if pitch and max(pitch) > 35:
        out.append(f"roof pitch {max(pitch):.0f} degrees (max 35)")
    hs = [float(v) * (1000 if u.upper() == "M" else 1) for v, u in _HEIGHT_MM.findall(wall_height or "")]
    hs = [v for v in hs if 1800 <= v <= 12000]
    if hs and max(hs) > 3000 * 1.02 and storeys <= 1:
        out.append(f"wall height {max(hs):.0f} (storey height max 3.0 m)")
    if storeys >= 3:
        out.append(f"{storeys} storeys (ground to top of roof max 8.5 m)")
    if not out:
        return []
    return [f"{title}: outside AS 4773.1 Cl 1.2.2 building limits - {'; '.join(out)} - masonry to AS 3700 "
            "(engineer to confirm)"]


def housing_provisions_scope(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                             site: str = "", storeys: int = 1, wall_height: str = "",
                             reentrant: int = 0) -> list[str]:
    """NCC 2022 Volume Two H1D4(2): the Housing Provisions footings (Section 4) only where any slab
    is not more than 18 m long or wide, has not more than one re-entrant corner, the building has
    not more than two trafficable floors and walls not more than 8 m high (excluding gables).
    (Class A / S / M only - site_outside_ncc names the others.)"""
    cls = _site_full(site)
    if cls not in ("A", "S", "M", ""):
        return []
    out = []
    if reentrant > 1:
        out.append(f"slab with {reentrant} re-entrant corners (max 1, H1D4(2)(c))")
    if scale:
        per_mm = 72 / 25.4 / scale
        w, h = page.rect.width, page.rect.height
        slabs = [e for e in sheet.elements if e.kind == "member" and _prefix(e.tag) == "S"
                 and not _EXTERNAL_SLAB.search(e.text or "")]
        spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
        slabs = [e for e in slabs if not _EXTERNAL_SLAB.search(spec.get(e.tag.strip().upper(), ""))]
        if slabs:
            xs = [v * w for e in slabs for v in (e.start.x, e.end.x)]
            ys = [v * h for e in slabs for v in (e.start.y, e.end.y)]
            big = max(max(xs) - min(xs), max(ys) - min(ys)) / per_mm
            if big > 18000 * 1.02:
                out.append(f"slab about {big / 1000:.1f} m long (max 18 m, H1D4(2)(b))")
    if storeys > 2:
        out.append(f"{storeys} storeys (max two trafficable floors, H1D4(2)(e))")
    hs = [float(v) * (1000 if u.upper() == "M" else 1) for v, u in _HEIGHT_MM.findall(wall_height or "")]
    if hs and max(hs) > 8000 * 1.02:
        out.append(f"wall height {max(hs) / 1000:.1f} m (max 8 m, H1D4(2)(e))")
    if not out:
        return []
    return [f"{title}: outside the NCC Housing Provisions footing rules - {'; '.join(out)} - footings and slab to "
            "AS 2870 by design (engineer to confirm)"]


def masonry_wind_scope(title: str, wind: str, masonry: bool, reinforced: bool = False) -> list[str]:
    """NCC Vol Two H1D5: the Housing Provisions masonry (Part 5) only to wind class N3; above that
    the masonry is to AS 4773.1 / AS 3700, and AS 4773.1 Cl 6.6 ties the roof to the footing with
    tie-down rods through unreinforced masonry."""
    kind, n = wind_rank(wind)
    if not masonry or not kind or (kind == "N" and n <= 3):
        return []
    out = [f"{title}: wind class {kind}{n} - the NCC Housing Provisions masonry (Part 5) applies to N3 and below "
           "(Vol Two H1D5): masonry to AS 4773.1 / AS 3700 (engineer to confirm)"]
    if not reinforced:
        out.append(f"{title}: wind class {kind}{n} with unreinforced masonry - AS 4773.1 Cl 6.6: the roof tied "
                   "independently to the footing with tie-down rods")
    return out


# AS 4773.1 Table 12.2: max opening (mm) for common steel lintels by load type - A masonry only up to
# 600 high, B up to 600 and a tiled roof, C up to 600 and a sheet roof, D timber floor, E masonry over 600.
LINTEL_TABLE_12_2 = {
    (90, 90, 6): (3000, 1950, 2200, 2050, 2650), (90, 90, 8): (3200, 2050, 2350, 2200, 2800),
    (100, 100, 6): (3350, 2100, 2400, 2250, 2900), (100, 100, 8): (3600, 2250, 2550, 2400, 3040),
    (150, 90, 8): (4200, 3000, 3450, 3150, 3850),
}
_ANGLE = re.compile(r"\b(\d{2,3})\s*[xX]\s*(\d{2,3})\s*[xX]\s*(\d{1,2})\s*(EA|UA)\b", re.I)
_POINT_LOAD = re.compile(r"GIRDER|STRUT|POINT\s+LOAD|CONCENTRATED|HANGING\s+BEAM", re.I)


def _table_angle(b1: int, b2: int, t: int):
    """The Table 12.2 angle for a section: itself, or the listed one with the deepest vertical leg
    not more than it and the thinnest wall not more than it (a lower bound). (section, exact?)"""
    if (b1, b2, t) in LINTEL_TABLE_12_2:
        return (b1, b2, t), True
    cands = [k for k in LINTEL_TABLE_12_2 if k[0] <= b1 and k[2] <= t]
    if not cands:
        return None, False
    top = max(k[0] for k in cands)
    return min((k for k in cands if k[0] == top), key=lambda k: (k[2], k[1])), False


def masonry_lintels_as4773(sheet: MarkupSheet, page: pymupdf.Page, scale: int | None, title: str,
                           masonry: bool = False, tiled_roof: bool = False) -> list[str]:
    """AS 4773.1 Cl 12.2 / Table 12.2 on a masonry job's wall sheet: the office angle lintels
    (100x75x8 UA, 150x100x10 UA) are not in the table - adequacy by calculation; an angle lintel
    drawn longer than the table allows for a roof load (type B tiled / C sheet - the nearest listed
    section where the size isn't in the table); and steel lintels carrying a girder truss / strutting
    beam point load (outside Table 12.2, Note 2)."""
    if not masonry:
        return []
    spec = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    w, h = page.rect.width, page.rect.height
    per_mm = (72 / 25.4 / scale) if scale else None
    long_, point = [], set()
    for e in sheet.elements:
        if e.kind != "member" or _prefix(e.tag) != "L":
            continue
        tag = e.tag.strip().upper()
        text = f"{spec.get(tag, '')} {e.text or ''}"
        m = _ANGLE.search(text)
        if not m and not _FLAT.search(text):
            continue
        if _POINT_LOAD.search(text):
            point.add(tag)
        if not m or not per_mm:
            continue
        key, exact = _table_angle(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if key is None:
            continue
        limit = LINTEL_TABLE_12_2[key][1 if tiled_roof else 2]
        span = abs(pymupdf.Point(e.end.x * w, e.end.y * h) - pymupdf.Point(e.start.x * w, e.start.y * h)) / per_mm
        if span > limit * 1.05:
            ref = "" if exact else f" (as {key[0]}x{key[1]}x{key[2]} {'EA' if key[0] == key[1] else 'UA'}, the nearest listed)"
            long_.append(f"{tag} {m.group(0).upper()} about {span:.0f} mm - max {limit}{ref}")
    out = [f"{title}: office masonry lintels 100x75x8 UA and 150x100x10 UA are not in AS 4773.1 Table 12.2 or NCC "
           "Table 5.6.7a - adequacy by calculation (engineer to confirm); 150x90x8 UA, the nearest listed, reaches "
           f"{LINTEL_TABLE_12_2[(150, 90, 8)][1 if tiled_roof else 2]} under a {'tiled' if tiled_roof else 'sheet'} roof"]
    if long_:
        out.append(f"{title}: masonry lintel(s) longer than AS 4773.1 Table 12.2 allows carrying a "
                   f"{'tiled' if tiled_roof else 'sheet'} roof (load type {'B' if tiled_roof else 'C'}): "
                   f"{'; '.join(long_)} - by calculation")
    if point:
        out.append(f"{title}: masonry lintel(s) {', '.join(sorted(point))} carry a girder truss / strutting beam point "
                   "load - outside AS 4773.1 Table 12.2 (Note 2): by calculation")
    return out


def subfloor_piers_as4773(sheet: MarkupSheet, title: str, masonry: bool = False) -> list[str]:
    """AS 4773.1 Cl 14.6 / 11.4.2: isolated brick subfloor piers are within the Standard only where
    perimeter masonry bracing walls total at least 3 m on each side of the building - a footing sheet
    with isolated brick piers (BP) under the enclosed floor but no brick base wall is flagged."""
    has_bp = any(re.match(r"BP\d", s.tag.strip().upper()) and re.search(r"BRICK|BLOCK|MASONRY", s.text, re.I)
                 for s in sheet.schedule)
    if not has_bp:
        return []
    texts = " ".join([s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements] + sheet.notes)
    if _BASE_WALL.search(texts) or any(re.match(r"EP\d", s.tag.strip().upper()) for s in sheet.schedule):
        return []
    return [f"{title}: isolated brick piers with no perimeter brick base wall - AS 4773.1 Cl 14.6 covers isolated "
            "subfloor piers only where perimeter masonry bracing walls total min 3 m on each side (panels under "
            "900 not counted, Cl 11.4.2); otherwise NCC 5.5 / by the engineer (subfloor bracing to AS 1684)"]


def parapets(sheet: MarkupSheet, title: str, wind: str) -> list[str]:
    """AS 4773.1 Cl 14.9: unreinforced parapets, chimneys and freestanding walls max 600 high and
    height / thickness max 3:1, in N1 - N3 only."""
    texts = " ".join([s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements]).upper()
    if not re.search(r"PARAPET|CHIMNEY|FREE.?STANDING\s+(?:BRICK|MASONRY|WALL)|BLADE\s+WALL", texts):
        return []
    kind, n = wind_rank(wind)
    beyond = kind == "C" or n > 3
    return [f"{title}: masonry parapet / chimney / freestanding wall shown - AS 4773.1 Cl 14.9: unreinforced, max "
            "600 high and height to thickness max 3:1, in N1 - N3 only"
            + (f"; wind class {kind}{n} is outside that - by the engineer" if beyond else " (check)")]


# AS 4773.1:2015 reinforced piers (Cl 6.7.2), N12 central reinforcement (the N16 values are never
# smaller), by square pier size (mm) and wind class, for wall heights 2.4 / 2.7 / 3.0 m (mm; None =
# not covered). Table 6.3: max pier spacing along a wall. Table 6.4: max opening width beside a pier.
PIER_HEIGHTS_MM = (2400, 2700, 3000)
TABLE_6_3 = {
    230: {"N1": (3000, 3000, 3000), "N2": (3000, 3000, 3000), "N3": (3000, 2400, 1800), "N4": (1800, 1500, 1200),
          "N5": (1500, None, None), "C1": (2400, 1800, 1200), "C2": (1500, None, None), "C3": (None, None, None)},
    290: {"N1": (3000, 3000, 3000), "N2": (3000, 3000, 3000), "N3": (3000, 3000, 3000), "N4": (3000, 2400, 1800),
          "N5": (1800, 1800, 1200), "C1": (3000, 2400, 2100), "C2": (2100, 1800, 1200), "C3": (1500, 1200, None)},
    350: {"N1": (3000, 3000, 3000), "N2": (3000, 3000, 3000), "N3": (3000, 3000, 3000), "N4": (3000, 3000, 3000),
          "N5": (2400, 1800, 1800), "C1": (3000, 3000, 2400), "C2": (3000, 2400, 1800), "C3": (1800, 1200, 1200)},
}
TABLE_6_4 = {
    230: {"N1": (5400, 5400, 5400), "N2": (5400, 4500, 3000), "N3": (3000, 2400, 1800), "N4": (1800, 1500, 1200),
          "N5": (1200, None, None), "C1": (1800, 1500, 1500), "C2": (1200, None, None), "C3": (None, None, None)},
    290: {"N1": (5400, 5400, 5400), "N2": (5400, 5400, 5400), "N3": (5400, 4200, 2400), "N4": (3000, 2400, 1800),
          "N5": (2400, 1200, 1200), "C1": (3600, 3000, 1800), "C2": (2400, 1500, 1500), "C3": (1500, 1200, None)},
    350: {"N1": (5400, 5400, 5400), "N2": (5400, 5400, 5400), "N3": (5400, 5400, 5400), "N4": (4800, 3000, 2400),
          "N5": (3000, 2400, 1500), "C1": (5400, 3600, 3000), "C2": (2400, 1800, 1800), "C3": (1800, 1800, 1200)},
}
# Table 9.2, unreinforced engaged piers in a 110 wall, pier 230 thick (A) x 350 wide (B) - the office EP1:
# max spacing without a tie-down bar (N1 / N2 only; N2 / N3 'with tie-down' is a reinforced pier).
TABLE_9_2_EP1 = {"N1": (2040, 1440, 1080), "N2": (1320, 960, 720)}
TALL_BASE_WALL_MM, BASE_WALL_MAX_MM = 2400.0, 3000.0  # office: 2400 - 3000 reinforced EPs; over 3000 engineer
EP_DEPTH_MM = 230  # EP1 350 along the wall x 230 overall: Table 6.3's 230 x 230 row governs
EP_BAR_TEXT = (", 1/N12 CENTRAL BAR IN A GROUTED POCKET, N12 STARTER FROM THE FOOTING, FIXED TO THE BEARER / "
               "WALL PLATE (AS 4773.1 CL 6.7.2, TABLE 6.3)")


def _col(height_mm: float) -> int | None:
    """The table column for a wall height: the next listed height up (no interpolation is given)."""
    for k, h in enumerate(PIER_HEIGHTS_MM):
        if height_mm <= h + 1:
            return k
    return None


def _wind_key(wind: str) -> str:
    kind, n = wind_rank(wind)
    return f"{kind}{n}" if kind else ""


def pier_table(table: dict, pier_mm: int, wind: str, height_mm: float) -> float | None:
    """A Table 6.3 / 6.4 value (mm) for a pier size, wind class and wall height, or None."""
    col, key = _col(height_mm), _wind_key(wind)
    row = table.get(pier_mm, {}).get(key)
    return None if row is None or col is None else row[col]


def engaged_pier_design(wind: str, height_mm: float, office_mm: float = 1800.0,
                        title: str = "") -> tuple[float, bool, list[str]]:
    """Engaged pier centres and reinforcement for a brick base wall (AS 4773.1): the office's max
    centres, closer where Table 6.3 (230 pier, N12) needs it for the wind class and wall height
    (heights under 2.4 m read as 2.4). A bar is needed wherever Table 9.2 doesn't cover the
    unreinforced EP1 at those centres. Returns (centres mm, bar needed, warnings)."""
    key = _wind_key(wind)
    if not key:
        return office_mm, False, []
    h = max(height_mm or 0.0, PIER_HEIGHTS_MM[0])
    col = _col(h)
    out = []
    unreinf = TABLE_9_2_EP1.get(key, (None, None, None))[col] if col is not None else None
    table = pier_table(TABLE_6_3, EP_DEPTH_MM, key, h)
    # 2400 - 3000 (office practice): 230 double brick with reinforced engaged piers, whatever the wind.
    bar = unreinf is None or unreinf < min(office_mm, table or office_mm) or h > TALL_BASE_WALL_MM
    if table is None:
        out.append(f"{title}: brick base wall about {h / 1000:.2f} m high in wind class {key} - outside AS 4773.1 "
                   f"Table 6.3 for a {EP_DEPTH_MM} engaged pier: engaged piers by the engineer (bigger piers or a "
                   "reinforced wall)")
        return office_mm, bar, out
    ctrs = min(office_mm, table)
    if ctrs < office_mm:
        out.append(f"{title}: engaged piers at max {ctrs:.0f} ctrs - AS 4773.1 Table 6.3 ({EP_DEPTH_MM} reinforced "
                   f"pier, N12, wind {key}, base wall to {h / 1000:.1f} m)")
    if bar:
        out.append(f"{title}: engaged piers reinforced with a central N12 (AS 4773.1 Cl 6.7.2, Table 6.3) - Table 9.2 "
                   f"doesn't cover unreinforced {EP_DEPTH_MM} x 350 piers at {ctrs:.0f} ctrs in wind class {key}")
    return ctrs, bar, out


_SIZE_X = re.compile(r"\d{2,4}\s*[xX]\s*\d{2,4}(?:\s*[xX]\s*\d{1,3})?")


def isolated_pier_heights(sheet: MarkupSheet, title: str) -> list[str]:
    """AS 4773.1 Cl 14.6, Figure 14.3 / 14.4: unreinforced isolated subfloor piers 230 x 230 to 1500
    (1200 over a 350 x 350 base), 2400 overall on 230 / 350 sections, 3000 with a 470 x 470 base;
    reinforced 190 x 190 with 1 N12 grouted to 3000; over 3000 outside the Standard. The brick piers'
    stated heights are checked against the tallest base wall stated on the sheet (the ground at its
    lowest)."""
    bps = [x for x in sheet.schedule if re.match(r"BP\d", x.tag.strip().upper())
           and re.search(r"BRICK|BLOCK|MASONRY|\d{3}\s*[xX]\s*\d{3}\s+PIER", x.text, re.I)]
    if not bps:
        return []
    out = []
    tallest = 0.0
    big = False
    for x in bps:
        t = re.sub(r"\d{2,4}\s*(?:MM\s*)?DIA\w*", " ", _SIZE_X.sub(" ", x.text.upper()))
        hs = [float(v) for v in re.findall(r"\b(\d{3,4})\b", t) if 300 <= float(v) <= 6000]
        if hs:
            tallest = max(tallest, max(hs))
            if max(hs) > 3000:
                out.append(f"{title}: {x.tag} brick pier {max(hs):.0f} high - over 3000 is outside AS 4773.1 "
                           "Figure 14.3 / 14.4: by the engineer")
        big |= bool(re.search(r"470|190\s*[xX]\s*190[^.]*N1[26]|REINFORCED", x.text, re.I))
    wall = base_wall_max_mm(sheet)
    if wall > 2400 and wall > tallest + 50 and not big:
        out.append(f"{title}: brick base wall up to {wall / 1000:.2f} m but the brick piers are scheduled to max "
                   f"{tallest:.0f} - bearer piers where the ground is that low need a 470 x 470 base to max 3000 "
                   "(AS 4773.1 Figure 14.3) or 190 x 190 reinforced, 1 N12, grouted (Figure 14.4)")
    return out


_DOOR = re.compile(r"(\d{4})\s*(?:MM\s*)?(?:WIDE\s+)?(?:COLORBOND\s+)?(?:ROLLER|PANEL[- ]?LIFT|TILT|SECTIONAL|GARAGE)"
                   r"\s*(?:DOOR|OPENING)|(?:ROLLER|PANEL[- ]?LIFT|SECTIONAL|GARAGE)\s+DOOR\s+(?:OPENING\s+)?(\d{4})",
                   re.I)


def _height_mm(text: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(M|MM)?\b", text or "")
    if not m:
        return 0.0
    v = float(m.group(1))
    return v * 1000 if (m.group(2) or "").upper() == "M" or v < 10 else v


def masonry_door_piers(sheet: MarkupSheet, title: str, wind: str, wall_height: str, wall_type: str) -> list[str]:
    """AS 4773.1 Cl 6.7.2 / Table 6.4 (Table 9.2 Note 2): a garage / roller door in single-leaf
    masonry has a reinforced pier each side, sized for the door width, wind class and wall height.
    Checked where the walls are full masonry or the sheet puts the garage in block / brickwork (not
    a veneer); names the smallest pier that covers the door, or the engineer."""
    texts = _sheet_texts(sheet)
    joined = " ".join(texts).upper()
    garage_masonry = any(re.search(r"GARAGE[^.]*\b(BLOCK\w*|BRICKWORK|MASONRY)|(BLOCK\w*|BRICKWORK|MASONRY)[^.]*GARAGE", x)
                         and not re.search(r"VENEER", x) for x in re.split(r"(?<=\.)\s+|\n", joined))
    if "full" not in (wall_type or "") and not garage_masonry:
        return []
    widths = sorted({int(a or b) for a, b in _DOOR.findall(joined) if 1800 <= int(a or b) <= 7000}, reverse=True)
    key = _wind_key(wind)
    if not widths or not key:
        return []
    h = max(_height_mm(wall_height), PIER_HEIGHTS_MM[0])
    out = []
    for w in widths[:1]:
        ok = [p for p in (230, 290, 350) if (pier_table(TABLE_6_4, p, key, h) or 0) >= w]
        if ok:
            out.append(f"{title}: {w} garage / roller door in masonry - reinforced piers each side, min {ok[0]} x "
                       f"{ok[0]} with a central N12 (AS 4773.1 Cl 6.7.2, Table 6.4: wind {key}, wall {h / 1000:.1f} m)"
                       + (" - check the walls are single-leaf masonry, not a veneer" if "full" not in wall_type else ""))
        else:
            out.append(f"{title}: {w} garage / roller door in masonry - wider than AS 4773.1 Table 6.4 allows beside a "
                       f"350 reinforced pier (wind {key}, wall {h / 1000:.1f} m): piers / frame by the engineer")
    return out


# Plan orientation from the sheets' own words: compass faces named with their place on the plan
# ('WIND ON THE LONG WEST / EAST FACES (PLAN TOP AND BOTTOM)'). Only the axis is read - which of the
# pair is on which side is not (Claude's word order doesn't follow the sides').
_CW = r"(NORTH|SOUTH|EAST|WEST)(?:ERN)?"
_SIDE = r"(TOP|BOTTOM|LEFT|RIGHT)"
_PAIR_SIDES = re.compile(_CW + r"\s*(?:/|AND|-)\s*" + _CW + r"\b[^()]{0,60}\(\s*PLAN\s+" + _SIDE +
                         r"\s*(?:/|AND|-)\s*" + _SIDE + r"\s*\)", re.I)
_ONE_SIDE = re.compile(_CW + r"\s+(?:WALL|FACE|END|SIDE|ELEVATION)S?\s*\(\s*PLAN\s+" + _SIDE + r"\s*\)", re.I)
_PAIR_OF = {"NORTH": "NS", "SOUTH": "NS", "EAST": "EW", "WEST": "EW"}
UP, ACROSS = "up the page", "across the page"


def compass_axes(texts) -> dict[str, str]:
    """{'NS': ..., 'EW': ...}: the page direction a span from a north wall to a south wall (east wall to
    west wall) runs, from text placing compass faces on the plan. Faces at the plan top / bottom ->
    spans between them run up the page. Contradicting evidence, or both pairs one way, gives {}."""
    seen: dict[str, set] = {}
    for t in texts:
        t = (t or "").upper()
        for a, b, sa, sb in _PAIR_SIDES.findall(t):
            if _PAIR_OF[a] == _PAIR_OF[b] and a != b and ({sa, sb} in ({"TOP", "BOTTOM"}, {"LEFT", "RIGHT"})):
                seen.setdefault(_PAIR_OF[a], set()).add(UP if sa in ("TOP", "BOTTOM") else ACROSS)
        for w, side in _ONE_SIDE.findall(t):
            seen.setdefault(_PAIR_OF[w], set()).add(UP if side in ("TOP", "BOTTOM") else ACROSS)
    out = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}
    if len(seen) != len(out):
        return {}
    if len(out) == 1:  # the other pair lies across it
        k, v = next(iter(out.items()))
        out["EW" if k == "NS" else "NS"] = ACROSS if v == UP else UP
    if out and out["NS"] == out["EW"]:
        return {}
    return out


# '... SPAN(S) NORTH WALL TO SOUTH WALL OF THE WING' - a span named by the walls it runs between.
SPAN_WALLS = re.compile(r"\b" + _CW + r"(\s+(?:WALL|SIDE|FACE)S?\b(?:\s+OF\s+THE\s+[A-Z0-9 ]{1,25}?)?\s+TO\s+"
                        r"(?:THE\s+)?)" + _CW + r"(?=\s+(?:WALL|SIDE|FACE)S?\b)", re.I)


def span_wall_phrases(text: str):
    """(match, pair, swapped text) for each 'NORTH WALL TO SOUTH WALL' / 'EAST WALL TO WEST WALL'
    phrase in text: the pair ('NS' / 'EW') it names, and the phrase with the other pair's walls."""
    out = []
    for m in SPAN_WALLS.finditer(text or ""):
        a, mid, b = m.group(1).upper(), m.group(2), m.group(3).upper()
        if _PAIR_OF[a] != _PAIR_OF[b] or a == b:
            continue
        new = ("WEST", "EAST") if _PAIR_OF[a] == "NS" else ("NORTH", "SOUTH")
        out.append((m, _PAIR_OF[a], f"{new[0]}{mid}{new[1]}"))
    return out
