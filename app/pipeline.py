"""End-to-end review: geotech -> architectural assessment -> mark-up sheets -> PDF."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

import pymupdf

from . import claude, refstore, spelling, stock, usage
from .pdf import build_markup_pdf, extract_pages, format_ranges, render_pages
from .refpages import page_map, MAX_REF_PAGES, RefDoc, prepare, report
from .rules import apply_rules, check_geotech
from .schemas import (SHEET_TITLES, DesignAssessment, Element, GeotechReview, InfoRequest, MarkupSheet, Point,
                      ScheduleItem, SheetKind)


class ReviewStopped(BaseException):
    """The engineer stopped the review. A BaseException, so the 'never lose the review over a
    side step' handlers (except Exception) don't swallow it; the runner catches it."""


@dataclass
class JobInput:
    project: str
    arch_pdf: bytes
    geotech_pdf: bytes | None | list[tuple[str, bytes]]  # one report, or [(name, pdf)] for several
    wind_class: str | None
    site_class: str | None
    construction: str
    notes: str
    references: list[RefDoc] = field(default_factory=list)  # pages=None -> chosen from the contents
    job_no: str = ""
    pages: list[int] = field(default_factory=list)  # selected drawing pages (1-based); empty = all
    rev: str = "A"
    made_by: str = ""
    sheet_notes: list[str] = field(default_factory=list)
    sheets: list[SheetKind] = field(default_factory=list)  # sheets to produce; empty = all
    combine_foundation: bool = True  # footings + floor framing / slab on one sheet
    calc_sheet: bool = True  # add the calculation sheet (racking / bracing check, member working)
    arete_title_block: bool = False  # sheets on the office Arete A3 title block
    client: str = ""  # title block client
    details: list = field(default_factory=list, repr=False)  # [(name, bytes, kind)] for the DETAILS sheet
    title_fields: dict = field(default_factory=dict)  # title block / notes fields typed in the tool
    notes_sheets: bool = False  # add the office structural notes (S01-01 to S01-05) at the front
    page_labels: list[str] = field(default_factory=list)  # source file + page of each page of arch_pdf
    # Asks the engineer about the information step 2 says is missing and waits for the
    # answers: ask([request dicts]) -> [{"answer": "yes"|"no"|"ignore", "files": [(name,
    # pdf)], "text": str}]. None (no one to ask): every request is treated as "no".
    ask: Callable[[list[dict]], list[dict]] | None = field(default=None, repr=False)
    # Pause point: checkpoint(stage) -> None to carry on, or the engineer's changes made while
    # paused: {"notes", "sheet_notes", "construction", "sheets"} (any subset).
    checkpoint: Callable[[str], dict | None] | None = field(default=None, repr=False)
    office_rules: str = ""  # office rules edited for this job (markdown); "" = the office defaults
    double_ledger: bool = False  # deck ledgers doubled (2/190x45 F7 TP) - form option
    previous_markup: bytes | None = None  # an earlier mark-up of this job (flattened PDF) - the starting point
    # Called with the review's result as soon as it exists (after step 2), so sheets finished
    # so far can be downloaded as a draft while the rest are still being drawn.
    on_result: Callable[["JobResult"], None] | None = field(default=None, repr=False)


@dataclass
class JobResult:
    geotech: GeotechReview
    design: DesignAssessment
    sheets: dict[SheetKind, MarkupSheet] = field(default_factory=dict)
    sheet_errors: dict[SheetKind, str] = field(default_factory=dict)
    references: list[str] = field(default_factory=list)
    reference_pages: list[dict] = field(default_factory=list)  # pages of each standard / guide used
    warnings: list[str] = field(default_factory=list)
    pdf: bytes = b""
    usage: dict = field(default_factory=dict)  # tokens and estimated cost of every Claude call
    # Kept so one sheet can be re-run without repeating the review (see rerun_sheet).
    base_warnings: list[str] = field(default_factory=list)  # references + design assessment
    sheet_warnings: dict[SheetKind, list[str]] = field(default_factory=dict)
    build_warnings: list[str] = field(default_factory=list)
    # Sheets as planned by Claude (after the rules), before any snapping / checks. Every PDF
    # build starts from copies of these: building moves members and adds check clouds, and
    # doing that twice (a re-run rebuilds every sheet) would duplicate the clouds.
    planned: dict[SheetKind, MarkupSheet] = field(default_factory=dict)
    reruns: list[dict] = field(default_factory=list)  # {"sheet", "note", "ok", "detail"}
    ctx: "RerunContext | None" = field(default=None, repr=False)

    def compose_warnings(self) -> None:
        self.warnings = self.base_warnings + [w for k in SheetKind for w in self.sheet_warnings.get(k, [])] \
            + self.build_warnings


@dataclass
class RerunContext:
    job: JobInput
    pages: list  # rendered drawing pages, exactly as sent the first time (so the cache still matches)
    text_refs: list  # stored text extracts of the standards (claude.Reference)
    files: list[tuple[str, bytes]]  # standards pages sent as PDF (re-uploaded for a re-run)
    log: usage.UsageLog


def _joint(tag: str) -> bool:
    return re.match(r"\s*(AJ|CJ)\d*\b", tag or "", re.I) is not None


def _norm(note: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", note.upper()).strip()


DOME_NOTE = "DOME TOP OF PIERS TO PREVENT PONDING. TYPICAL."


AS4773_NOTE = "ENGAGED PIERS AND BRICK BASE WALLS TO AS 4773.1 - ENGINEER TO CONFIRM."
def _wind_class(job: "JobInput", result: "JobResult") -> str:
    """The wind class the sheets are drawn for: the design's, else the geotech review's, else the form's."""
    for v in (getattr(result.design, "wind_classification_used", None),
              getattr(result.geotech, "wind_classification", None), getattr(job, "wind_class", None)):
        m = re.search(r"\b([NC]\d)\b", str(v or "").upper())
        if m:
            return m.group(1)
    return ""


# NCC 2022 Housing Provisions standard notes (office_rules.md), added where the sheet has the item.
VAPOUR_BARRIER_NOTE = ("VAPOUR BARRIER UNDER THE SLAB: 0.2 mm POLYETHYLENE BRANDED 'AS 2870 CONCRETE UNDERLAY, 0.2 mm "
                       "MEDIUM IMPACT RESISTANCE', LAPPED 200 AT JOINTS AND TAPED AT ALL PENETRATIONS (NCC 4.2.8).")
TILED_SLAB_NOTE = ("TILES / BRITTLE FLOOR COVERINGS OVER MORE THAN 16 m2 OF SLAB: SL92 MESH, OR MESH TOP AND BOTTOM, "
                   "THROUGHOUT THE TILED AREA; OR A BEDDING SYSTEM SUITED TO THE SLAB MOVEMENT; OR LAY THE TILES NOT "
                   "LESS THAN 3 MONTHS AFTER THE POUR (NCC 4.2.19).")
RECESS_NOTE = ("RECESSED SLAB AREAS (SET-DOWNS): RECESS UP TO HALF THE SLAB THICKNESS - MESH LAPPED MIN 400 FROM THE "
               "INSIDE FACE OF THE RECESS; DEEPER - 2 LAYERS OF SL72 BOTTOM MESH WITH THE TOP MESH OVERLAPPING IT MIN "
               "400 (NCC 4.2.22).")
INTERNAL_SF_NOTE = ("INTERNAL STRIP FOOTINGS TO BE THE SAME SIZE AND REINFORCEMENT AS THE EXTERNAL FOOTINGS, RUNNING "
                    "FROM EXTERNAL FOOTING TO EXTERNAL FOOTING (NCC 4.2.15).")
INTERNAL_SF_M_NOTE = (" CLASS M, FOOTINGS 700 DEEP OR MORE: INTERNAL FOOTINGS AT MAX 6 m CENTRES AND AT RE-ENTRANT "
                      "CORNERS, CONTINUED TO THE OPPOSITE EXTERNAL FOOTING.")
STUMP_NOTE = ("STUMPS EMBEDDED IN THE GROUND NOT LESS THAN THE GREATER OF 30% OF THEIR HEIGHT ABOVE GROUND AND "
              "450 (NCC 4.2.13).")
SUBFLOOR_VENT_NOTE = ("SUBFLOOR VENTILATION: VENTS IN EXTERNAL AND INTERNAL SUBFLOOR WALLS OF NOT LESS THAN 2000 / 4000 / "
                      "6000 mm2 PER m OF WALL IN CLIMATE ZONES A / B / C (HALF WITH A GROUND VAPOUR BARRIER), EVENLY "
                      "SPACED, MAX 600 FROM CORNERS AND ALIGNED THROUGH BOTH LEAVES; MIN 150 CLEARANCE GROUND TO "
                      "BEARERS (400 WHERE A TERMITE INSPECTION ZONE IS NEEDED) (NCC 6.2.1).")
VENT_AREA_TEXT = ("VENT AREA NOT LESS THAN 2000 / 4000 / 6000 mm2 PER m OF WALL IN CLIMATE ZONES A / B / C (HALF "
                  "WITH A GROUND VAPOUR BARRIER) (NCC 6.2.1).")
LINTEL_NCC_NOTE = ("STEEL LINTELS IN MASONRY (NCC 5.6.7): GRADE 300 MIN; BEARING MIN 100 EACH END FOR SPANS UP TO 1 m, "
                   "150 OVER (OFFICE 150); LONG LEG VERTICAL; MASONRY TO OVERHANG THE HORIZONTAL LEG BY MAX 25; MIN 3 "
                   "COURSES AND MAX 3 m OF MASONRY OVER THE OPENING. CORROSION PROTECTION TO TABLE 5.6.7b: R1 / R2 HOT "
                   "DIP GALVANISED 300 g/m2, R3 600 g/m2, R4 316L STAINLESS STEEL. MIN 3 COURSES OR 250 OVER THE "
                   "OPENING AND ANY GAP BEHIND THE VERTICAL LEG PACKED WITH MORTAR (AS 4773.1 CL 12.2).")
WALL_TIE_NOTE = ("WALL TIES (NCC 5.6.5): VENEER TIES AT MAX 450 HORIZONTAL x 600 VERTICAL WITH STUDS AT 450, OR 600 x "
                 "400 WITH STUDS AT 600; CAVITY WALL TIES AT MAX 600 AND SOLID WALL TIES AT MAX 400 CENTRES; WITHIN 300 "
                 "OF OPENINGS, PANEL EDGES AND EACH SIDE OF ARTICULATION JOINTS AND WITHIN 200 OF THE TOP OF ENGAGED "
                 "PIERS; TIE DURABILITY BY DISTANCE FROM BREAKING SURF / SALT WATER.")


# AS 4773.1:2015 Table 7.1 - type A veneer tie duty by wind class: (2400, 2700, 3000 high) x (450, 600 horizontal).
VENEER_TIE_DUTY = {
    "N1": "LLLLLL", "N2": "LLLLLL", "N3": "LLLMLM", "N4": "MMMMMM", "N5": "MHMHHH", "N6": "HHHHHH",
    "C1": "LLLMLM", "C2": "MMMMMM", "C3": "MHMHHH", "C4": "HHHHHH",
}
# Table 8.3 - type A cavity tie duty at 600 vertical, (300, 450, 600) horizontal.
CAVITY_TIE_DUTY = {
    "N1": "LLL", "N2": "LLM", "N3": "LMM", "N4": "MMH", "N5": "MHH", "N6": "HHH",
    "C1": "LMM", "C2": "MMH", "C3": "MHH", "C4": "HHH",
}
_DUTY = {"L": "LIGHT", "M": "MEDIUM", "H": "HEAVY"}
MASONRY_DURABILITY_NOTE = (
    "MASONRY CONSTRUCTION TO AS 4773.2. DURABILITY TO AS 4773.1 TABLE 4.1 BY EXPOSURE: MILD / MODERATE - BUILT-IN "
    "COMPONENTS (TIES, STRAPS, CONNECTORS) R1, MORTAR M3; MARINE (1 - 10 km FROM A SURF COAST OR 100 m - 1 km FROM "
    "A NON-SURF COAST) - R3, M3; SEVERE MARINE (WITHIN 1 km OF A SURF COAST OR 100 m OF A NON-SURF COAST) - R4 "
    "(316 STAINLESS), M4, EXPOSURE GRADE UNITS; LINTELS WITHIN 200 m OF A SURF COAST R5 (316 STAINLESS).")
DPC_NOTE = ("DAMP-PROOF COURSE AS LOW AS POSSIBLE AND NOT ABOVE FLOOR LEVEL, MIN 150 ABOVE FINISHED GROUND (100 ABOVE "
            "SANDY WELL-DRAINED GROUND), 75 ABOVE PAVING, 50 ABOVE PAVING UNDER A CARPORT / VERANDAH (AS 4773.1 "
            "CL 14.8.2).")
SINGLE_LEAF_NOTE = ("SINGLE-LEAF EXTERNAL MASONRY TO HABITABLE ROOMS: WEATHER-RESISTANT COATING (3 COATS 100% ACRYLIC "
                    "EXTERIOR PAINT, FIRST COAT BRUSHED IN, OR CEMENT PAINT + 2 COATS ACRYLIC, OR WATERPROOF RENDER + "
                    "ELASTOMERIC COATING), TOOLED JOINTS, WINDOW REVEALS AND SILLS WATERPROOFED (AS 4773.1 CL 14.8.1).")


def wall_tie_note(design, wind: str) -> str:
    """NCC 5.6.5 tie spacing plus the AS 4773.1 type A tie duty for this job's wind class and wall
    height (Table 7.1 veneer / Table 8.3 cavity)."""
    from .office_checks import wind_rank
    kind, n = wind_rank(wind)
    wt = str(getattr(design, "external_wall_type", "") or "").upper()
    cavity = bool(re.search(r"CAVITY|DOUBLE\s+(?:BRICK|SKIN|LEAF)", wt))
    duty = ""
    if kind:
        key = f"{kind}{n}"
        if cavity and key in CAVITY_TIE_DUTY:
            d = CAVITY_TIE_DUTY[key]
            duty = (f" CAVITY TIES TYPE A TO AS/NZS 2699.1, FOR {key}: {_DUTY[d[1]]} DUTY AT 450 OR {_DUTY[d[2]]} DUTY "
                    "AT 600 HORIZONTAL, 600 VERTICAL (AS 4773.1 TABLE 8.3); DOUBLE TIES AT INTERSECTING WALLS.")
        elif key in VENEER_TIE_DUTY:
            hs = [float(v) * (1000 if u.upper() == "M" else 1)
                  for v, u in re.findall(r"(\d+(?:\.\d+)?)\s*(M|MM)\b", str(getattr(design, "wall_height", "") or ""), re.I)]
            hs = [v for v in hs if 1800 <= v <= 6000]
            hmax = max(hs) if hs else 3000.0  # unknown: the tallest column
            col = 0 if hmax <= 2400 else 1 if hmax <= 2700 else 2
            d = VENEER_TIE_DUTY[key][col * 2: col * 2 + 2]
            duty = (f" VENEER TIES TYPE A TO AS/NZS 2699.1, FOR {key} AND WALLS TO {(2400, 2700, 3000)[col]} HIGH: "
                    f"{_DUTY[d[0]]} DUTY WITH STUDS AT 450, {_DUTY[d[1]]} DUTY AT 600 (AS 4773.1 TABLE 7.1).")
    return WALL_TIE_NOTE + duty


def _has_note(sheet: MarkupSheet, *words: str) -> bool:
    return any(all(w in n.upper() for w in words) for n in sheet.notes)


def ncc_notes(kind: SheetKind, sheet: MarkupSheet, design: DesignAssessment | None, wind: str = "") -> None:
    """NCC 2022 Housing Provisions notes where the sheet has the item: slab vapour barrier (4.2.8),
    tiles on a slab (4.2.19), slab recesses (4.2.22), internal strip footings (4.2.15), stumps
    (4.2.13), subfloor ventilation (6.2.1); on a masonry job's wall sheet, steel lintels (5.6.7)
    and wall ties (5.6.5). Each once, and not where a note already covers it."""
    from .pdf import _is_masonry
    from .office_checks import _site_full
    text = " ".join([s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements] + sheet.notes).upper()
    floor = " ".join(str(getattr(design, k, "") or "") for k in ("floor_system", "floor_description", "footing_system")
                     ).upper() + " " + " ".join(getattr(design, "footing_details", None) or []).upper()
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
        slab = any(re.match(r"S\d", s.tag.strip().upper()) and "SLAB" in s.text.upper() for s in sheet.schedule) or \
            bool(re.search(r"SLAB ON GROUND|RAFT|WAFFLE", floor))
        if slab:
            if not _has_note(sheet, "VAPOUR") and not _has_note(sheet, "UNDERLAY"):
                sheet.notes.append(f"-{VAPOUR_BARRIER_NOTE}")
            if re.search(r"\bTIL(?:E|ED|ES|ING)\b", floor) and not _has_note(sheet, "4.2.19") and \
                    not _has_note(sheet, "TILE", "SL92"):
                sheet.notes.append(f"-{TILED_SLAB_NOTE}")
            # A set-down / recess IN THE SLAB (not a trimmed-down timber floor for a shower).
            pieces = [s.text for s in sheet.schedule] + [e.text or "" for e in sheet.elements] + sheet.notes + \
                [str(getattr(design, k, "") or "") for k in ("floor_description", "footing_system")] + \
                list(getattr(design, "footing_details", None) or [])
            slab_floor = not re.search(r"TIMBER|SUSPENDED", str(getattr(design, "floor_system", "") or ""), re.I)
            recess = any(re.search(r"SET.?DOWN|RECESS", t, re.I) and (slab_floor or re.search(r"SLAB", t, re.I))
                         and not re.search(r"JOIST|TIMBER|TRIM", t, re.I) for t in pieces)
            if recess and not _has_note(sheet, "4.2.22"):
                sheet.notes.append(f"-{RECESS_NOTE}")
        if any(re.match(r"SF\d", s.tag.strip().upper()) and "INTERNAL" in s.text.upper() for s in sheet.schedule) \
                or re.search(r"INTERNAL\s+STRIP", text):
            if not _has_note(sheet, "INTERNAL STRIP FOOTINGS"):
                note = INTERNAL_SF_NOTE
                deep = [int(d) for d in re.findall(r"(\d{3})\s*(?:MM\s*)?(?:MIN\.?\s*)?DEEP", text)]
                if _site_full(str(getattr(design, "footing_site_class_used", "") or "")) == "M" and deep and max(deep) >= 700:
                    note += INTERNAL_SF_M_NOTE
                sheet.notes.append(f"-{note}")
        if re.search(r"\bSTUMPS?\b", text) and not _has_note(sheet, "STUMP", "EMBED"):
            sheet.notes.append(f"-{STUMP_NOTE}")
        # An enclosed suspended timber floor (decks on piers need no vents): the design says so, or a
        # base wall with engaged piers is drawn.
        system = str(getattr(design, "floor_system", "") or "").upper()
        suspended = re.search(r"SUSPENDED\s+TIMBER|TIMBER", system) or \
            any(re.match(r"EP\d", s.tag.strip().upper()) for s in sheet.schedule)
        if suspended:
            have = [i for i, n in enumerate(sheet.notes) if re.search(r"VENTILATION|6\.2\.1", n, re.I)]
            if not have:
                sheet.notes.append(f"-{SUBFLOOR_VENT_NOTE}")
            elif not any(re.search(r"\b[246]\s?000\b|MM2|MM²", sheet.notes[i], re.I) for i in have):
                # Claude's own ventilation note without the vent area: add it.
                i = have[0]
                sheet.notes[i] = sheet.notes[i].rstrip() + " " + VENT_AREA_TEXT
    elif kind == SheetKind.WALLS and design is not None and _is_masonry(design):
        if not _has_note(sheet, "5.6.7"):
            sheet.notes.append(f"-{LINTEL_NCC_NOTE}")
        if not _has_note(sheet, "WALL TIE") and not _has_note(sheet, "5.6.5"):
            sheet.notes.append(f"-{wall_tie_note(design, wind)}")
        if not _has_note(sheet, "TABLE 4.1") and not _has_note(sheet, "4773.2"):
            sheet.notes.append(f"-{MASONRY_DURABILITY_NOTE}")
        if not _has_note(sheet, "DAMP") and not _has_note(sheet, "DPC"):
            sheet.notes.append(f"-{DPC_NOTE}")
        wt = str(getattr(design, "external_wall_type", "") or "").upper()
        if re.search(r"SINGLE[\s-]+(?:LEAF|SKIN)|BLOCKWORK|BLOCK\s+WALL", wt) and \
                not re.search(r"VENEER|CAVITY|DOUBLE", wt) and not _has_note(sheet, "14.8.1"):
            sheet.notes.append(f"-{SINGLE_LEAF_NOTE}")


def office_notes(kind: SheetKind, sheet: MarkupSheet, references: list[str] | None = None, wind: str = "",
                 design: DesignAssessment | None = None) -> None:
    """Standing office notes the sheet always carries (office_rules.md), once, whatever Claude
    wrote: footing sheets with piers - 'DOME TOP OF PIERS TO PREVENT PONDING. TYPICAL.'; footing
    sheets with engaged piers when AS 4773.1 was not supplied - the AS 4773.1 engineer check;
    the NCC notes (ncc_notes)."""
    ncc_notes(kind, sheet, design, wind)
    if kind not in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
        return
    if any(e.kind == "pier" for e in sheet.elements):
        if not any("DOME" in n.upper() and "PIER" in n.upper() for n in sheet.notes):
            sheet.notes.append(f"-{DOME_NOTE}")
    has_ep = any(e.kind == "pier" and re.match(r"EP\d*$", e.tag.strip().upper()) for e in sheet.elements)
    supplied = any(re.search(r"4773", r or "") for r in (references or []))
    if has_ep and not supplied and not any("4773" in n and "CONFIRM" in n.upper() for n in sheet.notes):
        sheet.notes.append(f"-{AS4773_NOTE}")
    if has_ep:
        # The engaged pier as drawn: 350 along the wall x 230 (NCC 5.2.6) - Claude's own EP line may
        # not say which way it runs.
        for i, item in enumerate(sheet.schedule):
            if re.match(r"EP\d*$", item.tag.strip().upper()) and "ALONG THE WALL" not in item.text.upper():
                sheet.schedule[i] = item.model_copy(update={"text": EP_TEXT})
        if not any("5.2.6" in n for n in sheet.notes):
            sheet.notes.append(f"-{EP_NCC_NOTE}")
    strip_footing_pier_spacing(sheet)


DOUBLE_LEDGER_RULE = (
    "\n## Job option: double deck ledgers\n"
    "- Deck ledgers on this job are DOUBLE: 'LD1: 2/190x45 F7 TP DECK LEDGER' (2/240x45 F7 TP where the deck joists "
    "are deeper than 190), bolted through to the floor framing with M12 threaded rod at each end and max 600 centres. "
    "This overrides the single-ledger default.\n")


def _rules_for(job: JobInput) -> str:
    """The office rules this job runs with: its own (edited) rules or the defaults, plus the
    form options that change them (double deck ledgers)."""
    if not job.double_ledger:
        return job.office_rules
    return (job.office_rules.strip() or claude.OFFICE_RULES) + "\n" + DOUBLE_LEDGER_RULE


_LEDGER_SIZE = re.compile(r"(?<![/\d])(\d{2,3}\s*[xX]\s*\d{2})(?=\s+[^.]*?\bDECK\s+LEDGER)")


def double_ledgers(sheet: MarkupSheet) -> None:
    """Double deck ledgers (form option): every deck ledger size in the schedule and callouts
    reads '2/...' ('190x45 F7 TP DECK LEDGER' -> '2/190x45 F7 TP DECK LEDGER')."""
    def fix(text: str) -> str:
        return _LEDGER_SIZE.sub(lambda m: "2/" + m.group(1), text or "")
    for item in sheet.schedule:
        if re.match(r"LD\d", item.tag.strip().upper()) or "LEDGER" in item.text.upper():
            item.text = fix(item.text)
    sheet.elements = [e.model_copy(update={"text": fix(e.text)}) if e.text and "LEDGER" in e.text.upper() else e
                      for e in sheet.elements]


def _as_note(note: str) -> str:
    note = note.strip().upper()  # house style: notes in capitals
    return note if note.startswith("-") else f"-{note}"


_SPACING = re.compile(r"\b(?:AT\s+)?(?:MAX\.?\s+)?\d{3,4}\s*(?:MM\s*)?(?:CTRS|CENTRES|CENTERS|CRS)\b", re.I)


_REO = re.compile(r"\b\d+\s*/\s*[LN]\d{2}\s*TM?\b(?:\s+(?:TOP\s*(?:AND|&)\s*BOTTOM|TOP|BOTTOM|T&B))?|\bSL\d{2,3}\b(?:\s+TOP)?|\b[LN]\d{2}\s+(?:LIGS|LIGATURES)\b[^,.;]*", re.I)


def _abbrev(before: str) -> bool:
    """The full stop ending 'before' belongs to an abbreviation ('G.I', 'CL', 'NO'), not a sentence."""
    word = before.split()[-1] if before.split() else ""
    return "." in word or (word.isalpha() and len(word) <= 2) or word.upper() in ("CL", "NO", "APPROX", "MIN", "MAX")


def short_spec(text: str) -> str:
    """Schedule / legend text cut to the member type (size, grade, member, reinforcement)
    and its spacing: everything after the first note break ('. ', ' - ', ' (', '; ') goes,
    and a spacing given later is kept."""
    t = " ".join((text or "").split())
    cut = len(t)
    for sep in (". ", " - ", " – ", " (", "; ", " -- "):
        i = t.find(sep)
        # Too early to be the end of the member type ('TYPE (h) ...'), or a short code in
        # brackets that IS part of the type (one or two letters) ('PANEL TYPE (h)', 'TYPE (g)'): keep looking.
        while i != -1 and (i < 15 or (sep == " (" and re.match(r" \([A-Za-z]{1,2}\)", t[i:]))
                           or (sep == ". " and _abbrev(t[:i]))):
            i = t.find(sep, i + 1)
        if 0 < i < cut:
            cut = i
    head = t[:cut].rstrip(" .,;:-")
    rest = t[cut:]
    reo = [m.group(0).upper() for m in _REO.finditer(rest) if m.group(0).upper() not in head.upper()]
    if reo:  # footings / slabs: keep the reinforcement, it is part of the type
        head += ", " + ", ".join(dict.fromkeys(reo))
    if not _SPACING.search(head):
        m = _SPACING.search(rest)
        if m:
            sp = m.group(0).upper()
            head += " " + (sp if sp.startswith("AT") else "AT " + sp)
    return head or t


def _masonry(design: DesignAssessment) -> bool:
    if getattr(design, "masonry_walls", None):  # masonry on part of the new work
        return True
    text = f"{design.external_wall_type} {design.framing_material} {design.governing_standard}"
    return re.search(r"brick|masonry|block|veneer|AS ?3700|AS ?4773", text, re.I) is not None


def _stored_references(docs: list[RefDoc], progress: Callable[[str], None]):
    """Read each document's chosen pages from the reference store, transcribing (once,
    ever) any page not stored yet. Pages that can't be transcribed go as PDF pages.
    Returns (text references, [(name, pdf)] still to upload, warnings)."""
    refs: list[claude.Reference] = []
    files: list[tuple[str, bytes]] = []
    warnings: list[str] = []
    for d in docs:
        if not d.pages:
            continue
        key = refstore.doc_key(d.data)

        def transcribe(chunk: list[int], d=d) -> dict[int, str]:
            return claude.transcribe_reference_pages(d.stem, extract_pages(d.data, chunk), chunk)

        texts, new, failed = refstore.get_text(key, d.name, d.page_count, d.pages, transcribe, progress)
        reused = len(d.pages) - new - len(failed)
        parts = []
        if reused:
            parts.append(f"{reused} from stored extracts")
        if new:
            parts.append(f"{new} newly extracted and stored")
        if failed:
            parts.append(f"{len(failed)} sent as PDF pages")
        d.store = "; ".join(parts)
        if texts:
            refs.append(claude.Reference(title=f"{d.stem} (text extract of PDF pages {format_ranges(sorted(texts))})",
                                         text=refstore.as_text(d.stem, texts)))
        if failed:
            warnings.append(f"{d.stem}: pages {format_ranges(failed)} could not be extracted to text, so they "
                            "were sent as PDF pages (they will be tried again next time).")
            files.append((f"{d.stem} (pages {format_ranges(failed)} of {d.page_count}).pdf",
                          extract_pages(d.data, failed)))
    return refs, files, warnings


def run(job: JobInput, progress: Callable[[str], None] = lambda _: None) -> JobResult:
    log = usage.start()
    claude.set_office_rules(_rules_for(job))
    try:
        result = _run_all(job, progress, log)
    finally:
        s = _report_usage(log, "review")
    result.usage = s
    if job.office_rules.strip() and job.office_rules.strip() != claude.OFFICE_RULES:
        result.base_warnings.insert(0, "Office rules were edited for this job (the office defaults are unchanged)")
        result.compose_warnings()
    return result


def _report_usage(log: usage.UsageLog, what: str) -> dict:
    s = log.summary()
    print(f"[usage] {what} total: {len(s['calls'])} calls, est. ${s['cost_usd']:.2f}, "
          f"cache hit {s['cache_hit_rate']:.0%}", flush=True)
    for chk in s["cache_checks"]:
        mark = {True: "YES", False: "NO", None: "n/a"}[chk["ok"]]
        print(f"[cache] {chk['check']}: {mark} - {chk['detail']}", flush=True)
    return s


PREVIOUS_TITLE = "PREVIOUS MARK-UP OF THIS JOB (an earlier run - not a standard)"
PREVIOUS_DIRECTION = (
    "A PREVIOUS MARK-UP of this job is supplied (the document titled 'PREVIOUS MARK-UP OF THIS JOB'). Use it as "
    "the starting point: keep its member layout, tags, sizes and callouts where they are right, and correct "
    "anything that conflicts with the drawings, the geotechnical report, the office rules or this direction "
    "(this direction wins). Keep its callouts on the plan (each sheet carries its own callouts - don't move "
    "them into the notes). Do not copy its errors, and do not treat it as a standard.")


def flatten_markup(pdf: bytes, max_pages: int = 20) -> bytes:
    """A previous mark-up as Claude should see it: annotations and form fields baked into the
    page content (so every mark-up shows), at most max_pages pages."""
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    if doc.page_count > max_pages:
        doc.select(list(range(max_pages)))
    try:
        doc.bake(annots=True, widgets=True)
    except Exception:
        pass
    return doc.tobytes(garbage=3, deflate=True)


def options_used(job: JobInput) -> list[str]:
    """The form options a review runs with, as shown on its status card."""
    out = []
    if job.arete_title_block:
        out.append("title block")
    if job.notes_sheets:
        out.append("structural notes")
    if job.calc_sheet:
        out.append("calculation sheet")
    if job.details:
        out.append(f"details ({len(job.details)})")
    if job.double_ledger:
        out.append("double deck ledgers")
    if job.previous_markup:
        out.append("previous mark-up")
    if job.office_rules.strip():
        out.append("office rules edited")
    return out


def _check_options(job: JobInput, pdf: bytes) -> list[str]:
    """What was asked for on the form but is not in the PDF (never silent)."""
    out = []
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
        names = [w.field_name or "" for p in doc for w in p.widgets()]
    except Exception:
        return out
    if job.arete_title_block and not any(re.search(r"\(SSK-\d+\)$", n) for n in names):
        out.append("Title block was ticked but is not on the sheets - run the review again and tell the developer")
    if job.notes_sheets and not any(re.search(r"\(\d\)$", n) or n in ("ISSUE DATE - 1", "ADDRESS") for n in names):
        out.append("Structural notes were ticked but are not in the set - run the review again and tell the developer")
    return out


def _run_all(job: JobInput, progress: Callable[[str], None], log: usage.UsageLog) -> JobResult:
    progress("Rendering architectural drawings")
    pages = render_pages(job.arch_pdf, job.pages or None)
    if job.page_labels and len({lb.rsplit(" page ", 1)[0] for lb in job.page_labels}) > 1:
        for p in pages:  # several drawing sets: say which file each page came from
            if 0 < p.number <= len(job.page_labels):
                p.label = job.page_labels[p.number - 1]

    refs: list[claude.Reference] = []
    ref_warnings: list[str] = []
    files: list[tuple[str, bytes]] = []
    if job.references:
        context = (
            f"Construction: {job.construction}\nWind class: {job.wind_class or 'not given'}\n"
            f"Site class: {job.site_class or 'from geotech report'}\nEngineer's direction: {job.notes or 'none'}\n"
            "Drawing text (excerpt): " + " ".join(p.text for p in pages)[:3000]
        )
        files, ref_warnings = prepare(job.references, context, claude.select_reference_pages, MAX_REF_PAGES, progress)
        if refstore.enabled():
            refs, files, more = _stored_references(job.references, progress)
            ref_warnings += more
    text_refs = list(refs)
    if job.previous_markup:
        # An earlier mark-up of this job: sent with the references (uploaded once, kept for sheet
        # re-runs) and named in the direction as the starting point.
        files = list(files) + [(PREVIOUS_TITLE + ".pdf", job.previous_markup)]
        if PREVIOUS_DIRECTION not in job.notes:
            job.notes = (job.notes + "\n\n" + PREVIOUS_DIRECTION).strip()
    if files:
        progress(f"Uploading {len(files)} reference document(s)")
        refs += claude.upload_references(files)
    extra: dict = {"text_refs": [], "files": []}  # from the engineer's answers to step 2's requests
    try:
        result = _run(job, pages, refs, progress, extra)
        result.reference_pages = report(job.references)
        result.base_warnings = ref_warnings + result.base_warnings
        result.compose_warnings()
        result.ctx = RerunContext(job=job, pages=pages, text_refs=text_refs + extra["text_refs"],
                                  files=files + extra["files"], log=log)
        return result
    finally:
        claude.delete_references(refs)


def _apply_changes(job: JobInput, changes: dict | None) -> set[str]:
    """Apply the changes made while paused; returns which settings changed."""
    if not changes:
        return set()
    changed = set()
    if "notes" in changes and changes["notes"].strip() != job.notes.strip():
        job.notes = changes["notes"].strip()
        changed.add("notes")
    if "sheet_notes" in changes:
        new = [n.strip() for n in changes["sheet_notes"] if n.strip()]
        if new != job.sheet_notes:
            job.sheet_notes = new
            changed.add("sheet_notes")
    if changes.get("construction") and changes["construction"].strip() != job.construction:
        job.construction = changes["construction"].strip()
        changed.add("construction")
    if "sheets" in changes:
        new_sheets = [SheetKind(k) for k in changes["sheets"]]
        if new_sheets != job.sheets:
            job.sheets, job.combine_foundation = new_sheets, False
            changed.add("sheets")
    return changed


def _pause(job: JobInput, stage: str, progress: Callable[[str], None]) -> set[str]:
    if job.checkpoint is None:
        return set()
    try:
        changes = job.checkpoint(stage)
    except Exception as e:  # never lose the review over a pause
        print(f"[pause] {e!r}", flush=True)
        return set()
    changed = _apply_changes(job, changes)
    if changed:
        progress(f"Continuing with the changes ({', '.join(sorted(changed))})")
    return changed


def _run(job: JobInput, pages, refs, progress: Callable[[str], None], extra: dict | None = None) -> JobResult:
    progress("Step 1: reviewing geotechnical report and wind")
    geotech = claude.review_geotech(job.geotech_pdf, job.wind_class, job.site_class, refs, job.notes)
    _pause(job, "after step 1 (geotechnical review)", progress)

    extra = extra if extra is not None else {"text_refs": [], "files": []}

    def assess() -> tuple:
        progress("Step 2: reviewing architectural drawings")
        d = claude.assess_design(pages, geotech, job.construction, job.notes, refs)
        return _information(job, pages, refs, geotech, d, progress, extra)

    design, info_warnings = assess()
    # Changing the material / standard or the direction after the drawing review means redoing it.
    while _pause(job, "after step 2 (drawing review)", progress) & {"construction", "notes"}:
        design, info_warnings = assess()
    result = JobResult(geotech=geotech, design=design, references=[r.title for r in refs])
    result.base_warnings += info_warnings
    if job.on_result is not None:
        try:
            job.on_result(result)
        except Exception:
            pass
    # Claude's cross-reference of the plan and elevation views.
    result.base_warnings += [f"Plan vs elevations: {x}" for x in design.opening_crosscheck]
    result.base_warnings += [
        f"Plan vs elevation dimensions - {d.item}: plan {d.plan}, elevation {d.elevation}"
        + (f" ({d.note})" if d.note else "")
        for d in design.dimension_crosscheck if d.status.strip().lower().startswith("mismatch")
    ]
    # Firm (office) rules are enforced on the output, not just requested in the prompt.
    result.base_warnings += check_geotech([*geotech.recommendations, geotech.founding])
    result.base_warnings += apply_rules(design, "Design assessment")

    def make(kind: SheetKind) -> None:
        for attempt in (1, 2):  # one retry: a dropped stream or bad answer shouldn't lose the sheet
            try:
                _make_sheet(kind, job, pages, refs, result)
                return
            except Exception as e:  # keep the other sheets if one fails
                print(f"[sheet] {SHEET_TITLES[kind]} attempt {attempt} failed: {e!r}", flush=True)
                result.sheet_errors[kind] = str(e) or type(e).__name__

    def todo() -> list[SheetKind]:
        return [k for k in _wanted(job) if (k != SheetKind.ARTICULATION or _masonry(design))
                and k not in result.planned]

    def drop_unwanted() -> None:  # sheets unticked while paused
        wanted = set(_wanted(job))
        for k in list(result.planned):
            if k not in wanted:
                result.planned.pop(k, None)
                result.sheet_warnings.pop(k, None)
        for k in list(result.sheet_errors):
            if k not in wanted:
                result.sheet_errors.pop(k)

    first = True
    while True:
        kinds = todo()
        if kinds:
            if first:
                progress(f"Step 3: marking up sheets (1 of {len(kinds)})")
                make(kinds[0])  # first call warms the prompt cache for the rest
                kinds = kinds[1:]
                first = False
                if "sheets" in _pause(job, "after the first sheet", progress):
                    drop_unwanted()
                kinds = todo()
            if kinds:
                progress("Step 3: marking up remaining sheets" if result.planned else "Step 3: marking up sheets")
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for f in [usage.submit(pool, make, k) for k in kinds]:
                        f.result()
        changed = _pause(job, "before the PDF is built", progress)
        if "sheets" in changed:
            drop_unwanted()
        if not ("sheets" in changed and todo()):
            break
    if not result.planned and not result.sheet_errors:
        result.base_warnings.append("No sheets were produced (only the articulation joint sheet was selected and "
                                    "the walls aren't masonry, or no sheets were selected).")
    progress("Building mark-up PDF")
    _build(job, result)
    return result


_STD_DESIG = re.compile(r"\bAS\s*(?:/\s*NZS)?\s*(\d{4})(?:\s*[.:-]\s*(\d{1,2})(?!\d))?", re.I)


_STD_ITEM = re.compile(r"\b(?:TABLE|CLAUSE|FIGURE|SECTION)\s+\d+(?:\.\d+)*", re.I)


def _designations(text: str) -> set[tuple[str, str]]:
    """Standard designations named in text: 'AS 1684.2-2021 Table 8.18' -> {('1684', '2')}."""
    return {(m.group(1), m.group(2) or "") for m in _STD_DESIG.finditer(text or "")}


def _supplied_standard(req: InfoRequest, job: JobInput) -> list[RefDoc]:
    """The standard a request asks for, if it is already here: uploaded with this job, or kept in
    the reference store (with its PDF). Matched on the designation (AS 1684.2, AS 4055 ...); a
    request without a part number matches any part."""
    want = _designations(req.item)
    items = {re.sub(r"\s+", " ", m.group(0).upper()) for m in _STD_ITEM.finditer(req.item or "")}
    if not want and not items:
        return []

    def hit(name: str) -> bool:
        have = _designations(name)
        return any(n == wn and (not wp or p == wp) for wn, wp in want for n, p in have)

    def in_contents(data: bytes) -> bool:
        """A document named otherwise ('Bracing tables.pdf'): its title page, bookmarks and
        contents name the standard asked for and, where the request names one, its table /
        clause (e.g. AS 1684.2 ... TABLE 8.18)."""
        try:
            bookmarks, contents, pmap, _ = page_map(data)
        except Exception:
            return False
        text = f"{bookmarks}\n{contents}\n{pmap}"
        norm = re.sub(r"\s+", " ", text.upper())
        if want and not hit(text):
            return False
        return not items or any(i in norm for i in items)

    found = [d for d in job.references if d.data and (hit(d.name) or in_contents(d.data))]
    if refstore.enabled():
        seen = {refstore.doc_key(d.data) for d in found}
        try:
            for doc in refstore.list_documents():
                if doc["key"] in seen or not doc.get("has_pdf"):
                    continue
                named = any(hit(n) for n in doc["names"])
                got = refstore.load_pdf(doc["key"])
                if got is None or not (named or in_contents(got[1])):
                    continue
                found.append(RefDoc(got[0], got[1], got[2]))
                seen.add(doc["key"])
        except Exception as e:  # never lose the review over the store
            print(f"[info] reference store: {e!r}", flush=True)
    return found


def _information(job: JobInput, pages, refs: list, geotech: GeotechReview, design: DesignAssessment,
                 progress: Callable[[str], None], extra: dict) -> tuple[DesignAssessment, list[str]]:
    """Ask the engineer about the standards / documents / information step 2 says are missing.
    Yes: the uploads (standards are kept in the reference store, so they're read once) and any
    typed information are added and step 2 runs again with them. No: proceed with the stated
    assumption (recorded in the direction and assumptions). Ignore: proceed, nothing recorded
    on the sheets."""
    reqs: list[InfoRequest] = list(design.information_requests)
    if not reqs:
        return design, []
    warnings, direction, assumed = [], [], []
    typed = False  # information typed in as an answer
    std_docs: list[RefDoc] = []
    other_docs: list[RefDoc] = []
    # A standard asked for that is already here - uploaded with this job (the part needed was
    # not among the pages sent) or stored from an earlier review - is read from it, not asked for.
    ask_reqs = []
    for r in reqs:
        found = _supplied_standard(r, job) if r.kind == "standard" else []
        if found:
            for d in found:
                if all(refstore.doc_key(d.data) != refstore.doc_key(x.data) for x in std_docs):
                    std_docs.append(d)
            warnings.append(f"{r.item}: read from {', '.join(d.stem for d in found)} (already uploaded / stored - "
                            "not asked)")
        else:
            ask_reqs.append(r)
    answers: list[dict] = []
    if ask_reqs and job.ask is not None:
        progress("Waiting for your answers: more information requested")
        try:
            answers = job.ask([r.model_dump() for r in ask_reqs]) or []
        except Exception as e:  # never lose the review over the question
            print(f"[info] asking failed: {e!r}", flush=True)
    for i, r in enumerate(ask_reqs):
        a = answers[i] if i < len(answers) and answers[i] else {}
        ans = str(a.get("answer", "no")).lower()
        files = a.get("files") or []
        text = str(a.get("text") or "").strip()
        if ans == "yes" and (files or text):
            for name, data in files:
                try:
                    with pymupdf.open(stream=data, filetype="pdf") as d:
                        count = d.page_count
                except Exception:
                    warnings.append(f"{r.item}: '{name}' could not be opened as a PDF - not used")
                    continue
                (std_docs if r.kind == "standard" else other_docs).append(RefDoc(name, data, count))
            if text:
                direction.append(f"{r.item}: {text}")
                typed = True
            warnings.append(f"More information supplied: {r.item}"
                            + (f" ({', '.join(n for n, _ in files)})" if files else ""))
        elif ans == "ignore":
            warnings.append(f"Information request ignored: {r.item}")
        else:  # no (or yes with nothing supplied, or no answer)
            direction.append(f"{r.item} is NOT available - proceed with the assumption: {r.assumption}")
            assumed.append(f"{r.item} not available - assumed: {r.assumption}")
            warnings.append(f"Not available, assumed: {r.item} - {r.assumption}")
    if direction:
        job.notes = (f"{job.notes}\n" if job.notes else "") + \
            "Engineer's answers to the information requests:\n" + "\n".join(f"- {d}" for d in direction)
    new_refs: list = []
    if std_docs or other_docs:
        progress("Reading the additional documents")
        context = f"Needed for: {'; '.join(f'{r.item} ({r.why})' for r in reqs)}"
        files: list[tuple[str, bytes]] = []
        texts: list = []
        if other_docs:
            got, more = prepare(other_docs, context, claude.select_reference_pages, MAX_REF_PAGES // 2, progress)
            files += got
            warnings += more
        if std_docs:
            got, more = prepare(std_docs, context, claude.select_reference_pages, MAX_REF_PAGES // 2, progress)
            warnings += more
            if refstore.enabled():
                for d in std_docs:  # kept, so later reviews can tick it instead of uploading it again
                    try:
                        refstore.save_pdf(refstore.doc_key(d.data), d.name, d.data, d.page_count)
                    except OSError as e:
                        print(f"[refstore] could not store {d.name}: {e}", flush=True)
                # Its pages are transcribed once and kept as text (read from the store next time).
                texts, got, more = _stored_references(std_docs, progress)
                warnings += more
            files += got
        uploaded = claude.upload_references(files) if files else []
        new_refs = texts + uploaded
        refs.extend(new_refs)
        extra["text_refs"] += texts
        extra["files"] += files
        job.references += std_docs + other_docs
    if new_refs or typed:
        progress("Step 2 again: reviewing the drawings with the additional information")
        design = claude.assess_design(pages, geotech, job.construction, job.notes, refs)
    design.assumptions = list(design.assumptions) + [a for a in assumed if a not in design.assumptions]
    design.information_requests = reqs  # what was asked (not asked again)
    return design, warnings


_DRIVEWAY = re.compile(r"\bDRIVE\s?WAYS?\b", re.I)
_BY_OTHERS = re.compile(r"BY OTHERS|NOT PART OF|EXCLUDED|BY OWNER", re.I)


_SHOWER = re.compile(r"SHOWER|WET AREA|BATHROOM|ENSUITE", re.I)
_ON_SLAB = re.compile(r"BONDEK|SUSPENDED (?:CONCRETE )?SLAB|EXISTING (?:CONCRETE |FIRST FLOOR )?SLAB|"
                      r"FIRST FLOOR SLAB|UPPER FLOOR SLAB", re.I)
_FALLS_COVERED = re.compile(r"SET[- ]?DOWN|SCREED", re.I)
WET_ON_SLAB_NOTE = ("-WET AREAS / HOB-FREE SHOWER ON THE EXISTING SUSPENDED SLAB: PROVIDE A SET-DOWN OR TOPPING "
                    "SCREED FOR THE FALLS TO THE WATERSTOP. CONFIRM THE EXISTING SLAB THICKNESS, ITS CAPACITY FOR "
                    "THE ADDED SCREED AND TILE LOAD, AND ANY CUT FOR A SET-DOWN - ENGINEER TO CONFIRM.")


def wet_area_on_slab(design: DesignAssessment, sheet: MarkupSheet, title: str) -> list[str]:
    """Office practice: a shower / wet area on an existing suspended slab needs a set-down or
    screed for its falls - add the engineer check note if the sheet doesn't cover it."""
    text = design.model_dump_json()
    if not (_SHOWER.search(text) and _ON_SLAB.search(text)):
        return []
    if any(_FALLS_COVERED.search(n) for n in sheet.notes) or \
            any(_FALLS_COVERED.search(e.text or "") for e in sheet.elements if e.kind == "callout"):
        return []
    sheet.notes.append(WET_ON_SLAB_NOTE)
    return [f"{title}: wet area on an existing suspended slab - set-down / screed note added (engineer to confirm)"]


EP_TEXT = ("350 WIDE (ALONG THE WALL) x 230 BRICK ENGAGED PIER BONDED INTO BASE WALL (NCC 2022 HOUSING "
           "PROVISIONS 5.2.6)")
# The engineers' typical base-wall note (31 Pulfers Rd, Bruny Island ENG MUPS); the engaged piers
# along the wall and under the openings are also drawn (pdf._engaged_piers_infill).
BASE_WALL_NOTE = ("110 BRICK BASE WALL WITH ENGAGED PIERS AT MAX 1800 CTRS AND UNDER EACH SIDE OF EVERY WINDOW / "
                  "DOOR OPENING AND CONCENTRATED LOAD, TO MAX 1500 HIGH. WHERE GREATER THAN 1500 PROVIDE DOUBLE "
                  "BRICK TO MAX 2400 TOTAL HEIGHT. TYPICAL.")
_P1_1800 = re.compile(r"(BORED PIERS?\b[^.]*?\bMAX\s*)1800(\s*(?:MM\s*)?(?:CTRS|CENTRES))", re.I)


def strip_footing_pier_spacing(sheet: MarkupSheet) -> int:
    """Office practice: bored piers under strip footings / edge beams at corners, steps, AJs and MAX
    3000 centres (markup 67's 'P1 450 DIA BORED PIERS AT MAX 1800 CTRS AND AT CORNERS'). P schedule
    lines and callouts saying 1800 with corners / footing are put back to 3000. Returns how many."""
    n = 0

    def fix(text: str) -> str:
        nonlocal n
        if not re.search(r"CORNER|FOOTING|EDGE BEAM", text, re.I):
            return text
        new = _P1_1800.sub(r"\g<1>3000\g<2>", text)
        n += new != text
        return new
    for i, item in enumerate(sheet.schedule):
        if re.match(r"P\d*$", item.tag.strip().upper()):
            sheet.schedule[i] = item.model_copy(update={"text": fix(item.text)})
    for i, e in enumerate(sheet.elements):
        if e.text and (re.match(r"P\d*$", e.tag.strip().upper()) or re.match(r"\s*P\d+\b", e.text.upper())):
            sheet.elements[i] = e.model_copy(update={"text": fix(e.text)})
    return n
EP_NCC_NOTE = ("ENGAGED PIERS TO NCC 2022 HOUSING PROVISIONS 5.2.6: MAX 1.2 M HIGH, MAX 3 M CENTRES, 350 WIDE - WIDER "
               "THAN THE BEARER DEPTH, UNDER EACH SIDE OF WINDOW AND DOOR OPENINGS AND UNDER CONCENTRATED ROOF LOADS "
               "(GIRDER TRUSSES, ROOF BEAMS), SINGLE STOREY WITH ROOF FRAMING SPAN MAX 12 M, TIED (TIES TO 5.6.5) OR "
               "BONDED TO THE EXTERNAL MASONRY WALL, HOLLOW-CORE UNITS FILLED WITH GROUT, PIER FOOTINGS TO SECTION 4. "
               "OVER 1.2 M HIGH: ISOLATED PIERS (MIN 190x190, NCC FIGURE 5.5.6) OR ENGINEERED DESIGN.")
_NON_BEARING = re.compile(r"SKIRT|VENEER|NON[- ]?LOAD[- ]?BEARING|NOT\s+(?:A\s+)?LOAD[- ]?BEARING", re.I)


def non_bearing_footings(sheet: MarkupSheet) -> set[str]:
    """Strip footing tags (SF) under masonry that carries no floor framing - a brick veneer, a
    skirt / infill, anything described as non-loadbearing - from the schedule item, a callout or
    a note that names the tag. Engaged piers never go on these."""
    out = {s.tag.strip().upper() for s in sheet.schedule
           if re.match(r"SF\d*$", s.tag.strip().upper()) and _NON_BEARING.search(s.text)}
    texts = [e.text or "" for e in sheet.elements if e.kind == "callout"] + list(sheet.notes)
    # Sentence by sentence: the veneer / skirt words must be in the same sentence as the tag
    # ('...SLAB EDGES ON SF1 ON P1 PIERS. BRICK VENEER OVER ON EXTERNAL FACES.' says nothing about
    # SF1 being a veneer footing - markup 60 lost every engaged pier to that).
    sentences = [x for t in texts for x in re.split(r"(?<=\.)\s+|\n", t.upper()) if x.strip()]
    for t in sentences:
        if _NON_BEARING.search(t) and not re.search(r"ENGAGED\s+PIER", t):
            out |= set(re.findall(r"\b(SF\d+)\b", t))
    # A footing anything says carries the (loadbearing) brick base wall is a bearing footing.
    bearing = set()
    for t in sentences + [f"{s.tag.upper()} {s.text.upper()}" for s in sheet.schedule]:
        if re.search(r"BASE\s+WALL|(?<!NON-)(?<!NON )LOADBEARING|ENGAGED\s+PIER", t) and not re.search(
                r"NON[- ]?LOADBEARING|NOT\s+(?:A\s+)?LOADBEARING", t):
            bearing |= set(re.findall(r"\b(SF\d+)\b", t))
    return out - bearing
BEARER_PLATE_NOTE = ("BEARERS BEAR ON 190 BLOCKWORK / SLAB EDGE VIA 90x45 F7 TP WALL PLATE, M12 CHEMSET ANCHORS AT "
                     "MAX 900 CTRS. TYPICAL.")
_PIER_CTRS = re.compile(r"\s*(?:AT|@)\s*(?:MAX\.?\s*)?\d{3,4}\s*(?:mm\s*)?(?:MAX\.?\s*)?PIER\s+(?:CTRS|CENTRES)", re.I)


_PIER_REF = re.compile(r"\b(P\d+)\b\s+((?:\d{3,4}\s*(?:MM\s*)?(?:DIA\w*|SQ\w*|X\s*\d{3,4})|MASS\s+CONC|BORED|SCREW|"
                       r"BLOCK|PAD)[^.;:]*)", re.I)


def referenced_piers(sheet: MarkupSheet, title: str) -> list[str]:
    """A pier tag another item stands on ('BP2 ... ON P2 600 DIA MASS CONCRETE BORED PIER') but with
    no schedule line of its own (31 Saw Mill Court: P2 only in the BP2 line) gets one, from the
    fullest description given - placed after the other P lines. Returns warnings."""
    have = {x.tag.strip().upper() for x in sheet.schedule}
    texts = [f"{x.tag} {x.text}" for x in sheet.schedule] + [e.text or "" for e in sheet.elements] + list(sheet.notes)
    found: dict[str, str] = {}
    for t in texts:
        for tag, spec in _PIER_REF.findall(t or ""):
            tag = tag.upper()
            spec = re.split(r"\s+-\s+|\s+\(|,\s+(?:AT|WITH|UNDER|ENDS?)\b", spec.strip())[0].strip(" -,")
            if tag not in have and len(spec) > len(found.get(tag, "")):
                found[tag] = spec
    if not found:
        return []
    for tag, spec in sorted(found.items()):
        text = spec.upper()
        if "PIER" not in text:
            text += " PIER"
        if not re.search(r"\bTO\b|FOUNDED|INTO|\bON\b", text):  # the founding stratum the other piers state
            m = next((re.search(r"PIERS?\s+((?:TO|FOUNDED\s+(?:ON|IN|INTO))\s+[A-Z][A-Z ]*)$", x.text.upper().strip(" ."))
                      for x in sheet.schedule if re.fullmatch(r"P\d+", x.tag.strip().upper())), None)
            if m:
                text += " " + m.group(1).strip()
        last_p = max((i for i, x in enumerate(sheet.schedule) if re.fullmatch(r"P\d+", x.tag.strip().upper())),
                     default=-1)
        sheet.schedule.insert(last_p + 1 if last_p >= 0 else len(sheet.schedule), ScheduleItem(tag=tag, text=text))
    return [f"{title}: {', '.join(sorted(found))} named on the sheet but not in the schedule - added from the sheet's "
            f"own description ({'; '.join(f'{k}: {v}' for k, v in sorted(found.items()))}) - engineer to confirm"]


# A garage / carport slab on deep fill (office practice by fill depth): to 1.0 m a slab on fill compacted
# to AS 3798 Level 1; to 2.0 m that, with its edges on edge beams on bored piers; over 2.0 m or on
# uncontrolled fill a suspended slab on beams and piers, by the engineer.
SLAB_FILL_LEVEL1_MM, SLAB_FILL_EDGE_MM = 1000.0, 2000.0
_FILL_DEPTH = re.compile(r"(\d+(?:\.\d+)?)\s*(M|MM)\b\s+(?:OF\s+)?(?:[A-Z]+\s+){0,2}?FILL|FILL\b[^.;]{0,30}?"
                         r"(?:UP\s+TO\s+|ABOUT\s+|TO\s+)?(\d+(?:\.\d+)?)\s*(M|MM)\b(?:\s+DEEP)?", re.I)
_LEVEL1 = ("FILL PLACED AND COMPACTED TO AS 3798 LEVEL 1 (MAX 150 LAYERS, TOPSOIL AND ORGANICS STRIPPED), "
           "GEOTECHNICAL INSPECTION AND A COMPACTION CERTIFICATE BEFORE THE SLAB IS POURED")
_SLAB_FILL_OURS = re.compile(r"COMPACTION CERTIFICATE|FILL AS FORMWORK ONLY", re.I)


def _sentences(t: str) -> list[str]:
    return [x for x in re.split(r"(?<=\.)\s+", t or "") if x.strip()]


def garage_slab_on_fill(sheet: MarkupSheet, title: str) -> list[str]:
    """A slab the sheet says sits on fill (31 Saw Mill Court: 'GARAGE SLAB ON ABOUT 2 M OF FILL - ENGINEER
    TO CONFIRM; CONSIDER A SUSPENDED SLAB'): the open item is replaced by the office practice for the
    deepest fill stated - Level 1 compacted fill (to 1.0 m), plus edge beams on bored piers (to 2.0 m), or
    a suspended slab on beams and piers by the engineer (over 2.0 m, or uncontrolled fill). Returns
    warnings."""
    slabs = [x.tag.strip().upper() for x in sheet.schedule if re.fullmatch(r"S\d+", x.tag.strip().upper())]
    if not slabs:
        return []
    texts = list(sheet.notes) + [e.text or "" for e in sheet.elements if e.kind == "callout"]
    if any(_SLAB_FILL_OURS.search(t) for t in texts):
        return []
    depth, uncontrolled, tag = 0.0, False, None
    for t in texts:
        for sent in _sentences(t.upper()):
            if "FILL" not in sent or not re.search(r"SLAB|GARAGE|CARPORT", sent):
                continue
            for a, ua, b, ub in _FILL_DEPTH.findall(sent):
                v, u = (a, ua) if a else (b, ub)
                mm = float(v) * (1000 if u == "M" else 1)
                if 200 <= mm <= 10000:
                    depth = max(depth, mm)
            uncontrolled |= bool(re.search(r"UNCONTROLLED|NOT\s+CONTROLLED", sent))
            tag = tag or next((x for x in re.findall(r"\b(S\d+)\b", sent) if x in slabs), None)
    if not depth and not uncontrolled:
        return []
    tag = tag or next((x.tag.strip().upper() for x in sheet.schedule if x.tag.strip().upper() in slabs
                       and re.search(r"GARAGE|CARPORT", x.text, re.I)), slabs[0])
    d = f"ABOUT {depth / 1000:.1f} M OF FILL" if depth else "UNCONTROLLED FILL"
    if uncontrolled or depth > SLAB_FILL_EDGE_MM:
        band = "suspended slab on beams and piers, by the engineer"
        note = (f"-{tag} GARAGE SLAB OVER {d}: SUSPENDED REINFORCED CONCRETE SLAB ON BEAMS AND P1 BORED PIERS TO "
                "THE FOUNDING STRATUM, THE FILL AS FORMWORK ONLY - SLAB THICKNESS, REINFORCEMENT AND BEAM / PIER "
                "LAYOUT BY THE ENGINEER.")
        for i, x in enumerate(sheet.schedule):
            if x.tag.strip().upper() == tag:
                sheet.schedule[i] = x.model_copy(update={"text": "SUSPENDED REINFORCED SLAB ON BEAMS AND P1 PIERS - "
                                                                 "BY ENGINEER"})
    elif depth > SLAB_FILL_LEVEL1_MM:
        band = "slab on Level 1 fill with its edges on edge beams on bored piers"
        note = (f"-{tag} GARAGE SLAB ON {d}: {_LEVEL1}; SLAB EDGES ON 450 x 450 EDGE BEAMS (4/L11TM TOP AND "
                "BOTTOM) ON P1 BORED PIERS TO THE FOUNDING STRATUM AT CORNERS, DOOR JAMBS AND MAX 3000 CTRS; "
                "ISOLATION JOINT (10 ABELFLEX AND MASTIC) TO THE HOUSE FOOTINGS / BASE WALL.")
    else:
        band = "slab on Level 1 compacted fill"
        note = (f"-{tag} GARAGE SLAB ON {d}: {_LEVEL1}; ISOLATION JOINT (10 ABELFLEX AND MASTIC) TO THE HOUSE "
                "FOOTINGS / BASE WALL.")

    def open_item(sent):  # Claude's 'engineer to confirm / consider a suspended slab' and its fill spec
        u = sent.upper()
        return "FILL" in u and (re.search(r"SLAB|GARAGE|CARPORT", u) and re.search(r"CONFIRM|CONSIDER|ENGINEER", u)
                                or "3798" in u)
    kept = []
    for n in sheet.notes:
        rest = " ".join(x for x in _sentences(n) if not open_item(x)).strip()
        if rest and rest not in ("-", "."):
            kept.append(rest if rest.startswith("-") or not n.startswith("-") else "-" + rest)
    sheet.notes = kept + [note]
    sheet.elements = [e.model_copy(update={"text": " ".join(x for x in _sentences(e.text) if not open_item(x))})
                      if e.kind == "callout" and e.text and any(open_item(x) for x in _sentences(e.text)) else e
                      for e in sheet.elements]
    sheet.elements = [e for e in sheet.elements if not (e.kind == "callout" and not (e.text or "").strip())]
    out = [f"{title}: {tag} on {d.lower()} - {band} (office practice by fill depth, engineer to confirm)"]
    if "edge beams" in band:
        edges = [e for e in sheet.elements if e.kind == "member" and re.fullmatch(r"(SF|EB)\d+", e.tag.strip().upper())
                 and on_slab_edge(e.start, e.end, slab_boxes(sheet))]
        if len(edges) < 3:
            out.append(f"{title}: {tag} edges need edge beams on P1 piers - only {len(edges)} edge(s) of the slab have "
                       "a strip footing / edge beam drawn")
    return out


def bearer_spacing(sheet: MarkupSheet, title: str) -> list[str]:
    """Bearer schedule items give the bearer spacing, not the pier spacing ('AT 3000 PIER CTRS'
    is cut - the piers' spacing belongs with the piers)."""
    out = []
    for i, item in enumerate(sheet.schedule):
        if re.match(r"(B|DB)\d+$", item.tag.strip().upper()) and _PIER_CTRS.search(item.text):
            sheet.schedule[i] = item.model_copy(update={"text": _PIER_CTRS.sub("", item.text).strip()})
            out.append(item.tag.strip().upper())
    return [f"{title}: pier spacing removed from bearer schedule item(s) {', '.join(out)} - give the bearer "
            "spacing"] if out else []


def slab_boxes(sheet: MarkupSheet) -> list[tuple[float, float, float, float]]:
    """The slabs on a sheet (a slab is drawn as ONE member corner to corner, tag S1 ...), as
    normalised boxes (x1, y1, x2, y2)."""
    out = []
    for e in sheet.elements:
        if e.kind == "member" and re.fullmatch(r"S\d+", e.tag.strip().upper()):
            x1, x2 = sorted((e.start.x, e.end.x))
            y1, y2 = sorted((e.start.y, e.end.y))
            if x2 - x1 > 0.01 and y2 - y1 > 0.01:
                out.append((x1, y1, x2, y2))
    return out


def on_slab_edge(a, b, boxes, tol: float = 0.012) -> bool:
    """A footing line (normalised points with .x / .y) running along an edge of a slab box: the
    slab edge / block wall of a garage slab, not a brick base wall carrying floor framing."""
    for x1, y1, x2, y2 in boxes:
        if abs(a.y - b.y) <= tol and min(a.x, b.x) >= x1 - tol and max(a.x, b.x) <= x2 + tol and \
                any(abs((a.y + b.y) / 2 - y) <= tol for y in (y1, y2)):
            return True
        if abs(a.x - b.x) <= tol and min(a.y, b.y) >= y1 - tol and max(a.y, b.y) <= y2 + tol and \
                any(abs((a.x + b.x) / 2 - x) <= tol for x in (x1, x2)):
            return True
    return False


def engaged_piers(sheet: MarkupSheet, title: str, aspect: float = 1.414) -> list[str]:
    """Office practice: a bearer ending on a brick base wall (strip footing SF) bears on an
    engaged pier bonded into the wall. Each such bearer end gets an EP1, and EP1 goes in the
    schedule. An engaged pier needs no bored pier of its own but may sit on one: a footing P1
    already at the bearer end stays under the new EP1; any other pier there is re-tagged EP1.
    Returns warnings."""
    # Strip footings under a veneer, skirt or other non-loadbearing masonry carry no bearers: no
    # engaged piers there.
    skirt = non_bearing_footings(sheet)
    slabs = slab_boxes(sheet)
    # A strip footing round a slab (a garage on block walls) is a slab edge: bearer ends there sit
    # on a bolted wall plate, like an edge beam - no engaged piers.
    walls = [e for e in sheet.elements if e.kind == "member" and re.match(r"SF\d*$", e.tag.strip().upper())
             and e.tag.strip().upper() not in skirt and not on_slab_edge(e.start, e.end, slabs)]
    bearers = [e for e in sheet.elements if e.kind == "member" and re.match(r"B\d+$", e.tag.strip().upper())]
    if not walls or not bearers:
        return []

    def xy(p):
        return (p.x * aspect, p.y)

    def foot(pt, a, b):
        (px, py), (ax, ay), (bx, by) = xy(pt), xy(a), xy(b)
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 < 1e-12 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
        fx, fy = ax + dx * t, ay + dy * t
        return ((px - fx) ** 2 + (py - fy) ** 2) ** 0.5, Point(x=fx / aspect, y=fy)

    def dist(p, q):
        return (((p.x - q.x) * aspect) ** 2 + (p.y - q.y) ** 2) ** 0.5

    tol = 0.014
    added = retagged = 0
    new_els = []
    for b in bearers:
        for end in (b.start, b.end):
            best = min((foot(end, w.start, w.end) for w in walls), key=lambda r: r[0])
            if best[0] > tol:
                continue
            at = best[1]
            near = [e for e in sheet.elements + new_els if e.kind == "pier" and dist(e.start, at) <= tol]
            if any(re.match(r"EP\d*$", e.tag.strip().upper()) for e in near):
                continue
            if near and not any(re.match(r"P\d+$", e.tag.strip().upper()) for e in near):
                for e in near:
                    e.tag = "EP1"
                    retagged += 1
                continue
            new_els.append(Element(kind="pier", tag="EP1", start=at, end=at, text=""))
            added += 1
    # Bearer ends on a blockwork / slab-edge wall (EB) bear on a bolted wall plate - say so once.
    edge = [e for e in sheet.elements if e.kind == "member" and (re.match(r"EB\d*$", e.tag.strip().upper())
            or (re.match(r"SF\d*$", e.tag.strip().upper()) and on_slab_edge(e.start, e.end, slabs)))]
    plated = False
    if edge and not any(e.kind == "callout" and re.search(r"WALL PLATE", e.text or "", re.I) for e in sheet.elements):
        for b in bearers:
            for end in (b.start, b.end):
                d, at = min((foot(end, w.start, w.end) for w in edge), key=lambda r: r[0])
                if d <= tol and not plated:
                    new_els.append(Element(kind="callout", tag="", start=at, end=at, text=BEARER_PLATE_NOTE))
                    plated = True
    if not (added or retagged):
        sheet.elements += new_els
        return [f"{title}: wall plate callout added where a bearer bears on blockwork"] if plated else []
    sheet.elements += new_els
    if not any(s.tag.strip().upper() == "EP1" for s in sheet.schedule):
        sheet.schedule.append(ScheduleItem(tag="EP1", text=EP_TEXT))
    still = {e.tag.strip().upper() for e in sheet.elements}
    sheet.schedule = [s for s in sheet.schedule if s.tag.strip().upper() in still or not re.match(r"P\d+$", s.tag.strip().upper())]
    return [f"{title}: engaged piers EP1 at {added + retagged} bearer end(s) on the brick base walls "
            f"({added} added, {retagged} pier(s) re-tagged)"]


def perimeter_base_wall(sheet: MarkupSheet, title: str, tol: float = 0.012) -> list[str]:
    """Office practice: a suspended timber floor (house bearers B on the sheet) has a brick base
    wall on SF strip footings round its whole perimeter (decks excluded). Warn when there is no
    SF, or the SF runs don't close into a loop (a side is missing)."""
    if not any(e.kind == "member" and re.match(r"B\d+$", e.tag.strip().upper()) for e in sheet.elements):
        return []
    sf = [e for e in sheet.elements if e.kind == "member" and re.match(r"SF\d*$", e.tag.strip().upper())]
    if not sf:
        return [f"{title}: suspended timber floor with no strip footing - office practice is a brick base wall on "
                "an SF strip footing round the whole perimeter of the floor (decks excluded); check"]
    ends = [p for e in sf for p in (e.start, e.end)]

    def joined(p) -> bool:
        return sum(abs(p.x - q.x) <= tol and abs(p.y - q.y) <= tol for q in ends) >= 2 or any(
            _on_segment(p, e, tol) for e in sf if p is not e.start and p is not e.end)

    loose = sum(not joined(p) for p in ends)
    if loose:
        return [f"{title}: the strip footing doesn't close round the floor ({loose} loose end(s)) - office practice is "
                "a brick base wall round the whole perimeter of the new floor (decks excluded); check every side"]
    return []


def _on_segment(p, e: Element, tol: float) -> bool:
    ax, ay, bx, by = e.start.x, e.start.y, e.end.x, e.end.y
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < 1e-12:
        return False
    t = max(0.0, min(1.0, ((p.x - ax) * dx + (p.y - ay) * dy) / L2))
    return abs(p.x - (ax + dx * t)) <= tol and abs(p.y - (ay + dy * t)) <= tol


def drop_driveways(sheet: MarkupSheet, title: str) -> list[str]:
    """Office practice: driveways are ignored. Driveway slab members / schedule items,
    callouts and notes about a driveway are removed (a note that it is 'by others' stays)."""
    gone = {s.tag.strip().upper() for s in sheet.schedule if _DRIVEWAY.search(s.text)}
    before = len(sheet.elements) + len(sheet.schedule) + len(sheet.notes)
    sheet.schedule = [s for s in sheet.schedule if s.tag.strip().upper() not in gone]
    sheet.elements = [e for e in sheet.elements
                      if e.tag.strip().upper() not in gone
                      and not (e.kind in ("callout", "tag", "cloud") and _DRIVEWAY.search(e.text or ""))]
    sheet.notes = [n for n in sheet.notes if not _DRIVEWAY.search(n) or _BY_OTHERS.search(n)]
    removed = before - (len(sheet.elements) + len(sheet.schedule) + len(sheet.notes))
    return [f"{title}: {removed} driveway item(s) removed (driveways are not marked up)"] if removed else []


def ledger_tags(sheet: MarkupSheet, title: str) -> list[str]:
    """Office practice: ledgers are tagged LD, never L (lintels only). A ledger scheduled under
    an L tag ('L5: 140x45 F17/LVL LEDGER') is re-tagged LD with the same number where free
    (L5 -> LD5), everywhere on the sheet: members, schedule, callouts and notes."""
    used = {s.tag.strip().upper() for s in sheet.schedule} | {e.tag.strip().upper() for e in sheet.elements}
    renames: dict[str, str] = {}
    for item in sheet.schedule:
        tag = item.tag.strip().upper()
        m = re.fullmatch(r"L(\d+)", tag)
        if not m or not re.search(r"\bLEDGER", item.text, re.I) or re.search(r"\bLINTEL", item.text, re.I):
            continue
        new, n = f"LD{m.group(1)}", int(m.group(1))
        while new in used:
            n += 1
            new = f"LD{n}"
        used.add(new)
        renames[tag] = new
    if not renames:
        return []
    rx = re.compile(r"\b(" + "|".join(map(re.escape, renames)) + r")\b", re.I)

    def sub(text: str) -> str:
        return rx.sub(lambda m: renames[m.group(1).upper()], text or "")

    sheet.schedule = [s.model_copy(update={"tag": renames.get(s.tag.strip().upper(), s.tag)}) for s in sheet.schedule]
    sheet.elements = [e.model_copy(update={"tag": renames.get(e.tag.strip().upper(), e.tag), "text": sub(e.text)})
                      for e in sheet.elements]
    sheet.notes = [sub(n) for n in sheet.notes]
    return [f"{title}: ledger tag(s) {', '.join(f'{a} -> {b}' for a, b in renames.items())} "
            "(ledgers are tagged LD; L is for lintels)"]


CALLOUT_SHEETS = {SheetKind.ROOF, SheetKind.WALLS, SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR}
MIN_CALLOUTS = 3


def _make_sheet(kind: SheetKind, job: JobInput, pages, refs, result: JobResult, change: str = "") -> None:
    """Plan one sheet and store it (with its rule warnings) on the result. Raises on failure."""
    direction = job.notes
    if change:
        direction = (f"{direction}\n" if direction else "") + \
            f"Re-run of this sheet - the engineer asked for this change: {change}"
    if job.details and kind != SheetKind.ARTICULATION:
        listing = "; ".join(f"DETAIL {i} - {name.upper()}" for i, (name, _, _) in enumerate(job.details, 1))
        direction = (f"{direction}\n" if direction else "") + (
            f"This job's DETAILS sheet has these standard details: {listing}. In the callout of each member / "
            "element on this sheet that a detail applies to, add 'SEE DETAIL n' (its number above); don't "
            "reference a detail that doesn't apply.")
    sheet = claude.plan_sheet(kind, pages, result.geotech, result.design, refs, direction)
    n_call = sum(e.kind == "callout" for e in sheet.elements)
    has_members = any(e.kind in ("member", "pier", "column", "bracing") for e in sheet.elements)
    if kind in CALLOUT_SHEETS and has_members and n_call < MIN_CALLOUTS:
        # A plan sheet with (almost) no callouts - the notes alone don't point at the members.
        # Asked once more; the version with more callouts is kept.
        again = claude.plan_sheet(kind, pages, result.geotech, result.design, refs, (
            f"{direction}\n" if direction else "") + (
            f"This sheet came back with only {n_call} callout(s). Every plan sheet carries about 4-12 "
            "callouts ON THE PLAN, each pointing at the member / element it describes (sizes, fixings, "
            "conditions) - the construction notes for the key members go in callouts, not only in the notes."))
        if sum(e.kind == "callout" for e in again.elements) > n_call:
            sheet = again
    if kind != SheetKind.ARTICULATION:
        # Articulation / control joints belong on the elevation sheet only.
        dropped = [e for e in sheet.elements if e.kind == "member" and _joint(e.tag)]
        if dropped:
            sheet.elements = [e for e in sheet.elements if e not in dropped]
    result.sheet_warnings[kind] = apply_rules(sheet, SHEET_TITLES[kind])
    result.sheet_warnings[kind] += ledger_tags(sheet, SHEET_TITLES[kind])
    result.sheet_warnings[kind] += drop_driveways(sheet, SHEET_TITLES[kind])
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS) and getattr(result.design, "masonry_walls", None):
        has_footing = any(e.kind == "member" and re.match(r"(SF|EB)\d*$", e.tag.strip().upper()) for e in sheet.elements)
        if not has_footing:
            result.sheet_warnings[kind].append(
                f"{SHEET_TITLES[kind]}: the design has masonry walls ({'; '.join(result.design.masonry_walls)[:200]}) "
                "but no strip footing / edge beam is drawn under them - add one (re-run this sheet)")
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
        result.sheet_warnings[kind] += perimeter_base_wall(sheet, SHEET_TITLES[kind])
    if kind in (SheetKind.FOUNDATION, SheetKind.FLOOR):
        result.sheet_warnings[kind] += wet_area_on_slab(result.design, sheet, SHEET_TITLES[kind])
        try:
            pg = next((p for p in pages if getattr(p, "number", None) == sheet.source_page_number), None)
            aspect = (pg.width / pg.height) if pg is not None and getattr(pg, "width", 0) else 1.414
        except Exception:
            aspect = 1.414
        result.sheet_warnings[kind] += engaged_piers(sheet, SHEET_TITLES[kind], aspect)
        result.sheet_warnings[kind] += bearer_spacing(sheet, SHEET_TITLES[kind])
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS, SheetKind.FLOOR):
        result.sheet_warnings[kind] += referenced_piers(sheet, SHEET_TITLES[kind])
    if kind in (SheetKind.FOUNDATION, SheetKind.FOOTINGS):
        result.sheet_warnings[kind] += garage_slab_on_fill(sheet, SHEET_TITLES[kind])
    # House style: schedules list only the member type and spacing - no notes.
    sheet.schedule = [s.model_copy(update={"text": short_spec(s.text)}) for s in sheet.schedule]
    result.sheet_warnings[kind] += stock.check(sheet.schedule, SHEET_TITLES[kind], job.office_rules or None)
    sheet.legend = [s.model_copy(update={"text": short_spec(s.text)}) for s in sheet.legend]
    # Australian English on everything written on the sheet (catches American spellings).
    # Units in their SI case (450 mm, 27 kN, 0.8 kPa) and no value cited 'from memory'.
    sheet.notes = [spelling.tidy(n) for n in sheet.notes]
    sheet.classification = spelling.tidy(sheet.classification)
    sheet.elements = [e.model_copy(update={"text": spelling.tidy(e.text)}) for e in sheet.elements]
    sheet.schedule = [s.model_copy(update={"text": spelling.tidy(s.text)}) for s in sheet.schedule]
    sheet.legend = [s.model_copy(update={"text": spelling.tidy(s.text)}) for s in sheet.legend]
    result.planned[kind] = sheet
    result.sheets[kind] = sheet
    result.sheet_errors.pop(kind, None)


_SECTION = re.compile(r"(?:\d/)?\d{2,3}X\d{1,3}(?:\.\d+)?|\d{3}\s?PFC|\d{3}UB\d+(?:\.\d+)?")
_SAME_MEMBER = {"VB": "ROOFBEAM", "RB": "ROOFBEAM"}  # tag prefixes that name the same kind of member


def _retag(sheet: MarkupSheet, renames: dict[str, str]) -> None:
    rx = re.compile(r"(?<![A-Z0-9])(" + "|".join(map(re.escape, renames)) + r")(?![A-Z0-9])", re.I)

    def sub(text: str) -> str:
        return rx.sub(lambda m: renames[m.group(1).upper()], text or "")

    sheet.schedule = [s.model_copy(update={"tag": renames.get(s.tag.strip().upper(), s.tag)}) for s in sheet.schedule]
    sheet.elements = [e.model_copy(update={"tag": renames.get(e.tag.strip().upper(), e.tag), "text": sub(e.text)})
                      for e in sheet.elements]
    sheet.notes = [sub(n) for n in sheet.notes]


def consistent_tags(sheets: dict[SheetKind, MarkupSheet]) -> list[str]:
    """One tag per member across the set: a deck / verandah roof beam scheduled as VB1 on one
    sheet and RB1 (same section) on another takes the tag of the first sheet (roof before
    walls before footings) everywhere. Returns warnings naming each change."""
    first: dict[tuple[str, frozenset], str] = {}  # (member kind, sections) -> tag
    out = []
    for kind in SheetKind:
        sheet = sheets.get(kind)
        if sheet is None:
            continue
        renames: dict[str, str] = {}
        for item in sheet.schedule:
            tag = item.tag.strip().upper()
            m = re.match(r"([A-Z]+)\d+$", tag)
            group = _SAME_MEMBER.get(m.group(1)) if m else None
            sections = frozenset(_SECTION.findall(item.text.upper()))
            if not group or not sections:
                continue
            key = (group, sections)
            if key in first and first[key] != tag:
                renames[tag] = first[key]
            else:
                first.setdefault(key, tag)
        used = {s.tag.strip().upper() for s in sheet.schedule} - set(renames)
        renames = {a: b for a, b in renames.items() if b not in used}  # never merge two members
        if renames:
            _retag(sheet, renames)
            out.append(f"{SHEET_TITLES[kind]}: tag(s) {', '.join(f'{a} -> {b}' for a, b in renames.items())} "
                       "to match the other sheets (one tag per member)")
    return out


# Words in a detail's name -> the tag prefixes of the members it applies to.
_DETAIL_WORDS = [
    (r"ENGAGED\s+PIER", ("EP",)), (r"BRICK\s+PIER|ISOLATED\s+PIER", ("BP",)),
    (r"BORED\s+PIER|\bPIER\b", ("P",)), (r"STRIP\s+FOOTING", ("SF",)), (r"EDGE\s+BEAM", ("EB",)),
    (r"INTERNAL\s+BEAM", ("IB",)), (r"\bSLAB\b", ("S",)), (r"LINTEL", ("L", "SL")), (r"DECK\s+BEARER", ("DB",)), (r"STRINGER", ("ST",)),
    (r"BEARER", ("B",)), (r"LEDGER", ("LD",)), (r"JOIST", ("J",)), (r"RAFTER", ("R",)),
    (r"VERANDAH\s+BEAM|ROOF\s+BEAM", ("VB", "RB")), (r"COLUMN|\bPOST\b", ("C",)), (r"DOUBLE\s+STUD", ("DS",)),
]


def _detail_tags(name: str, tags: set[str]) -> list[str]:
    """Tags on a sheet that a detail (by its name) applies to: tags named in it (EP1), else
    every tag with a prefix its words point to (PIER -> P1, P2)."""
    up = name.upper()
    named = [t for t in tags if re.search(rf"(?<![A-Z0-9]){re.escape(t)}(?![A-Z0-9])", up)]
    if named:
        return sorted(named)
    for rx, prefixes in _DETAIL_WORDS:
        if re.search(rx, up):
            return sorted(t for t in tags if (m := re.fullmatch(r"([A-Z]+)\d*", t)) and m.group(1) in prefixes)
    return []


def detail_callouts(sheet: MarkupSheet, details: list) -> int:
    """'SEE DETAIL n' on the mark-up for each detail that applies to a member on this sheet,
    where Claude hasn't already referenced it: one callout at the first such member. Returns
    how many were added."""
    tags = {e.tag.strip().upper() for e in sheet.elements if e.kind in ("member", "pier", "column", "bracing")
            and e.tag.strip()}
    said = " ".join([e.text or "" for e in sheet.elements] + list(sheet.notes)).upper()
    added = 0
    for i, (name, _, _) in enumerate(details, 1):
        if re.search(rf"DETAIL\s*{i}(?!\d)", said):
            continue
        hit = _detail_tags(name, tags)
        if not hit:
            continue
        at = next(e for e in sheet.elements if e.tag.strip().upper() in hit
                  and e.kind in ("member", "pier", "column", "bracing"))
        pt = Point(x=(at.start.x + at.end.x) / 2, y=(at.start.y + at.end.y) / 2)
        sheet.elements.append(Element(kind="callout", tag="", start=pt, end=pt,
                                      text=f"{'/'.join(hit[:3])}: SEE DETAIL {i} - {name.upper()}"))
        added += 1
    return added


def draft_pdf(job: JobInput, result: JobResult) -> tuple[bytes, int]:
    """The sheets finished so far as a PDF marked DRAFT, without touching the running review
    (works on copies). Returns (pdf, number of mark-up sheets)."""
    planned = dict(result.planned)  # snapshot: sheets still being drawn may add to it
    sheets = {k: planned[k].model_copy(deep=True) for k in SheetKind if k in planned}
    for kind, sheet in sheets.items():
        have = {_norm(n) for n in sheet.notes}
        sheet.notes += [_as_note(n) for n in job.sheet_notes if _norm(n) not in have]
        office_notes(kind, sheet, result.references, _wind_class(job, result), result.design)
        if job.double_ledger:
            double_ledgers(sheet)
        if job.details and kind != SheetKind.ARTICULATION:
            detail_callouts(sheet, job.details)
    consistent_tags(sheets)
    pdf, _ = build_markup_pdf(job.arch_pdf, job.project, result.geotech, result.design, sheets, result.references,
                              job_no=job.job_no, rev=job.rev, made_by=job.made_by, calc_sheet=job.calc_sheet,
                              arete_title_block=job.arete_title_block, client=job.client, details=job.details,
                              notes_sheets=job.notes_sheets, title_fields=job.title_fields)
    return stamp_draft(pdf), len(sheets)


def stamp_draft(pdf: bytes) -> bytes:
    """'DRAFT - REVIEW IN PROGRESS' in red at the top right of every page."""
    import pymupdf as _pm
    doc = _pm.open(stream=pdf, filetype="pdf")
    for page in doc:
        r = page.rect
        a = page.add_freetext_annot(_pm.Rect(r.x1 - 330, 12, r.x1 - 14, 44), "DRAFT - REVIEW IN PROGRESS",
                                    fontsize=16, fontname="Helv", text_color=(0.85, 0, 0), align=2)
        a.set_info(title="Resi Mark-Up Tool", subject="Draft")
        a.update()
    return doc.tobytes(garbage=3, deflate=True)


def _build(job: JobInput, result: JobResult) -> None:
    result.sheets = {k: result.planned[k].model_copy(deep=True) for k in SheetKind if k in result.planned}
    # The engineer's own notes go on every sheet word for word (after the rules, so they are
    # never rewritten), skipping any Claude already wrote. Added here, at build time, so notes
    # changed while the review was paused reach every sheet.
    for kind, sheet in result.sheets.items():
        have = {_norm(n) for n in sheet.notes}
        sheet.notes += [_as_note(n) for n in job.sheet_notes if _norm(n) not in have]
        office_notes(kind, sheet, result.references, _wind_class(job, result), result.design)
        if job.double_ledger:
            double_ledgers(sheet)
        if job.details and kind != SheetKind.ARTICULATION:
            detail_callouts(sheet, job.details)
    retagged = consistent_tags(result.sheets)
    result.pdf, result.build_warnings = build_markup_pdf(
        job.arch_pdf,
        job.project,
        result.geotech,
        result.design,
        result.sheets,
        result.references,
        job_no=job.job_no,
        rev=job.rev,
        made_by=job.made_by,
        calc_sheet=job.calc_sheet,
        arete_title_block=job.arete_title_block,
        client=job.client,
        details=job.details,
        notes_sheets=job.notes_sheets,
        title_fields=job.title_fields,
    )
    result.build_warnings = retagged + result.build_warnings + _check_options(job, result.pdf)
    result.compose_warnings()


def _wanted(job: JobInput) -> list[SheetKind]:
    """Sheets to produce, in drawing order: footings and floor become one FOOTING & FLOOR
    sheet when combining is ticked and both are wanted."""
    split = (SheetKind.FOOTINGS, SheetKind.FLOOR)
    if job.sheets:
        wanted = list(job.sheets)
        if SheetKind.FOUNDATION in wanted:  # the combined sheet covers both
            wanted = [k for k in wanted if k not in split]
    else:  # no choice given (API clients): every sheet
        wanted = [k for k in SheetKind if k != SheetKind.FOUNDATION]
    if job.combine_foundation and all(k in wanted for k in split):
        wanted = [k for k in wanted if k not in split] + [SheetKind.FOUNDATION]
    return [k for k in SheetKind if k in wanted]


def can_rerun(result: JobResult, kind: SheetKind) -> bool:
    """Sheets offered for re-run / adding: those made, plus the others for this review's
    combine-footings-and-floor choice."""
    if result.ctx is None or (kind == SheetKind.ARTICULATION and not _masonry(result.design)):
        return False
    if kind in result.sheets:
        return True
    split = (SheetKind.FOOTINGS, SheetKind.FLOOR)
    if SheetKind.FOUNDATION in result.sheets:
        combined = True  # footings and floor already on one sheet: don't offer them again
    elif any(k in result.sheets for k in split):
        combined = False  # one of them made on its own: offer the other on its own
    else:
        job = result.ctx.job
        combined = SheetKind.FOUNDATION in job.sheets or (
            not any(k in job.sheets for k in split) and job.combine_foundation)
    return kind not in split if combined else kind != SheetKind.FOUNDATION


def rerun_sheet(result: JobResult, kind: SheetKind, change: str = "",
                progress: Callable[[str], None] = lambda _: None) -> None:
    """Re-plan one sheet from the stored review (geotech + design assessment are not
    repeated) and rebuild the PDF. If the re-run fails the previous sheet is kept."""
    ctx = result.ctx
    assert ctx is not None
    usage.use(ctx.log)  # the re-run's calls count toward this review's usage
    claude.set_office_rules(_rules_for(ctx.job))  # the job's own rules, if edited
    title = SHEET_TITLES[kind]
    refs = list(ctx.text_refs)
    uploaded: list = []
    entry = {"sheet": title, "note": change, "ok": True, "detail": ""}
    try:
        if ctx.files:
            progress(f"Re-running {title}: uploading reference pages")
            uploaded = claude.upload_references(ctx.files)
        progress(f"Re-running {title}")
        n0 = len(ctx.log.calls)
        try:
            _make_sheet(kind, ctx.job, ctx.pages, refs + uploaded, result, change)
            cost = sum(c.cost_usd or 0 for c in ctx.log.calls[n0:])
            entry["detail"] = f"re-run complete (est. US${cost:.2f})"
        except Exception as e:
            entry.update(ok=False, detail=(f"re-run failed ({e or type(e).__name__}); "
                                           + ("the previous version is kept" if kind in result.sheets
                                              else "sheet still not produced")))
            if kind not in result.sheets:
                result.sheet_errors[kind] = str(e) or type(e).__name__
    finally:
        claude.delete_references(uploaded)
    progress("Rebuilding mark-up PDF")
    _build(ctx.job, result)
    result.reruns.append(entry)
    result.usage = _report_usage(ctx.log, f"review + re-run of {title}")
