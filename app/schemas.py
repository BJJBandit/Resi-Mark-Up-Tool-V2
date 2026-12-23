"""Structured-output schemas for each review step.

Kept deliberately flat and simple: the API compiles each schema into a grammar
with a size limit, and nullable unions / enums are what make it grow. So every
field is required, values that may be missing are plain strings ("not stated"),
and allowed values are listed in descriptions rather than as enums.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


NS = 'Use "not stated" when the documents do not give it.'

# ---------------------------------------------------------------------------
# Step 1 - geotechnical report and wind
# ---------------------------------------------------------------------------


class GeotechReview(Strict):
    report_provided: bool
    site_classification: str = Field(
        description="AS 2870 site class: A, S, M, M-D, H1, H1-D, H2, H2-D, E, E-D, P or Unknown."
    )
    ys: str = Field(description=f"Characteristic surface movement, e.g. '30 mm'. {NS}")
    bearing_capacity: str = Field(description=f"Allowable bearing pressure, e.g. '100 kPa at 500 mm'. {NS}")
    founding: str = Field(description=f"Recommended founding depth and material. {NS}")
    fill: str = Field(description=f"Fill presence and depth. {NS}")
    groundwater: str = Field(description=NS)
    trees_or_moisture: str = Field(description=f"Trees / abnormal moisture conditions. {NS}")
    wind_classification: str = Field(
        description="AS 4055 wind class (e.g. N2, C1). Use the user-provided value if given, else 'not provided'."
    )
    wind_source: str = Field(description="user, report, drawings or not_provided.")
    recommendations: list[str]
    concerns: list[str] = Field(description="Issues the engineer must resolve.")


# ---------------------------------------------------------------------------
# Step 2 - architectural review / design assessment
# ---------------------------------------------------------------------------


class PageRole(Strict):
    page_number: int = Field(description="1-based page number in the architectural set.")
    title: str
    kind: str = Field(description="site plan, floor plan, roof plan, elevation, section, detail, notes or other.")
    scale: str = Field(default="", description="The scale of this drawing, looked for in this order: the sheet's "
                       "TITLE BLOCK ('Scale 1:100', '1:100 @ A1'); if it says 'as indicated' / gives none, the scale "
                       "printed under or beside the view ('GROUND FLOOR PLAN 1:100'); if neither, the scale a "
                       "dimension string gives (its figure against the length of its dimension line) - then say "
                       "'from dimensions'. With the paper size when given, e.g. '1:100 @ A1', '1:200 @ A3', "
                       "'1:100'. Not falls, grades or slopes ('1:80 fall', 'max 1:4'). 'not shown' if none.")


class LoadPathStep(Strict):
    element: str
    carries: str
    transfers_to: str


class BracingWall(Strict):
    location: str
    bracing_type: str = Field(description="e.g. AS 1684 Table 8.18 type (g) ply.")
    capacity: str = Field(description="e.g. '6.4 kN'.")


class DimCheck(Strict):
    item: str = Field(description="What was compared, e.g. 'OVERALL LENGTH - NORTH ELEVATION vs PLAN', "
                      "'ALFRESCO ROOF EXTENT - EAST ELEVATION vs PLAN', 'WALL HEIGHT (FFL TO CEILING)'.")
    plan: str = Field(description="Value on the proposed plan view(s) (or roof plan), with units, or 'not shown'.")
    elevation: str = Field(description="Value on the proposed elevation, with units, or 'not shown'.")
    status: str = Field(description="match, mismatch, or not shown.")
    note: str = Field(description="Short explanation; for a mismatch say which drawing is likely wrong if clear.")


class RackingCase(Strict):
    wind_direction: str = Field(description="Which faces the wind acts on, e.g. 'Wind on the long NE / SW faces'.")
    bracing_walls: Literal["across the page", "up the page"] = Field(
        description="Direction, on the wall framing plan as drawn, of the walls whose bracing resists this force "
        "(they run parallel to the wind): 'across the page' = left-right walls, 'up the page' = top-bottom walls.")
    storey: str = Field(description="e.g. 'single storey', 'lower of two storeys'.")
    width_m: float = Field(description="Building width W used for the pressure table (m).")
    roof_pitch_deg: float
    area_working: str = Field(description="How the area of elevation was worked out, to AS 1684.2 Cl 8.3.3 / "
                              "Fig 8.2: dimensions and parts, e.g. 'walls 14.1 x 1.2 (half wall height) = 16.9; "
                              "roof 14.1 x 1.6 = 22.6; gable 0.5 x 8.0 x 1.7 = 6.8'.")
    area_m2: float
    pressure_kpa: float = Field(description="Wind pressure on the area of elevation (kPa).")
    pressure_ref: str = Field(description="Table and inputs, e.g. 'AS 1684.2 Table 8.2: N2, W 8.0 m, pitch 22.5, "
                              "hip roof'. Where the table was not supplied add 'engineer to confirm' (never 'from memory').")
    force_kn: float = Field(description="Racking force = area x pressure (kN).")


class BracingCapacity(Strict):
    type: str = Field(description="Bracing type label as used on the legend and tags, e.g. 'h(b)', 'g', 'd'.")
    description: str
    kn_per_m: float = Field(description="Capacity per metre of bracing wall (kN/m).")
    ref: str = Field(description="e.g. 'AS 1684.2 Table 8.18 (h)'; where the table was not supplied add "
                     "'engineer to confirm' (never 'from memory').")


class CalcItem(Strict):
    topic: str = Field(description="e.g. 'Roof load width - SW wall', 'Lintel L3 - SD2121', 'Bearer B1'.")
    basis: str = Field(description="Standard, clause / table and the inputs used.")
    working: str = Field(description="The working: values read from the table / the arithmetic.")
    result: str


class InfoRequest(Strict):
    item: str = Field(description="What is needed, e.g. 'AS 1684.2 Table 8.18 (bracing capacities)', "
                      "'Truss layout with girder positions', 'BAL report'.")
    kind: Literal["standard", "document", "information"] = Field(
        description="standard = a standard / guide / table; document = a project document (truss layout, "
        "survey, BAL report, engineering for an existing structure ...); information = a fact the engineer "
        "can type (e.g. ceiling height, roof cladding).")
    why: str = Field(description="What in the design depends on it.")
    assumption: str = Field(description="What will be assumed if it is not available.")


class DesignAssessment(Strict):
    project_summary: str
    pages: list[PageRole]

    roof_form: str = Field(description="gable, hip, skillion, flat, combination ...")
    roof_construction: str = Field(description="pitched rafters, trusses, skillion rafters, flat deck or mixed.")
    roof_pitch: str
    roof_cladding: str = Field(description="Cladding and whether sheet or tile.")
    deck_areas: list[str] = Field(description="Decks / verandahs / balconies and how they are framed and roofed.")

    external_wall_type: str = Field(description="e.g. brick veneer, clad timber frame, double brick, blockwork.")
    masonry_walls: list[str] = Field(
        default_factory=list,
        description="Every NEW wall (or part of one) built in masonry - brick, block, stone, reclaimed brick - as "
        "shown on the elevations / sections and their material tags or legend (e.g. 'MA - masonry, reclaimed red "
        "brick'), each with its location, extent and openings, e.g. 'Link south wall (office, W01): reclaimed red "
        "brick (MA) outer skin full height, 1900 long'. Empty if the new work has no masonry. Existing walls are "
        "not listed.")
    internal_wall_type: str
    framing_material: str = Field(description="timber, light gauge steel, masonry, concrete block or mixed.")
    governing_standard: str = Field(description="e.g. AS 1684.2, NASH, AS 3700, AS 4773.")
    storeys: int = Field(description="Storeys with NEW structure (floors on which new framing is built, ground floor "
                         "= 1): each floor above the ground floor gets its own floor and wall framing sheets. An "
                         "alteration to a two-storey house with new work on the ground floor only is 1.")
    wall_height: str

    load_paths: list[LoadPathStep]

    footing_system: str = Field(description="e.g. waffle raft, stiffened raft, strip footings, piers.")
    footing_site_class_used: str
    footing_as2870_basis: str = Field(description="AS 2870 clause / figure / table basis for the selection.")
    footing_details: list[str] = Field(description="Edge beams, internal beams, slab thickness, mesh, special requirements.")

    wind_classification_used: str
    racking_summary: str = Field(description="Racking force basis per the relevant standard.")
    racking: list[RackingCase] = Field(
        default_factory=list,
        description="Racking force for each wind direction (and storey) - the bracing calculation.")
    bracing_capacities: list[BracingCapacity] = Field(
        default_factory=list, description="Capacity of each bracing type used (AS 1684.2 Table 8.18).")
    bracing_walls: list[BracingWall]
    tie_down: str
    lintels_and_beams: list[str]
    articulation_and_control_joints: list[str]

    floor_system: str = Field(description="slab on ground, suspended timber, suspended steel, suspended slab or mixed.")
    floor_description: str

    assumptions: list[str]
    engineer_checks: list[str] = Field(description="Items needing confirmation by the design engineer.")
    dimension_crosscheck: list[DimCheck] = Field(
        description="Proposed plan view dimensions compared with the proposed elevations, including "
        "the extent of closed / covered roof areas."
    )
    opening_crosscheck: list[str] = Field(
        description="Each discrepancy found when cross-referencing the plan and elevation views for "
        "openings (code, size, position, which elevation / wall), one per line. Empty if they agree."
    )
    calculations: list[CalcItem] = Field(
        default_factory=list,
        description="Calculation sheet entries for the key design decisions (max ~12): roof load widths, "
        "lintels / beams by span and load, bearers / joists / rafters, columns, footing and slab selection, "
        "tie-down. Each with its basis (standard, clause / table), working and result. Load each member "
        "the way the support layout in this assessment carries it (e.g. a wall that sits on a base wall / "
        "strip footing adds nothing to a bearer; check the bearer under the loadbearing wall that does sit "
        "on it); state each beam's span as 'SPAN x.x m' for the longest span between its supports.")
    information_requests: list[InfoRequest] = Field(
        default_factory=list,
        description="Standards, documents or information NOT supplied that the design depends on - every "
        "input assumed because the documents don't show it (max 8, most important first). Empty only if "
        "everything needed was supplied.")


# ---------------------------------------------------------------------------
# Step 3 - mark-up sheets
# ---------------------------------------------------------------------------


class SheetKind(str, Enum):
    LOAD_PATHS = "load_paths"
    ROOF = "roof"
    WALLS = "walls"
    FOUNDATION = "foundation"  # footings and floor framing / slab on one sheet (when combined)
    FOOTINGS = "footings"
    FLOOR = "floor"
    ARTICULATION = "articulation"  # masonry jobs only; drawn on the elevations
    # The floors above the ground floor, each on its own sheet (made when the drawing review finds
    # that many storeys and the ground floor sheet is wanted): floor framing and wall framing.
    FLOOR_1 = "floor_first"
    WALLS_1 = "walls_first"
    FLOOR_2 = "floor_second"
    WALLS_2 = "walls_second"


LEVEL_NAMES = ["GROUND FLOOR", "FIRST FLOOR", "SECOND FLOOR"]
# Upper floor sheet -> (the ground floor sheet it repeats, level: 1 first floor, 2 second floor)
UPPER_SHEETS: dict["SheetKind", tuple["SheetKind", int]] = {
    SheetKind.FLOOR_1: (SheetKind.FLOOR, 1), SheetKind.WALLS_1: (SheetKind.WALLS, 1),
    SheetKind.FLOOR_2: (SheetKind.FLOOR, 2), SheetKind.WALLS_2: (SheetKind.WALLS, 2),
}


def base_kind(kind: "SheetKind") -> "SheetKind":
    """The ground floor sheet an upper floor sheet repeats (the sheet itself otherwise)."""
    return UPPER_SHEETS.get(kind, (kind, 0))[0]


def sheet_level(kind: "SheetKind") -> int:
    return UPPER_SHEETS.get(kind, (kind, 0))[1]


def upper_sheets(kind: "SheetKind", storeys: int) -> list["SheetKind"]:
    """The upper floor sheets that go with a ground floor sheet for this many storeys
    (floor framing for FLOOR / FOUNDATION, wall framing for WALLS)."""
    base = SheetKind.FLOOR if kind in (SheetKind.FLOOR, SheetKind.FOUNDATION) else kind
    return [k for k, (b, lvl) in UPPER_SHEETS.items() if b == base and lvl < max(1, storeys)]


SHEET_TITLES: dict[SheetKind, str] = {
    SheetKind.LOAD_PATHS: "LOAD PATH PLAN",
    SheetKind.ROOF: "ROOF FRAMING PLAN",
    SheetKind.WALLS: "WALL FRAMING PLAN",
    SheetKind.FOUNDATION: "FOOTING & FLOOR PLAN",
    SheetKind.FOOTINGS: "FOOTING PLAN",
    SheetKind.FLOOR: "FLOOR FRAMING PLAN",
    SheetKind.ARTICULATION: "ARTICULATION JOINT ELEVATIONS",
    SheetKind.FLOOR_1: "FLOOR FRAMING PLAN - FIRST FLOOR",
    SheetKind.WALLS_1: "WALL FRAMING PLAN - FIRST FLOOR",
    SheetKind.FLOOR_2: "FLOOR FRAMING PLAN - SECOND FLOOR",
    SheetKind.WALLS_2: "WALL FRAMING PLAN - SECOND FLOOR",
}


class Point(Strict):
    x: float = Field(description="Normalised 0-1 across the source page image width.")
    y: float = Field(description="Normalised 0-1 down the source page image height.")


class Element(Strict):
    kind: Literal["member", "span", "pier", "column", "bracing", "cloud", "callout", "tag"] = Field(
        description=(
            "member: thick line along a structural member (bearer, lintel, beam, footing) from start to end. "
            "span: double-arrow line showing span / load direction (joists, rafters, trusses). "
            "pier: bored pier / pad at start. column: post / column at start. "
            "bracing: line along a bracing wall panel from start to end. "
            "cloud: revision cloud around the box start-end. "
            "callout: note text with a leader arrow pointing at start. "
            "tag: text label placed at start."
        )
    )
    tag: str = Field(
        description="Schedule tag, e.g. B1, J1, L2, VB1, R1, C1, DS, EB1, P1, LP1. "
        "For bracing use the type and length, e.g. 'h(b) - 900', 'g - 600', 'd - 2400'. Empty for callouts."
    )
    start: Point
    end: Point = Field(description="End point for member / span / bracing / cloud; same as start otherwise.")
    text: str = Field(description="Callout or tag text in UPPERCASE; empty for other kinds.")


class ScheduleItem(Strict):
    tag: str = Field(description="e.g. B1, L2, C1, or a bracing type such as h(b), g, d.")
    text: str = Field(description="UPPERCASE description, e.g. '2/240x45 F7 TP CONTINUOUS BEARER'.")


class Box(Strict):
    x1: float
    y1: float
    x2: float
    y2: float


class MarkupSheet(Strict):
    source_page_number: int = Field(description="1-based page of the architectural set to mark up: the FLOOR PLAN "
                                    "of the level being framed - the same page for the roof, wall, footing and floor "
                                    "sheets (the walls that carry the roof show on it). The roof plan is read for the "
                                    "roof shape, falls and extent, not marked up. Elevations only for the articulation sheet.")
    plan_region: Box = Field(
        description="Normalised box on that page around the plan drawing only (exclude the architect's "
        "title block, notes and other views). This is cropped onto the mark-up sheet."
    )
    classification: str = Field(
        description="e.g. 'AS2870 2011 SITE CLASSIFICATION: M' or 'AS4055 2021 WIND CLASSIFICATION: N3'."
    )
    schedule_title: str = Field(description="e.g. 'FLOOR FRAMING SCHEDULE:', 'LINTEL SCHEDULE:'.")
    schedule: list[ScheduleItem]
    legend_title: str = Field(description="e.g. 'BRACING LEGEND:'; empty if no legend.")
    legend: list[ScheduleItem]
    elements: list[Element]
    notes: list[str] = Field(description="Sheet notes in UPPERCASE, each starting with '-'.")


# ---------------------------------------------------------------------------
# Reference documents - which pages of a standard / guide the review needs
# ---------------------------------------------------------------------------


class RefSection(Strict):
    title: str = Field(description="Section / clause / table title, e.g. 'Section 8 Racking and shear force'.")
    pdf_pages: str = Field(description="PDF page numbers (the 'p' numbers in the page map), e.g. '45-60, 72'.")
    why: str = Field(description="One line: which part of this review needs it.")


class RefSelection(Strict):
    sections: list[RefSection]


class RefPageText(Strict):
    pdf_page: int = Field(description="PDF page number of the original document (as given in the request).")
    text: str = Field(description="Complete transcription of the page (see instructions).")


class RefTranscript(Strict):
    pages: list[RefPageText]
