import pymupdf
import pytest

from app import office_checks, stock
from app.pdf import _fit_region, _sizes, _turn_span_arrows, format_ranges, parse_page_range
from app.pipeline import JobInput, _wanted, short_spec
from app.rules import apply_rules
from app.schemas import Box, Element, MarkupSheet, Point, ScheduleItem
from app.schemas import SheetKind as K
from app.usage import Call, cache_checks


def sheet(elements=(), schedule=()):
    return MarkupSheet(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), classification="",
                       schedule_title="", schedule=list(schedule), legend_title="", legend=[],
                       elements=list(elements), notes=[])


def el(kind, tag, x1, y1, x2, y2, text=""):
    return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text=text)


# --- firm rules -------------------------------------------------------------------

def test_strip_footing_and_beam_widths_are_enforced():
    s = sheet(schedule=[ScheduleItem(tag="SF1", text="300W x 450 DEEP STRIP FOOTING"),
                        ScheduleItem(tag="EB1", text="300W x 450 DEEP EDGE BEAM"),
                        ScheduleItem(tag="P1", text="450 DIA BORED PIER")])
    warnings = apply_rules(s, "FOOTING PLAN")
    assert "450W" in s.schedule[0].text and "450W" in s.schedule[1].text
    assert s.schedule[2].text == "450 DIA BORED PIER"
    assert len(warnings) == 2


# --- schedules: type and spacing only ----------------------------------------------

@pytest.mark.parametrize("raw, want", [
    ("90X35 F17/LVL LINTEL - A2106 (600 SPAN) IN RECESS RETURN WALL, NO ROOF LOAD", "90X35 F17/LVL LINTEL"),
    ("140X45 F7 TP DECK JOIST AT 400 CTRS (EAST DECK, MAX SPAN 2460)", "140X45 F7 TP DECK JOIST AT 400 CTRS"),
    ("2/190X45 F7 TP DECK BEARER (EAST DECK) ON POSTS AT MAX 2000 CTRS", "2/190X45 F7 TP DECK BEARER AT MAX 2000 CTRS"),
    ("450W X 450 DEEP STRIP FOOTING (MIN), N25 CONCRETE, 4/L11TM TOP AND BOTTOM, 50 COVER. SPANS BETWEEN P1",
     "450W X 450 DEEP STRIP FOOTING, 4/L11TM TOP AND BOTTOM"),
    ("TYPE (h) STRUCTURAL PLYWOOD BRACING PANEL (MIN 900 LONG) TO AS 1684.2", "TYPE (h) STRUCTURAL PLYWOOD BRACING PANEL"),
])
def test_short_spec(raw, want):
    assert short_spec(raw) == want


# --- office stock list ---------------------------------------------------------------

def test_stock_sizes_pass_and_others_are_named():
    ok = [ScheduleItem(tag="L1", text="90X35 F17/LVL LINTEL"), ScheduleItem(tag="B1", text="2/240X45 F7 TP BEARER"),
          ScheduleItem(tag="C1", text="89X3.5 SHS COLUMN"), ScheduleItem(tag="BM", text="250UB31.4 BEAM"),
          ScheduleItem(tag="SF1", text="450W X 450 DEEP STRIP FOOTING, 4/L11TM TOP AND BOTTOM"),
          ScheduleItem(tag="C2", text="89X5 SHS POST ON 90X190X10 PLATE")]
    assert stock.check(ok, "T") == []
    bad = [ScheduleItem(tag="VB1", text="290X45 F17/LVL VERANDAH BEAM"), ScheduleItem(tag="X", text="2/240X45 MGP12 LINTEL"),
           ScheduleItem(tag="BM2", text="200UB25.4 BEAM")]
    (warning,) = stock.check(bad, "T")
    assert all(t in warning for t in ("VB1", "X", "BM2"))


# --- which sheets get made -------------------------------------------------------------

def job(sheets, combine=False):
    return JobInput(project="", arch_pdf=b"", geotech_pdf=None, wind_class=None, site_class=None,
                    construction="", notes="", sheets=sheets, combine_foundation=combine)


def test_wanted_sheets():
    assert _wanted(job([K.WALLS, K.FOUNDATION])) == [K.WALLS, K.FOUNDATION]
    assert _wanted(job([K.FOOTINGS, K.FLOOR])) == [K.FOOTINGS, K.FLOOR]
    assert _wanted(job([K.FOUNDATION, K.FOOTINGS])) == [K.FOUNDATION]  # combined covers both
    assert K.FOUNDATION in _wanted(job([], combine=True)) and K.FOOTINGS not in _wanted(job([], combine=True))


def test_wanted_sheets_per_floor():
    """Each floor above the ground floor gets its own floor and wall framing sheet, when the
    drawing review finds that many storeys and the ground floor sheet is wanted."""
    class D:
        def __init__(self, n):
            self.storeys = n
    assert _wanted(job([K.WALLS, K.FLOOR]), D(1)) == [K.WALLS, K.FLOOR]
    assert _wanted(job([K.WALLS, K.FLOOR, K.ROOF]), D(2)) == [K.ROOF, K.WALLS, K.FLOOR, K.WALLS_1, K.FLOOR_1] \
        or set(_wanted(job([K.WALLS, K.FLOOR, K.ROOF]), D(2))) == {K.ROOF, K.WALLS, K.FLOOR, K.WALLS_1, K.FLOOR_1}
    assert set(_wanted(job([K.FOUNDATION, K.WALLS]), D(3))) == {K.FOUNDATION, K.WALLS, K.FLOOR_1, K.FLOOR_2,
                                                                K.WALLS_1, K.WALLS_2}
    assert set(_wanted(job([K.ROOF]), D(2))) == {K.ROOF}  # no ground floor wall / floor sheet: none above
    assert _wanted(job([K.WALLS, K.WALLS_1])) == [K.WALLS]  # never ticked directly: from the storeys


def test_sheet_numbers_per_floor():
    """Arete numbering: one series per kind of plan, the floors numbered on within it."""
    from app.pdf import sheet_numbers
    n = sheet_numbers({K.FOOTINGS, K.FLOOR, K.FLOOR_1, K.WALLS, K.WALLS_1, K.ROOF})
    assert n[K.FOOTINGS] == ("S10-01", "FOOTING PLAN")
    assert n[K.FLOOR] == ("S11-01", "FLOOR FRAMING PLAN - GROUND FLOOR")
    assert n[K.FLOOR_1] == ("S11-02", "FLOOR FRAMING PLAN - FIRST FLOOR")
    assert n[K.WALLS] == ("S12-01", "WALL FRAMING PLAN - GROUND FLOOR")
    assert n[K.WALLS_1] == ("S12-02", "WALL FRAMING PLAN - FIRST FLOOR")
    assert n[K.ROOF] == ("S13-01", "ROOF FRAMING PLAN")
    n = sheet_numbers({K.FLOOR, K.FLOOR_1, K.FLOOR_2})
    assert [n[k][0] for k in (K.FLOOR, K.FLOOR_1, K.FLOOR_2)] == ["S10-01", "S10-02", "S10-03"]
    assert n[K.FLOOR_2][1] == "FLOOR FRAMING PLAN - SECOND FLOOR"
    n = sheet_numbers({K.FOUNDATION, K.FLOOR_1, K.WALLS})  # ground floor on the combined sheet
    assert n[K.FOUNDATION][0] == "S10-01" and n[K.FLOOR_1] == ("S11-01", "FLOOR FRAMING PLAN - FIRST FLOOR")
    assert n[K.WALLS] == ("S12-01", "WALL FRAMING PLAN")  # one floor of walls: no floor in the title


def test_upper_floor_briefs():
    from app import claude
    w1 = claude.SHEET_BRIEFS[K.WALLS_1]
    assert "FIRST FLOOR ONLY" in w1 and "LINTEL SCHEDULE" in w1 and claude.MULTI_FLOOR_WALLS not in w1
    f2 = claude.SHEET_BRIEFS[K.FLOOR_2]
    assert "SECOND FLOOR ONLY" in f2 and "No footings" in f2

    class D:
        storeys = 2
    assert "GROUND FLOOR ONLY" in claude._level_direction(K.WALLS, D())
    assert claude._level_direction(K.ROOF, D()) == "" and claude._level_direction(K.WALLS_1, D()) == ""


# --- page ranges -------------------------------------------------------------------------

def test_page_ranges():
    assert parse_page_range("3-5, 8", 10) == [3, 4, 5, 8]
    assert parse_page_range("", 3) == [1, 2, 3]
    assert format_ranges([1, 2, 3, 7]) == "1-3, 7"
    with pytest.raises(ValueError):
        parse_page_range("9-12", 10)


# --- drawing helpers -----------------------------------------------------------------------

def test_sizes_read_from_schedule_text():
    assert _sizes("230X230 BRICK PIER ON 450 DIA BORED PIER") == (450.0, 230.0)
    assert _sizes("89X3.5 SHS COLUMN") == (None, 89.0)


def test_plan_region_grows_to_take_in_marks_outside_it():
    s = sheet([el("member", "EB1", .2, .2, .4, .2), el("member", "EB1", .6, .6, .8, .6)])
    s.plan_region = Box(x1=.5, y1=.5, x2=.9, y2=.9)
    assert _fit_region(s) == 1
    assert s.plan_region.x1 < .2 and s.plan_region.y1 < .2


def _px(e):
    return pymupdf.Point(e.start.x * 100, e.start.y * 100), pymupdf.Point(e.end.x * 100, e.end.y * 100)


def test_every_joist_gets_its_own_arrow_across_it():
    s = sheet([el("member", "J2", .5, .1, .5, .2),      # north deck joist (up / down the page)
               el("span", "J2", .3, .15, .7, .15),      # its arrow: already across
               el("member", "J2", .85, .5, .95, .5),    # east deck joist (across the page)
               el("span", "J2", .8, .45, .95, .45),     # its arrow drawn ALONG it: must turn
               el("member", "J1", .4, .3, .4, .8)])     # floor joist with no arrow: gets one

    def put(i, r):
        s.elements[i] = s.elements[i].model_copy(update={"start": Point(x=r[0].x / 100, y=r[0].y / 100),
                                                         "end": Point(x=r[1].x / 100, y=r[1].y / 100)})

    _turn_span_arrows(s, _px, put)
    arrows = [e for e in s.elements if e.kind == "span"]
    assert len(arrows) == 3

    def horizontal(e):
        return abs(e.end.x - e.start.x) >= abs(e.end.y - e.start.y)

    assert horizontal(arrows[0])        # north deck: across its vertical joist
    assert not horizontal(arrows[1])    # east deck: turned to run across its horizontal joist
    assert horizontal(arrows[2])        # J1: added across the vertical joist


# --- office practice checks ------------------------------------------------------------------

class _Page:  # A3 landscape in points
    rect = pymupdf.Rect(0, 0, 1190, 842)


def test_pier_spacing_over_office_limit_is_named():
    w = 1190
    mm = 72 / 25.4 / 100  # points per mm at 1:100
    xs = [200, 200 + 3000 * mm, 200 + (3000 + 4200) * mm]  # second gap is 4200 mm
    s = sheet([el("member", "B1", 200 / w, .5, xs[-1] / w, .5)] + [el("pier", "P2", x / w, .5, x / w, .5) for x in xs])
    (warning,) = office_checks.pier_spacing(s, _Page, 100, "FOOTING & FLOOR PLAN")
    assert "B1" in warning and "4200" in warning
    ok = sheet([el("member", "B1", 200 / w, .5, xs[1] / w, .5)] + [el("pier", "P2", x / w, .5, x / w, .5) for x in xs[:2]])
    assert office_checks.pier_spacing(ok, _Page, 100, "T") == []


def test_schedule_practice():
    s = sheet([el("bracing", "g - 600", .1 * i, .1, .1 * i + .05, .1) for i in range(1, 8)],
              [ScheduleItem(tag="B3", text="FLAME-SHIELD STEEL DECK BEARER"),
               ScheduleItem(tag="L1", text="2/190X45 MGP12 LINTEL"),
               ScheduleItem(tag="J2", text="140X45 F7 TP DECK JOIST AT 400 CTRS"),
               ScheduleItem(tag="J3", text="190X45 F7 TP DECK JOIST AT 400 CTRS")])
    text = " | ".join(office_checks.schedule_practice(s, "T"))
    assert "deck framing in steel (B3)" in text
    assert "not a single F17 / LVL member (L1)" in text
    assert "2 deck joist types" in text
    assert "all 7 bracing panels are type g" in text
    good = sheet(schedule=[ScheduleItem(tag="L3", text="140X45 F17/LVL LINTEL"),
                           ScheduleItem(tag="J2", text="190X45 F7 TP DECK JOIST AT 400 CTRS")])
    assert office_checks.schedule_practice(good, "T") == []


# --- cache checks -----------------------------------------------------------------------------

def test_cache_checks_report_shared_and_not_shared():
    def call(step, write=0, read=0):
        return Call(step=step, model="claude-opus-5-5", cache_write_1h=write, cache_read=read)

    shared = cache_checks([call("Step 2 (architectural review)", write=40000),
                           call("Step 3 (WALL FRAMING PLAN)", write=15000, read=40000),
                           call("Step 3 (FOOTING PLAN)", read=55000)])
    assert [c["ok"] for c in shared] == [True, True]
    broken = cache_checks([call("Step 2 (architectural review)", write=40000),
                           call("Step 3 (WALL FRAMING PLAN)", write=55000)])
    assert broken[0]["ok"] is False


def test_text_boxes_carry_their_font_size_for_editors():
    """Bluebeam / Acrobat edit from /DS and /RC; without them a clicked box jumps to 12 pt."""
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    a = P._text(page, pymupdf.Rect(100, 100, 250, 140), "C1 89X3.5 SHS\nCONTINUOUS", 6.5, P.RED, "Callout", align=1)
    obj = doc.xref_object(a.xref)
    assert "/DS (font: Helvetica,sans-serif 6.5pt; text-align:center; color:#FF0000)" in obj
    assert "/RC" in obj and "6.5pt" in obj.split("/RC", 1)[1]


def test_australian_spelling():
    from app.spelling import to_au
    assert to_au("BOLTS AT 600 CENTERS, GALVANIZED, 0.2 MM VAPOR BARRIER") == "BOLTS AT 600 CENTRES, GALVANISED, 0.2 MM VAPOUR BARRIER"
    assert to_au("Center of gray fiber") == "Centre of grey fibre"
    assert to_au("PARAMETERS, SIZE, CTRS") == "PARAMETERS, SIZE, CTRS"  # whole words only


def test_strip_footings_drawn_as_bands_with_closed_corners():
    """Solid outer line + dashed inner line, inside found from the outline (recess comes
    out right), corners closed."""
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    m.mm_pt = 72 / 25.4 / 100 * m.scale

    def seg(x1, y1, x2, y2):
        return el("member", "SF1", x1 / 1190, y1 / 842, x2 / 1190, y2 / 842)

    # outline with a recess in the top edge
    s = sheet([seg(100, 100, 200, 100), seg(200, 100, 200, 150), seg(200, 150, 400, 150), seg(400, 150, 400, 100),
               seg(400, 100, 500, 100), seg(500, 100, 500, 400), seg(500, 400, 100, 400), seg(100, 400, 100, 100)])
    bands = P._footing_bands(s, m)
    assert all(len(v) == 2 for v in bands.values())
    recess_side = bands[id(s.elements[1])]  # vertical recess wall at x = 200: outside is to the right
    solid = next(l for l in recess_side if not l[2])
    dashed = next(l for l in recess_side if l[2])
    assert solid[0].x > dashed[0].x
    top_left = bands[id(s.elements[0])]
    left = bands[id(s.elements[7])]
    solid_top = next(l for l in top_left if not l[2])
    solid_left = next(l for l in left if not l[2])
    corner = min((solid_top[0], solid_top[1]), key=lambda p: p.x)
    assert min(abs(corner - solid_left[0]), abs(corner - solid_left[1])) < 0.5  # outer corner closes


def test_untagged_footing_lines_and_slab_cloud_follow_house_style():
    """Untagged runs: perimeter -> EB / SF tag, inside -> IB tag; a big slab cloud becomes S1 diagonal."""
    from app import pdf as P

    class Page:
        rect = pymupdf.Rect(0, 0, 1000, 1000)

    def seg(x1, y1, x2, y2, tag=""):
        return el("member", tag, x1 / 1000, y1 / 1000, x2 / 1000, y2 / 1000)

    s = sheet([seg(100, 100, 200, 100), seg(200, 100, 200, 150), seg(200, 150, 400, 150), seg(400, 150, 400, 100),
               seg(400, 100, 500, 100), seg(500, 100, 500, 400), seg(500, 400, 100, 400, "EB1"), seg(100, 400, 100, 100),
               seg(100, 250, 500, 250), seg(300, 150, 300, 400),
               el("cloud", "", .09, .09, .51, .41)],
              [ScheduleItem(tag="EB1", text="450W X 450 DEEP EDGE BEAM"), ScheduleItem(tag="IB1", text="450W X 450 DEEP INTERNAL BEAM"),
               ScheduleItem(tag="S1", text="100 THICK SLAB SL82 TOP")])
    s.plan_region = Box(x1=0, y1=0, x2=.6, y2=.5)
    warnings = P._footing_house_style(s, Page, "T")
    tags = [e.tag for e in s.elements if e.kind == "member"]
    assert tags[:8] == ["EB1"] * 8          # the whole outline, recess included
    assert tags[8:10] == ["IB1", "IB1"]     # the two internal runs
    assert not any(e.kind == "cloud" for e in s.elements)
    assert any(e.kind == "member" and e.tag == "S1" for e in s.elements)
    assert len(warnings) == 2


def test_footing_practice_checks():
    s = sheet(schedule=[ScheduleItem(tag="EB1", text="450W X MIN 450 DEEP EDGE BEAM WITH 3/L11TM BOTTOM"),
                        ScheduleItem(tag="SF1", text="450W X 450 DEEP STRIP FOOTING, 4/L11TM TOP AND BOTTOM"),
                        ScheduleItem(tag="S1", text="100 THICK SLAB, SL82 TOP, N20 CONCRETE")])
    text = " | ".join(office_checks.footing_practice(s, "T"))
    assert "(EB1)" in text and "SF1" not in text.split("|")[0]
    assert "S1 (N20)" in text


def test_tags_do_not_overlap_and_use_8pt():
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    for i in range(12):  # a tight row of piers, all tagged P1
        c = pymupdf.Point(400 + i * 14, 400)
        m.boxes.append(pymupdf.Rect(c.x - 5, c.y - 5, c.x + 5, c.y + 5))
        m.label_requests.append(("point", (c, 5.0), "P1", P.TAG_FS, P.RED, "Pier Tag"))
    m.segments.append((pymupdf.Point(380, 400), pymupdf.Point(580, 400)))
    m.label_requests.append(("line", (pymupdf.Point(380, 400), pymupdf.Point(580, 400)), "EB1", P.TAG_FS, P.RED, "Member Tag"))
    P._place_labels(page, m)
    tags = [a for a in page.annots() if a.type[1] == "FreeText"]
    rects = [a.rect for a in tags]
    assert all(not r.intersects(q) for i, r in enumerate(rects) for q in rects[i + 1:])
    assert all("/Helv 8 Tf" in doc.xref_object(a.xref) or "/Helv 8.0 Tf" in doc.xref_object(a.xref) for a in tags)
    assert any(a.info["content"] == "EB1" for a in tags)


def test_short_spec_keeps_bracing_type_codes():
    assert short_spec("STRUCTURAL PLYWOOD BRACING PANEL TYPE (h) TO AS1684.2 TABLE 8.18 (6.0 KN/M)") == \
        "STRUCTURAL PLYWOOD BRACING PANEL TYPE (h) TO AS1684.2 TABLE 8.18"
    assert short_spec("DIAGONAL METAL STRAP BRACING TYPE (d) - TENSIONED") == "DIAGONAL METAL STRAP BRACING TYPE (d)"


def test_masonry_lintel_schedule_box_on_wall_sheet():
    from types import SimpleNamespace
    from app import pdf as P
    assert P._is_masonry(SimpleNamespace(external_wall_type="BRICK VENEER", framing_material="TIMBER", governing_standard=""))
    assert not P._is_masonry(SimpleNamespace(external_wall_type="WEATHERBOARD", framing_material="TIMBER", governing_standard="AS 1684"))
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    P._schedule(page, "LINTEL SCHEDULE:", [ScheduleItem(tag="L1", text="90x35 F17/LVL LINTEL")], "", [], masonry=True)
    text = " ".join(a.info["content"] for a in page.annots() if a.type[1] == "FreeText")
    assert "MASONRY LINTEL SCHEDULE:" in text and "100x75x8 UA" in text and "MIN 150" in text


def test_reentrant_bars_and_slab_callout():
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))

    def seg(x1, y1, x2, y2, tag="EB1"):
        return Element(kind="member", tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    # outline with a notch in the top: two re-entrant corners at (200,150) and (400,150)
    els = [seg(100, 100, 200, 100), seg(200, 100, 200, 150), seg(200, 150, 400, 150), seg(400, 150, 400, 100),
           seg(400, 100, 500, 100), seg(500, 100, 500, 400), seg(500, 400, 100, 400), seg(100, 400, 100, 100),
           seg(100, 400, 500, 100, "S1")]
    s = sheet(els, [ScheduleItem(tag="S1", text="100 THICK N25 SLAB, SL82 MESH TOP, 30 COVER")])
    assert P._reentrant_bars(page, s, m) == 2
    assert any("RE-ENTRANT" in n for n in s.notes)
    m.specs = {x.tag: x.text for x in s.schedule}
    P._slab_line(page, els[-1], m(els[-1].start), m(els[-1].end), P.RED, m)
    ring = [a for a in page.annots() if a.type[1] == "Circle"]
    mid = (m(els[-1].start) + m(els[-1].end)) * 0.5
    assert ring and ring[0].rect.contains(mid)  # callout ring at the middle of the line
    texts = [a.info["content"] for a in page.annots() if a.type[1] == "FreeText"]
    assert "S1" in texts  # the ring holds the tag only - the schedule gives the detail
    assert ring[0].rect.width < 30


def test_reentrant_bars_ignore_porch_stub():
    """A porch edge beam butting into the outline part-way along an edge must not turn an
    outside corner into a re-entrant one (Schouten St markup 30)."""
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))

    def seg(x1, y1, x2, y2, tag="EB1"):
        return Element(kind="member", tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    # L-shape: low wing 429-632 x 335-573, high wing 632-838 x 237-573; porch stub at x 616
    els = [seg(429, 573, 838, 573), seg(838, 573, 838, 237), seg(632, 237, 838, 237), seg(632, 237, 632, 335),
           seg(429, 335, 632, 335), seg(429, 335, 429, 573), seg(616, 244, 632, 244), seg(616, 244, 616, 335),
           seg(429, 573, 838, 237, "S1")]
    s = sheet(els, [ScheduleItem(tag="S1", text="100 THICK N25 SLAB")])
    assert P._reentrant_bars(page, s, m) == 1
    bars = [a for a in page.annots() if a.info["subject"] == "Re-entrant Bars"]
    corner = m(els[3].end)
    assert all(abs(pymupdf.Point(v) - corner) < 60 for a in bars for v in a.vertices)


def test_callouts_do_not_overlap_or_cross():
    """Callout boxes don't overlap each other and their leaders don't cross."""
    import random

    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    m.placed = pymupdf.Rect(380, 230, 900, 600)
    random.seed(3)
    cos = []
    for i in range(12):
        x, y = random.uniform(390, 890) / 1190, random.uniform(240, 590) / 842
        cos.append(Element(kind="callout", tag="", start=Point(x=x, y=y), end=Point(x=x, y=y),
                           text=f"NOTE {i} " + "SOME LONGER TEXT ABOUT THE FOOTINGS " * random.randint(1, 3)))
    unplaced = P._draw_callouts(page, cos, m)
    boxes = [a for a in page.annots() if a.info["subject"] == "Call-out"]
    assert len(boxes) + len(unplaced) == 12
    rects = m.boxes  # the text boxes (an annotation's rect also spans its leader)
    for i, r in enumerate(rects):
        for q in rects[i + 1:]:
            assert (r & q).is_empty or (r & q).get_area() < 1
    leaders = [a for a in page.annots() if a.info["subject"] == "Call-out Leader" and a.type[1] == "PolyLine"]
    assert len(leaders) == len(boxes)
    legs = [(pymupdf.Point(a.vertices[0]), pymupdf.Point(a.vertices[1])) for a in leaders]  # point to shoulder

    def side(a, b, c):
        return (c.x - a.x) * (b.y - a.y) - (c.y - a.y) * (b.x - a.x)

    for i, (p1, p2) in enumerate(legs):
        for p3, p4 in legs[i + 1:]:
            assert not (side(p3, p4, p1) * side(p3, p4, p2) < 0 and side(p1, p2, p3) * side(p1, p2, p4) < 0)


def test_external_slabs_separate():
    """Porch / paving slabs are separate from the house slab: the app adds the expansion
    joint note and warns when the porch is wrapped in edge beams."""
    from app import pdf as P

    def seg(x1, y1, x2, y2, tag="EB1", text=""):
        return Element(kind="member", tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text=text)

    house = [seg(0.2, 0.4, 0.8, 0.4), seg(0.8, 0.4, 0.8, 0.8), seg(0.8, 0.8, 0.2, 0.8), seg(0.2, 0.8, 0.2, 0.4)]
    porch = [seg(0.5, 0.3, 0.6, 0.3), seg(0.5, 0.3, 0.5, 0.4), seg(0.6, 0.3, 0.6, 0.4)]
    sched = [ScheduleItem(tag="S1", text="100 THICK N25 SLAB"), ScheduleItem(tag="S2", text="100 THICK PORCH SLAB, SL82")]
    s = sheet(house + porch + [seg(0.2, 0.8, 0.8, 0.4, "S1"), seg(0.5, 0.4, 0.6, 0.3, "S2")], sched)
    assert P._external_slab_note(s)
    assert any("ABELFLEX" in n for n in s.notes)
    assert not P._external_slab_note(s)  # once only
    assert office_checks.external_slabs(s, "F") and "S2" in office_checks.external_slabs(s, "F")[0]
    s2 = sheet(house + [seg(0.2, 0.8, 0.8, 0.4, "S1"), seg(0.5, 0.4, 0.6, 0.3, "S2")], sched)
    assert office_checks.external_slabs(s2, "F") == []  # separate porch: no warning
    s3 = sheet(house + [seg(0.2, 0.8, 0.8, 0.4, "S1")], sched[:1])
    assert not P._external_slab_note(s3)  # no external slab, no note


def test_window_beside_cavity_line_found():
    """A window in a wall with a cavity line drawn along it (broken only at the window)
    shows as an opening when its short glazing lines are kept (A1806, Schouten St)."""
    from app.snap import Geometry, _solid
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=400)
    sh = page.new_shape()
    for y in (100, 106):  # wall faces, 0-300 continuous except the window frame
        sh.draw_line((50, y), (350, y))
    sh.draw_line((50, 102.5), (180, 102.5))  # cavity line, broken at the window
    sh.draw_line((197, 102.5), (350, 102.5))
    for y in (101.8, 103.2, 104.4):  # short glazing lines in the window
        sh.draw_line((180, y), (197, y))
    for x in (180, 197):  # jambs
        sh.draw_line((x, 100), (x, 106))
    sh.finish(color=(0, 0, 0), width=0.5)
    sh.commit()
    geo = Geometry(page)
    old = _solid(geo, True, 103, 6, 50, 350)
    new = _solid(geo, True, 103, 6, 50, 350, glazing=True)
    gaps = [(new[i][1], new[i + 1][0]) for i in range(len(new) - 1)]
    assert len(old) == 1  # the window reads as solid wall without glazing
    assert any(178 <= a <= 182 and 195 <= b <= 199 for a, b in gaps)


def test_bracing_in_doorway_moves_onto_wall():
    """A bracing panel Claude draws right across a doorway (a cavity slider's opening, so
    no wall under it at all) slides onto the solid wall beside it (markup 1, 820 CSD)."""
    from app.snap import Geometry, snap_bracing
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=600)
    sh = page.new_shape()
    for x in (300, 302.3):  # internal wall faces, doorway between y 220 and 242
        sh.draw_line((x, 150), (x, 220))
        sh.draw_line((x, 242), (x, 330))
    for y in (220, 242):  # jambs
        sh.draw_line((300, y), (302.3, y))
    sh.finish(color=(0, 0, 0), width=0.5)
    sh.commit()
    geo = Geometry(page)
    r = snap_bracing(geo, pymupdf.Point(298, 220), pymupdf.Point(298, 242), 25.5)
    assert r is not None and "moved" in r[2]
    lo, hi = sorted((r[0].y, r[1].y))
    assert hi <= 220.5 or lo >= 241.5  # off the doorway
    assert abs((hi - lo) - 25.5) < 0.5


def test_missing_piers_warned():
    """Piers scheduled but hardly any drawn along a long perimeter footing (markup 2)."""
    doc = pymupdf.open()
    page = doc.new_page(width=1000, height=1000)

    def el(kind, tag, x1, y1, x2=None, y2=None):
        x2, y2 = (x1, y1) if x2 is None else (x2, y2)
        return Element(kind=kind, tag=tag, start=Point(x=x1 / 1000, y=y1 / 1000), end=Point(x=x2 / 1000, y=y2 / 1000), text="")

    eb = [el("member", "EB1", 100, 100, 400, 100), el("member", "EB1", 400, 100, 400, 400),
          el("member", "EB1", 400, 400, 100, 400), el("member", "EB1", 100, 400, 100, 100)]
    sched = [ScheduleItem(tag="P1", text="450 DIA BORED PIER"), ScheduleItem(tag="EB1", text="450 X 450 EDGE BEAM")]
    few = sheet(eb + [el("pier", "P1", 100, 100)], sched)
    assert any("only 1 pier" in w for w in office_checks.pier_spacing(few, page, 100, "F"))
    piers = [el("pier", "P1", x, y) for x in range(100, 401, 75) for y in (100, 400)] + \
        [el("pier", "P1", x, y) for x in (100, 400) for y in range(175, 400, 75)]
    many = sheet(eb + piers, sched)
    assert not any("only" in w for w in office_checks.pier_spacing(many, page, 100, "F"))


def _calc_design(force_up=10.0, force_across=10.0):
    from app.schemas import BracingCapacity, DesignAssessment, RackingCase

    def case(walls, f):
        return RackingCase(wind_direction=f"Wind {walls}", bracing_walls=walls, storey="single", width_m=8,
                           roof_pitch_deg=22.5, area_working="x", area_m2=f / 0.5, pressure_kpa=0.5,
                           pressure_ref="T8.2", force_kn=f)
    return DesignAssessment.model_construct(
        racking=[case("up the page", force_up), case("across the page", force_across)],
        bracing_capacities=[BracingCapacity(type="h", description="ply", kn_per_m=6.0, ref="T8.18"),
                            BracingCapacity(type="d", description="strap", kn_per_m=1.5, ref="T8.18")],
        calculations=[], racking_summary="", wind_classification_used="N2", storeys=1, external_wall_type="BV",
        framing_material="timber", roof_form="hip", roof_construction="trusses", roof_pitch="22.5",
        roof_cladding="sheet", wall_height="2400", governing_standard="AS 1684.2")


def test_bracing_check_totals_each_direction():
    """Panels on the wall plan are totalled per direction (h(b) matched to the 'h' capacity)."""
    from app import calcs

    def br(tag, x1, y1, x2, y2):
        return Element(kind="bracing", tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    walls = MarkupSheet.model_construct(source_page_number=1, elements=[
        br("h(b) - 900", 0.2, 0.2, 0.2, 0.25), br("h(b) - 1200", 0.8, 0.2, 0.8, 0.27),  # up the page
        br("d - 2400", 0.3, 0.5, 0.4, 0.5),  # across the page
        br("x - 900", 0.3, 0.6, 0.35, 0.6)])  # type with no capacity
    chk = calcs.bracing_check(_calc_design(force_up=12.0, force_across=10.0), walls, 1.414)
    up, across = chk
    assert abs(up.provided_kn - 2.1 * 6.0) < 1e-6 and up.ok
    assert abs(across.provided_kn - 2.4 * 1.5) < 1e-6 and not across.ok and across.missing == ["x"]
    w = calcs.warnings(chk)
    assert any("less than the racking force 10.0 kN" in x for x in w) and any("type(s) x" in x for x in w)
    text = "\n".join(calcs.lines(GeoStub(), _calc_design(), chk, []))
    assert "HOW THE TIMBER BRACING IS DETERMINED" in text and "NOT ADEQUATE - ADD BRACING" in text


class GeoStub:
    site_classification = "M"
    ys = "YS 40 MM"
    wind_classification = "N2"


def test_calc_sheet_page_added():
    from app import calcs
    from app import pdf as P
    out = pymupdf.open()
    meta = P.SheetMeta("JOB", "", "A", "", "01/01/2026")
    P._calc_sheet(out, meta, calcs.lines(GeoStub(), _calc_design(), [], ["AS 1684.2"]))
    assert out.page_count == 1
    texts = " ".join(a.info["content"] for a in out[0].annots())
    assert "CALCULATION SHEET" in texts and "RACKING FORCES" in texts


def test_calc_sheet_has_no_title_block():
    from app import calcs
    from app import pdf as P
    out = pymupdf.open()
    meta = P.SheetMeta("JOB", "J1", "A", "DM", "01/01/2026", arete=True)
    P._calc_sheet(out, meta, calcs.lines(GeoStub(), _calc_design(), [], []))
    texts = " ".join(a.info["content"] for a in out[0].annots())
    assert "S90-01" not in texts and "Job No" not in texts
    assert not list(out[0].widgets()) and "ARETE ENGINEERING" not in out[0].get_text()  # never the title block
    assert meta.register == []  # and not in the cover sheet's drawing register


def test_short_spec_keeps_abbreviations():
    assert short_spec("DIAGONAL 30x0.8 G.I. STRAP BRACING BOTH WAYS. NAILED TO PLATES") == \
        "DIAGONAL 30x0.8 G.I. STRAP BRACING BOTH WAYS"


def test_calc_sheet_drops_claude_bracing_item_and_long_basis():
    from app import calcs
    from app.schemas import CalcItem
    d = _calc_design()
    d.calculations = [CalcItem(topic="Racking / bracing check", basis="x", working="provided 30.6", result="ok"),
                      CalcItem(topic="Lintel L3", basis="tables", working="span 2.1 → L3 ≈ ok", result="140x45")]
    d.external_wall_type = "Brick veneer: 110 brick + cavity + 90 timber stud frame (250 overall). Vapour membrane."
    text = "\n".join(calcs.lines(GeoStub(), d, [], []))
    assert "PROVIDED 30.6" not in text and "LINTEL L3" in text
    assert "SPAN 2.1 -> L3 ~ OK" in text and "VAPOUR" not in text


def test_units_case_and_no_memory():
    from app.spelling import tidy
    assert tidy("-H(B) 6.00 KN/M (AS 1684.2 TABLE 8.18 (H) - TABLE NOT SUPPLIED, VALUE FROM MEMORY, CONFIRM)") == \
        "-H(B) 6.00 kN/m (AS 1684.2 TABLE 8.18 (H) - ENGINEER TO CONFIRM)"
    out = tidy("-WALLS 14.1 X 1.2 = 16.9 M2. 450W X 450 DEEP, 4/L11 TM, N25 (25 MPA), YS 20-40 MM, "
               "4/M12 CHEMSET, 2 M12 RODS, CLASS M, 0.8 KPA, 3.4 M SPAN, RACKING (KN)")
    assert "14.1 x 1.2 = 16.9 m²" in out and "450W x 450" in out and "25 MPa" in out and "20-40 mm" in out
    assert "4/M12" in out and "2 M12 RODS" in out and "CLASS M," in out and "0.8 kPa" in out
    assert "3.4 m SPAN" in out and "(kN)" in out and "N25" in out and "L11" in out


def test_units_superscripts_and_times():
    from app.spelling import tidy
    out = tidy("Z = 45 X 240² / 6 = 432,000 MM³; I = 51.8 X 10⁶ MM⁴; 2.40 m X 1.50 kN/m; 450W X MIN 400; "
               "AREA OF ELEVATION X PRESSURE; AS 1684.2 CLAUSE 2.6.? ROOF; TYPE X BRACING")
    assert "45 x 240²" in out and "432,000 mm³" in out and "10⁶ mm⁴" in out and "2.40 m x 1.50" in out
    assert "450W x MIN" in out and "ELEVATION x PRESSURE" in out and "CLAUSE 2.6 ROOF" in out
    assert "TYPE X BRACING" in out


def test_containment_backs_off_when_outline_wrong(monkeypatch):
    """Alterations (markup 25): the outline found is only the existing house, so most new-work
    lintels / bracing look 'outside' - nothing is moved or removed, a warning instead."""
    from app import pdf as P

    class FakeFP:
        ok = True

        def __init__(self, geo):
            pass

        def line_inside(self, p, q, tol=0):
            return p.x > 500  # only the 'existing house' on the right is inside

        def move_inside(self, p, q):
            raise AssertionError("must not move anything")

    monkeypatch.setattr(P, "Footprint", FakeFP)
    els = [Element(kind="bracing", tag="h(b) - 900", start=Point(x=0.1 * i, y=0.5), end=Point(x=0.1 * i, y=0.55), text="")
           for i in range(1, 5)] + [Element(kind="member", tag="L1", start=Point(x=0.9, y=0.2), end=Point(x=0.95, y=0.2), text="")]
    s = sheet(els)

    def pts(e):
        return pymupdf.Point(e.start.x * 1000, e.start.y * 1000), pymupdf.Point(e.end.x * 1000, e.end.y * 1000)

    w = P._contain(None, s, [4], [0, 1, 2, 3], pts, lambda i, r: None, "WALLS", None)
    assert len(s.elements) == 5 and "outline unclear" in w[0]


def test_wall_racking_note_matches_the_check():
    from app import calcs

    def br(tag, x1, y1, x2, y2):
        return Element(kind="bracing", tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    walls = MarkupSheet.model_construct(source_page_number=1, notes=[
        "-RACKING: WIND ON NORTH 11.9 KN, BRACING PROVIDED UP THE PAGE 19.3 KN.", "-ALL FRAMING TO AS 1684.2."],
        elements=[br("h(b) - 900", 0.2, 0.2, 0.2, 0.25), br("d - 2400", 0.3, 0.5, 0.4, 0.5)])
    notes = calcs.racking_notes(_calc_design(force_up=11.9, force_across=2.0), walls, 1.414)
    assert "-ALL FRAMING TO AS 1684.2." in notes and not any("19.3" in n for n in notes)
    assert "11.9 kN REQUIRED, 5.4 kN PROVIDED (NOT ADEQUATE - ADD BRACING)" in notes[-1]
    assert "REFER CALCULATION SHEET" in notes[-1]


def test_brief_keeps_ranges():
    from app.calcs import _brief
    assert _brief("0 - 20 mm (reactivity equivalent to class S)") == "0 - 20 mm"
    assert _brief("clad timber frame - weatherboard") == "clad timber frame"


def test_scale_for_paper_size_and_claude_hint():
    """1:100 @ A1 printed on an A3 page is 1:200 on the page; Claude's reading is used when the
    sheet's text can't be read (markup 26: piers drawn twice their size at a guessed 1:100)."""
    from app.snap import drawing_scale, scale_for_page
    doc = pymupdf.open()
    a3 = doc.new_page(width=1190.55, height=841.89)
    assert scale_for_page("SCALE 1:100 @ A1", a3) == [200]
    assert scale_for_page("1:100 @ A3", a3) == [100] and scale_for_page("1:50", a3) == [50]
    assert drawing_scale(a3) == (None, "scale not found")
    doc.scale_hints = {0: "1:100 @ A1"}
    assert drawing_scale(doc[0])[0] == 200
    a3.insert_text((50, 50), "SCALE 1:100")  # plain on the sheet: the reading with the paper wins
    assert drawing_scale(doc[0])[0] == 200
    doc.scale_hints = {}
    assert drawing_scale(doc[0])[0] == 100


def test_ledgers_retagged_ld():
    from app.pipeline import ledger_tags
    s = sheet([Element(kind="member", tag="L5", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.1), text=""),
               Element(kind="member", tag="L1", start=Point(x=0.3, y=0.1), end=Point(x=0.4, y=0.1), text=""),
               Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.1, y=0.1),
                       text="L5 LEDGER BOLTED TO EXISTING WALL. R2 TO L5 WITH HANGERS. L1 OVER DOOR")],
              [ScheduleItem(tag="L5", text="140x45 F17/LVL LEDGER"), ScheduleItem(tag="L1", text="90x35 F17/LVL LINTEL"),
               ScheduleItem(tag="LD5", text="190x45 F7 TP DECK LEDGER")])
    w = ledger_tags(s, "ROOF")
    assert [x.tag for x in s.schedule] == ["LD6", "L1", "LD5"]  # LD5 taken: next free
    assert [e.tag for e in s.elements][:2] == ["LD6", "L1"]
    assert s.elements[2].text == "LD6 LEDGER BOLTED TO EXISTING WALL. R2 TO LD6 WITH HANGERS. L1 OVER DOOR"
    assert "L5 -> LD6" in w[0]


def test_calc_vs_schedule_mismatch():
    """Markup 28: calc says RB1 2/290x45 (or 200 PFC), the roof schedule says 290x35."""
    from app import calcs
    from app.schemas import CalcItem
    d = _calc_design()
    d.calculations = [
        CalcItem(topic="Roof beam RB1 - deck recess hip line", basis="x", working="y",
                 result="2/290x45 F17/LVL roof beam (or 200 PFC) - engineer to confirm"),
        CalcItem(topic="Bearers B1 and joists J1", basis="x", working="y",
                 result="J1 140x45 F7 TP at 450; B1 2/240x45 F7 TP"),
        CalcItem(topic="Column C1", basis="x", working="y", result="89x3.5 SHS continuous")]
    roof = MarkupSheet.model_construct(schedule=[ScheduleItem(tag="RB1", text="290x35 F17/LVL ROOF BEAM"),
                                                 ScheduleItem(tag="C1", text="89x3.5 SHS CONTINUOUS COLUMN")])
    floor = MarkupSheet.model_construct(schedule=[ScheduleItem(tag="B1", text="2/240x45 F7 TP CONTINUOUS BEARER"),
                                                  ScheduleItem(tag="J1", text="140x45 F7 TP JOIST AT 450 CTRS")])
    mism = calcs.schedule_mismatches(d, {"roof": roof, "floor": floor})
    assert list(mism) == [0] and mism[0][0][0] == "RB1"
    text = "\n".join(calcs.lines(GeoStub(), d, [], [], mism))
    assert "-CHECK: THE SCHEDULE SHOWS 290x35 F17/LVL ROOF BEAM" in text


def test_typical_tags_thinned():
    """Piers / footing runs tagged once per ~3.5 m stretch (markup 29 had 54 pier tags)."""
    from app import pdf as P
    doc = pymupdf.open()
    pg = doc.new_page(width=1190, height=842)
    m = P.PlanMap(pg, Box(x1=0, y1=0, x2=1, y2=1))
    m.mm_pt = 0.02  # 2000 mm = 40 pt, 3500 mm = 70 pt
    m.label_requests = [("point", (pymupdf.Point(100 + 40 * i, 100), 5), "P1", 9, P.RED, "Pier Tag") for i in range(10)]
    m.label_requests += [("point", (pymupdf.Point(100 + 40 * i, 140), 5), "P2", 9, P.RED, "Pier Tag") for i in range(3)]
    m.label_requests += [("line", (pymupdf.Point(100, 300), pymupdf.Point(400, 300)), "B1", 9, P.BLUE, "Member Tag"),
                         ("line", (pymupdf.Point(100, 320), pymupdf.Point(400, 320)), "B1", 9, P.BLUE, "Member Tag")]
    assert P._thin_tags(m) == 6  # every second pier at 2000 ctrs keeps its tag
    kept = [r[2] for r in m.label_requests]
    assert kept.count("P1") == 5 and kept.count("P2") == 2 and kept.count("B1") == 2  # bearers keep every tag


def test_driveways_ignored():
    from app.pipeline import drop_driveways
    s = sheet([Element(kind="member", tag="S2", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.2), text=""),
               Element(kind="member", tag="S1", start=Point(x=0.3, y=0.3), end=Point(x=0.4, y=0.4), text=""),
               Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.1, y=0.1),
                       text="ISOLATE DRIVEWAY SLAB FROM BUILDING SLAB")],
              [ScheduleItem(tag="S1", text="100 THICK N25 SLAB"), ScheduleItem(tag="S2", text="100 THICK DRIVEWAY SLAB")])
    s.notes = ["-DRIVEWAY SLAB 100 THICK SL82.", "-DRIVEWAY AND RETAINING WALLS BY OTHERS.", "-N25 THROUGHOUT."]
    w = drop_driveways(s, "F")
    assert [x.tag for x in s.schedule] == ["S1"] and [e.tag for e in s.elements] == ["S1"]
    assert s.notes == ["-DRIVEWAY AND RETAINING WALLS BY OTHERS.", "-N25 THROUGHOUT."] and w


def test_perimeter_footings_dashed():
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    m.mm_pt = 0.03

    def seg(tag, x1, y1, x2, y2):
        return Element(kind="member", tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    for tag in ("SF1", "EB1"):
        els = [seg(tag, 100, 100, 400, 100), seg(tag, 400, 100, 400, 300), seg(tag, 400, 300, 100, 300), seg(tag, 100, 300, 100, 100)]
        s = sheet(els, [ScheduleItem(tag=tag, text="450W x 450 DEEP")])
        m.bands = P._footing_bands(s, m)
        for e in els:
            P._draw_element(page, e, m)
    lines = [a for a in page.annots() if a.type[1] == "Line"]
    sf = [a for a in lines if a.info["subject"] == "Member SF"]
    eb = [a for a in lines if a.info["subject"] == "Member EB"]
    assert sf and all(a.border.get("dashes") for a in sf)
    assert eb and all(a.border.get("dashes") for a in eb)  # edge beams too (office practice)


def test_wet_area_on_existing_slab_note():
    from app.pipeline import WET_ON_SLAB_NOTE, wet_area_on_slab
    from app.schemas import DesignAssessment
    d = DesignAssessment.model_construct(floor_description="Existing Bondek first floor slab retained; bathroom remodel "
                                         "with hob-free shower falling 1:80 to a waterstop.")
    s = sheet([])
    s.notes = ["-N25 THROUGHOUT."]
    assert wet_area_on_slab(d, s, "F") and s.notes[-1] == WET_ON_SLAB_NOTE
    assert not wet_area_on_slab(d, s, "F")  # once
    s2 = sheet([])
    s2.notes = ["-SHOWER SET-DOWN 40 mm IN SLAB."]
    assert not wet_area_on_slab(d, s2, "F")
    d2 = DesignAssessment.model_construct(floor_description="Suspended timber floor; new ensuite shower.")
    assert not wet_area_on_slab(d2, sheet([]), "F")


def test_consistent_tags_and_unsized():
    """Markup 4: VB1/VB2 on the roof sheet were RB1/RB2 on the wall sheet; L5 'steel lintel by calculation'."""
    from app import calcs
    from app.pipeline import consistent_tags
    from app.schemas import CalcItem, DesignAssessment
    from app.schemas import SheetKind as SK
    roof = sheet([Element(kind="member", tag="VB1", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.1), text="")],
                 [ScheduleItem(tag="VB1", text="2/190x45 F17/LVL VERANDAH"), ScheduleItem(tag="VB2", text="190x45 F17/LVL VERANDAH")])
    walls = sheet([Element(kind="member", tag="RB1", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.1), text="")],
                  [ScheduleItem(tag="RB1", text="2/190x45 F17/LVL DECK ROOF BEAM"), ScheduleItem(tag="RB2", text="190x45 F17/LVL ROOF BEAM"),
                   ScheduleItem(tag="L5", text="STEEL LINTEL BY CALCULATION"), ScheduleItem(tag="L1", text="90x35 F17/LVL LINTEL")])
    walls.notes = ["-RB1 ON C1 POSTS."]
    w = consistent_tags({SK.ROOF: roof, SK.WALLS: walls})
    assert [x.tag for x in walls.schedule][:2] == ["VB1", "VB2"] and walls.elements[0].tag == "VB1"
    assert walls.notes == ["-VB1 ON C1 POSTS."] and "RB1 -> VB1" in w[0]
    d = DesignAssessment.model_construct(calculations=[CalcItem(topic="Deck roof beam VB1", basis="", working="", result="")])
    assert calcs.unsized(d, {SK.WALLS: walls}) == [("L5", "STEEL LINTEL BY CALCULATION")]


def test_no_reentrant_bars_on_timber_floor():
    """Markup 32: strip footings round a suspended timber floor + a separate rectangular garage
    slab - no bars at the timber floor's inside corners."""
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))

    def seg(x1, y1, x2, y2, tag="SF1"):
        return Element(kind="member", tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    # L-shaped house outline (strip footings): notch at top right -> two re-entrant corners
    els = [seg(100, 100, 300, 100), seg(300, 100, 300, 150), seg(300, 150, 500, 150), seg(500, 150, 500, 400),
           seg(500, 400, 100, 400), seg(100, 400, 100, 100),
           seg(100, 100, 200, 200, "S1")]  # garage slab in the top-left corner only
    s = sheet(els, [ScheduleItem(tag="S1", text="100 THICK N25 SLAB")])
    assert P._reentrant_bars(page, s, m) == 0
    els[-1] = seg(100, 400, 500, 100, "S1")  # slab over the whole outline: the notch corners get bars
    s = sheet(els, [ScheduleItem(tag="S1", text="100 THICK N25 SLAB")])
    assert P._reentrant_bars(page, s, m) >= 1


def test_no_reentrant_bars_where_slab_meets_timber_floor():
    """Markup 33: the garage slab's corner where the house outline steps is re-entrant in the
    house outline but not in the slab (the other quadrants are timber floor)."""
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))

    def seg(x1, y1, x2, y2, tag="SF1"):
        return Element(kind="member", tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    # house: top part 200-600 x 100-300; lower wing 100-600 x 300-450 sticks out to the left
    els = [seg(200, 100, 600, 100), seg(600, 100, 600, 450), seg(600, 450, 100, 450), seg(100, 450, 100, 300),
           seg(100, 300, 200, 300), seg(200, 300, 200, 100),
           seg(200, 100, 350, 300, "S1")]  # garage slab: 200-350 x 100-300, its corner (200,300) meets the step
    s = sheet(els, [ScheduleItem(tag="S1", text="100 THICK N25 SLAB")])
    assert P._reentrant_bars(page, s, m) == 0


def test_engaged_piers_at_bearer_ends_on_base_walls():
    from app.pipeline import engaged_piers

    def m(tag, x1, y1, x2, y2, kind="member"):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    els = [m("SF1", 0.2, 0.2, 0.6, 0.2), m("SF1", 0.6, 0.2, 0.6, 0.5), m("SF1", 0.6, 0.5, 0.2, 0.5), m("SF1", 0.2, 0.5, 0.2, 0.2),
           m("B1", 0.205, 0.3, 0.595, 0.3), m("B1", 0.205, 0.4, 0.595, 0.4),
           m("P1", 0.2, 0.4, 0.2, 0.4, "pier"),  # footing P1 at one bearer end -> the EP1 sits on it
           m("P1", 0.4, 0.3, 0.4, 0.3, "pier")]  # mid-span pier stays P1
    s = sheet(els, [ScheduleItem(tag="P1", text="450 DIA BORED PIER"), ScheduleItem(tag="B1", text="2/240x45 F7 TP")])
    w = engaged_piers(s, "F")
    eps = [e for e in s.elements if e.tag == "EP1"]
    assert len(eps) == 4 and "4 added, 0 pier(s) re-tagged" in w[0]
    assert sum(e.tag == "P1" for e in s.elements) == 2 and any(x.tag == "EP1" for x in s.schedule)
    assert all(abs(e.start.x - 0.2) < 1e-6 or abs(e.start.x - 0.6) < 1e-6 for e in eps)  # on the wall line


def test_engaged_piers_follow_snapped_bearers():
    from app import pdf as P

    def m(tag, x1, y1, x2, y2, kind="member"):
        return Element(kind=kind, tag=tag, start=Point(x=x1 / 1000, y=y1 / 1000), end=Point(x=x2 / 1000, y=y2 / 1000), text="")

    s = sheet([m("SF1", 100, 100, 100, 500), m("SF1", 600, 100, 600, 500),
               m("B1", 104, 300, 596, 300),  # bearer as finally snapped
               m("EP1", 100, 290, 100, 290, "pier"), m("EP1", 600, 312, 600, 312, "pier"),  # snapped off it
               m("P1", 350, 300, 350, 300, "pier")])
    assert P._align_engaged_piers(s, pymupdf.Rect(0, 0, 1000, 1000)) == 2
    eps = [e for e in s.elements if e.tag == "EP1"]
    assert all(abs(e.start.y * 1000 - 300) < 1e-6 for e in eps)
    assert sorted(round(e.start.x * 1000) for e in eps) == [100, 600]


def test_bearer_plate_and_spacing():
    from app.pipeline import BEARER_PLATE_NOTE, bearer_spacing, engaged_piers

    def m(tag, x1, y1, x2, y2, kind="member"):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    els = [m("EB1", 0.2, 0.2, 0.2, 0.5), m("SF1", 0.6, 0.2, 0.6, 0.5), m("B1", 0.205, 0.3, 0.595, 0.3)]
    s = sheet(els, [ScheduleItem(tag="B1", text="2/240x45 F7 TP CONTINUOUS BEARER AT 3000 PIER CTRS")])
    engaged_piers(s, "F")
    plates = [e for e in s.elements if e.kind == "callout" and e.text == BEARER_PLATE_NOTE]
    assert len(plates) == 1 and abs(plates[0].start.x - 0.2) < 1e-6  # on the block wall end
    assert sum(e.tag == "EP1" for e in s.elements) == 1  # only the brick base wall end
    assert bearer_spacing(s, "F") and s.schedule[0].text == "2/240x45 F7 TP CONTINUOUS BEARER"


def test_arete_title_block_layout():
    """Sheets on the Arete A3 title block: template under the sheet, fields filled, layout
    restored after the build."""
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[], legend=[], notes=["-A NOTE."], classification="",
                                    schedule_title="", legend_title="")
    notes_before = P.NOTES
    out, w = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: s}, job_no="J1", rev="B",
                                made_by="DM", calc_sheet=False, arete_title_block=True)
    doc = pymupdf.open(stream=out)
    nos = [next((w.field_value for w in p.widgets() if w.field_name.startswith("SHEET NUMBER")), "") for p in doc]
    assert nos == ["S00-01", "S10-01", ""]  # cover, plan, then the sheet notes with no title block
    assert "SHEET NOTES" in doc[2].get_text() + " ".join(a.info["content"] for a in doc[2].annots())
    page = doc[1]
    tb = {w.field_name: w.field_value for w in page.widgets()}
    assert tb["SHEET NUMBER (S10-01)"] == "S10-01" and tb["PROJECT NUMBER (S10-01)"] == "J1"
    assert tb["DRAWING TITLE 1 (S10-01)"] == "WALL FRAMING PLAN" and tb["DRAWING STATUS (S10-01)"] == "PRELIMINARY"
    assert tb["CHECKED BY (S10-01)"] == ""  # fillable, blank
    assert "ARETE ENGINEERING PTY LTD" in page.get_text()
    assert P.NOTES == notes_before  # layout restored
    # The title block names the drawing: no heading on the sheet itself.
    assert not [a for a in page.annots() if a.info.get("subject") == "Title"]
    s.schedule = [ScheduleItem(tag="B1", text="2/240x45 F7 TP BEARER")]
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: s}, calc_sheet=False,
                                arete_title_block=True)
    sched = [a.rect for a in pymupdf.open(stream=out)[1].annots() if a.info.get("subject") == "Schedule"]
    assert sched and min(r.y0 for r in sched) < 60 and min(r.x0 for r in sched) > 900  # top right corner


def test_tighten_region_and_client():
    from app import pdf as P

    def m(tag, x1, y1, x2, y2, kind="member"):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0.1, y1=0.1, x2=0.9, y2=0.9),
                                    elements=[m("B1", 0.3, 0.4, 0.6, 0.4), m("B1", 0.3, 0.55, 0.6, 0.55),
                                              m("P1", 0.3, 0.4, 0.3, 0.4, "pier"),
                                              m("", 0.85, 0.85, 0.85, 0.85, "callout")])
    assert P._tighten_region(s)
    r = s.plan_region
    assert 0.25 < r.x1 < 0.3 and 0.6 < r.x2 < 0.65 and 0.35 < r.y1 < 0.4 and 0.55 < r.y2 < 0.6
    assert not P._tighten_region(s)  # already tight
    # client goes in the title block
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    sh = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                     schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                     legend_title="")
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: sh}, calc_sheet=False,
                                arete_title_block=True, client="J & K SMITH")
    tb = {w.field_name: w.field_value for w in pymupdf.open(stream=out)[1].widgets()}
    assert tb["CLIENT (S10-01)"] == "J & K SMITH"


def test_no_engaged_pier_under_skirt():
    from app.pipeline import engaged_piers

    def m(tag, x1, y1, x2, y2, kind="member", text=""):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text=text)

    els = [m("SF1", 0.6, 0.2, 0.6, 0.5), m("B1", 0.2, 0.3, 0.595, 0.3),
           m("", 0.6, 0.3, 0.6, 0.3, "callout", "SF1 450W x 450 DEEP STRIP FOOTING UNDER BRICK SKIRT (MA), NOT BEARING")]
    s = sheet(els, [ScheduleItem(tag="SF1", text="450W x 450 DEEP STRIP FOOTING")])
    assert engaged_piers(s, "F") == [] and not any(e.tag == "EP1" for e in s.elements)


def test_detail_callouts():
    from app.pipeline import detail_callouts

    def m(tag, x, kind="member", text=""):
        return Element(kind=kind, tag=tag, start=Point(x=x, y=0.3), end=Point(x=x + 0.1, y=0.3), text=text)

    s = sheet([m("EP1", 0.1, "pier"), m("P1", 0.3, "pier"), m("P2", 0.5, "pier"), m("SF1", 0.2),
               m("", 0.6, "callout", "LD1 BOLTED TO BEARER. SEE DETAIL 3.")])
    details = [("EP1 engaged pier", b"", "png"), ("Bored pier", b"", "png"), ("Deck ledger", b"", "png"),
               ("Balustrade", b"", "png")]
    assert detail_callouts(s, details) == 2  # 3 already referenced, 4 matches nothing on the sheet
    texts = [e.text for e in s.elements if e.kind == "callout"]
    assert "EP1: SEE DETAIL 1 - EP1 ENGAGED PIER" in texts and "P1/P2: SEE DETAIL 2 - BORED PIER" in texts
    assert detail_callouts(s, details) == 0  # not twice


def test_masonry_walls_make_job_masonry():
    from app import pdf as P
    from app import pipeline as PL
    from app.schemas import DesignAssessment
    d = DesignAssessment.model_construct(external_wall_type="Clad timber frame (vertical timber)", framing_material="timber",
                                         governing_standard="AS 1684.2", masonry_walls=[])
    assert not P._is_masonry(d) and not PL._masonry(d)
    d.masonry_walls = ["Link south wall (office, W01): reclaimed red brick (MA), full height"]
    assert P._is_masonry(d) and PL._masonry(d)


def test_masonry_wall_line_and_engaged_piers():
    from app import pdf as P
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    m = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    m.mm_pt = 0.02  # 1800 mm = 36 pt

    def seg(tag, x1, y1, x2, y2, kind="member"):
        return Element(kind=kind, tag=tag, start=Point(x=x1 / 1190, y=y1 / 842), end=Point(x=x2 / 1190, y=y2 / 842), text="")

    els = [seg("SF1", 100, 100, 300, 100), seg("SF1", 300, 100, 300, 300), seg("SF1", 300, 300, 100, 300),
           seg("SF1", 100, 300, 100, 100), seg("EB1", 400, 100, 500, 100), seg("EP1", 100, 200, 100, 200, "pier")]
    s = sheet(els, [ScheduleItem(tag="SF1", text="450W x 450 DEEP STRIP FOOTING"), ScheduleItem(tag="EB1", text="EDGE BEAM")])
    assert P._masonry_tags(s) == {"SF1"}
    s.elements.append(Element(kind="callout", tag="", start=Point(x=0.4, y=0.1), end=Point(x=0.4, y=0.1),
                              text="EB1 UNDER 190 CORE-FILLED BLOCKWORK"))
    assert P._masonry_tags(s) == {"SF1", "EB1"}
    m.masonry = {"SF1"}
    m.bands = P._footing_bands(s, m)
    for e in s.elements:
        if e.kind != "callout":
            P._draw_element(page, e, m)
    subjects = [a.info.get("subject") for a in page.annots()]
    assert subjects.count("Masonry Wall") == 4 and subjects.count("Engaged Pier") == 1
    # Office practice: the engaged piers along the wall are the typical note, not drawn one by one.
    assert P._engaged_piers_along_walls(page, s, m) == 0
    assert [a.info.get("subject") for a in page.annots()].count("Engaged Pier") == 1
    assert any("ENGAGED PIERS AT MAX 1800" in n for n in s.notes)


def test_no_engaged_piers_under_veneer():
    """Markup 8: SF1 under the link's brick veneer wall got engaged piers (bearer ends and along
    the wall) although the sheet said the veneer is not a loadbearing base wall."""
    from app import pdf as P
    from app.pipeline import engaged_piers, non_bearing_footings

    def m(tag, x1, y1, x2, y2, kind="member", text=""):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text=text)

    els = [m("SF1", 0.6, 0.2, 0.6, 0.5), m("B1", 0.2, 0.3, 0.595, 0.3),
           m("", 0.6, 0.3, 0.6, 0.3, "callout", "450W x 450 DEEP STRIP FOOTING SF1 UNDER BRICK VENEER LINK SOUTH WALL")]
    s = sheet(els, [ScheduleItem(tag="SF1", text="450W x 450 DEEP STRIP FOOTING")])
    s.notes = ["-LINK BEARERS BEAR ON BP1 ON P1 AT THE SF1 ENDS (VENEER IS NOT A LOADBEARING BASE WALL)."]
    assert non_bearing_footings(s) == {"SF1"}
    assert engaged_piers(s, "F") == [] and not any(e.tag == "EP1" for e in s.elements)
    doc = pymupdf.open()
    page = doc.new_page(width=1190, height=842)
    pm = P.PlanMap(page, Box(x1=0, y1=0, x2=1, y2=1))
    pm.mm_pt = 0.02
    pm.masonry_lines = [(pymupdf.Point(100, 100), pymupdf.Point(400, 100), "SF1")]
    assert P._engaged_piers_along_walls(page, s, pm) == 0 and not any("1800" in n for n in s.notes)
    # a brick base wall still gets them
    s.notes, s.elements = [], [m("SF2", 0.6, 0.2, 0.6, 0.5)]
    pm.masonry_lines = [(pymupdf.Point(100, 100), pymupdf.Point(400, 100), "SF2")]
    P._engaged_piers_along_walls(page, s, pm)
    assert any("ENGAGED PIERS AT MAX 1800" in n for n in s.notes)


def test_perimeter_base_wall_warning():
    from app.pipeline import perimeter_base_wall

    def m(tag, x1, y1, x2, y2):
        return Element(kind="member", tag=tag, start=Point(x=x1, y=y1), end=Point(x=x2, y=y2), text="")

    b = m("B1", 0.25, 0.3, 0.55, 0.3)
    loop = [m("SF1", 0.2, 0.2, 0.6, 0.2), m("SF1", 0.6, 0.2, 0.6, 0.5), m("SF1", 0.6, 0.5, 0.2, 0.5), m("SF1", 0.2, 0.5, 0.2, 0.2)]
    assert perimeter_base_wall(sheet(loop + [b]), "F") == []
    assert "no strip footing" in perimeter_base_wall(sheet([b]), "F")[0]
    assert "loose end" in perimeter_base_wall(sheet([loop[2], b]), "F")[0]  # only the link wall (markup 8)
    assert perimeter_base_wall(sheet(loop), "F") == []  # no bearers: not a suspended floor sheet


def test_structural_notes_sheets_fillable():
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    sh = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                     schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                     legend_title="")
    out, w = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: sh}, calc_sheet=False,
                                arete_title_block=True, client="J SMITH", job_no="J9", made_by="DM", notes_sheets=True)
    doc = pymupdf.open(stream=out)
    assert doc.page_count == 7 and "S01-01" in doc[1].get_text() and "S01-05" in doc[5].get_text()
    notes = {x.field_name: x.field_value for x in doc[1].widgets()}
    assert notes["CLIENT"] == "J SMITH" and notes["PROJECT NUMBER"] == "J9" and notes["CHECKED BY"] == ""
    sheet = {x.field_name: x.field_value for x in doc[6].widgets()}
    assert sheet["CLIENT (S10-01)"] == "J SMITH" and sheet["SHEET NUMBER (S10-01)"] == "S10-01"


def test_dome_pier_note_on_footing_sheets_with_piers():
    from app.pipeline import office_notes
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
                                    elements=[Element(kind="pier", tag="P1", start=Point(x=0.5, y=0.5),
                                                      end=Point(x=0.5, y=0.5), text="")],
                                    schedule=[], legend=[], notes=["-A NOTE."], classification="",
                                    schedule_title="", legend_title="")
    office_notes(K.FOUNDATION, s)
    office_notes(K.FOUNDATION, s)  # once only
    assert s.notes == ["-A NOTE.", "-DOME TOP OF PIERS TO PREVENT PONDING. TYPICAL."]
    w = s.model_copy(deep=True)
    w.notes = []
    office_notes(K.WALLS, w)
    assert w.notes == []


def test_double_deck_ledger_option():
    from app import claude
    from app.pipeline import JobInput, _rules_for, double_ledgers
    s = MarkupSheet.model_construct(
        source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
        elements=[Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.2),
                          text="LD1 190X45 F7 TP DECK LEDGER BOLTED TO FLOOR FRAMING. TYPICAL.")],
        schedule=[ScheduleItem(tag="LD1", text="190x45 F7 TP DECK LEDGER"),
                  ScheduleItem(tag="LD2", text="2/240x45 F7 TP DECK LEDGER"),
                  ScheduleItem(tag="B1", text="2/240x45 F7 TP CONTINUOUS BEARER")],
        legend=[], notes=[], classification="", schedule_title="", legend_title="")
    double_ledgers(s)
    assert [i.text for i in s.schedule] == ["2/190x45 F7 TP DECK LEDGER", "2/240x45 F7 TP DECK LEDGER",
                                            "2/240x45 F7 TP CONTINUOUS BEARER"]
    assert s.elements[0].text.startswith("LD1 2/190X45 F7 TP DECK LEDGER")
    job = JobInput.__new__(JobInput)
    job.office_rules, job.double_ledger = "", True
    assert "DOUBLE" in _rules_for(job) and claude.OFFICE_RULES.strip()[:40] in _rules_for(job)
    job.double_ledger = False
    assert _rules_for(job) == ""


def test_ramp_without_stringers_is_named():
    from app import office_checks
    s = MarkupSheet.model_construct(
        source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
        elements=[Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.2, y=0.2),
                          text="RAMP J2 SPAN FROM LD1 TO OUTER DB1 ON BP1 PIERS.")],
        schedule=[ScheduleItem(tag="J2", text="140x45 F7 TP DECK JOIST AT 400 CTRS")],
        legend=[], notes=[], classification="", schedule_title="", legend_title="")
    out = office_checks.stringers(s, "FOOTING & FLOOR PLAN")
    assert out and "ramp" in out[0] and "stringer" in out[0]
    assert office_checks.stringers(s, "WALL FRAMING PLAN") == []
    s.schedule.append(ScheduleItem(tag="ST1", text="2/190x45 F7 TP RAMP / WALKWAY STRINGER"))
    assert office_checks.stringers(s, "FOOTING & FLOOR PLAN") == []


def test_ticked_title_block_and_notes_are_checked_in_the_pdf():
    from app import pipeline
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[], legend=[], notes=["-A."], classification="", schedule_title="",
                                    legend_title="")
    job = pipeline.JobInput.__new__(pipeline.JobInput)
    for k, v in dict(arch_pdf=src.tobytes(), project="1 TEST ST", sheet_notes=[], details=[], job_no="J", rev="A",
                     made_by="DM", calc_sheet=False, arete_title_block=True, client="", notes_sheets=True,
                     title_fields={}, double_ledger=False, previous_markup=None, office_rules="").items():
        setattr(job, k, v)
    r = pipeline.JobResult.__new__(pipeline.JobResult)
    r.planned, r.geotech, r.design, r.references = {K.WALLS: s}, None, None, []
    r.compose_warnings = lambda: None
    pipeline._build(job, r)
    assert not any("ticked" in w for w in r.build_warnings)
    assert pipeline.options_used(job) == ["title block", "structural notes"]
    from app import pdf as P
    plain = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: s}, calc_sheet=False)[0]
    missing = pipeline._check_options(job, plain)
    assert len(missing) == 2 and "Title block" in missing[0]


def test_veneer_mentioned_in_another_sentence_does_not_make_the_base_wall_non_bearing():
    """markup 60: 'SLAB EDGES ON SF1 ON P1 PIERS. BRICK VENEER OVER ON EXTERNAL FACES.' took every
    engaged pier off the perimeter base wall."""
    from app.pipeline import non_bearing_footings

    def sheet(*texts):
        return MarkupSheet.model_construct(
            source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
            elements=[Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.1, y=0.1), text=t)
                      for t in texts], schedule=[], legend=[], notes=[], classification="", schedule_title="",
            legend_title="")
    assert non_bearing_footings(sheet(
        "190 CORE-FILLED BLOCK RETAINING WALL TO GARAGE SLAB EDGES ON SF1 ON P1 PIERS. BRICK VENEER OVER ON "
        "EXTERNAL FACES. TYPICAL.")) == set()
    assert non_bearing_footings(sheet("SF2 UNDER THE BRICK VENEER SKIRT TO THE DECK. TYPICAL.")) == {"SF2"}
    assert non_bearing_footings(sheet("SF2 UNDER THE BRICK VENEER SKIRT. TYPICAL.",
                                      "SF2 UNDER LOADBEARING BRICK BASE WALL. TYPICAL.")) == set()


def test_no_engaged_piers_on_a_garage_slab_edge():
    """markup 61: the garage (S1 slab on block walls) was tagged SF1 like the brick base wall and got
    engaged piers - a bearer ending on the garage wall sits on a wall plate instead."""
    from app.pipeline import engaged_piers

    def m(kind, tag, x1, y1, x2=None, y2=None):
        return Element(kind=kind, tag=tag, start=Point(x=x1, y=y1),
                       end=Point(x=x2 if x2 is not None else x1, y=y2 if y2 is not None else y1), text="")
    els = [m("member", "S1", 0.10, 0.20, 0.30, 0.40),  # garage slab, corner to corner
           m("member", "SF1", 0.10, 0.20, 0.30, 0.20), m("member", "SF1", 0.30, 0.20, 0.30, 0.40),
           m("member", "SF1", 0.10, 0.40, 0.30, 0.40), m("member", "SF1", 0.10, 0.20, 0.10, 0.40),
           m("member", "SF1", 0.30, 0.20, 0.70, 0.20), m("member", "SF1", 0.70, 0.20, 0.70, 0.40),
           m("member", "SF1", 0.30, 0.40, 0.70, 0.40),
           m("member", "B1", 0.30, 0.30, 0.70, 0.30)]  # bearer from the garage wall to the east base wall
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=els,
                                    schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                    legend_title="")
    engaged_piers(s, "FOOTINGS")
    eps = [round(e.start.x, 2) for e in s.elements if e.kind == "pier" and e.tag == "EP1"]
    assert eps == [0.7]  # only the end on the brick base wall
    assert any(e.kind == "callout" and "WALL PLATE" in e.text for e in s.elements)


def test_as4773_note_when_not_supplied():
    from app.pipeline import AS4773_NOTE, office_notes
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
                                    elements=[Element(kind="pier", tag="EP1", start=Point(x=0.5, y=0.5),
                                                      end=Point(x=0.5, y=0.5), text="")],
                                    schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                    legend_title="")
    office_notes(K.FOUNDATION, s, ["AS 1684.2-2021 Section 9"])
    office_notes(K.FOUNDATION, s, ["AS 1684.2-2021 Section 9"])  # once
    assert sum(AS4773_NOTE in n for n in s.notes) == 1
    s2 = s.model_copy(deep=True)
    s2.notes = []
    office_notes(K.FOUNDATION, s2, ["AS 4773.1-2015 Masonry in small buildings (pages 20-31)"])
    assert not any(AS4773_NOTE in n for n in s2.notes)  # supplied: Claude cites it instead


def test_scale_from_the_title_block_then_drawing_labels_not_falls():
    from app.snap import drawing_scale, drawing_label_scales, title_block_scale
    doc = pymupdf.open()
    a3 = doc.new_page(width=1190.55, height=841.89)
    a3.insert_text((60, 300), "Set down shower floors to accommodate 1:80 fall to waste", fontsize=8)
    a3.insert_text((60, 320), "MAX. 1:10 SLOPE", fontsize=8)
    a3.insert_text((60, 340), "1:100 and connected to the legal point of stormwater discharge", fontsize=8)
    a3.insert_text((60, 780), "DO NOT SCALE", fontsize=8)
    assert drawing_label_scales(a3) == [] and title_block_scale(a3) == (None, "")
    a3.insert_text((850, 800), "Scale", fontsize=8)
    a3.insert_text((900, 800), "As indicated", fontsize=8)
    assert title_block_scale(a3) == (None, "as indicated")
    a3.insert_text((400, 600), "GROUND FLOOR PLAN 1:50", fontsize=10)
    assert drawing_scale(a3) == (50, "drawing scale on the sheet (title block: as indicated)")
    b = doc.new_page(width=1190.55, height=841.89)
    b.insert_text((850, 800), "Scale", fontsize=8)
    b.insert_text((900, 800), "1 : 100", fontsize=8)
    b.insert_text((400, 600), "GROUND FLOOR PLAN 1:50", fontsize=10)  # the title block comes first
    assert drawing_scale(b) == (100, "title block")


def test_engaged_piers_to_ncc_5_2_6():
    """NCC 2022 Housing Provisions 5.2.6: pier 350 along the wall (wider than the 240 bearer), max 1.2 m
    high, the 5.2.6 note on the sheet; no Table 9.2 tie-down."""
    from app import office_checks
    from app.pipeline import EP_TEXT, office_notes
    s = MarkupSheet.model_construct(
        source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
        elements=[Element(kind="pier", tag="EP1", start=Point(x=0.5, y=0.5), end=Point(x=0.5, y=0.5), text="")],
        schedule=[ScheduleItem(tag="EP1", text="230 WIDE x 350 PROJECTING BRICK ENGAGED PIER, ON P1"),
                  ScheduleItem(tag="B1", text="2/240x45 F7 TP CONTINUOUS BEARER AT 1800 CTRS")],
        legend=[], notes=[], classification="", schedule_title="", legend_title="")
    office_notes(K.FOUNDATION, s, ["4773.1 2015"], "N3")
    office_notes(K.FOUNDATION, s, ["4773.1 2015"], "N3")
    assert s.schedule[0].text == EP_TEXT and "350 WIDE (ALONG THE WALL)" in EP_TEXT
    assert sum("5.2.6" in n for n in s.notes) == 1 and not any("TIE-DOWN BAR" in n for n in s.notes)
    assert office_checks.engaged_pier_width(s, "F") == []  # 350 > 240
    s.schedule[1] = ScheduleItem(tag="B1", text="2/360x63 LVL BEARER")
    assert office_checks.engaged_pier_width(s, "F")


def test_base_wall_height_against_ncc_5_2_6():
    from app import office_checks

    def sheet(*texts):
        return MarkupSheet.model_construct(
            source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
            elements=[Element(kind="callout", tag="", start=Point(x=0.1, y=0.1), end=Point(x=0.1, y=0.1), text=t)
                      for t in texts], schedule=[], legend=[], notes=[], classification="", schedule_title="",
            legend_title="")
    t = "FOOTING & FLOOR PLAN"
    assert office_checks.base_wall_height(sheet("BRICK BASE WALL UP TO ABOUT 0.9 M HIGH. TYPICAL."), t) == []
    w = office_checks.base_wall_height(sheet("BRICK BASE WALL UP TO ABOUT 1.4 M HIGH AT THE NE CORNER."), t)
    assert w and "1.2 m" in w[0] and "isolated piers" in w[0]
    w = office_checks.base_wall_height(sheet("BRICK BASE WALL UP TO ABOUT 2.0 M HIGH."), t)
    assert w and "double brick" in w[0]
    w = office_checks.base_wall_height(sheet("BRICK BASE WALL UP TO ABOUT 2.55 M HIGH AT NE CORNER."), t)
    assert w and "by the engineer" in w[0]



def test_bracing_on_external_wall_goes_on_the_inside_face():
    """Saw Mill: h(b) panels Claude drew outside the Bed 1 wing's walls are put on the inside face;
    on an internal wall (building both sides) the panel keeps the side it was drawn on."""
    from app.snap import Geometry, snap_bracing
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=600)
    sh = page.new_shape()
    for y in (100, 103.3):  # north wall, outside above (y < 100)
        sh.draw_line((100, y), (400, y))
    for x in (300, 302.3):  # internal wall
        sh.draw_line((x, 103.3), (x, 300))
    sh.finish(color=(0, 0, 0), width=0.5)
    sh.commit()
    geo = Geometry(page)

    def inside(p):  # the building: 100-400 x 100-400
        return 100 <= p.x <= 400 and 100 <= p.y <= 400

    def veneer(p):  # brick veneer: 8 pt of outer leaf / cavity outside the frame line reads as building
        return 100 <= p.x <= 400 and 92 <= p.y <= 400

    r = snap_bracing(geo, pymupdf.Point(150, 96), pymupdf.Point(200, 96), 50, veneer)
    assert r is not None and r[0].y > 101.65

    r = snap_bracing(geo, pymupdf.Point(150, 96), pymupdf.Point(200, 96), 50, inside)  # drawn outside
    assert r is not None and r[0].y > 101.65  # moved to the inside face
    r = snap_bracing(geo, pymupdf.Point(304.5, 150), pymupdf.Point(304.5, 200), 50, inside)
    assert r is not None and r[0].x > 301.15  # internal wall: kept on the side drawn
    r = snap_bracing(geo, pymupdf.Point(297.5, 150), pymupdf.Point(297.5, 200), 50, inside)
    assert r is not None and r[0].x < 301.15


def test_subfloor_columns_instead_of_brick_piers_warned():
    """Saw Mill: B1 on C3 89 SHS subfloor columns - office practice is brick piers to 2400."""
    from app import office_checks
    from app.schemas import ScheduleItem
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[ScheduleItem(tag="C3", text="89x3.5 SHS SUBFLOOR COLUMN ON P1"),
                                              ScheduleItem(tag="C2", text="89x3.5 SHS DECK POST")],
                                    legend=[], notes=[], classification="", schedule_title="", legend_title="")
    w = office_checks.subfloor_columns_not_brick_piers(s, "FOOTING PLAN")
    assert len(w) == 1 and "C3" in w[0] and "C2" not in w[0] and "brick piers" in w[0]


def test_title_block_fields_one_font_and_size():
    """Every title block value in the same font and size; a long project title runs on to the
    address line instead of shrinking (Saw Mill: '31 SAW MILL COURT, AUSTINS FERRY TAS' was 5.5 pt)."""
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                    legend_title="")
    out, _ = P.build_markup_pdf(src.tobytes(), "31 SAW MILL COURT, AUSTINS FERRY TAS", None, None, {K.FOOTINGS: s},
                                calc_sheet=False, arete_title_block=True, client="K COTTON")
    ws = list(pymupdf.open(stream=out)[0].widgets())
    assert {(w.text_font, w.text_fontsize) for w in ws} == {("Helv", P.TB_FS)}
    v = {w.field_name.split(" (")[0]: w.field_value for w in ws}
    assert v["PROJECT TITLE"] == "31 SAW MILL COURT," and v["ADDRESS"] == "AUSTINS FERRY TAS"


def test_sheet_notes_after_details_no_title_block():
    """The notes derived from the mark-ups follow the details with no title block and no number,
    notes numbered 1, 2 ... under each sheet."""
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[], legend=[], notes=["-FIRST NOTE.", "SECOND NOTE."],
                                    classification="WIND N2", schedule_title="", legend_title="")
    d = pymupdf.open()
    d.new_page(width=300, height=200).draw_rect(pymupdf.Rect(20, 20, 280, 180))
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: s}, calc_sheet=False,
                                arete_title_block=True, notes_sheets=True, details=[("D1", d.tobytes(), "pdf")])
    doc = pymupdf.open(stream=out)
    nos = [next((w.field_value for w in p.widgets() if w.field_name.startswith("SHEET NUMBER")), None) for p in doc]
    assert nos[0] == "S00-01" and nos[6:] == ["S10-01", "S30-01", None]  # cover, 5 notes, plan, details, notes
    last = doc[-1]
    assert not list(last.widgets()) and "ARETE ENGINEERING" not in last.get_text()
    text = " ".join(a.info["content"] for a in last.annots())
    assert "S10-01 WALL FRAMING PLAN" in text and "WIND N2" in text
    assert "1. FIRST NOTE." in text and "2. SECOND NOTE." in text and "-FIRST" not in text


def test_cover_sheet_register():
    import re
    """With the title block the set opens with the Arete cover sheet S00-01: STRUCTURAL
    DRAWINGS, the project and address, and the drawing register of every sheet in order."""
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    sh = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                     schedule=[], legend=[], notes=["-A NOTE."], classification="",
                                     schedule_title="", legend_title="")
    out, w = P.build_markup_pdf(src.tobytes(), "31 SAW MILL COURT, AUSTINS FERRY TAS", None, None,
                                {K.FOOTINGS: sh, K.WALLS: sh}, calc_sheet=False, arete_title_block=True,
                                notes_sheets=True, rev="A")
    doc = pymupdf.open(stream=out)
    cover = doc[0]
    tb = {x.field_name: x.field_value for x in cover.widgets()}
    assert tb["SHEET NUMBER (S00-01)"] == "S00-01" and tb["DRAWING TITLE 1 (S00-01)"] == "COVER SHEET"
    texts = [a.info["content"] for a in cover.annots() if a.info.get("subject", "").startswith("Cover")]
    assert texts[:3] == ["STRUCTURAL DRAWINGS", "31 SAW MILL COURT", "AUSTINS FERRY TAS"]
    nos = [t for t in texts if re.fullmatch(r"S\d\d-\d\d", t)]
    assert nos == ["S00-01", "S01-01", "S01-02", "S01-03", "S01-04", "S01-05", "S10-01", "S11-01"]
    assert "SHEET NOTES" not in texts  # not a drawing: no number, not in the register
    assert "GENERAL NOTES - SHEET 1" in texts and "WHS NOTES - SHEET 2" in texts and "WALL FRAMING PLAN" in texts



def test_per_floor_sheets_in_the_set():
    from app import pdf as P
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    src.new_page(width=1190.55, height=841.89)

    def sh(page):
        return MarkupSheet.model_construct(source_page_number=page, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
                                           elements=[], schedule=[], legend=[], notes=["-A NOTE."],
                                           classification="", schedule_title="", legend_title="")
    out, w = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None,
                                {K.WALLS: sh(1), K.WALLS_1: sh(2), K.ROOF: sh(2)}, calc_sheet=False,
                                arete_title_block=True)
    doc = pymupdf.open(stream=out)
    tb = [{x.field_name.rsplit(" (", 1)[0]: x.field_value for x in p.widgets()} for p in doc]
    assert tb[1]["DRAWING TITLE 1"] == "WALL FRAMING PLAN -" and tb[1]["DRAWING TITLE 2"] == "GROUND FLOOR"
    got = [(t.get("SHEET NUMBER"), f"{t.get('DRAWING TITLE 1')} {t.get('DRAWING TITLE 2') or ''}".strip())
           for t in tb if t.get("SHEET NUMBER")]
    assert got == [("S00-01", "COVER SHEET"), ("S10-01", "WALL FRAMING PLAN - GROUND FLOOR"),
                   ("S10-02", "WALL FRAMING PLAN - FIRST FLOOR"), ("S11-01", "ROOF FRAMING PLAN")]
    assert not any("different drawing pages" in x for x in w)  # the roof is on the top floor's plan
