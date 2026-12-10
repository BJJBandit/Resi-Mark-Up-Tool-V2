"""Snap lintels onto openings, and bearers / beams / footings onto walls, in a vector
(CAD-exported) drawing.

Claude places mark-ups by reading a page image, so a lintel can land a little off
its opening. Most architectural PDFs are CAD exports where every wall and opening
is an exact vector line. In plan, each opening is bounded by two short **jamb**
lines drawn across the wall thickness. This module finds the pair of jambs that
best matches where Claude put the lintel and moves the lintel onto them: along
the wall centreline, from jamb to jamb, plus a bearing of about one wall
thickness each side (matching the engineer's own mark-ups).

If no convincing opening is found nearby (or the drawing is a raster scan with no
vectors) the lintel is left where Claude placed it and reported, never guessed.
"""

from __future__ import annotations

from dataclasses import dataclass

import pymupdf


SKEW_MIN_DEG, SKEW_MAX_DEG = 0.3, 10.0  # walls this far off square are followed at their angle


@dataclass
class Seg:
    a: float  # position along the axis (start)
    b: float  # position along the axis (end), a <= b
    c: float  # fixed coordinate across the axis


class Geometry:
    """Axis-aligned, neutral-coloured line work of the architectural drawing, in
    displayed page coordinates (the same space the page image Claude saw uses)."""

    def __init__(self, page: pymupdf.Page) -> None:
        self.h: list[Seg] = []  # horizontal: a..b along x at y=c
        self.v: list[Seg] = []  # vertical:   a..b along y at x=c
        # Lines a little off square (a wall drawn out of square, e.g. a rear boundary wall at
        # 1.3 degrees): (p, q), for skew_walls.
        self.skew: list[tuple[pymupdf.Point, pymupdf.Point]] = []
        m = page.rotation_matrix
        for g in page.get_drawings():
            col = g.get("color")
            # Architectural line work is grey/black; skip coloured mark-up lines.
            if col and max(col) - min(col) > 0.15:
                continue
            for it in g["items"]:
                if it[0] == "l":
                    self._add(it[1] * m, it[2] * m)
                elif it[0] == "re":
                    r = it[1] * m
                    for p, q in ((r.tl, r.tr), (r.bl, r.br), (r.tl, r.bl), (r.tr, r.br)):
                        self._add(p, q)

    def _add(self, p: pymupdf.Point, q: pymupdf.Point) -> None:
        if abs(p.y - q.y) < 0.3 and abs(p.x - q.x) > 0.3:
            self.h.append(Seg(min(p.x, q.x), max(p.x, q.x), (p.y + q.y) / 2))
        elif abs(p.x - q.x) < 0.3 and abs(p.y - q.y) > 0.3:
            self.v.append(Seg(min(p.y, q.y), max(p.y, q.y), (p.x + q.x) / 2))
        elif abs(q - p) >= 15:
            ang = abs(math.degrees(math.atan2(q.y - p.y, q.x - p.x))) % 90
            if SKEW_MIN_DEG <= min(ang, 90 - ang) <= SKEW_MAX_DEG:
                self.skew.append((pymupdf.Point(p), pymupdf.Point(q)))

    @property
    def usable(self) -> bool:
        return len(self.h) + len(self.v) > 200  # a raster scan has (almost) none

    _walls: tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]] | None = None

    @property
    def walls(self) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        """Wall centreline pieces (c, lo, hi, thickness) for horizontal and vertical
        walls: pairs of parallel face lines 1.5-12 pt apart that run alongside each
        other for at least 8 pt."""
        if self._walls is None:
            self._walls = (_wall_pieces(self.h), _wall_pieces(self.v))
        return self._walls


def _wall_pieces(segs: list[Seg], min_len: float = 8.0) -> list[tuple[float, float, float, float]]:
    long = sorted((s for s in segs if s.b - s.a >= min_len), key=lambda s: s.c)
    out = []
    for i, s1 in enumerate(long):
        for s2 in long[i + 1:]:
            t = s2.c - s1.c
            if t > 12:
                break
            if t < 1.5:
                continue
            lo, hi = max(s1.a, s2.a), min(s1.b, s2.b)
            if hi - lo >= min_len:
                out.append(((s1.c + s2.c) / 2, lo, hi, t))
    return out


def _coverage(pieces: list[tuple[float, float, float, float]], a0: float, a1: float) -> float:
    """Length of [a0, a1] covered by the union of the pieces (gaps <= 3 pt bridged,
    so a wall interrupted by a jamb or junction still counts as one wall)."""
    ivs = sorted((max(lo, a0), min(hi, a1)) for _, lo, hi, _ in pieces if min(hi, a1) > max(lo, a0))
    total, cur = 0.0, None
    for lo, hi in ivs:
        if cur is None or lo > cur[1] + 3:
            if cur:
                total += cur[1] - cur[0]
            cur = [lo, hi]
        else:
            cur[1] = max(cur[1], hi)
    if cur:
        total += cur[1] - cur[0]
    return total


def snap_to_wall(geo: Geometry, p: pymupdf.Point, q: pymupdf.Point) -> tuple[pymupdf.Point, pymupdf.Point] | None:
    """Move a bearer / beam / footing onto the wall it runs along, if there is one.

    Only snaps when a wall centreline within reach covers at least half the member's
    length; bearers spanning mid-room (no wall under them) return None and stay put.
    Each end then snaps to a crossing wall's centreline if one is close."""
    horizontal = abs(q.x - p.x) >= abs(q.y - p.y)
    if horizontal:
        a0, a1 = sorted((p.x, q.x))
        c0 = (p.y + q.y) / 2
    else:
        a0, a1 = sorted((p.y, q.y))
        c0 = (p.x + q.x) / 2
    span = a1 - a0
    if span < 8:
        return None
    along, across = (geo.walls[0], geo.walls[1]) if horizontal else (geo.walls[1], geo.walls[0])

    across_tol = 8.0
    near = [w for w in along if abs(w[0] - c0) <= across_tol and w[2] > a0 and w[1] < a1]
    if not near:
        return None
    best = None
    for c in sorted({round(w[0] * 2) / 2 for w in near}):
        group = [w for w in near if abs(w[0] - c) <= 1.0]
        cover = _coverage(group, a0, a1) / span
        centre = sum(w[0] for w in group) / len(group)
        score = cover - 0.02 * abs(centre - c0)
        if best is None or score > best[0]:
            best = (score, cover, centre)
    if best is None or best[1] < 0.5:
        return None
    c = best[2]

    # Ends: snap to the centreline of a crossing wall, if one is close.
    end_tol = min(12.0, max(6.0, 0.3 * span))

    def snap_end(v: float) -> float:
        # At an L-corner the crossing wall's centreline stops at our wall's inner face,
        # so allow a wall thickness of slack when checking that it reaches our wall.
        cands = [w[0] for w in across if w[1] - w[3] - 1 <= c <= w[2] + w[3] + 1 and abs(w[0] - v) <= end_tol]
        return min(cands, key=lambda x: abs(x - v)) if cands else v

    s, e = snap_end(a0), snap_end(a1)
    if e - s < 0.5 * span:  # ends collapsed onto the same wall: keep Claude's
        s, e = a0, a1
    if horizontal:
        return pymupdf.Point(s, c), pymupdf.Point(e, c)
    return pymupdf.Point(c, s), pymupdf.Point(c, e)


def snap_span(geo: Geometry, p: pymupdf.Point, q: pymupdf.Point) -> tuple[pymupdf.Point, pymupdf.Point] | None:
    """Return the snapped lintel end points (displayed page coords), or None."""
    horizontal = abs(q.x - p.x) >= abs(q.y - p.y)
    if horizontal:
        a0, a1 = sorted((p.x, q.x))
        c0 = (p.y + q.y) / 2
        jambs_src = geo.v  # jambs of a horizontal wall are vertical
    else:
        a0, a1 = sorted((p.y, q.y))
        c0 = (p.x + q.x) / 2
        jambs_src = geo.h
    span = a1 - a0
    if span < 3:
        return None

    across_tol = max(14.0, 0.25 * span)  # how far off the wall Claude may be
    along_tol = max(12.0, 0.35 * span)   # how far off each end may be

    # Jambs: short lines across the wall, near the lintel's line and span.
    jambs = [
        s for s in jambs_src
        if 1.0 <= s.b - s.a <= 22.0
        and a0 - along_tol <= s.c <= a1 + along_tol
        and s.a - across_tol <= c0 <= s.b + across_tol
    ]
    if len(jambs) < 2:
        return None
    faces = geo.h if horizontal else geo.v

    def is_jamb(j: Seg, outward: int) -> bool:
        """A real opening jamb has both wall faces running away from it on the
        outside of the opening (tiles, joinery and dimension ticks don't)."""
        for end in (j.a, j.b):
            if not any(
                abs(f.c - end) <= 0.8
                and (f.a <= j.c - 2 and f.b >= j.c - 0.8 if outward < 0 else f.a <= j.c + 0.8 and f.b >= j.c + 2)
                for f in faces
            ):
                return False
        return True

    lefts = [j for j in jambs if is_jamb(j, -1)]
    rights = [j for j in jambs if is_jamb(j, +1)]

    cands: list[tuple[float, float, float, float, float]] = []
    for left in lefts:
        for right in rights:
            if right.c <= left.c:
                continue
            width = right.c - left.c
            if width < 0.5 * span or width > 1.6 * span:
                continue
            # Both jambs must cross the same wall (their extents overlap).
            lo, hi = max(left.a, right.a), min(left.b, right.b)
            if hi - lo < 0.5 * min(left.b - left.a, right.b - right.a):
                continue
            e_left, e_right = abs(left.c - a0), abs(right.c - a1)
            if e_left > along_tol or e_right > along_tol:
                continue
            centre = (lo + hi) / 2
            e_across = abs(centre - c0)
            if e_across > across_tol:
                continue
            score = e_left + e_right + 0.5 * e_across
            cands.append((score, left.c, right.c, lo, hi))
    if not cands:
        return None
    cands.sort()
    best = cands[0]
    # Ambiguous: a clearly different opening fits about as well -> don't guess.
    for other in cands[1:]:
        different = abs(other[1] - best[1]) > 3 or abs(other[2] - best[2]) > 3
        if different and other[0] <= best[0] * 1.25 + 2:
            return None
        if different:
            break

    _, x_left, x_right, lo, hi = best
    centre = (lo + hi) / 2
    bearing = min(hi - lo, 0.1 * (x_right - x_left))  # ~ one wall thickness
    s, e = x_left - bearing, x_right + bearing
    if horizontal:
        return pymupdf.Point(s, centre), pymupdf.Point(e, centre)
    return pymupdf.Point(centre, s), pymupdf.Point(centre, e)


FOOTING_TAGS = {"EB", "SF", "IB"}  # drawn on the wall centreline
BEAM_TAGS = {"B", "VB", "RB", "LD"}  # bearers / beams / ledgers
SIDE_OFFSET = 3.0  # pt: a bearer beside a footing line is drawn this far off it


def snap_members(
    geo: Geometry,
    members: list[tuple[str, pymupdf.Point, pymupdf.Point]],
    supports: list[pymupdf.Point] = [],
):
    """Snap a sheet's footings, bearers and beams together.

    members: (tag prefix, p, q); supports: the sheet's pier / column points as Claude
    placed them. Returns a list of (p, q) or None per member.
    - Footings go on the wall centreline (if on a wall).
    - A bearer / beam on a wall goes on its centreline, or SIDE_OFFSET beside a footing
      line already there (the engineer's house style, so both lines show).
    - A bearer / beam not on a wall but running along a footing line goes SIDE_OFFSET
      beside that footing, on the side Claude placed it.
    - Otherwise, a bearer running over a row of piers / columns (2+ within reach) goes
      onto the line through them (averaged with the bearer's own position, since all are
      estimates of the same line); the piers are then snapped back onto the bearer."""
    out: list = [None] * len(members)
    footings: list[tuple[bool, float, float, float]] = []  # horizontal?, c, lo, hi
    order = sorted(range(len(members)), key=lambda i: members[i][0] not in FOOTING_TAGS)

    def line(p: pymupdf.Point, q: pymupdf.Point) -> tuple[bool, float, float, float]:
        h = abs(q.x - p.x) >= abs(q.y - p.y)
        lo, hi = sorted((p.x, q.x) if h else (p.y, q.y))
        return h, ((p.y + q.y) / 2 if h else (p.x + q.x) / 2), lo, hi

    def at(h: bool, c: float, lo: float, hi: float) -> tuple[pymupdf.Point, pymupdf.Point]:
        return (pymupdf.Point(lo, c), pymupdf.Point(hi, c)) if h else (pymupdf.Point(c, lo), pymupdf.Point(c, hi))

    for i in order:
        tag, p, q = members[i]
        r = snap_to_wall(geo, p, q)
        h0, c0, lo0, hi0 = line(p, q)
        if tag in FOOTING_TAGS:
            out[i] = r
            footings.append(line(*r) if r else (h0, c0, lo0, hi0))
            continue

        def footing_near(c: float, lo: float, hi: float, tol: float):
            near = [(abs(fc - c), fc) for fh, fc, flo, fhi in footings
                    if fh == h0 and abs(fc - c) <= tol and min(fhi, hi) - max(flo, lo) > 0.5 * (hi - lo)]
            return min(near)[1] if near else None

        if r is not None:
            h, c, lo, hi = line(*r)
            fc = footing_near(c, lo, hi, 3.0)
            if fc is not None:  # a footing already on this wall: draw the bearer beside it
                c = fc + (SIDE_OFFSET if c0 >= fc else -SIDE_OFFSET)
            out[i] = at(h, c, lo, hi)
            continue
        # Not on a wall: beside a footing line it runs along ...
        fc = footing_near(c0, lo0, hi0, 8.0)
        if fc is not None:
            out[i] = at(h0, fc + (SIDE_OFFSET if c0 >= fc else -SIDE_OFFSET), lo0, hi0)
            continue
        # ... or onto the row of piers / columns it sits on.
        row = sorted((s.y if h0 else s.x) for s in supports
                     if lo0 - 3 <= (s.x if h0 else s.y) <= hi0 + 3 and abs((s.y if h0 else s.x) - c0) <= 6)
        if len(row) >= 2:
            # Piers and bearer are all Claude's estimates of the same line: average them.
            out[i] = at(h0, (sum(row) + c0) / (len(row) + 1), lo0, hi0)
    return out


# ---------------------------------------------------------------------------
# Bracing walls
# ---------------------------------------------------------------------------

import math  # noqa: E402
import re  # noqa: E402

STANDARD_SCALES = {20, 25, 50, 75, 100, 125, 150, 200, 250, 500}


PAPER_LONG_MM = {"A0": 1189, "A1": 841, "A2": 594, "A3": 420, "A4": 297}
_SCALE_RX = re.compile(r"\b1\s*:\s*(\d{2,4})\b(?:\s*(?:@|AT)\s*(A[0-4])\b)?", re.I)


def scale_for_page(text: str, page: pymupdf.Page) -> list[int]:
    """Scales printed in text ('1:100', '1:100 @ A1'), each as it applies to THIS page: a scale
    stated for other paper is converted (1:100 @ A1 printed on A3 is 1:200 on the page)."""
    long_mm = max(page.rect.width, page.rect.height) * 25.4 / 72
    out = []
    for m in _SCALE_RX.finditer(text or ""):
        base = int(m.group(1))
        if base not in STANDARD_SCALES:
            continue
        paper = PAPER_LONG_MM.get((m.group(2) or "").upper())
        if paper and abs(paper / long_mm - 1) > 0.1:
            base = int(round(base * paper / long_mm))
        out.append(base)
    return out


_NOT_A_SCALE = re.compile(r"FALL|GRADE|GRADIENT|SLOPE|BATTER|RAMP|PITCH|STORMWATER|DISCHARGE|PIPE|DRAIN|"
                          r"SHOWER|WASTE|MIN\.?\b|MAX\.?\b|MINIMUM|MAXIMUM", re.I)
_VIEW = re.compile(r"\bSCALE\b|PLAN|ELEVATION|SECTION|DETAIL|LAYOUT|SETOUT|SET\s*OUT", re.I)
_AS_INDICATED = re.compile(r"AS\s+(?:INDICATED|SHOWN|NOTED)|\bNTS\b|N\.T\.S|VARIES", re.I)


def _text_lines(page: pymupdf.Page) -> list[tuple[str, pymupdf.Rect]]:
    out = []
    for b in page.get_text("dict").get("blocks", []):
        for ln in b.get("lines", []):
            t = " ".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if t:
                out.append((t, pymupdf.Rect(ln["bbox"])))
    return out


def title_block_scale(page: pymupdf.Page) -> tuple[int | None, str]:
    """The scale in the page's title block: a 'SCALE' label (not 'DO NOT SCALE') and the value beside
    or under it ('1 : 100', '1:100 @ A3'). Returns (scale, '') or (None, 'as indicated' / '')."""
    lines = _text_lines(page)
    for t, r in lines:
        if not re.search(r"\bSCALE\b", t, re.I) or re.search(r"NOT\s+(?:TO\s+)?SCALE|SCALED|SCALES\b", t, re.I):
            continue
        near = [t] + [t2 for t2, r2 in lines if (abs(r2.y0 - r.y0) <= 8 and 0 < r2.x0 - r.x0 <= 220)
                      or (0 < r2.y0 - r.y1 <= 30 and r2.x0 < r.x1 + 120 and r2.x1 > r.x0 - 20)]
        text = " ".join(near)
        found = scale_for_page(text, page)
        if found:
            return found[0], ""
        if _AS_INDICATED.search(text):
            return None, "as indicated"
    return None, ""


def drawing_label_scales(page: pymupdf.Page) -> list[int]:
    """Scales under / beside the drawings on the page ('GROUND FLOOR PLAN 1:100', a lone '1 : 100'),
    not falls, grades or slopes ('1:80 fall to waste', 'MAX. 1:4', '1:100 ... stormwater')."""
    out = []
    for t, _ in _text_lines(page):
        if not _SCALE_RX.search(t) or _NOT_A_SCALE.search(t):
            continue
        lone = re.fullmatch(r"\s*(?:SCALE\s*:?)?\s*1\s*:\s*\d{2,4}(?:\s*(?:@|AT)\s*A[0-4])?\s*", t, re.I)
        if lone or _VIEW.search(t):
            out += scale_for_page(t, page)
    return out


def dimension_scale(page: pymupdf.Page) -> int | None:
    """The scale the dimension strings give: each dimension figure (300-30000 mm) against the
    dimension line it sits on (parallel, just beside it, spanning it). The standard scale most of
    them agree on (at least 3, within 8 %)."""
    m = page.rotation_matrix
    segs = []
    for g in page.get_drawings():
        for it in g["items"]:
            if it[0] == "l":
                p, q = it[1] * m, it[2] * m
                if abs(q - p) > 10:
                    segs.append((p, q))
    votes: dict[int, int] = {}
    for w in page.get_text("words"):
        if not re.fullmatch(r"\d{3,5}", w[4]):
            continue
        val = int(w[4])
        if not 900 <= val <= 30000:  # short dimensions (eaves, offsets) sit on leaders - unreliable
            continue
        r = pymupdf.Rect(w[:4]) * m
        horiz = r.width >= r.height
        c = pymupdf.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
        best = None
        for p, q in segs:
            if horiz != (abs(q.x - p.x) >= abs(q.y - p.y)):
                continue
            lo, hi = sorted((p.x, q.x) if horiz else (p.y, q.y))
            along, across = (c.x, (p.y + q.y) / 2 - c.y) if horiz else (c.y, (p.x + q.x) / 2 - c.x)
            if lo + 2 < along < hi - 2 and abs(across) <= 8:
                L = hi - lo
                if best is None or abs(across) < best[0]:
                    best = (abs(across), L)
        if best:
            est = val / (best[1] * 25.4 / 72)
            sc = min(STANDARD_SCALES, key=lambda s_: abs(math.log(est / s_)))
            if abs(est / sc - 1) <= 0.08:
                votes[sc] = votes.get(sc, 0) + 1
    if not votes:
        return None
    sc, n = max(votes.items(), key=lambda kv: kv[1])
    return sc if n >= 4 and n >= 0.6 * sum(votes.values()) else None


def drawing_scale(page: pymupdf.Page, geo: Geometry | None = None) -> tuple[int | None, str]:
    """Plan scale on this page, in this order: the page's title block; the drawing scale labels on
    the page (when the title block says 'as indicated' or gives none); Claude's reading of the sheet
    (page.parent.scale_hints - CAD text is often line work the app can't read, title block
    included); the title blocks of the other sheets; drawing labels elsewhere in the set; the
    drawing's own dimension strings; and last the wall thickness (internal 90 mm studs). A scale is
    checked against the dimensions where they give one. Returns (scale, how) or (None, reason)."""
    dims = None
    got: tuple[int | None, str] = (None, "")

    def checked(sc: int, how: str) -> tuple[int, str]:
        nonlocal dims
        if dims is None:
            try:
                dims = dimension_scale(page) or 0
            except Exception:
                dims = 0
        if dims and dims != sc:
            return sc, f"{how}; the dimensions suggest 1:{dims} - check"
        return sc, how

    hint = (getattr(page.parent, "scale_hints", None) or {}).get(page.number) or ""
    hinted = scale_for_page(hint, page)
    with_paper = lambda t: any(m.group(2) for m in _SCALE_RX.finditer(t or ""))  # noqa: E731
    # Claude's reading that names the paper ('1:100 @ A1' - an A1 sheet printed on A3) beats a plain
    # '1:100' read from the sheet's text, which can't say what paper it means.
    if hinted and with_paper(hint):
        return checked(hinted[0], f"read from the sheet ({hint})")
    tb, why = title_block_scale(page)
    if tb:
        return checked(tb, "title block")
    labels = drawing_label_scales(page)
    if labels:
        return checked(max(set(labels), key=labels.count),
                       "drawing scale on the sheet" + (" (title block: as indicated)" if why else ""))
    if hinted:
        return checked(hinted[0], f"read from the sheet ({hint})")
    if why == "as indicated":  # this sheet's drawings carry their own scales: its dimensions next
        try:
            dims = dimension_scale(page)
        except Exception:
            dims = None
        if dims:
            return dims, "from the drawing dimensions (title block: as indicated)"
    others = []
    for pg in page.parent:
        if pg.number != page.number:
            try:
                sc, _ = title_block_scale(pg)
            except Exception:
                sc = None
            if sc:
                others.append(sc)
    if others:
        return checked(max(set(others), key=others.count), "title block of another sheet in the set")
    others = [x for pg in page.parent if pg.number != page.number for x in drawing_label_scales(pg)]
    if others:
        return checked(max(set(others), key=others.count), "drawing scale elsewhere in the set")
    try:
        dims = dimension_scale(page)
    except Exception:
        dims = None
    if dims:
        return dims, "from the drawing dimensions"
    if geo is not None:
        # The internal stud walls (about 90 mm) are the thinnest walls with a real share of the plan;
        # external walls (cladding / veneer) and existing brick walls are thicker. Measured by wall
        # LENGTH - counting pieces let the external walls win and read a 1:100 plan as 1:50 (McRobies).
        by_t: dict[float, float] = {}
        for w in geo.walls[0] + geo.walls[1]:
            if 1.5 <= w[3] <= 8:
                t = round(w[3] * 5) / 5  # 0.2 pt bins
                by_t[t] = by_t.get(t, 0.0) + (w[2] - w[1])
        total = sum(by_t.values())
        if total > 0:
            main = [t for t, L in by_t.items() if L >= 0.12 * total]
            t = min(main) if main else max(by_t, key=by_t.get)
            est = 90 / (t * 25.4 / 72)  # 90 mm stud wall drawn t pt thick
            best = min((50, 100, 200), key=lambda s_: abs(math.log(est / s_)))
            if abs(math.log(est / best)) < 0.3:
                return best, "inferred from wall thickness"
    return None, "scale not found"


def mm_to_pt(mm: float, scale: int) -> float:
    return mm / scale * 72 / 25.4


def bracing_length_mm(tag: str) -> float | None:
    """'h(b) - 900' -> 900; 'd - 2400' -> 2400."""
    m = re.search(r"(\d{3,4})\s*$", (tag or "").strip())
    return float(m.group(1)) if m else None


def _find_wall(geo: Geometry, horizontal: bool, a0: float, a1: float, c0: float, across_tol: float = 8.0,
               min_cover: float = 0.5):
    """(centre, thickness) of the wall running along [a0, a1] near c0, or None."""
    along = geo.walls[0] if horizontal else geo.walls[1]
    near = [w for w in along if abs(w[0] - c0) <= across_tol and w[2] > a0 and w[1] < a1]
    best = None
    for c in sorted({round(w[0] * 2) / 2 for w in near}):
        group = [w for w in near if abs(w[0] - c) <= 1.0]
        cover = _coverage(group, a0, a1) / max(a1 - a0, 1e-6)
        centre = sum(w[0] for w in group) / len(group)
        thick = sum(w[3] for w in group) / len(group)
        score = cover - 0.02 * abs(centre - c0)
        if best is None or score > best[0]:
            best = (score, cover, centre, thick)
    if best is None or best[1] < min_cover:
        return None
    return best[2], best[3]


def _run(geo: Geometry, horizontal: bool, c: float, at: float) -> tuple[float, float] | None:
    """Extent of the continuous wall (gaps <= 3 pt bridged) on centreline c through 'at'."""
    along = geo.walls[0] if horizontal else geo.walls[1]
    ivs = sorted((lo, hi) for wc, lo, hi, _ in along if abs(wc - c) <= 1.0)
    merged: list[list[float]] = []
    for lo, hi in ivs:
        if merged and lo <= merged[-1][1] + 3:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    if not merged:
        return None
    best = min(merged, key=lambda iv: 0 if iv[0] <= at <= iv[1] else min(abs(at - iv[0]), abs(at - iv[1])))
    return best[0], best[1]


def _solid(geo: Geometry, horizontal: bool, c: float, thick: float, lo: float, hi: float,
           glazing: bool = False) -> list[tuple[float, float]]:
    """Stretches of [lo, hi] that are solid wall: both faces drawn and no window
    glazing line between them (doors show as gaps in the faces). With glazing=True a
    cavity line drawn along the wall is dropped on its own, keeping the short glazing
    lines of a window beside it (else such a window reads as solid wall)."""
    faces = geo.h if horizontal else geo.v
    f1 = [s for s in faces if abs(s.c - (c - thick / 2)) <= 0.8 and s.b > lo and s.a < hi]
    f2 = [s for s in faces if abs(s.c - (c + thick / 2)) <= 0.8 and s.b > lo and s.a < hi]
    mid = [s for s in faces if c - thick / 2 + 0.4 < s.c < c + thick / 2 - 0.4 and s.b > lo and s.a < hi]
    cov = lambda segs, x: any(s.a - 0.3 <= x <= s.b + 0.3 for s in segs)  # noqa: E731
    step = 0.5
    xs = [lo + i * step for i in range(int((hi - lo) / step) + 1)]
    # Cavity / framing lines drawn along the whole wall are construction, not windows.
    if glazing:
        groups: dict[float, list] = {}
        for s in mid:
            key = next((k for k in groups if abs(k - s.c) <= 0.15), s.c)
            groups.setdefault(key, []).append(s)
        mid = [s for g in groups.values() if sum(cov(g, x) for x in xs) <= 0.5 * len(xs) for s in g]
    elif mid and sum(cov(mid, x) for x in xs) > 0.7 * len(xs):
        mid = []
    out: list[tuple[float, float]] = []
    start = None
    for x in xs:
        ok = cov(f1, x) and cov(f2, x) and not cov(mid, x)
        if ok and start is None:
            start = x
        if not ok and start is not None:
            out.append((start, x - step))
            start = None
    if start is not None:
        out.append((start, xs[-1]))
    return out


def snap_bracing(geo: Geometry, p: pymupdf.Point, q: pymupdf.Point, length_pt: float | None, inside=None):
    """Place a bracing panel on its wall, house style: SIDE_OFFSET beside the wall
    centreline, at its scaled length, and slid along the wall off any window or door. On an
    external wall it goes on the inside face (the bracing is the inside lining / framing face) -
    `inside(point)` tells the building from the outside; on an internal wall it stays on the side
    Claude drew it. Returns (p, q, note) or None if no wall is found."""
    horizontal = abs(q.x - p.x) >= abs(q.y - p.y)
    a0, a1 = sorted((p.x, q.x) if horizontal else (p.y, q.y))
    c0 = (p.y + q.y) / 2 if horizontal else (p.x + q.x) / 2
    drawn = a1 - a0
    if drawn < 3:
        return None
    # Look for the wall along a slightly longer stretch: panels are short.
    pad = max(0.0, (25 - drawn) / 2)
    # Panels are drawn ~3 pt off the centreline, so allow for that plus Claude's error.
    wall = _find_wall(geo, horizontal, a0 - pad, a1 + pad, c0, across_tol=12.0)
    length = length_pt if length_pt and 0.4 <= length_pt / drawn <= 2.5 else drawn
    if wall is None:
        # Drawn across a doorway (e.g. a cavity slider's opening): look along the same wall
        # line either side and slide it onto the solid wall beside the opening.
        reach = max(30.0, 2.0 * length)
        wall = _find_wall(geo, horizontal, a0 - reach, a1 + reach, c0, across_tol=12.0, min_cover=0.3)
        if wall is None:
            return None
    c, thick = wall
    mid = (a0 + a1) / 2
    note = ""
    run = _run(geo, horizontal, c, mid)
    if run:
        all_solid = _solid(geo, horizontal, c, thick, *run)
        if sum(e - s for s, e in all_solid) < 0.4 * (run[1] - run[0]):
            # The wall's line work can't be read reliably (e.g. thick masonry with
            # several face lines): keep the panel where Claude placed it along the wall.
            all_solid = [(-1e9, 1e9)]
        # A panel may fill a short wall return that is a touch shorter than it.
        solid = [iv for iv in all_solid if iv[1] - iv[0] >= 0.9 * length - 0.5]
        here = sum(max(0.0, min(e, mid + length / 2) - max(s, mid - length / 2)) for s, e in all_solid)
        if here >= 0.75 * length:  # already (essentially) on solid wall: don't move it
            solid = [(mid - length / 2, mid + length / 2)]
        best = None
        for s, e in solid:
            if e - s < length:  # shorter than the panel: centre it on the stretch
                centre = (s + e) / 2
            else:
                centre = min(max(mid, s + length / 2), e - length / 2)
            if best is None or abs(centre - mid) < abs(best - mid):
                best = centre
        if best is None:
            note = "no stretch of solid wall long enough here"
        elif abs(best - mid) > max(30.0, 2.0 * length):
            note = "nearest solid wall is too far along to move it"
        else:
            if abs(best - mid) > 1.0:
                note = "moved along the wall, off an opening"
            mid = best
    side = SIDE_OFFSET if c0 >= c else -SIDE_OFFSET
    if inside is not None:
        def at(off):
            return pymupdf.Point(mid, c + off) if horizontal else pymupdf.Point(c + off, mid)

        # Probed a little way out each side: a brick veneer's outer leaf and cavity still read as
        # building beside the frame line, so a single probe close in can't tell the outside.
        def open_side(sign):
            return any(not inside(at(sign * (thick / 2 + k))) for k in (6.0, 10.0, 14.0, 18.0))

        plus_out, minus_out = open_side(1), open_side(-1)
        if plus_out != minus_out:  # an external wall: the inside face
            side = -SIDE_OFFSET if plus_out else SIDE_OFFSET
    cc = c + side
    s, e = mid - length / 2, mid + length / 2
    if horizontal:
        return pymupdf.Point(s, cc), pymupdf.Point(e, cc), note
    return pymupdf.Point(cc, s), pymupdf.Point(cc, e), note


# ---------------------------------------------------------------------------
# Joists and rafters: ends onto their supports
# ---------------------------------------------------------------------------


def is_decking(geo: Geometry, horizontal: bool, c: float, lo: float, hi: float) -> bool:
    segs = geo.h if horizontal else geo.v
    same = [g for g in segs if abs(g.c - c) <= 20 and abs(g.a - lo) <= 6 and abs(g.b - hi) <= 6]
    return len({round(g.c, 1) for g in same}) >= 7


def _wall_runs(geo: Geometry, horizontal: bool, min_len: float = 20.0) -> list[tuple[float, float, float, float]]:
    """Continuous walls (c, lo, hi, thickness): wall pieces on the same centreline
    joined across gaps <= 3 pt (jambs, junctions), keeping those >= min_len long."""
    key = ("runs", horizontal, min_len)
    cache = geo.__dict__.setdefault("_cache", {})
    if key in cache:
        return cache[key]
    pieces = sorted(geo.walls[0] if horizontal else geo.walls[1], key=lambda w: (round(w[0]), w[1]))
    runs: list[list[float]] = []  # c, lo, hi, t, n
    for c, lo, hi, t in pieces:
        for r in runs:
            if abs(r[0] - c) <= 1.0 and lo <= r[2] + 3 and hi >= r[1] - 3:
                r[1], r[2] = min(r[1], lo), max(r[2], hi)
                r[3] = (r[3] * r[4] + t) / (r[4] + 1)
                r[4] += 1
                break
        else:
            runs.append([c, lo, hi, t, 1])
    long = [(r[0], r[1], r[2], r[3]) for r in runs if r[2] - r[1] >= min_len]

    def overlap(a, b) -> float:
        return max(0.0, min(a[2], b[2]) - max(a[1], b[1])) / max(1e-6, min(a[2] - a[1], b[2] - b[1]))

    # Decking and stair treads are many identical parallel lines whose pairs look like
    # walls. A masonry / veneer wall has at most ~5 face lines, so count the actual
    # lines of the same extent in a 40 pt band: 7 or more is decking, not a wall.
    out = [w for w in long if not is_decking(geo, horizontal, w[0], w[1], w[2])]
    cache[key] = out
    return out

SPAN_TAGS = {"J", "R", "T"}  # joists, rafters, trusses (span arrows and representative members)

Support = tuple[bool, float, float, float]  # horizontal?, centre c, lo, hi along the support


def snap_span_ends(
    geo: Geometry, p: pymupdf.Point, q: pymupdf.Point, supports: list[Support] = []
) -> tuple[pymupdf.Point, pymupdf.Point, int] | None:
    """Move each end of a joist / rafter line onto the support it bears on: the
    nearest wall centreline, or bearer / beam / ledger on this sheet, that crosses
    the line within reach of that end. The line keeps its position across the
    room (a representative joist can sit anywhere along its supports). An end with
    no support nearby stays put. Returns (p, q, ends moved) or None."""
    horizontal = abs(q.x - p.x) >= abs(q.y - p.y)
    a0, a1 = (p.x, q.x) if horizontal else (p.y, q.y)
    pos = (p.y + q.y) / 2 if horizontal else (p.x + q.x) / 2
    span = abs(a1 - a0)
    if span < 8:
        return None
    end_tol = min(12.0, max(6.0, 0.15 * span))
    # Supports cross the line: real walls (continuous runs >= 20 pt, so joinery,
    # shelving and benchtops don't count) and members on this sheet, perpendicular to it.
    cands = [(c, lo - t - 1, hi + t + 1) for c, lo, hi, t in _wall_runs(geo, not horizontal)]
    cands += [(c, lo - 1, hi + 1) for h, c, lo, hi in supports if h != horizontal]
    cands = [(c, lo, hi) for c, lo, hi in cands if lo <= pos <= hi]

    def snap(v: float, other: float) -> float:
        near = [c for c, _, _ in cands if abs(c - v) <= end_tol and abs(c - other) > 0.5 * span]
        return min(near, key=lambda c: abs(c - v)) if near else v

    b0, b1 = snap(a0, a1), snap(a1, a0)
    moved = (abs(b0 - a0) > 0.05) + (abs(b1 - a1) > 0.05)
    if abs(b1 - b0) < 0.5 * span:  # collapsed: keep Claude's
        return None
    if horizontal:
        return pymupdf.Point(b0, p.y), pymupdf.Point(b1, q.y), moved
    return pymupdf.Point(p.x, b0), pymupdf.Point(q.x, b1), moved


# ---------------------------------------------------------------------------
# Piers and columns: onto the member / wall they support
# ---------------------------------------------------------------------------

Line = tuple[bool, float, float, float]  # horizontal?, c, lo, hi


def point_targets(lines: list[Line], member_lines: list[Line]) -> list[pymupdf.Point]:
    """Places a pier / column naturally sits: ends of members, and crossings of
    two perpendicular lines (member / wall)."""
    pts = []
    for h, c, lo, hi in member_lines:
        pts += [pymupdf.Point(lo, c), pymupdf.Point(hi, c)] if h else [pymupdf.Point(c, lo), pymupdf.Point(c, hi)]
    hs = [ln for ln in lines if ln[0]]
    vs = [ln for ln in lines if not ln[0]]
    for _, y, x0, x1 in hs:
        for _, x, y0, y1 in vs:
            if x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1:
                pts.append(pymupdf.Point(x, y))
    return pts


def snap_point(pt: pymupdf.Point, lines: list[Line], targets: list[pymupdf.Point],
               point_tol: float = 5.0, line_tol: float = 6.0) -> pymupdf.Point | None:
    """A pier / column: to a member end or line crossing within point_tol, else
    straight onto the nearest member / wall line within line_tol (keeping its place
    along it), else None (left as placed)."""
    if targets:
        t = min(targets, key=lambda t: abs(t - pt))
        if abs(t - pt) <= point_tol:
            return pymupdf.Point(t)
    best = None
    for h, c, lo, hi in lines:
        a, b = (pt.x, pt.y) if h else (pt.y, pt.x)
        if not (lo - 2 <= a <= hi + 2):
            continue
        d = abs(b - c)
        if d <= line_tol and (best is None or d < best[0]):
            best = (d, h, c, min(max(a, lo), hi))
    if best is None:
        return None
    _, h, c, a = best
    return pymupdf.Point(a, c) if h else pymupdf.Point(c, a)


def _unit(p: pymupdf.Point, q: pymupdf.Point) -> pymupdf.Point:
    d = q - p
    u = d / abs(d)
    # One direction per line: rightwards for near-horizontal, downwards for near-vertical.
    if (abs(u.x) >= abs(u.y) and u.x < 0) or (abs(u.x) < abs(u.y) and u.y < 0):
        u = u * -1
    return u


def _dot(a: pymupdf.Point, b: pymupdf.Point) -> float:
    return a.x * b.x + a.y * b.y


def skew_walls(geo: Geometry, max_thick: float = 15.0) -> list[tuple[pymupdf.Point, pymupdf.Point]]:
    """Centrelines of walls drawn a little off square: two parallel off-square lines (the wall
    faces) 1.5-15 pt apart, overlapping along; collinear pieces joined. [(a, b), ...]"""
    if "skew_walls" in getattr(geo, "_cache", {}):
        return geo._cache["skew_walls"]
    lines = [(p, q, _unit(p, q)) for p, q in geo.skew]
    pieces = []
    for i, (p1, q1, u1) in enumerate(lines):
        n1 = pymupdf.Point(-u1.y, u1.x)
        for p2, q2, u2 in lines[i + 1:]:
            if abs(u1.x * u2.y - u1.y * u2.x) > math.sin(math.radians(0.3)):
                continue  # not parallel
            d = _dot((p2 + q2) * 0.5 - p1, n1)
            if not 1.5 <= abs(d) <= max_thick:
                continue
            s1 = sorted((_dot(p1 - p1, u1), _dot(q1 - p1, u1)))
            s2 = sorted((_dot(p2 - p1, u1), _dot(q2 - p1, u1)))
            lo, hi = max(s1[0], s2[0]), min(s1[1], s2[1])
            if hi - lo < 8:
                continue
            off = n1 * (d / 2)
            pieces.append((p1 + u1 * lo + off, p1 + u1 * hi + off, u1))
    # Join collinear pieces (same line within 1.5 pt, gaps up to 15 pt - doors, windows).
    walls: list[list] = []
    for a, b, u in sorted(pieces, key=lambda t: (round(t[2].x, 2), _dot(t[0], t[2]))):
        n = pymupdf.Point(-u.y, u.x)
        for w in walls:
            wa, wb, wu = w
            if abs(wu.x * u.y - wu.y * u.x) < math.sin(math.radians(0.3)) and abs(_dot(a - wa, n)) < 1.5 \
                    and _dot(a - wb, wu) < 15 and _dot(b - wa, wu) > -15:
                pts = sorted((wa, wb, a, b), key=lambda p: _dot(p - wa, wu))
                w[0], w[1] = pts[0], pts[-1]
                break
        else:
            walls.append([a, b, u])
    out = [(a, b) for a, b, _ in walls if abs(b - a) >= 40]
    geo.__dict__.setdefault("_cache", {})["skew_walls"] = out
    return out


# ---------------------------------------------------------------------------
# The architect's roof lines: the dashed eaves outline, ridges and hips / valleys drawn on the
# floor plan (each dash a separate short line in the PDF).
# ---------------------------------------------------------------------------

ROOF_DASH_MIN, ROOF_DASH_MAX = 1.5, 12.0  # pt: one dash
ROOF_GAP_MIN, ROOF_GAP_MAX = 1.0, 8.0  # pt: between dashes
ROOF_RUN_MIN_DASHES, ROOF_RUN_MIN_PT = 5, 40.0
ROOF_JOIN_PT = 20.0  # a ridge / eave this close to a hip end belongs to the roof


def _dashed_runs(page: pymupdf.Page) -> list[tuple[int, pymupdf.Point, pymupdf.Point]]:
    """Dashed lines (equal dashes, regular gaps) at 0 / 45 / 90 / 135 degrees: (angle, a, b)."""
    from collections import defaultdict
    groups: dict = defaultdict(list)
    m = page.rotation_matrix
    for g in page.get_drawings():
        col = g.get("color")
        if col and max(col) - min(col) > 0.15:
            continue
        for it in g["items"]:
            if it[0] != "l":
                continue
            a, b = it[1] * m, it[2] * m
            ln = abs(b - a)
            if not ROOF_DASH_MIN <= ln <= ROOF_DASH_MAX:
                continue
            ang = math.degrees(math.atan2(b.y - a.y, b.x - a.x)) % 180
            k = min((0, 45, 90, 135, 180), key=lambda t: abs(t - ang))
            if abs(k - ang) > 2:
                continue
            k %= 180
            u = pymupdf.Point(math.cos(math.radians(k)), math.sin(math.radians(k)))
            off = -a.x * u.y + a.y * u.x
            t0, t1 = sorted((a.x * u.x + a.y * u.y, b.x * u.x + b.y * u.y))
            groups[(k, round(off * 2) / 2)].append((t0, t1, ln))
    out = []
    for (k, off), ds in groups.items():
        u = pymupdf.Point(math.cos(math.radians(k)), math.sin(math.radians(k)))
        n = pymupdf.Point(-u.y, u.x)
        ds.sort()

        def flush(run):
            if len(run) >= ROOF_RUN_MIN_DASHES and run[-1][1] - run[0][0] >= ROOF_RUN_MIN_PT:
                out.append((k, n * off + u * run[0][0], n * off + u * run[-1][1]))

        run = [ds[0]]
        for x in ds[1:]:
            if ROOF_GAP_MIN < x[0] - run[-1][1] < ROOF_GAP_MAX and abs(x[2] - run[-1][2]) < 0.5:
                run.append(x)
            else:
                flush(run)
                run = [x]
        flush(run)
    r = page.rect
    return [(k, a, b) for k, a, b in out if r.contains(a) and r.contains(b)]


def roof_lines(page: pymupdf.Page) -> dict[str, list[tuple[pymupdf.Point, pymupdf.Point]]]:
    """{'eaves': [...], 'ridges': [...], 'hips': [...]} read from the dashed roof lines on a plan.
    Hips / valleys are the 45 degree dashed lines; a square dashed line belongs to the roof if it
    is long (150 pt+) or meets a hip end; it is an eave if no parallel roof line lies beyond it
    over the same stretch, else a ridge. Empty when the plan has no dashed hips."""
    runs = _dashed_runs(page)
    hips = [(a, b) for k, a, b in runs if k in (45, 135)]
    if not hips:
        return {"eaves": [], "ridges": [], "hips": []}
    ends = [p for a, b in hips for p in (a, b)]
    sq = [(k, a, b) for k, a, b in runs if k in (0, 90)
          and (abs(b - a) >= 150 or any(min(abs(p - a), abs(p - b)) <= ROOF_JOIN_PT for p in ends))]
    eaves, ridges = [], []
    for k, a, b in sq:
        c = a.y if k == 0 else a.x
        lo, hi = (a.x, b.x) if k == 0 else (a.y, b.y)
        lo, hi = min(lo, hi), max(lo, hi)
        before = after = False
        for k2, a2, b2 in sq:
            if k2 != k or (a2, b2) == (a, b):
                continue
            c2 = a2.y if k == 0 else a2.x
            lo2, hi2 = (a2.x, b2.x) if k == 0 else (a2.y, b2.y)
            if min(hi, max(lo2, hi2)) - max(lo, min(lo2, hi2)) <= 10:
                continue  # no common stretch
            if c2 < c - 5:
                before = True
            elif c2 > c + 5:
                after = True
        (ridges if before and after else eaves).append((a, b))
    return {"eaves": eaves, "ridges": ridges, "hips": hips}


def under_roof(p: pymupdf.Point, eaves: list[tuple[pymupdf.Point, pymupdf.Point]], tol: float = 3.0) -> bool:
    """A point inside the eaves outline: an eave line beyond it in all four directions."""
    up = down = left = right = False
    for a, b in eaves:
        if abs(a.y - b.y) < 0.5:  # horizontal eave
            if min(a.x, b.x) - tol <= p.x <= max(a.x, b.x) + tol:
                up |= a.y <= p.y + tol
                down |= a.y >= p.y - tol
        else:
            if min(a.y, b.y) - tol <= p.y <= max(a.y, b.y) + tol:
                left |= a.x <= p.x + tol
                right |= a.x >= p.x - tol
    return up and down and left and right
