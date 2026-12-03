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


def base_wall_height(sheet: MarkupSheet, title: str) -> list[str]:
    """Engaged piers carrying subfloor framing are limited to 1.2 m high (NCC 2022 Housing Provisions
    5.2.6); above that, isolated piers (min 190x190, Figure 5.5.6) or an engineered design. The office's
    engineered practice (110 brickwork to 1500, double brick to 2400) is named as the alternative.
    Heights stated on the sheet for a base wall (callouts, notes, schedule) are checked."""
    texts = [s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements if e.kind == "callout"] \
        + list(sheet.notes)
    worst = 0.0
    for t in texts:
        for sent in re.split(r"(?<=\.)\s+|\n", t or ""):
            if not _BASE_WALL.search(sent) or not re.search(r"HIGH|HEIGHT|TALL", sent, re.I):
                continue
            for v, u in _HEIGHT.findall(sent):
                mm = float(v) * (1000 if u.upper() == "M" else 1)
                if 300 <= mm <= 6000:
                    worst = max(worst, mm)
    if worst <= 1200:
        return []
    msg = (f"{title}: brick base wall up to about {worst / 1000:.2f} m high - engaged piers are limited to 1.2 m "
           "(NCC 5.2.6): use isolated piers (min 190x190, NCC Figure 5.5.6) or an engineered design")
    if worst > 2400:
        return [msg + " (over 2400 is by the engineer in any case)"]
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
        if e.kind == "member" and _prefix(e.tag) in ("AJ", "CJ"):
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
    aj_texts = [x.text for x in sheet.schedule if _prefix(x.tag) in ("AJ", "CJ")] + \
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
