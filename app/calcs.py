"""Calculation sheet: the design basis, the racking (bracing) check and Claude's working
for the key members. The racking force for each wind direction and the capacity of each
bracing type come from the design assessment (AS 1684.2 Section 8); the bracing provided
is totalled here from the panels actually drawn on the wall framing plan."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from . import spelling
from .schemas import CalcItem, DesignAssessment, GeotechReview, MarkupSheet
from .snap import bracing_length_mm

METHOD = [
    "HOW THE TIMBER BRACING IS DETERMINED (AS 1684.2 SECTION 8)",
    "1. WIND CLASSIFICATION TO AS 4055 (SITE / GEOTECHNICAL REPORT OR AS ENTERED).",
    "2. AREA OF ELEVATION FOR EACH WIND DIRECTION (CL 8.3.3, FIG 8.2): THE ELEVATION OF THE BUILDING "
    "FROM HALF THE STOREY'S WALL HEIGHT UP TO THE ROOF, INCLUDING THE ROOF AND GABLES, FOR WIND ON EACH "
    "FACE (EACH STOREY SEPARATELY).",
    "3. PRESSURE ON THE AREA OF ELEVATION (TABLES 8.1 TO 8.5) FOR THE WIND CLASS, BUILDING WIDTH, "
    "ROOF PITCH AND ROOF FORM.",
    "4. RACKING FORCE = AREA OF ELEVATION x PRESSURE (kN), FOR EACH DIRECTION.",
    "5. BRACING CAPACITY = SUM OF (BRACING WALL LENGTH x CAPACITY PER METRE, TABLE 8.18) FOR THE "
    "BRACING WALLS PARALLEL TO THE WIND. IT MUST BE AT LEAST THE RACKING FORCE IN EACH DIRECTION.",
    "6. BRACING WALLS DISTRIBUTED THROUGH THE BUILDING IN BOTH DIRECTIONS AT NO MORE THAN THE "
    "SPACING OF CL 8.3.6, WITH HOLD-DOWNS / FIXINGS TO CL 8.3.6.9 AND TABLE 8.18. PLASTERBOARD "
    "NOMINAL BRACING IS NOT RELIED ON UNLESS NOTED.",
]


def _type_key(tag: str) -> str:
    """'h(b) - 900' -> 'h(b)'."""
    return re.split(r"\s*-\s*\d", (tag or "").strip().lower(), maxsplit=1)[0].replace(" ", "")


@dataclass
class DirectionCheck:
    wind: str
    walls: str
    required_kn: float
    provided_kn: float
    panels: dict[str, list[float]] = field(default_factory=dict)  # type -> lengths (mm)
    missing: list[str] = field(default_factory=list)  # bracing types with no capacity given

    @property
    def ok(self) -> bool:
        return self.provided_kn >= self.required_kn - 1e-6


ACROSS, UP = "across the page", "up the page"


def walls_for_wind(wind_direction: str, long_axis: str | None = None) -> str | None:
    """The bracing walls that resist wind on the faces a racking case names: walls parallel to the
    wind, i.e. perpendicular to the loaded faces. Wind on the plan's top / bottom faces -> walls up
    the page; on its left / right faces -> walls across the page. Failing that, 'long' / 'short'
    (or 'end') faces with the building's long axis on the page. None when it can't be told."""
    t = re.split(r"RESIST", (wind_direction or "").upper())[0]
    tb = re.search(r"\b(TOP|BOTTOM|ABOVE|BELOW)\b", t)
    lr = re.search(r"\b(LEFT|RIGHT)\b", t)
    if tb and not lr:
        return UP
    if lr and not tb:
        return ACROSS
    if long_axis in (ACROSS, UP):
        other = UP if long_axis == ACROSS else ACROSS
        long_, short = re.search(r"\bLONG", t), re.search(r"\bSHORT|\bENDS?\b", t)
        if long_ and not short:
            return other  # long faces lie along the long axis: the walls run across them
        if short and not long_:
            return long_axis
    return None


def fix_racking_directions(design: DesignAssessment, long_axis: str | None = None) -> list[str]:
    """Each racking case's bracing walls checked against the faces it names (walls_for_wind):
    Claude's 'across' / 'up the page' is corrected where it contradicts them (31 Saw Mill Court:
    wind on the plan's top and bottom faces counted against the left-right walls, so the short
    direction passed on walls that don't resist it). Only applied when the corrected cases still
    cover both directions. Returns warnings."""
    cases = list(getattr(design, "racking", None) or [])
    want = [walls_for_wind(r.wind_direction, long_axis) for r in cases]
    final = [w or r.bracing_walls for r, w in zip(cases, want)]
    if len(cases) >= 2 and len(set(final)) < 2:
        return ["Calculation sheet: the racking cases don't cover both directions on the plan - check which "
                "walls resist each wind direction"]
    out = []
    for r, w in zip(cases, want):
        if w and w != r.bracing_walls:
            out.append(f"Calculation sheet: '{r.wind_direction}' was counted against the walls {r.bracing_walls}; "
                       f"the walls parallel to that wind run {w} - the bracing check uses those")
            r.bracing_walls = w
    return out


def bracing_check(design: DesignAssessment, walls: MarkupSheet | None, aspect: float = 1.414) -> list[DirectionCheck]:
    """Bracing provided on the wall framing plan against the racking force, each direction.
    aspect = source page width / height (to tell left-right panels from top-bottom ones)."""
    caps: dict[str, float] = {}
    for c in design.bracing_capacities:
        caps[_type_key(c.type)] = c.kn_per_m
    out = []
    panels = [e for e in (walls.elements if walls else []) if e.kind == "bracing"]
    for r in design.racking:
        across = r.bracing_walls == "across the page"
        chk = DirectionCheck(r.wind_direction, r.bracing_walls, r.force_kn, 0.0)
        for e in panels:
            dx, dy = (e.end.x - e.start.x) * aspect, e.end.y - e.start.y
            if (abs(dx) >= abs(dy)) != across:
                continue
            mm = bracing_length_mm(e.tag)
            if not mm:
                continue
            key = _type_key(e.tag)
            cap = caps.get(key)
            if cap is None:  # 'h(b)' scheduled as 'h' (or the reverse): match on the letter
                cap = next((v for k, v in caps.items() if k[:1] == key[:1]), None)
            chk.panels.setdefault(key, []).append(mm)
            if cap is None:
                if key not in chk.missing:
                    chk.missing.append(key)
                continue
            chk.provided_kn += cap * mm / 1000
        out.append(chk)
    return out


def warnings(checks: list[DirectionCheck]) -> list[str]:
    out = []
    for c in checks:
        if not c.panels:
            out.append(f"Calculation sheet: no bracing drawn {c.walls} for {c.wind.lower()} "
                       f"(racking {c.required_kn:.1f} kN)")
        elif not c.ok:
            out.append(f"Calculation sheet: bracing {c.walls} {c.provided_kn:.1f} kN is less than the racking "
                       f"force {c.required_kn:.1f} kN for {c.wind.lower()} - add bracing")
        if c.missing:
            out.append(f"Calculation sheet: no capacity given for bracing type(s) {', '.join(c.missing)} - "
                       "not counted")
    return out


_ASCII = {"→": "->", "⇒": "->", "≈": "~", "≃": "~", "−": "-", "–": "-", "—": "-", "×": "x", "≥": ">=",
          "≤": "<=", "’": "'", "‘": "'", "“": '"', "”": '"', "…": "..."}


def _plain(text: str) -> str:
    """Characters the sheet's PDF font shows (no arrows / approx signs)."""
    return "".join(_ASCII.get(ch, ch) for ch in text)


def _brief(text: str, n: int = 90) -> str:
    """First clause of a long description, at most about n characters."""
    t = " ".join(str(text or "").split())
    # A clause break - not the dash of a range ('0 - 20 mm') or the point of a number ('2.5').
    m = re.search(r"(?<!\d)\.\s|;\s|\s\(|,\s+WITH\s|(?<!\d)\s-\s|\s-\s(?!\d)", t, re.I)
    if m and m.start() > 0:
        t = t[:m.start()]
    if len(t) > n:
        t = t[:n].rsplit(" ", 1)[0] + " ..."
    return t.rstrip(" .,;")


def _bracing_item(topic: str) -> bool:
    """Claude's own racking / bracing working - the app's check (from the panels actually
    drawn) replaces it, so the sheet never shows two different totals."""
    return re.search(r"RACKING|BRACING", topic or "", re.I) is not None


def _f(x: float) -> str:
    return f"{x:.1f}"


def lines(geotech: GeotechReview, design: DesignAssessment, checks: list[DirectionCheck],
          references: list[str], mismatches: dict[int, list[tuple[str, str]]] | None = None,
          app_items: list[CalcItem] | None = None) -> list[str]:
    """The calculation sheet as text lines (blank line between items; upper case, house style)."""
    L: list[str] = ["DESIGN BASIS", ""]
    L += [f"-SITE CLASSIFICATION: {_brief(geotech.site_classification, 40)} (AS 2870), {_brief(geotech.ys, 60)}.",
          f"-WIND CLASSIFICATION: {_brief(design.wind_classification_used or geotech.wind_classification, 40)} "
          "(AS 4055).",
          f"-STRUCTURE: {design.storeys} STOREY, {_brief(design.external_wall_type, 50)}, "
          f"{_brief(design.framing_material, 30)} FRAMING, {_brief(design.roof_form, 40)} ROOF, "
          f"{_brief(design.roof_construction, 50)}, PITCH {_brief(design.roof_pitch, 25)}, "
          f"{_brief(design.roof_cladding, 40)}, WALL HEIGHT {_brief(design.wall_height, 30)}.",
          f"-GOVERNING STANDARD: {_brief(design.governing_standard, 140)}.",
          "-STANDARDS / GUIDES SUPPLIED: " + ("; ".join(references) if references else "NONE - VALUES TO THE "
                                             "CURRENT EDITIONS OF THE STANDARDS, ENGINEER TO CONFIRM") + ".",
          ""]
    L += METHOD + [""]
    L += ["RACKING FORCES", ""]
    if not design.racking:
        L += ["-NOT CALCULATED IN THIS REVIEW: " + (design.racking_summary or "SEE NOTES") + ".", ""]
    for r in design.racking:
        L += [f"{r.wind_direction} ({r.storey}) - RESISTED BY WALLS {r.bracing_walls}",
              f"-AREA OF ELEVATION: {r.area_working} = {_f(r.area_m2)} m2",
              f"-PRESSURE: {r.pressure_kpa:.2f} kPa ({r.pressure_ref}), W = {_f(r.width_m)} m, "
              f"PITCH {r.roof_pitch_deg:.1f} DEG",
              f"-RACKING FORCE = {_f(r.area_m2)} x {r.pressure_kpa:.2f} = {_f(r.force_kn)} kN", ""]
    L += ["BRACING CAPACITIES (AS 1684.2 TABLE 8.18)", ""]
    L += [f"-{c.type}: {c.description} - {c.kn_per_m:.2f} kN/m ({c.ref})" for c in design.bracing_capacities] \
        or ["-NONE GIVEN"]
    L += [""]
    L += ["BRACING CHECK - PANELS ON THE WALL FRAMING PLAN", ""]
    caps = {_type_key(c.type): c.kn_per_m for c in design.bracing_capacities}
    for c in checks:
        L.append(f"{c.wind} - WALLS {c.walls}")
        for key, lengths in sorted(c.panels.items()):
            cap = caps.get(key, next((v for k, v in caps.items() if k[:1] == key[:1]), None))
            total = sum(lengths) / 1000
            if cap is None:
                L.append(f"-{key}: {len(lengths)} PANEL(S), {total:.2f} m - NO CAPACITY GIVEN, NOT COUNTED")
            else:
                L.append(f"-{key}: {len(lengths)} PANEL(S), {' + '.join(f'{x / 1000:.1f}' for x in lengths)} = "
                         f"{total:.2f} m x {cap:.2f} kN/m = {_f(total * cap)} kN")
        if not c.panels:
            L.append("-NO BRACING PANELS DRAWN IN THIS DIRECTION")
        L.append(f"-PROVIDED {_f(c.provided_kn)} kN {'>=' if c.ok else '<'} REQUIRED {_f(c.required_kn)} kN - "
                 + ("OK" if c.ok and c.panels else "NOT ADEQUATE - ADD BRACING"))
        L.append("")
    if not checks:
        if getattr(design, "racking", None):  # forces worked out, but no wall sheet with panels to count
            L += ["-NO WALL FRAMING SHEET IN THIS SET - THE BRACING PANELS ARE NOT CHECKED AGAINST THE RACKING "
                  "FORCES ABOVE. ENGINEER TO CONFIRM.", ""]
        else:
            L += ["-NO RACKING FORCES TO CHECK.", ""]
    members = [(i, c) for i, c in enumerate(design.calculations) if not _bracing_item(c.topic)]
    extra = list(app_items or [])
    if members or extra:
        L += ["MEMBER AND FOOTING CALCULATIONS", ""]

        def item(c):
            return [c.topic, f"-BASIS: {c.basis}", f"-WORKING: {c.working}", f"-RESULT: {c.result}"]
        for i, c in members:
            L += item(c)
            for tag, text in (mismatches or {}).get(i, []):
                L.append(f"-CHECK: THE SCHEDULE SHOWS {text} - DIFFERENT FROM THIS RESULT. ENGINEER TO RESOLVE.")
            L.append("")
            # The app's own check of the same footing straight after Claude's working.
            for a in [a for a in extra if re.search(r"STRIP\s+FOOTING", c.topic, re.I)
                      and re.search(r"STRIP\s+FOOTING", a.topic, re.I)]:
                L += item(a) + [""]
                extra.remove(a)
        for a in extra:
            L += item(a) + [""]
    L += ["PRELIMINARY CALCULATIONS FOR THE MARK-UP - TO BE VERIFIED BY THE DESIGN ENGINEER."]
    return [spelling.tidy(_plain(x).upper()) for x in L]


_RACKING_NOTE = re.compile(r"RACKING|BRACING", re.I)
_TOTALS = re.compile(r"PROVIDED|REQUIRED|\d\s*kN\b", re.I)


def racking_notes(design: DesignAssessment, walls: MarkupSheet, aspect: float) -> list[str]:
    """The wall sheet's notes with Claude's racking / bracing totals replaced by one note
    from the bracing check (the panels as drawn), so the notes and the calculation sheet
    agree. Other notes are kept as written."""
    checks = bracing_check(design, walls, aspect)
    if not checks:
        return list(walls.notes)
    kept = [n for n in walls.notes if not (_RACKING_NOTE.search(n) and _TOTALS.search(n))]
    parts = [f"{c.wind} - {c.required_kn:.1f} kN REQUIRED, {c.provided_kn:.1f} kN PROVIDED "
             f"({'OK' if c.ok and c.panels else 'NOT ADEQUATE - ADD BRACING'})" for c in checks]
    note = spelling.tidy(("-RACKING TO AS 1684.2 SECTION 8: " + "; ".join(parts) + ". REFER CALCULATION SHEET.").upper())
    return kept + [note]


_SIZE = re.compile(r"(?:\d/)?\d{2,3}X\d{1,3}(?:\.\d+)?|\d{3}\s?PFC|\d{3}UB\d+(?:\.\d+)?|\d{3}X\d{3}X\d{1,2}")


def _sizes(text: str) -> set[str]:
    return {m.replace(" ", "") for m in _SIZE.findall((text or "").upper())}


def schedule_mismatches(design: DesignAssessment, sheets: dict) -> dict[int, list[tuple[str, str]]]:
    """Member calculations whose result names a different section from the schedule entry of
    a tag named in their topic (e.g. calc 'RB1 ... 2/290x45' vs schedule 'RB1: 290x35').
    Returns {index in design.calculations: [(tag, schedule text)]}."""
    sched: dict[str, str] = {}
    for sh in sheets.values():
        for item in getattr(sh, "schedule", []) or []:
            tag = item.tag.strip().upper()
            if tag and _sizes(item.text):
                sched.setdefault(tag, item.text.upper())
    out: dict[int, list[tuple[str, str]]] = {}
    for i, c in enumerate(design.calculations):
        got = _sizes(c.result)
        if not got:
            continue
        for tag, text in sched.items():
            if re.search(rf"(?<![A-Z0-9]){re.escape(tag)}(?![A-Z0-9])", (c.topic or "").upper()) and \
                    not (_sizes(text) & got):
                out.setdefault(i, []).append((tag, text))
    return out


_MEMBER_TAG = re.compile(r"^(L|VB|RB|B|DB|R|J|LD|C|BM|SB|TR)\d+$")


def unsized(design: DesignAssessment, sheets: dict) -> list[tuple[str, str]]:
    """Scheduled members with no section size ('L5: STEEL LINTEL BY CALCULATION') and no member
    calculation naming their tag - they need sizing before issue."""
    topics = " ".join((c.topic or "") + " " + (c.result or "") for c in design.calculations).upper()
    out = []
    for sh in sheets.values():
        for item in getattr(sh, "schedule", []) or []:
            tag = item.tag.strip().upper()
            if not _MEMBER_TAG.match(tag) or _sizes(item.text):
                continue
            if re.search(rf"(?<![A-Z0-9]){re.escape(tag)}(?![A-Z0-9])", topics):
                continue
            out.append((tag, item.text.upper()))
    return list(dict.fromkeys(out))


# Strip footing spanning between bored piers (office practice on class P / fill sites): the load on
# each pier, unfactored G + Q, against its allowable end bearing. Office unit weights (kPa on the
# wall face / plan): brick 19 kN/m3 - 110 = 2.1, 230 = 4.4; 190 block 3.0; veneer on frame 2.4;
# clad frame 0.5; sheet roof + ceiling 0.4 (tile 0.9); roof live 0.25; floor 0.4 + 1.5; concrete 24.
_KPA = re.compile(r"(\d{2,4})\s*KPA", re.I)
_CTRS = re.compile(r"MAX\.?\s*(\d{4})\s*(?:MM\s*)?(?:CTRS|CENTRES)", re.I)
_DIA = re.compile(r"(\d{3,4})\s*(?:MM\s*)?DIA", re.I)
_RLW = re.compile(r"(?:RLW|ROOF\s+LOAD\s+WIDTH)\D{0,25}?(\d+(?:\.\d+)?)\s*M\b", re.I)


def _wall_kpa(wall_type: str) -> tuple[float, str]:
    t = (wall_type or "").upper()
    if re.search(r"DOUBLE\s+BRICK|CAVITY|FULL\s+MASONRY|SOLID\s+BRICK", t):
        return 4.4, "DOUBLE BRICK 4.4 kPa"
    if re.search(r"BLOCK", t) and not re.search(r"VENEER", t):
        return 3.0, "190 BLOCK 3.0 kPa"
    if re.search(r"VENEER|BRICK|MASONRY", t):
        return 2.4, "BRICK VENEER ON FRAME 2.4 kPa"
    return 0.5, "CLAD FRAME 0.5 kPa"


def _mm(text: str, default: float) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(M|MM)?\b", text or "")
    if not m:
        return default
    v = float(m.group(1))
    return v * 1000 if (m.group(2) or "").upper() == "M" or v < 10 else v


def strip_footing_piers(design: DesignAssessment, geotech: GeotechReview,
                        sheet: MarkupSheet | None) -> tuple[CalcItem | None, list[str]]:
    """The strip footing's bored piers checked by the app: the line load built up from the footing,
    the brick base wall at its tallest (double brick over 1500, office practice), the external wall,
    the roof (RLW from the calculations) and the floor (half the bearer spacing), times the stated
    pier centres, against the pier's area x the allowable end bearing stated for it. Not adequate ->
    the max centres for that pier and the diameter needed at the stated centres (31 Saw Mill Court:
    Claude's 15 kN/m left out the footing and the 2.5 m base wall)."""
    from .office_checks import base_wall_max_mm
    if sheet is None:
        return None, []
    tags = {s.tag.strip().upper(): s.text for s in sheet.schedule}
    sf = next((t for t in tags if re.fullmatch(r"SF\d+", t)), None)
    if not sf:
        return None, []
    texts = [f"{s.tag} {s.text}" for s in sheet.schedule] + [e.text or "" for e in sheet.elements
                                                            if e.kind == "callout"] + list(sheet.notes)
    sf_texts = [t for t in texts if re.search(rf"\b{sf}\b", t, re.I)]
    on = [p for t in sf_texts for p in re.findall(r"\b(P\d+)\b", t.upper()) if p in tags]
    pier = on[0] if on else next((t for t in tags if re.fullmatch(r"P\d+", t)), None)
    if not pier:
        return None, []  # strip footing on the ground, not on piers
    p_texts = [t for t in texts if re.search(rf"\b{pier}\b", t, re.I)]
    dia = next((float(m.group(1)) for t in p_texts if (m := _DIA.search(t))), None)
    ctrs = max([float(v) for t in p_texts + sf_texts for v in _CTRS.findall(t)] or [3000.0])
    kpa = next((float(m.group(1)) for t in p_texts if (m := _KPA.search(t))), None)
    title = f"STRIP FOOTING {sf} ON {pier} PIERS - APP CHECK"
    if not dia or not kpa:
        miss = " and ".join(x for x, v in (("diameter", dia), ("allowable bearing (kPa)", kpa)) if not v)
        return None, [f"Calculation sheet: {sf} on {pier} piers not checked - the {pier} {miss} isn't stated on "
                      "the footing sheet"]
    sw = re.search(r"(\d{3,4})\s*W?\s*[xX]\s*(\d{3,4})", tags[sf] or "")
    b, d = (float(sw.group(1)), float(sw.group(2))) if sw else (450.0, 450.0)
    parts: list[tuple[str, float]] = [(f"FOOTING {b / 1000:.2f} x {d / 1000:.2f} x 24", b * d / 1e6 * 24)]
    h = base_wall_max_mm(sheet)
    if h:
        kpa_w, wall = (4.4, "230") if h > 1500 else (2.1, "110")
        parts.append((f"BASE WALL {wall} BRICK x {h / 1000:.2f} M x {kpa_w}", kpa_w * h / 1000))
    wk, wname = _wall_kpa(getattr(design, "external_wall_type", ""))
    wh = _mm(getattr(design, "wall_height", ""), 2400.0)
    parts.append((f"WALL ({wname}) x {wh / 1000:.1f} M", wk * wh / 1000))
    calc_text = " ".join(f"{c.topic} {c.working} {c.result}" for c in (getattr(design, "calculations", None) or []))
    rlws = [float(v) for v in _RLW.findall(calc_text) + _RLW.findall(" ".join(texts)) if 0.5 <= float(v) <= 12]
    if rlws:
        rlw, how = max(rlws), "FROM THE CALCULATIONS"
    else:
        width = max([r.width_m for r in (getattr(design, "racking", None) or [])] or [7.4])
        rlw, how = width / 2 + 0.6, "HALF THE BUILDING WIDTH + EAVES, ASSUMED"
    g_roof = 0.9 if re.search(r"\bTIL", str(getattr(design, "roof_cladding", "") or ""), re.I) else 0.4
    parts.append((f"ROOF RLW {rlw:.2f} M ({how}) x ({g_roof} + 0.25)", rlw * (g_roof + 0.25)))
    bsp = [float(v) for t, x in tags.items() if re.fullmatch(r"D?B\d+", t)
           for v in re.findall(r"AT\s*(?:MAX\.?\s*)?(\d{3,4})\s*(?:MM\s*)?CTRS", x, re.I)]
    if bsp:
        flw = max(bsp) / 2000
        parts.append((f"FLOOR FLW {flw:.2f} M x (0.4 + 1.5)", flw * 1.9))
    w = sum(v for _, v in parts)
    load = w * ctrs / 1000
    area = math.pi * (dia / 1000) ** 2 / 4
    cap = area * kpa
    working = "; ".join(f"{k} = {v:.1f}" for k, v in parts) + \
        f"; w = {w:.1f} kN/m; PIER LOAD = {w:.1f} x {ctrs / 1000:.1f} = {load:.1f} kN; CAPACITY {dia:.0f} DIA = " \
        f"{area:.3f} m2 x {kpa:.0f} kPa = {cap:.1f} kN"
    basis = ("UNFACTORED G + Q AGAINST THE ALLOWABLE END BEARING STATED FOR THE PIER; THE FOOTING SPANS BETWEEN "
             "PIERS (NO BEARING UNDER IT, NO SKIN FRICTION); OFFICE UNIT WEIGHTS - BRICK 19 kN/m3, CONCRETE "
             "24 kN/m3, SHEET ROOF + CEILING 0.4 kPa (TILE 0.9), ROOF LIVE 0.25 kPa, FLOOR 0.4 + 1.5 kPa; "
             "BASE WALL AT ITS TALLEST, DOUBLE BRICK OVER 1500")
    if load <= cap:
        return CalcItem(topic=title, basis=basis, working=working,
                        result=f"OK - {load:.1f} kN <= {cap:.1f} kN ({load / cap:.0%} OF CAPACITY)."), []
    s_max = math.floor(cap / w * 10) * 100  # mm, to the 100 below
    d_need = math.ceil(math.sqrt(4 * load / (math.pi * kpa)) * 20) * 50  # mm, to the 50 above
    result = (f"NOT ADEQUATE - {load:.1f} kN > {cap:.1f} kN: {pier} {dia:.0f} DIA AT MAX {s_max:.0f} CTRS, OR "
              f"{d_need:.0f} DIA AT {ctrs:.0f} CTRS, WHERE THE BASE WALL IS TALLEST. ENGINEER TO CONFIRM.")
    return CalcItem(topic=title, basis=basis, working=working, result=result), [
        f"Calculation sheet: {sf} on {pier} piers - pier load {load:.1f} kN ({w:.1f} kN/m x {ctrs / 1000:.1f} m) is "
        f"more than {dia:.0f} dia x {kpa:.0f} kPa = {cap:.1f} kN: {pier} at max {s_max:.0f} ctrs or {d_need:.0f} dia "
        "where the base wall is tallest (engineer to confirm)"]
