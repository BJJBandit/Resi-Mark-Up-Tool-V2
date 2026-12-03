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
