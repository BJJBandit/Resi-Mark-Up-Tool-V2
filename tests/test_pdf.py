

def test_no_notes_on_markup_sheets_they_go_after_details():
    """Mark-up sheets carry only the plan, callouts and schedules; the notes follow the details,
    then the calculation sheet."""
    import inspect
    from app import pdf
    src = inspect.getsource(pdf._markup_sheet)
    assert "_notes(page" not in src
    body = inspect.getsource(pdf._build_markup_pdf)
    assert body.index("_details_sheets(") < body.index("_sheet_notes(out") < body.index("_calc_sheet(")
    assert pdf.PLAN.x0 < 50  # the plan takes the old notes column


def test_title_fields_typed_in_the_tool_fill_sheets_and_notes():
    import pymupdf
    from app import pdf as P
    from app.main import _title_fields
    from app.schemas import Box, MarkupSheet
    from app.schemas import SheetKind as K
    typed = _title_fields('{"ADDRESS": "12 Smith St", "CHECKED BY": "jb", "ISSUE DESCRIPTION - 2": "for approval",'
                          ' "ISSUE REVISION - 2": "b", "DRAWING STATUS": "for construction", "BOGUS": "x"}')
    assert "BOGUS" not in typed and typed["CHECKED BY"] == "JB"
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=[],
                                    schedule=[], legend=[], notes=[], classification="",
                                    schedule_title="", legend_title="")
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {K.WALLS: s}, job_no="J1", rev="A",
                                made_by="DM", calc_sheet=False, arete_title_block=True, notes_sheets=True,
                                title_fields=typed)
    doc = pymupdf.open(stream=out)
    notes = {w.field_name: w.field_value for w in doc[1].widgets()}  # S00-01 cover, then S01-01
    assert notes["ADDRESS"] == "12 SMITH ST" and notes["CHECKED BY"] == "JB"
    assert notes["ISSUE DESCRIPTION - 2 (1)"] == "FOR APPROVAL" and notes["ISSUE DESCRIPTION - 1"] == "PRELIMINARY MARK-UP"
    sheet = next(p for p in doc if any((w.field_name or "").endswith("(S10-01)") for w in p.widgets()))
    tb = {w.field_name: w.field_value for w in sheet.widgets()}
    assert tb["DRAWING STATUS (S10-01)"] == "FOR CONSTRUCTION" and tb["ISSUE REVISION - 2 (S10-01)"] == "B"
    assert tb["PROJECT NUMBER (S10-01)"] == "J1"  # untouched defaults stay


def test_members_follow_an_out_of_square_wall():
    """A wall drawn 1.3 degrees off square: the footing along it follows its angle, the bearer
    ending on it and the pier on it move onto it; a member not near it stays put."""
    import math
    import pymupdf
    from app import pdf as P
    from app.schemas import Element, Point
    from app.snap import Geometry, skew_walls
    doc = pymupdf.open()
    pg = doc.new_page(width=1190, height=842)
    for k in range(260):  # square line work so the page counts as a vector drawing
        pg.draw_line((100 + k, 700), (100 + k, 720))
    t = math.tan(math.radians(-1.3))
    for off in (0, 4):  # the two faces of the rear wall
        pg.draw_line((250, 198 + off), (665, 198 + off + 415 * t))
    pg.draw_line((300, 400), (305, 400.1))  # short off-square bit, ignored
    geo = Geometry(pg)
    (a, b), = skew_walls(geo)
    assert abs(math.degrees(math.atan2(b.y - a.y, b.x - a.x)) + 1.3) < 0.05
    w, h = pg.rect.width, pg.rect.height
    els = [Element(kind=k, tag=tg, start=Point(x=x1 / w, y=y1 / h), end=Point(x=x2 / w, y=y2 / h), text="")
           for k, tg, x1, y1, x2, y2 in [("member", "SF1", 252, 195, 660, 195), ("member", "B1", 450, 195, 450, 500),
                                          ("pier", "EP1", 450, 195, 450, 195), ("member", "J1", 252, 330, 650, 330)]]
    s = type("S", (), {})()
    s.elements = els
    pts = lambda e: (pymupdf.Point(e.start.x * w, e.start.y * h), pymupdf.Point(e.end.x * w, e.end.y * h))

    def put(i, r):
        s.elements[i] = s.elements[i].model_copy(update={"start": Point(x=r[0].x / w, y=r[0].y / h),
                                                         "end": Point(x=r[1].x / w, y=r[1].y / h)})
    assert P._follow_skewed_walls(geo, s, pts, put) == 3
    centre = lambda x: 200 + (x - 250) * t
    sf, bearer, pier, joist = (pts(e) for e in s.elements)
    assert abs(sf[0].y - centre(252)) < 0.3 and abs(sf[1].y - centre(660)) < 0.3  # along the wall, at its angle
    assert abs(bearer[0].y - centre(450)) < 0.3 and bearer[1].y == 500  # end on the wall, other end kept
    assert abs(pier[0].y - centre(450)) < 0.3
    assert joist[0].y == 330 and joist[1].y == 330


def _sheet(els, schedule=()):
    from app.schemas import Box, MarkupSheet, ScheduleItem
    return MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1),
                                       elements=els, schedule=[ScheduleItem(tag=t, text=x) for t, x in schedule],
                                       legend=[], notes=[], classification="", schedule_title="", legend_title="")


def _el(kind, tag, x1, y1, x2=None, y2=None, w=1190.0, h=842.0):
    from app.schemas import Element, Point
    x2 = x1 if x2 is None else x2
    y2 = y1 if y2 is None else y2
    return Element(kind=kind, tag=tag, start=Point(x=x1 / w, y=y1 / h), end=Point(x=x2 / w, y=y2 / h), text="")


def test_end_bay_wider_than_bearer_spacing_is_named():
    import pymupdf
    from app import pdf as P
    from app.snap import mm_to_pt
    pg = pymupdf.open().new_page(width=1190, height=842)
    s18, x0 = mm_to_pt(1800, 100), 100.0
    xs = [x0 + s18 * k for k in (1, 2, 3)]
    els = [_el("member", "SF1", x0, 100, x0, 400), _el("member", "SF1", xs[-1] + mm_to_pt(2200, 100), 100,
                                                            xs[-1] + mm_to_pt(2200, 100), 400)]
    els += [_el("member", "B1", x, 100, x, 400) for x in xs]
    out = P._spacing_check(_sheet(els, [("B1", "2/240x45 F7 BEARER AT 1800 CTRS MAX")]), pg, 100, "FLOOR")
    assert len(out) == 1 and "end bay" in out[0] and "2200 mm" in out[0]


def test_beam_span_longer_than_its_calculation_is_named():
    import pymupdf
    from app import pdf as P
    from app.schemas import CalcItem
    from app.snap import mm_to_pt
    pg = pymupdf.open().new_page(width=1190, height=842)
    design = type("D", (), {"calculations": [CalcItem(topic="DECK BEAM VB1 240x45 F17", basis="SPAN 2.8 m BETWEEN C1",
                                                      working="", result="OK")]})()
    spans = P._calc_spans(design)
    assert spans == {"VB1": 2800.0}
    L = mm_to_pt(7600, 100)
    els = [_el("member", "VB1", 100, 100, 100, 100 + L), _el("column", "C1", 100, 100 + L / 2)]  # 3.8 m spans
    out = P._beam_span_check(_sheet(els), pg, 100, "ROOF", spans)
    assert len(out) == 1 and "3.8 m" in out[0] and "2.8 m" in out[0]
    els.append(_el("column", "C1", 100, 100 + L / 4))
    els.append(_el("column", "C1", 100, 100 + 3 * L / 4))
    assert P._beam_span_check(_sheet(els), pg, 100, "ROOF", spans) == []  # 1.9 m spans


def test_columns_match_the_footing_sheet():
    from app import pdf as P
    footing = [_el("column", "C1", 100, 200), _el("column", "C1", 100, 300), _el("column", "C1", 100, 400)]
    roof = _sheet([_el("member", "VB1", 100, 100, 100, 400), _el("column", "C1", 100, 260), _el("column", "C1", 100, 400)])
    w = P._sync_columns(roof, 0, (0, footing, "FOOTING & FLOOR PLAN"), "ROOF FRAMING PLAN")
    assert w and "C1 (2 -> 3)" in w[0]
    ys = sorted(round(e.start.y * 842) for e in roof.elements if e.kind == "column")
    assert ys == [200, 300, 400]
    assert P._sync_columns(roof, 1, (0, footing, "FOOTING & FLOOR PLAN"), "ROOF FRAMING PLAN") == []  # other page


def test_timber_lintel_over_a_steel_one_is_dropped():
    import pymupdf
    from app import pdf as P
    els = [_el("member", "L1", 688, 341, 688, 389), _el("member", "L6", 688, 341, 688, 389),
           _el("member", "L2", 276, 263, 358, 263), _el("member", "L3", 250, 256, 375, 256)]
    s = _sheet(els, [("L6", "2/100x75x8 UA LINTEL"), ("L1", "90x35 F17/LVL LINTEL"),
                     ("L2", "120x35 F17/LVL LINTEL"), ("L3", "140x45 F17/LVL LINTEL")])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    out = P._lintel_checks(None, s, pts, "WALLS")
    assert [e.tag for e in s.elements] == ["L6", "L2", "L3"]
    assert any("L1 removed" in o for o in out) and any("L2 and L3 overlap" in o for o in out)


def test_bearers_along_the_base_wall_are_removed_or_trimmed():
    """markup 9: B1 drawn 4-5 pt beside the perimeter SF1 at the laundry west wall (removed), the east
    wall (removed) and down the D01 line past the laundry / kitchen wall (trimmed to the internal
    wall part); bearers clear of the footings stay."""
    import pymupdf
    from app import pdf as P
    sf = [(250, 198, 675, 188), (675, 188, 675, 514), (373, 514, 675, 514), (373, 275, 373, 514),
          (373, 275, 250, 275), (250, 198, 250, 275)]
    els = [_el("member", "SF1", *c) for c in sf]
    els += [_el("member", "B1", *c) for c in [(245, 198, 245, 275), (313, 197, 313, 275), (377, 195, 377, 517),
                                              (445, 194, 445, 516), (670, 189, 670, 514)]]
    s = _sheet(els)
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))

    def put(i, r):
        from app.schemas import Point
        s.elements[i] = s.elements[i].model_copy(update={"start": Point(x=r[0].x / 1190, y=r[0].y / 842),
                                                         "end": Point(x=r[1].x / 1190, y=r[1].y / 842)})
    out = P._bearers_off_base_walls(s, pts, put, "FOOTINGS")
    bearers = sorted((round(pts(e)[0].x), round(pts(e)[0].y), round(pts(e)[1].y)) for e in s.elements if e.tag == "B1")
    assert bearers == [(313, 197, 275), (377, 195, 275), (445, 194, 516)]
    assert any("removed" in o for o in out) and any("trimmed" in o for o in out)


def test_separate_floor_sheet_bearers_checked_against_footing_sheet():
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    footings = [_el("member", "SF1", *c) for c in [(250, 198, 675, 188), (675, 188, 675, 514), (250, 198, 250, 275)]]
    floor = _sheet([_el("member", "B1", 245, 198, 245, 275), _el("member", "B1", 445, 194, 445, 516),
                    _el("member", "B1", 670, 189, 670, 514), _el("member", "J1", 250, 300, 670, 300)])
    out = P._floor_bearers_vs_footings(floor, pg, 0, (0, footings), "FLOOR FRAMING PLAN")
    assert [round(e.start.x * 1190) for e in floor.elements] == [445, 250]  # B1 at 445 and the joist kept
    assert not any(e.tag == "SF1" for e in floor.elements)  # borrowed footings not drawn
    assert out and "footing sheet" in out[0]
    assert P._floor_bearers_vs_footings(_sheet([_el("member", "B1", 245, 198, 245, 275)]), pg, 1, (0, footings),
                                        "FLOOR FRAMING PLAN") == []  # other page


def test_wet_area_joists_are_not_stretched_wall_to_wall():
    from app import pdf as P
    s = _sheet([], [("J1", "140x45 F7 TP CONTINUOUS JOIST AT 450 CTRS"),
                    ("J3", "140x45 F7 TP CONTINUOUS JOIST AT 350 CTRS UNDER WET / TILED AREAS")])
    assert P._wet_joist_tags(s) == {"J3"}
    assert P._wet_joist_tags(_sheet([], [("J1", "140x45 F7 TP JOIST AT 450 CTRS UNDER BATH")])) == set()  # only one


def test_bracing_over_a_lintel_moves_onto_solid_wall():
    import pymupdf
    from app import pdf as P
    from app.snap import Geometry
    pg = pymupdf.open().new_page(width=1190, height=842)
    for y in (500, 504):  # wall faces with a window gap 380-420
        pg.draw_line((300, y), (380, y))
        pg.draw_line((420, y), (600, y))
    geo = Geometry(pg)
    s = _sheet([_el("member", "L1", 380, 502, 420, 502), _el("bracing", "g - 900", 380, 503, 420, 503)])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))

    def put(i, r):
        from app.schemas import Point
        s.elements[i] = s.elements[i].model_copy(update={"start": Point(x=r[0].x / 1190, y=r[0].y / 842),
                                                         "end": Point(x=r[1].x / 1190, y=r[1].y / 842)})
    out = P._bracing_off_lintels(geo, s, pts, put, "WALLS")
    a, b = pts(s.elements[1])
    assert out and "moved" in out[0]
    assert (round(a.x), round(b.x)) == (339, 379)  # nearest side with solid wall, clear of the lintel


def test_tall_brick_pier_drawn_at_its_350_base_and_600_pier():
    from app.pdf import _sizes
    assert _sizes("230x230 PIER MAX 1200 HIGH ON 350x350 PIER, MAX 2400 TOTAL, ON P2 600 DIA MASS CONCRETE "
                  "BORED PIER") == (600.0, 350.0)
    assert _sizes("230x230 BRICK PIER TO MAX 1500 HIGH ON P1 450 DIA BORED PIER") == (450.0, 230.0)


def test_strip_footing_under_an_existing_wall_moves_beside_it():
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    pg.draw_rect(pymupdf.Rect(664, 178, 670, 525), color=None, fill=(0.7, 0.7, 0.7))  # existing wall, grey fill
    sf = [(277, 192, 667, 183), (667, 183, 667, 481), (391, 481, 667, 481), (391, 192, 391, 481)]
    els = [_el("member", "SF1", *c) for c in sf] + [_el("pier", "EP1", 667, 300), _el("pier", "EP1", 500, 481)]
    s = _sheet(els, [("SF1", "450W x 450 DEEP STRIP FOOTING")])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    out = P._footings_off_existing_walls(pg, s, pts, "FOOTINGS")
    sfs = [pts(e) for e in s.elements if e.tag == "SF1"]
    east = next(l for l in sfs if abs(l[0].x - l[1].x) < 0.1 and l[0].x > 600)
    assert len(sfs) == 4  # kept
    from app.snap import Geometry, drawing_scale, mm_to_pt
    sc = drawing_scale(pg, Geometry(pg))[0]
    half = mm_to_pt(225, sc) if sc else 6.0
    assert abs(east[0].x + half - 664) < 0.3  # parallel, its outside face hard against the existing wall
    north = next(l for l in sfs if abs(l[0].y - l[1].y) > 1 or l[0].y < 200)
    assert abs(max(north[0].x, north[1].x) - east[0].x) < 0.2  # the north footing's end follows it
    ep = next(pts(e)[0] for e in s.elements if e.tag == "EP1" and pts(e)[0].y < 400)
    assert abs(ep.x - east[0].x) < 0.2  # its engaged pier too
    assert out and "parallel" in out[0]
    # Every wall filled grey (new ones too): nothing moves.
    for x in (277, 391):
        pg.draw_rect(pymupdf.Rect(x - 3, 180, x + 3, 485), color=None, fill=(0.7, 0.7, 0.7))
    pg.draw_rect(pymupdf.Rect(270, 478, 670, 484), color=None, fill=(0.7, 0.7, 0.7))
    s2 = _sheet([_el("member", "SF1", *c) for c in sf])
    assert P._footings_off_existing_walls(pg, s2, pts, "FOOTINGS") == []


def test_lintel_inside_the_existing_building_is_removed():
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    g = (0.7, 0.7, 0.7)
    for r in [(513, 270, 519, 333), (513, 369, 519, 520),  # existing wall the new work joins (opening 333-369)
              (814, 381, 819, 410), (814, 446, 819, 523)]:  # existing internal wall deep in the house
        pg.draw_rect(pymupdf.Rect(*r), color=None, fill=g)
    s = _sheet([_el("member", "L1", 474, 378, 508, 378), _el("member", "B1", 480, 200, 480, 520),
                _el("member", "L6", 516, 336, 516, 371), _el("member", "L6", 816, 407, 816, 449)])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    out = P._lintels_off_existing(pg, s, pts, "WALLS")
    assert [round(e.start.x * 1190) for e in s.elements if e.tag == "L6"] == [516]  # the junction opening stays
    assert out and "existing building" in out[0]



def test_strip_footing_set_back_from_an_existing_wall_moves_beside_it_round_a_chimney():
    """markup 53: the link east SF drawn about 1 m in from the existing west wall - it runs right
    beside the wall, stepping round the chimney breast (drawn as an outline, hollow between)."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    g = (0.7, 0.7, 0.7)
    for r in [(677, 170, 683, 424), (658, 424, 702, 432), (677, 432, 683, 468), (658, 468, 702, 477),
              (677, 477, 683, 523)]:
        pg.draw_rect(pymupdf.Rect(*r), color=None, fill=g)
    sf = [(288, 188, 639, 180), (639, 180, 639, 479), (406, 479, 639, 479), (406, 185, 406, 479)]
    s = _sheet([_el("member", "SF1", *c) for c in sf] + [_el("pier", "EP1", 639, 300)],
               [("SF1", "450W x 450 DEEP STRIP FOOTING")])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    out = P._footings_off_existing_walls(pg, s, pts, "FOOTINGS")
    assert out and "beside" in out[0]
    from app.snap import Geometry, drawing_scale, mm_to_pt
    sc = drawing_scale(pg, Geometry(pg))[0]
    half = mm_to_pt(225, sc) if sc else 6.0
    xs = sorted({round(pts(e)[0].x + half, 1) for e in s.elements if e.tag == "SF1"
                 and abs(pts(e)[0].x - pts(e)[1].x) < 0.1 and pts(e)[0].x > 600})
    assert xs == [658.0, 677.0]  # outside face hard against the wall (677) and round the chimney (658)
    assert abs(pts(next(e for e in s.elements if e.tag == "EP1"))[0].x + half - 677) < 0.3


def test_footing_step_between_parallel_runs_is_drawn():
    """A short step between two parallel footing runs (round a chimney breast) closes onto each
    run at its own end - it used to close both ends onto the first run and vanish."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Box
    pg = pymupdf.open().new_page(width=1190, height=842)
    sf = [(300, 200, 600, 200), (600, 200, 600, 450), (600, 450, 585, 450), (585, 450, 585, 500),
          (585, 500, 300, 500), (300, 500, 300, 200)]
    s = _sheet([_el("member", "SF1", *c) for c in sf], [("SF1", "450W x 450 DEEP STRIP FOOTING")])
    s.plan_region = Box(x1=0, y1=0, x2=1, y2=1)
    m = P.PlanMap(pg, s.plan_region)
    bands = P._footing_bands(s, m)
    step = next(v for k, v in bands.items() if k == id(s.elements[2]))
    assert all(abs(q - p) > 5 for p, q, _ in step)  # both faces of the step have length


def test_footing_drawn_in_pieces_beside_an_existing_wall_is_merged_and_placed():
    """markup 56: Claude drew the footing beside the existing wall as a run, a short run by the
    chimney, a jog and a stub, with the south footing running into the wall - it is merged into one
    run hard against the wall face, stepping round the chimney, and the south footing meets it."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    for r in [(677, 170, 683, 424), (658, 424, 702, 432), (677, 432, 683, 468), (658, 468, 702, 477),
              (677, 477, 683, 523)]:
        pg.draw_rect(pymupdf.Rect(*r), color=None, fill=(0.7, 0.7, 0.7))
    sf = [(288, 188, 650, 180), (650, 180, 650, 429), (649, 422, 649, 474), (649, 474, 672, 474),
          (672, 474, 672, 480), (406, 480, 672, 480), (406, 185, 406, 480)]
    s = _sheet([_el("member", "SF1", *c) for c in sf], [("SF1", "450W x 450 DEEP STRIP FOOTING")])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    assert P._footings_off_existing_walls(pg, s, pts, "FOOTINGS")
    from app.snap import Geometry, drawing_scale, mm_to_pt
    sc = drawing_scale(pg, Geometry(pg))[0]
    half = mm_to_pt(225, sc) if sc else 6.0
    verts = sorted({round(pts(e)[0].x + half, 1) for e in s.elements if abs(pts(e)[0].x - pts(e)[1].x) < 0.1
                    and pts(e)[0].x > 600 and abs(pts(e)[1].y - pts(e)[0].y) > 1})
    assert verts == [658.0, 677.0]  # outside faces: round the chimney, and hard against the wall
    south = next(pts(e) for e in s.elements if abs(pts(e)[0].y - 480) < 1 and abs(pts(e)[1].y - 480) < 1)
    assert max(south[0].x, south[1].x) + half <= 658.5  # meets the footing, not on into the wall


def test_callouts_with_their_end_out_in_the_margin_are_still_placed():
    """markup 10: Claude's callouts ended out in the margin (where it pictured the box), outside the
    cropped plan - they all went to the notes. Only the anchor has to be on the plan."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Box
    from app.schemas import SheetKind as K
    src = pymupdf.open()
    pg = src.new_page(width=1190, height=842)
    for k in range(60):
        pg.draw_line((200 + 5 * k, 300), (200 + 5 * k, 500))
    texts = [f"R{i} 240X45 F17/LVL RAFTER AT 600 CTRS. FIX WITH A FRAMING ANCHOR. TYPICAL." for i in range(1, 5)]
    els = [_el("member", "R1", 250, 400, 450, 400)]
    els += [_el("callout", "", x, y, 1150, 40) for x, y in ((260, 350), (300, 420), (400, 380), (440, 460))]
    for e, t in zip(els[1:], texts):
        e.text = t
    s = _sheet(els)
    s.plan_region = Box(x1=180 / 1190, y1=280 / 842, x2=520 / 1190, y2=520 / 842)
    out, _ = P.build_markup_pdf(src.tobytes(), "T", None, None, {K.ROOF: s}, calc_sheet=False)
    page = pymupdf.open(stream=out)[0]
    assert sum(a.info.get("subject") == "Call-out" for a in page.annots()) == 4


def test_plan_sheets_on_one_page_share_one_crop():
    """markup 58: the roof sheet was cropped to its own mark-up and cut through the west wing -
    every plan sheet on the same drawing page now uses the union crop."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Box
    from app.schemas import SheetKind as K
    src = pymupdf.open()
    src.new_page(width=1190, height=842)
    walls = _sheet([_el("member", "L1", 150, 300, 300, 300), _el("member", "L2", 900, 500, 1000, 500),
                    _el("bracing", "h(b) - 900", 150, 500, 200, 500)])
    roof = _sheet([_el("member", "R1", 600, 300, 1000, 300), _el("member", "VB1", 900, 350, 1000, 350),
                   _el("column", "C1", 1000, 500)])
    for s in (walls, roof):
        s.plan_region = Box(x1=0, y1=0, x2=1, y2=1)
    P.build_markup_pdf(src.tobytes(), "T", None, None, {K.ROOF: roof, K.WALLS: walls}, calc_sheet=False)
    assert roof.plan_region == walls.plan_region
    assert roof.plan_region.x1 < 150 / 1190  # the west of the building is on the roof sheet too


def test_bored_pier_beside_an_engaged_pier_is_removed_corners_kept():
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    els = [_el("member", "SF1", 100, 200, 500, 200), _el("member", "SF1", 500, 200, 500, 400)]
    els += [_el("pier", "EP1", x, 200) for x in (200, 260, 320)]  # bearer ends about 1.8 m apart
    # An engaged pier needs no P1 of its own but may sit on one (office practice), no scale: 5 pt
    # "under", 25 pt "beside", 85 pt max P1 spacing. 203 stays under EP 200; 220 goes (one already
    # under 200); 250 moves under EP 260 and 280 then goes; 330 stays beside EP 320 (moving it would
    # leave 140 pt between P1s); 140 / 400 / 460 are clear of the engaged piers.
    els += [_el("pier", "P1", x, 200) for x in (100, 140, 203, 220, 250, 280, 330, 400, 460, 500)]
    s = _sheet(els)
    out = P._piers_to_engaged(s, pg, "FOOTINGS")
    left = sorted(round(e.start.x * 1190) for e in s.elements if e.tag == "P1")
    assert left == [100, 140, 203, 260, 330, 400, 460, 500]
    assert any("moved under" in o for o in out) and any("removed" in o for o in out)


def test_timber_lintel_beside_a_steel_one_in_the_next_leaf_is_dropped():
    """markup 62: L2 in the new link stud wall right beside L6 (2/100x75x8 UA) in the existing brick
    wall, over the same widened hall opening - one opening, one lintel."""
    import pymupdf
    from app import pdf as P
    els = [_el("member", "L2", 663.5, 334, 663.5, 376), _el("member", "L6", 674.7, 334, 674.7, 376),
           _el("member", "L2", 596, 334, 596, 376)]  # another opening, another wall - stays
    s = _sheet(els, [("L2", "120x35 F17/LVL LINTEL"), ("L6", "2/100x75x8 UA STEEL LINTEL")])
    pts = lambda e: (pymupdf.Point(e.start.x * 1190, e.start.y * 842), pymupdf.Point(e.end.x * 1190, e.end.y * 842))
    out = P._lintel_checks(None, s, pts, "WALLS")
    assert sorted((e.tag, round(e.start.x * 1190)) for e in s.elements) == [("L2", 596), ("L6", 675)]
    assert any("L2 removed" in o for o in out)


def test_sheets_in_order_floor_walls_roof():
    import pymupdf
    from app import pdf as P
    from app.schemas import SheetKind as K
    src = pymupdf.open()
    src.new_page(width=1190, height=842)
    sheets = {k: _sheet([_el("member", "B1", 200, 300, 600, 300)]) for k in (K.ROOF, K.WALLS, K.FOUNDATION)}
    out, _ = P.build_markup_pdf(src.tobytes(), "T", None, None, sheets, calc_sheet=False)
    doc = pymupdf.open(stream=out)
    titles = [next(l for l in doc[i].get_text().splitlines() if "PLAN" in l) for i in range(3)]
    assert titles == ["FOOTING & FLOOR PLAN", "WALL FRAMING PLAN", "ROOF FRAMING PLAN"]


def test_doubled_engaged_pier_at_a_bearer_end_is_merged():
    """markup 63: two engaged piers 9 pt apart at the end of the east bearer - the one on the wall
    line stays."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("member", "SF1", 300, 470, 650, 470), _el("member", "B1", 578.5, 190, 578.5, 470),
                _el("pier", "EP1", 578.5, 470), _el("pier", "EP1", 584, 475), _el("pier", "EP1", 462, 470)])
    out = P._piers_to_engaged(s, pg, "FOOTINGS")
    eps = sorted((round(e.start.x * 1190, 1), round(e.start.y * 842, 1)) for e in s.elements if e.tag == "EP1")
    assert eps == [(462.0, 470.0), (578.5, 470.0)] and any("merged" in o for o in out)


def test_columns_on_one_line_with_their_bearer_and_a_pad_under_each():
    """markup 64: deck columns at x 280 and 286 with DB1 at 286, south row at y 516-518 with DB1 at
    513, and the SW column with no pier - columns go on the bearer lines, each on a pad pier."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    els = [_el("member", "DB1", 285.6, 270, 285.6, 516), _el("member", "DB1", 323.7, 512.8, 587.5, 512.8),
           _el("column", "C1", 279.9, 391.5), _el("column", "C1", 285.6, 516.2), _el("column", "C1", 392.1, 518),
           _el("column", "C1", 579.5, 518),
           _el("pier", "P1", 279.9, 391.5), _el("pier", "P1", 392.1, 518), _el("pier", "P1", 579.5, 518),
           _el("pier", "BP1", 285.6, 348.8)]
    s = _sheet(els, [("P1", "450 DIA BORED PIER"), ("C1", "89x3.5 SHS")])
    out = P._columns_and_pads(s, pg, "FOOTINGS")
    cols = sorted((round(e.start.x * 1190, 1), round(e.start.y * 842, 1)) for e in s.elements if e.kind == "column")
    assert cols == [(285.6, 391.5), (285.6, 512.8), (392.1, 512.8), (579.5, 512.8)]
    pads = sorted((round(e.start.x * 1190, 1), round(e.start.y * 842, 1)) for e in s.elements if e.tag == "P1")
    assert pads == cols  # one pad pier under every column
    assert out


def test_outrigger_beam_ends_at_its_column():
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("member", "VB1", 392.1, 475.8, 392.1, 520.7), _el("column", "C1", 392.1, 512.8),
                _el("column", "C1", 579.5, 512.8)])
    P._columns_and_pads(s, pg, "ROOF")
    vb = s.elements[0]
    assert round(vb.end.y * 842, 1) == 512.8


def test_beams_follow_copied_columns_on_the_other_sheets():
    """markup 65: on the roof sheet VB1 sat 1.8 pt off the columns copied from the footing sheet and
    the outriggers 1.5 pt off theirs - the beams move onto the columns; the columns stay put."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("member", "VB1", 294.3, 257.1, 294.3, 517.7), _el("member", "VB1", 409.6, 470.8, 409.6, 517.7),
                _el("column", "C1", 292.5, 382.8), _el("column", "C1", 292.5, 517.3),
                _el("column", "C1", 408.1, 517.3)])
    P._columns_and_pads(s, pg, "ROOF", move_columns=False)
    cols = sorted((round(e.start.x * 1190, 1), round(e.start.y * 842, 1)) for e in s.elements if e.kind == "column")
    assert cols == [(292.5, 382.8), (292.5, 517.3), (408.1, 517.3)]
    vb = [(round(e.start.x * 1190, 1), round(e.end.x * 1190, 1), round(e.end.y * 842, 1))
          for e in s.elements if e.tag == "VB1"]
    assert vb == [(292.5, 292.5, 517.3), (408.1, 408.1, 517.3)]


def test_scale_inferred_from_the_internal_stud_walls_by_length():
    """McRobies WD: external clad walls (4.0 pt) outnumber the internal 90 studs (2.8 pt) - by count
    the plan read 1:50; by length, thinnest main wall, it is 1:100."""
    import pymupdf
    from app.snap import Geometry, drawing_scale
    pg = pymupdf.open().new_page(width=1190, height=842)
    for k in range(40):  # many short external wall pieces, 4.0 pt thick
        y = 100 + 10 * k
        pg.draw_line((100, y), (130, y))
        pg.draw_line((100, y + 4.0), (130, y + 4.0))
    for k in range(8):  # fewer, long internal stud walls, 2.8 pt thick
        y = 100 + 50 * k
        pg.draw_line((300, y), (700, y))
        pg.draw_line((300, y + 2.8), (700, y + 2.8))
    assert drawing_scale(pg, Geometry(pg)) == (100, "inferred from wall thickness")


def test_columns_move_onto_the_architects_posts():
    import pymupdf
    from app import pdf as P
    from app.snap import mm_to_pt
    pg = pymupdf.open().new_page(width=1190, height=842)
    s9 = mm_to_pt(90, 100)
    for y in (300, 400, 500):  # the architect's 90x90 posts on the deck edge (x 200)
        pg.draw_rect(pymupdf.Rect(200 - s9 / 2, y - s9 / 2, 200 + s9 / 2, y + s9 / 2))
    pg.draw_rect(pymupdf.Rect(230 - s9 / 2, 360 - s9 / 2, 230 + s9 / 2, 360 + s9 / 2))  # stair newel, off the line
    for k in range(260):
        pg.draw_line((600, 100 + 2 * k), (620, 100 + 2 * k))
    pg.insert_text((50, 50), "FLOOR PLAN SCALE 1:100", fontsize=8)
    s = _sheet([_el("member", "DB1", 200, 280, 200, 520), _el("column", "C1", 200, 388)])
    out = P._columns_to_posts(s, pg, "FOOTINGS")
    ys = sorted(round(e.start.y * 842) for e in s.elements if e.kind == "column")
    assert ys == [300, 400, 500] and out  # moved onto 400, added at 300 / 500; not at the newel


def test_engaged_piers_under_opening_jambs_and_point_loads():
    """NCC 5.2.6: an engaged pier under each side of an opening (the lintel's ends on the wall sheet)
    and under a double stud carrying a concentrated load - not where one already is, not off the wall."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Point
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("member", "SF1", 100, 200, 600, 200), _el("pier", "EP1", 400, 200)])
    W, H = 1190, 842
    pts = [Point(x=250 / W, y=201 / H), Point(x=330 / W, y=201 / H),  # lintel ends over an opening
           Point(x=402 / W, y=200 / H),  # a lintel end at the existing EP: no second one
           Point(x=520 / W, y=199 / H),  # a double stud under a girder truss
           Point(x=300 / W, y=400 / H)]  # an internal wall far from the base wall: nothing
    out = P._engaged_piers_at_openings(s, pg, 0, (0, pts), "FOOTINGS")
    xs = sorted(round(e.start.x * W) for e in s.elements if e.tag == "EP1")
    assert xs == [250, 330, 400, 520] and out
    assert any(i.tag == "EP1" for i in s.schedule)


def test_opening_engaged_pier_beside_a_bearer_end_pier_is_merged():
    """NCC 5.2.6(e): an engaged pier BENEATH each opening side / concentrated load. A jamb / point-load
    pier within about 300 mm of a bearer-end pier on the same wall is that pier; one further along
    (Saw Mill: the SD2130 jamb 680 mm from the bearer-end pier) stays as its own pier."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)  # no scale: about 8.6 pt merge reach
    els = [_el("member", "SF1", 100, 200, 500, 200)]
    els += [_el("member", "B1", x, 200, x, 450) for x in (200, 258, 316)]
    els += [_el("pier", "EP1", x, 200) for x in (206, 200, 258, 278, 316, 380)]
    s = _sheet(els)
    out = P._piers_to_engaged(s, pg, "FOOTINGS")
    eps = sorted(round(e.start.x * 1190) for e in s.elements if e.tag == "EP1")
    assert eps == [200, 258, 278, 316, 380] and any("merged" in o for o in out)


def test_strip_footing_bored_piers_at_3000_not_1800():
    """markup 67: 'P1 450 DIA BORED PIERS AT MAX 1800 CTRS AND AT CORNERS' - office practice is
    corners, steps, AJs and max 3000 centres. Stringer / bearer pier spacing is left alone."""
    from app.pipeline import strip_footing_pier_spacing
    s = _sheet([_el("callout", "", 100, 100).model_copy(update={"text": "P1 450 DIA BORED PIERS AT MAX 1800 CTRS AND AT CORNERS, STEPS AND AJS"}),
                _el("callout", "", 100, 100).model_copy(update={"text": "ST1 2/190x45 STRINGER ON OWN P1 PIERS AT MAX 1800 CTRS"})],
               [("P1", "450 DIA BORED PIER AT CORNERS AND MAX 1800 CENTRES UNDER STRIP FOOTING"),
                ("BP1", "230x230 BRICK PIER ON 450 DIA BORED PIER AT MAX 1800 CTRS")])
    assert strip_footing_pier_spacing(s) == 2
    assert "MAX 3000 CTRS AND AT CORNERS" in s.elements[0].text and "1800" in s.elements[1].text
    assert "MAX 3000 CENTRES" in s.schedule[0].text and "1800" in s.schedule[1].text


def test_ncc_526_single_storey_and_12m_roof_span():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    # 1:100 - 1 pt = 35.3 mm: walls 400 x 300 pt = 14.1 x 10.6 m (within 12 m across)
    els = [_el("member", "SF1", 100, 100, 500, 100), _el("member", "SF1", 500, 100, 500, 400),
           _el("member", "SF1", 500, 400, 100, 400), _el("member", "SF1", 100, 400, 100, 100),
           _el("pier", "EP1", 100, 250)]
    s = _sheet(els)
    assert OC.engaged_pier_limits(s, pg, 100, "F", 1) == []
    out = OC.engaged_pier_limits(s, pg, 100, "F", 2)
    assert len(out) == 1 and "single storey" in out[0]
    wide = _sheet(els[:1] + [_el("member", "SF1", 500, 100, 500, 500), _el("member", "SF1", 500, 500, 100, 500),
                             _el("member", "SF1", 100, 500, 100, 100), _el("pier", "EP1", 100, 250)])
    out = OC.engaged_pier_limits(wide, pg, 100, "F", 1)  # 14.1 m both ways
    assert len(out) == 1 and "12 m" in out[0]
    assert OC.engaged_pier_limits(_sheet(els[:4]), pg, 100, "F", 2) == []  # no engaged piers


def test_ncc_523_steel_lintels_in_masonry():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    # 1:100: 34 pt = 1200 mm, 10 pt = 353 mm, 100 pt = 3530 mm
    s = _sheet([_el("member", "L1", 100, 100, 134, 100), _el("member", "L2", 200, 100, 210, 100),
                _el("member", "L3", 300, 100, 334, 100), _el("member", "L4", 400, 100, 500, 100),
                _el("member", "L5", 100, 300, 134, 300)],
               [("L1", "2/140x45 F7 TP LINTEL IN BRICK VENEER OUTER SKIN"), ("L2", "90x45 TIMBER IN BRICKWORK"),
                ("L3", "100x75x8 UA STEEL LINTEL TO BRICKWORK"), ("L4", "150x100x10 UA TO BRICKWORK"),
                ("L5", "2/140x45 F7 TP LINTEL")])
    out = OC.masonry_lintels(s, pg, 100, "W", masonry=True)
    assert len(out) == 2 and "L1 in the brickwork" in out[0] and "L2" not in out[0] and "L5" not in out[0]
    assert "L4" in out[1] and "3300" in out[1]
    assert OC.masonry_lintels(s, pg, 100, "W", masonry=False) == []


def test_ncc_525_articulation_joints_to_ncc_568_and_as4773():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    # 1:100 (1 pt = 35.3 mm). One elevation: joints at x 100, 250 (5.3 m), 330 (2.8 m), 2.5 m high.
    els = [_el("member", t, x, 300, x, 371) for t, x in (("AJ1", 100), ("AJ2", 250), ("AJ3", 330))]
    s = _sheet(els)
    s.classification = "AS2870 SITE CLASSIFICATION: M"
    assert OC.articulation_joints(s, pg, 100, "A") == []  # M face finish: 6.0 m
    out = OC.articulation_joints(s, pg, 100, "A", rendered=True)  # M rendered: 5.5 m - still ok
    assert out == []
    s.classification = "AS2870 SITE CLASSIFICATION: H2"  # NCC 6 m ok; AS 4773.1 Table 13.1 5.0 m face
    out = OC.articulation_joints(s, pg, 100, "A")
    assert len(out) == 1 and "within the NCC" in out[0] and "5.3 m (max 5.0 m)" in out[0] and "H2" in out[0]
    s.classification = "SITE CLASS: S"
    assert OC.articulation_joints(s, pg, 100, "A") == []
    s.classification = ""
    out = OC.articulation_joints(s, pg, 100, "A", site="P (AS 2870)")  # NCC 5.6.8 still applies on P
    assert len(out) == 1 and "NCC 5.6.8 spacing applied" in out[0]
    # a 1200 x 1200 opening between AJ1 and AJ2 (5.3 m): NCC 5.6.8(2)(b) max 5 m, joints within 1.2 m
    # of the openings - AJ1 1.8 m, AJ2 2.3 m and AJ3 5.2 m away
    win = pymupdf.Rect(150, 310, 184, 344)
    out = OC.articulation_joints(s, pg, 100, "A", openings=[win], site="M")
    assert len(out) == 2 and "5.3 m (max 5 m" in out[0] and "AJ1 1.8 m" in out[1] and "5.6.8(2)(b)" in out[1]
    # joint width and sealant (5.6.8(2), (4))
    s3 = _sheet(els, [("AJ", "8 WIDE ARTICULATION JOINT, POLYURETHANE FILLER")])
    out = OC.articulation_joints(s3, pg, 100, "A", site="M")
    assert any("8 mm wide" in o for o in out) and any("sealant" in o for o in out)
    s3 = _sheet(els, [("AJ", "10 WIDE ARTICULATION JOINT, FLEXIBLE SEALANT ON BACKER ROD")])
    assert OC.articulation_joints(s3, pg, 100, "A", site="M") == []
    # a joint over a 4.8 m garage door opening
    door = pymupdf.Rect(300, 330, 436, 371)
    s2 = _sheet([_el("member", "AJ1", 350, 300, 350, 330)])
    out = OC.articulation_joints(s2, pg, 100, "A", openings=[door], site="M")
    assert any("garage door" in o for o in out)
    assert "no articulation joints" in OC.articulation_joints(_sheet([]), pg, 100, "A", site="H1")[0]


def test_ncc_522_veneer_height():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("member", "AJ1", 100, 100, 100, 360)])  # 260 pt at 1:100 = 9.2 m
    out = OC.veneer_height(s, pg, 100, "A")
    assert len(out) == 1 and "8.5 m" in out[0] and "AJ1" in out[0]
    s = _sheet([_el("member", "AJ1", 100, 100, 100, 180)])  # 2.8 m
    assert OC.veneer_height(s, pg, 100, "A", "2.4 m ceilings", 2) == []
    assert "3 storey" in OC.veneer_height(s, pg, 100, "A", "2.4 m", 3)[0]
    assert "stated wall height" in OC.veneer_height(s, pg, 100, "A", "9.0 m to the parapet", 2)[0]


def test_ncc_525_articulation_joints_corner_distance_per_elevation():
    """AS 4773.1 Cl 13.3(f): joints within 4500 of each corner, not closer than 230 (veneer). Two
    elevations side by side (K Cotton: north beside east) are measured separately, and corners are
    the full-height wall lines, not the eaves beyond them."""
    import pymupdf
    from app import office_checks as OC
    from app.snap import Geometry
    pg = pymupdf.open().new_page(width=1190, height=842)
    for x0, x1 in ((100, 300), (400, 700)):  # 1:100 - 1 pt = 35.3 mm
        pg.draw_line((x0 - 5, 300), (x1 + 5, 300))  # eaves, overhanging the walls
        pg.draw_line((x0 - 10, 371), (x1 + 10, 371))  # ground line
        for x in (x0 + 10, x1 - 10):  # outer wall corners, full height
            pg.draw_line((x, 300), (x, 371))
        for y in range(310, 371, 10):  # brick coursing
            pg.draw_line((x0 + 10, y), (x1 - 10, y))
    geo = Geometry(pg)
    # AJ1 141 mm from the west corner (too close); AJ2 fine; AJ3 5.3 m from the corner (too far); AJ4 fine
    s = _sheet([_el("member", t, x, 300, x, 371) for t, x in (("AJ1", 114), ("AJ2", 250), ("AJ3", 560), ("AJ4", 650))])
    out = OC.articulation_joints(s, pg, 100, "A", site="M", geo=geo)
    assert len(out) == 1, out  # no spacing warning across the gap between the two elevations
    assert "AJ1 141 mm" in out[0] and "AJ3 5.3 m" in out[0] and "AJ2" not in out[0] and "AJ4" not in out[0]
    assert "min 470" in OC.articulation_joints(s, pg, 100, "A", site="M", geo=geo, cavity=True)[0]
    # without the line work: the old row-wide spacing check (no corners)
    assert "further apart" in OC.articulation_joints(s, pg, 100, "A", site="M")[0]


def test_ncc_525_articulation_joints_internal_corner():
    """AS 4773.1 Cl 13.3(f) at internal corners / steps: a full-height line in the wall face where
    the coursing stops. A downpipe (two lines ~100 apart, no coursing between) is not a corner."""
    import pymupdf
    from app import office_checks as OC
    from app.snap import Geometry

    def page():
        pg = pymupdf.open().new_page(width=1190, height=842)  # 1:100 - 1 pt = 35.3 mm
        pg.draw_line((105, 300), (495, 300))  # eaves
        for x in (110, 300, 490):  # outer corners and a step in the wall face, full height
            pg.draw_line((x, 300), (x, 371))
        for x in (380, 383):  # downpipe
            pg.draw_line((x, 295), (x, 371))
        for y in range(305, 371, 6):  # coursing, stopping at the step and either side of the downpipe
            for a, b in ((110, 300), (300, 380), (383, 490)):
                pg.draw_line((a, y), (b, y))
        return pg

    pg = page()
    geo = Geometry(pg)
    assert [round(c) for c in OC._inner_corners(geo, 110, 490, [("AJ", 200, 300, 371)], 72 / 25.4 / 100)] == [300]
    # AJ2 141 mm from the step (min 230)
    s = _sheet([_el("member", t, x, 300, x, 371) for t, x in (("AJ1", 140), ("AJ2", 296), ("AJ3", 450))])
    out = OC.articulation_joints(s, pg, 100, "A", site="M", geo=geo)
    assert len(out) == 1 and "AJ2 141 mm from the internal corner" in out[0] and "AJ3" not in out[0]
    # a joint right at the step (change of height, Cl 13.3(b)) is fine
    s = _sheet([_el("member", t, x, 300, x, 371) for t, x in (("AJ1", 140), ("AJ2", 300), ("AJ3", 450))])
    assert OC.articulation_joints(s, pg, 100, "A", site="M", geo=geo) == []
    # no joint within 4.5 m of the step
    s = _sheet([_el("member", t, x, 300, x, 371) for t, x in (("AJ1", 135), ("AJ3", 465))])
    out = OC.articulation_joints(s, pg, 100, "A", site="H2", geo=geo)
    assert any("no joint within 4.5 m of the internal corner" in o for o in out)


def test_ncc_552_masonry_piers_carrying_the_roof():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    s = _sheet([_el("column", "BP3", 100, 100), _el("column", "BP3", 200, 100), _el("column", "BP3", 260, 100),
                _el("pier", "BP1", 100, 300), _el("pier", "BP1", 300, 300)],
               [("BP3", "230x230 BRICK PIER SUPPORTING VERANDAH BEAM 2/190x45 F7, 3000 HIGH, 100 BEARING"),
                ("BP1", "230x230 BRICK PIER TO MAX 1500 HIGH ON P1 450 DIA BORED PIER")])  # subfloor - 5.5.6, not 5.5.2
    out = OC.roof_piers(s, pg, 100, "R")  # 1:100: 100 pt = 3.5 m between the first two
    assert len(out) == 2 and out[0].startswith("R: BP3")
    assert "230x230 (min 290x290)" in out[0] and "3.0 m high" in out[0] and "100 bearing" in out[0]
    assert "190x45" not in out[0] and "BP1" not in " ".join(out)
    assert "3.5 m apart" in out[1]
    ok = _sheet([_el("column", "BP3", 100, 100), _el("column", "BP3", 180, 100)],
                [("BP3", "350x350 BRICK PIER TO CARPORT ROOF BEAM, MAX 2400 HIGH, 150 MIN BEARING")])
    assert OC.roof_piers(ok, pg, 100, "R") == []


def test_ncc_4215_strip_footings_by_site_class_and_wall_type():
    from app import office_checks as oc
    assert oc.ncc_wall_type("BRICK VENEER", articulated=True) == "articulated veneer"
    assert oc.ncc_wall_type("Brick veneer") == "veneer"
    assert oc.ncc_wall_type("double brick cavity") == "full"
    assert oc.ncc_wall_type("weatherboard clad timber frame") == "frame"
    office = _sheet([], [("SF1", "450W X 450 DEEP STRIP FOOTING WITH 4/L11TM TOP AND BOTTOM, 50 COVER")])
    # Class S veneer (400x300 3-L8TM) and class M articulated veneer (450x300 3-L11TM): the office footing is fine.
    assert oc.strip_footings_ncc(office, "FOOTINGS", "S", "veneer") == []
    assert oc.strip_footings_ncc(office, "FOOTINGS", "Class M", "articulated veneer") == []
    # Class M masonry veneer: 500 deep (4/L11TM = 360 mm2 covers 3-L12TM = 333).
    (w,) = oc.strip_footings_ncc(office, "FOOTINGS", "AS2870 SITE CLASSIFICATION: M", "veneer")
    assert "SF1 (450 deep)" in w and "4.2.15c" in w and "500 deep" in w
    # Class M full masonry: 900 deep and 4-L12TM.
    (w,) = oc.strip_footings_ncc(office, "FOOTINGS", "M", "full")
    assert "450 deep" in w and "4/L11TM" in w and "900 deep" in w
    # Depth written first, and outside the tables: no Table 4.2.15 check.
    deep = _sheet([], [("SF1", "STRIP FOOTING 600 DEEP x 400 WIDE, 4/L12TM T&B")])
    assert oc.strip_footings_ncc(deep, "FOOTINGS", "M", "articulated full") == []
    assert oc.strip_footings_ncc(office, "FOOTINGS", "H1", "veneer") == []
    assert oc.strip_footings_ncc(office, "FOOTINGS", "M", "") == []


def test_ncc_422_sites_outside_the_housing_provisions():
    from app import office_checks as oc
    sh = _sheet([], [("SF1", "450W X 450 DEEP STRIP FOOTING")])
    assert oc.site_outside_ncc(sh, "FOOTINGS", "M") == []
    assert oc.site_outside_ncc(sh, "FOOTINGS", "") == []
    (w,) = oc.site_outside_ncc(sh, "FOOTINGS", "Class H2")
    assert "H2" in w and "AS 2870" in w
    (w,) = oc.site_outside_ncc(sh, "FOOTINGS", "M-D")
    assert "M-D" in w


def test_ncc_42115_external_slab_cover():
    from app import office_checks as oc
    sh = _sheet([], [("S1", "100 THICK SLAB, SL82 TOP, 30 COVER"),
                     ("S2", "PORCH SLAB 100 THICK, SL82 MESH TOP, 30 COVER"),
                     ("S3", "CARPORT SLAB 100 THICK SL82 TOP, COVER 25"),
                     ("S4", "PAVING SLAB 100 THICK, SL82 TOP, 40 COVER")])
    (w,) = oc.external_slab_cover(sh, "FOOTINGS")
    assert "S2 (30 cover)" in w and "S3 (25 cover)" in w and "S1" not in w and "S4" not in w


def test_ncc_567_flat_bar_lintels_and_schedule():
    import pymupdf
    from app import office_checks as oc, pdf as P
    assert ("UP TO 900", "100x10 FL") in P.MASONRY_LINTELS
    pg = pymupdf.open().new_page(width=1190, height=842)
    per = 72 / 25.4 / 100  # 1:100
    els = [_el("member", "L5", 100, 100, 100 + 850 * per, 100),
           _el("member", "L6", 100, 200, 100 + 850 * per, 200),
           _el("member", "L7", 100, 300, 100 + 1200 * per, 300)]
    sh = _sheet(els, [("L5", "75x10 FL GALV LINTEL IN BRICKWORK"), ("L6", "100x10 FL GALV"), ("L7", "100x10 FL GALV")])
    ws = oc.flat_bar_lintels(sh, pg, 100, "WALLS")
    assert len(ws) == 2 and "L5" in ws[0] and "to 700" in ws[0] and "L7" in ws[1] and "to 900" in ws[1]
    assert oc.flat_bar_lintels(sh, pg, None, "WALLS") == []


def test_ncc_standard_notes_where_the_sheet_has_the_item():
    from types import SimpleNamespace
    from app import pipeline
    from app.schemas import SheetKind
    design = SimpleNamespace(floor_system="slab on ground", floor_description="ceramic tiled living and wet areas",
                             footing_system="stiffened raft", footing_details=["wet area set-down 50"],
                             footing_site_class_used="M", external_wall_type="brick veneer", masonry_walls=[],
                             framing_material="timber", governing_standard="AS 1684.2")
    sh = _sheet([], [("S1", "100 THICK SLAB SL82 TOP"), ("SF1", "INTERNAL STRIP FOOTING 450W X 700 DEEP")])
    pipeline.ncc_notes(SheetKind.FOOTINGS, sh, design)
    joined = " ".join(sh.notes)
    for clause in ("4.2.8", "4.2.19", "4.2.22", "4.2.15"):
        assert clause in joined, clause
    assert "6 m CENTRES" in joined and "6.2.1" not in joined and "STUMP" not in joined
    n = len(sh.notes)
    pipeline.ncc_notes(SheetKind.FOOTINGS, sh, design)
    assert len(sh.notes) == n  # once
    timber = SimpleNamespace(floor_system="suspended timber", floor_description="timber floor", footing_system="stumps",
                             footing_details=[], footing_site_class_used="S")
    sh = _sheet([], [("ST1", "100x100 F7 TP STUMPS ON 400 DIA PADS")])
    pipeline.ncc_notes(SheetKind.FOOTINGS, sh, timber)
    joined = " ".join(sh.notes)
    assert "6.2.1" in joined and "4.2.13" in joined and "4.2.8" not in joined
    walls = _sheet([], [])
    pipeline.ncc_notes(SheetKind.WALLS, walls, design)
    assert any("5.6.7" in n for n in walls.notes) and any("5.6.5" in n for n in walls.notes)
    clad = SimpleNamespace(external_wall_type="weatherboard", masonry_walls=[], framing_material="timber",
                           governing_standard="AS 1684.2")
    walls = _sheet([], [])
    pipeline.ncc_notes(SheetKind.WALLS, walls, clad)
    assert walls.notes == []


def _elevations(spans, y0=300, y1=371):
    """Elevations at 1:100 with brick coursing between y0 and y1, one per (x0, x1) in pt."""
    import pymupdf
    from app.snap import Geometry
    pg = pymupdf.open().new_page(width=1190, height=842)
    for x0, x1 in spans:
        pg.draw_line((x0 - 10, y1), (x1 + 10, y1))
        for x in (x0, x1):
            pg.draw_line((x, y0), (x, y1))
        for y in range(y0 + 10, y1, 10):
            pg.draw_line((x0, y), (x1, y))
    return pg, Geometry(pg)


def test_as4773_movement_joints_on_every_site_class():
    """Cl 13.5: clay walls 12 m or longer need expansion joints at max 8 m, within 4.5 m of corners;
    Cl 13.4: block walls contraction joints at max 7 m. On class S, with no articulation joints."""
    import pymupdf
    from app import office_checks as OC
    pg, geo = _elevations([(100, 500)])  # 400 pt = 14.1 m
    win = pymupdf.Rect(200, 320, 230, 350)  # an opening gives the elevation row when no joints are drawn
    s = _sheet([])
    s.classification = "AS2870 SITE CLASSIFICATION: S"
    (w,) = OC.movement_joints(s, pg, 100, "AJ", [win], geo, "clay")
    assert "14.1 m wall with no expansion joint" in w and "13.5" in w
    # EJ1 at 4.2 m, EJ2 at 12.0 m (7.8 m apart, 2.1 m from the east corner): fine
    ej = [_el("member", "EJ1", 100 + 4200 / 35.28, 300, 100 + 4200 / 35.28, 371),
          _el("member", "EJ2", 100 + 12000 / 35.28, 300, 100 + 12000 / 35.28, 371)]
    s = _sheet(ej)
    s.classification = "AS2870 SITE CLASSIFICATION: S"
    assert OC.movement_joints(s, pg, 100, "AJ", [win], geo, "clay") == []
    # one joint only: 9.9 m from the east corner
    s = _sheet(ej[:1])
    (w,) = OC.movement_joints(s, pg, 100, "AJ", [win], geo, "clay")
    assert "9.9 m from a corner" in w
    # a 10 m clay wall needs none; a 10 m block wall needs contraction joints
    pg, geo = _elevations([(100, 100 + 10000 / 35.28)])
    assert OC.movement_joints(_sheet([]), pg, 100, "AJ", [win], geo, "clay") == []
    (w,) = OC.movement_joints(_sheet([]), pg, 100, "AJ", [win], geo, "concrete")
    assert "no contraction joint" in w and "13.4" in w
    assert OC.masonry_material("200 series concrete blockwork") == "concrete"
    assert OC.masonry_material("brick veneer") == "clay"


def test_as4773_lintels_table_12_2():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    per = 72 / 25.4 / 100
    els = [_el("member", "L5", 100, 100, 100 + 3200 * per, 100),
           _el("member", "L6", 100, 200, 100 + 2200 * per, 200),
           _el("member", "L7", 100, 300, 100 + 1400 * per, 300)]
    sh = _sheet(els, [("L5", "150x100x10 UA GALV LINTEL"), ("L6", "90x90x6 EA GALV"),
                      ("L7", "100x75x8 UA GALV UNDER GIRDER TRUSS")])
    out = OC.masonry_lintels_as4773(sh, pg, 100, "WALLS", masonry=True, tiled_roof=True)
    assert "not in AS 4773.1 Table 12.2" in out[0] and "3000 under a tiled roof" in out[0]
    assert "L5 150X100X10 UA about 3200 mm - max 3000" in out[1] and "nearest listed" in out[1]
    assert "L6 90X90X6 EA about 2200 mm - max 1950" in out[1] and "L7" not in out[1]
    assert "L7" in out[2] and "girder" in out[2]
    out = OC.masonry_lintels_as4773(sh, pg, 100, "WALLS", masonry=True, tiled_roof=False)  # sheet roof: 3450 / 2200
    assert len(out) == 2 and "L7" in out[1]
    assert OC.masonry_lintels_as4773(sh, pg, 100, "WALLS", masonry=False) == []


def test_ncc_vol2_scope_and_as4773_limits():
    import pymupdf
    from app import office_checks as OC
    pg = pymupdf.open().new_page(width=1190, height=842)
    per = 72 / 25.4 / 100
    slab = _el("member", "S1", 100, 100, 100 + 19500 * per, 100 + 9000 * per)
    (w,) = OC.housing_provisions_scope(_sheet([slab]), pg, 100, "F", "M", 1, "2.7 m", reentrant=2)
    assert "2 re-entrant corners" in w and "19.5 m long" in w and "H1D4" in w
    small = _el("member", "S1", 100, 100, 100 + 15000 * per, 100 + 9000 * per)
    assert OC.housing_provisions_scope(_sheet([small]), pg, 100, "F", "M", 2, "2.7 m", reentrant=1) == []
    assert "3 storeys" in OC.housing_provisions_scope(_sheet([small]), pg, 100, "F", "S", 3)[0]
    assert OC.housing_provisions_scope(_sheet([slab]), pg, 100, "F", "H1", reentrant=3) == []  # named elsewhere
    assert OC.masonry_wind_scope("W", "N3", True) == []
    out = OC.masonry_wind_scope("W", "WIND CLASS N4", True)
    assert len(out) == 2 and "H1D5" in out[0] and "tie-down rods" in out[1]
    assert len(OC.masonry_wind_scope("W", "C2", True, reinforced=True)) == 1
    assert OC.masonry_wind_scope("W", "N4", False) == []
    (w,) = OC.building_limits("W", "40°", 1, "3.3 m", True)
    assert "40 degrees" in w and "3300" in w
    assert OC.building_limits("W", "22.5 deg", 2, "2.7 m", True) == []
    piers = _sheet([], [("BP1", "230x230 BRICK PIER ON P1"), ("B1", "2/240x45 F7 TP BEARER")])
    assert "14.6" in OC.subfloor_piers_as4773(piers, "F")[0]
    piers.schedule.append(piers.schedule[0].model_copy(update={"tag": "EP1", "text": "350 x 230 ENGAGED PIER"}))
    assert OC.subfloor_piers_as4773(piers, "F") == []
    par = _sheet([], [("W1", "190 BLOCK PARAPET 900 HIGH")])
    assert "14.9" in OC.parapets(par, "W", "N2")[0] and "outside" in OC.parapets(par, "W", "N4")[0]


def test_as4773_wall_notes_tie_duty():
    from types import SimpleNamespace
    from app import pipeline
    from app.schemas import SheetKind
    veneer = SimpleNamespace(external_wall_type="brick veneer", wall_height="2.7 m", masonry_walls=[],
                             framing_material="timber", governing_standard="AS 1684.2")
    walls = _sheet([], [])
    pipeline.ncc_notes(SheetKind.WALLS, walls, veneer, "N3")
    joined = " ".join(walls.notes)
    assert "FOR N3 AND WALLS TO 2700 HIGH: LIGHT DUTY WITH STUDS AT 450, MEDIUM DUTY AT 600" in joined
    assert "TABLE 4.1" in joined and "14.8.2" in joined and "14.8.1" not in joined and "CL 12.2" in joined
    cavity = SimpleNamespace(external_wall_type="double brick cavity", wall_height="", masonry_walls=[],
                             framing_material="masonry", governing_standard="AS 4773.1")
    walls = _sheet([], [])
    pipeline.ncc_notes(SheetKind.WALLS, walls, cavity, "N2")
    assert "FOR N2: LIGHT DUTY AT 450 OR MEDIUM DUTY AT 600" in " ".join(walls.notes)
    block = SimpleNamespace(external_wall_type="single leaf 190 blockwork", wall_height="", masonry_walls=[],
                            framing_material="masonry", governing_standard="AS 4773.1")
    walls = _sheet([], [])
    pipeline.ncc_notes(SheetKind.WALLS, walls, block, "N2")
    assert any("14.8.1" in n for n in walls.notes)


def test_ncc_notes_from_markup_69():
    """Job 69: a shower set-down trimmed into the TIMBER floor is not a slab recess (no 4.2.22
    note); Claude's own subfloor ventilation note without the vent area gets the area added."""
    from types import SimpleNamespace
    from app import pipeline
    from app.schemas import SheetKind
    design = SimpleNamespace(floor_system="suspended timber floor, garage slab on ground",
                             floor_description="timber floor, step-free shower", footing_system="strip footings",
                             footing_details=[], footing_site_class_used="P")
    sh = _sheet([], [("S1", "100 THICK GARAGE SLAB, SL82 TOP, N25"),
                     ("J3", "140x45 F7 TP JOIST AT 350 CTRS. TRIM / SET DOWN FOR STEP-FREE SHOWER FALLS"),
                     ("EP1", "350 WIDE x 230 ENGAGED PIER")])
    sh.notes = ["- SUBFLOOR VENTILATION TO NCC 2022 HOUSING PROVISIONS 6.2.1: VENTS EVENLY SPACED, MAX 600 FROM CORNERS."]
    pipeline.ncc_notes(SheetKind.FOOTINGS, sh, design)
    joined = " ".join(sh.notes)
    assert "4.2.22" not in joined
    assert "2000 / 4000 / 6000 mm2" in sh.notes[0] and sum("VENTILATION" in n for n in sh.notes) == 1
    sh = _sheet([], [("S1", "100 THICK SLAB WITH 50 SET-DOWN TO SHOWERS")])
    pipeline.ncc_notes(SheetKind.FOOTINGS, sh, design)
    assert any("4.2.22" in n for n in sh.notes)


def test_piers_merged_and_paired_job_70():
    """Mark-up 70: a BP1 drawn 250 mm beside a deck column's P1 on the same deck bearer is merged into
    the column's pad; the BP1s under the north ramp stringer are set in pairs with the columns / piers
    under the south one; a stringer pier 420 mm from a base-wall P1 is named as a clash."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Element, Point
    pg = pymupdf.open().new_page(width=1190, height=842)

    def col(x, y):
        return Element(kind="column", tag="C1", start=Point(x=x / 1190, y=y / 842), end=Point(x=x / 1190, y=y / 842), text="")

    els = [_el("member", "DB1", 269, 250, 269, 518), _el("member", "ST1", 269, 482, 590, 482),
           _el("member", "ST1", 269, 518, 590, 518), _el("member", "SF1", 380, 470, 600, 470),
           col(269, 475), _el("pier", "P1", 269, 475), _el("pier", "BP1", 269, 482), _el("pier", "BP1", 269, 453),
           col(386, 518), _el("pier", "P1", 386, 518), _el("pier", "BP1", 394, 482),
           col(580, 518), _el("pier", "P1", 580, 518), _el("pier", "BP1", 590, 482),
           _el("pier", "P1", 470, 470)]
    sh = _sheet(els, [("BP1", "230x230 BRICK PIER ON P1"), ("P1", "450 DIA BORED PIER")])
    out = P._pier_clashes(sh, pg, 100, "FOOTINGS")
    piers = sorted((round(e.start.x * 1190), round(e.start.y * 842), e.tag) for e in sh.elements if e.kind == "pier")
    assert (269, 482, "BP1") not in piers and (269, 475, "P1") in piers and (269, 453, "BP1") in piers
    assert (386, 482, "BP1") in piers and (580, 482, "BP1") in piers  # paired with the south columns
    assert any("merged" in o and "BP1 247 mm from P1" in o for o in out)
    assert any("pair up" in o for o in out)
    assert not any("clash" in o for o in out)  # base-wall P1 at 470 is clear of the stringer piers
    sh.elements.append(_el("pier", "P1", 390, 470))  # a base-wall pier right beside the stringer pier
    sh.elements.append(_el("member", "SF1", 380, 470, 600, 470))
    out = P._pier_clashes(sh, pg, 100, "FOOTINGS")
    assert any("clash" in o and ("BP1 / P1" in o or "P1 / BP1" in o) for o in out), out


def test_double_studs_match_on_wall_and_roof_job_70():
    """Mark-up 70: the wall sheet had DS at (386,342) and (386,475), the roof sheet at (269,250),
    (388,475) and (580,475). Both sheets now show the same four: the roof's (388,475) is the wall's
    (386,475), the others are added to the sheet that lacked them."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    wall = _sheet([_el("column", "DS", 386, 342), _el("column", "DS", 386, 475)])
    roof = _sheet([_el("column", "DS", 269, 250), _el("column", "DS", 388, 475), _el("column", "DS", 580, 475),
                   _el("column", "C1", 269, 522)])
    u = P._union_columns([(wall, "WALL"), (roof, "ROOF")], pg, 100, {"C1"})
    want = [(269, 250), (386, 342), (386, 475), (580, 475)]
    assert sorted((round(c.start.x * 1190), round(c.start.y * 842)) for c in u) == want
    for sh, t in ((wall, "WALL"), (roof, "ROOF")):
        out = P._sync_columns(sh, 0, (0, u, "wall and roof sheets"), t)
        assert out and "wall and roof sheets" in out[0]
        ds = sorted((round(e.start.x * 1190), round(e.start.y * 842)) for e in sh.elements if e.tag == "DS")
        assert ds == want
    assert any(e.tag == "C1" for e in roof.elements)  # master-sheet columns left to the master sync


def test_pier_hole_cutting_strip_footing_is_named():
    """McRobies / Saw Mill: a ramp / stair stringer run 225 mm beside the base wall puts its piers'
    holes into the 450 wide strip footing; a pier on the footing, or one clear of it, is not named."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    # 1:100 -> 1 mm = 0.02835 pt; 225 mm = 6.4 pt, 900 mm = 25.5 pt
    els = [_el("member", "SF1", 380, 470, 700, 470), _el("member", "ST1", 380, 476.4, 650, 476.4),
           _el("pier", "BP1", 420, 476.4), _el("pier", "P1", 500, 470), _el("pier", "BP1", 600, 495.5)]
    sh = _sheet(els, [("SF1", "450W x 450 DEEP STRIP FOOTING"), ("P1", "600 DIA BORED PIER"),
                      ("BP1", "230x230 BRICK PIER ON P1")])
    out = P._pier_clashes(sh, pg, 100, "FOOTINGS")
    cut = [o for o in out if "cut into the strip footing" in o]
    assert cut and "(1)" in cut[0] and "BP1 226 mm from SF1" in cut[0], out


def _dashed(page, a, b, dash=9.0, gap=5.5):
    """A dashed line drawn as separate short lines, as architects' PDFs do."""
    import math
    import pymupdf
    a, b = pymupdf.Point(a), pymupdf.Point(b)
    L = abs(b - a)
    u = (b - a) / L
    t = 0.0
    while t + dash <= L:
        page.draw_line(a + u * t, a + u * (t + dash), color=(0, 0, 0), width=0.36)
        t += dash + gap


def _hip_roof_page():
    """31 Saw Mill Court's main roof: eaves 122-836 x 196-522, ridge at y 358 from 274 to 672,
    hips to the four corners (the deck is under the east hip end)."""
    import pymupdf
    pg = pymupdf.open().new_page(width=1190, height=842)
    for a, b in (((122, 196), (836, 196)), ((836, 196), (836, 522)), ((122, 522), (836, 522)),
                 ((122, 196), (122, 522)), ((274, 358), (672, 358)), ((122, 196), (274, 348)),
                 ((122, 522), (276, 368)), ((836, 196), (682, 350)), ((836, 522), (682, 368))):
        _dashed(pg, a, b)
    return pg


def test_roof_lines_read_from_dashed_plan_lines():
    from app.snap import roof_lines
    from app import pdf as P
    pg = _hip_roof_page()
    r = roof_lines(pg)
    assert len(r["eaves"]) == 4 and len(r["ridges"]) == 1 and len(r["hips"]) == 4
    (a, b), = r["ridges"]
    assert abs(a.y - 358) < 1 and 270 < min(a.x, b.x) < 290 and 655 < max(a.x, b.x) < 675
    note = P._roof_note(pg)
    assert "RIDGE" in note and "EAVES" in note and "HIPS" in note


def test_deck_beam_past_the_eaves_is_named():
    """Saw Mill: VB1 / C1 at the deck edge (x 857, y 533) are past the eaves (836, 522); on the
    wall lines (812, 497) they are under the roof."""
    from app import pdf as P
    pg = _hip_roof_page()
    els = [_el("member", "VB1", 728, 533, 857, 533), _el("member", "VB1", 857, 354, 857, 533),
           _el("column", "C1", 857, 533), _el("column", "C1", 728, 533)]
    out = P._outside_eaves(_sheet(els), pg, "ROOF")
    assert out and "C1, VB1 (4)" in out[0], out
    els = [_el("member", "VB1", 728, 497, 812, 497), _el("member", "VB1", 812, 354, 812, 497),
           _el("column", "C1", 812, 497)]
    assert P._outside_eaves(_sheet(els), pg, "ROOF") == []


def test_bearers_set_out_at_1800_and_engaged_piers_at_their_ends():
    """31 Saw Mill Court: B1 'AT MAX 1800 CTRS' drawn at 1790 / 1290 / 1320 / 1230 from the north
    wall, engaged piers all along the walls. Set out from the north wall at 1800: 4 bearers (two
    merged), the BP piers go with them, and only the bearer-end engaged piers stay."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    # 1:100: 1800 mm = 51.0 pt. North wall y 200, south wall y 200 + 8270 mm = 434.4
    mm = 72 / 25.4 / 100
    N, S = 200.0, 200.0 + 8270 * mm
    ys = [N + d * mm for d in (1790, 3080, 4400, 5630, 7000)]
    els = [_el("member", "SF1", 100, N, 700, N), _el("member", "SF1", 100, S, 700, S),
           _el("member", "SF1", 100, N, 100, S), _el("member", "SF1", 700, N, 700, S)]
    els += [_el("member", "B1", 100, y, 700, y) for y in ys]
    els += [_el("pier", "BP1", 400, y) for y in ys]
    els += [_el("pier", "EP1", x, y) for y in ys for x in (100, 700)]
    els += [_el("pier", "EP1", x, N) for x in (180, 260, 340)]  # along the north wall: no bearer lands
    els += [_el("member", "B2", 300, N - 30, 340, N - 30)]  # a landing bearer outside (no centres): ignored
    sh = _sheet(els, [("B1", "2/240x45 F7 TP CONTINUOUS BEARER AT MAX 1800 CTRS"), ("SF1", "450W STRIP"),
                      ("B2", "2/190x45 F7 TP DECK BEARER"),
                      ("BP1", "230x230 BRICK PIER"), ("EP1", "ENGAGED PIER")])
    out = P._bearer_grid(sh, pg, 100, "FOOTINGS")
    assert out and "1800 ctrs" in out[0] and "merged" in out[0], out
    rows = sorted(round((e.start.y * 842 - N) / mm) for e in sh.elements if e.tag == "B1")
    assert rows == [1800, 3600, 5400, 7200], rows
    bp = sorted(round((e.start.y * 842 - N) / mm) for e in sh.elements if e.tag == "BP1")
    assert set(bp) == {1800, 3600, 5400, 7200}
    P._align_engaged_piers(sh, pg.rect)
    out = P._engaged_piers_at_bearer_ends(sh, pg, 100, "FOOTINGS")
    assert out and "removed" in out[0]
    eps = sorted((round(e.start.x * 1190), round((e.start.y * 842 - N) / mm)) for e in sh.elements if e.tag == "EP1")
    assert [y for x, y in eps if x == 100] == [1800, 3600, 5400, 7200], eps
    assert not any(y == 0 for x, y in eps)


def test_strip_footing_corner_pier_not_merged_into_deck_column_pad():
    """Saw Mill: the P1 at the dining's south-east footing corner was merged into the deck column's
    pad 550 mm away (both on the deck bearer B2), leaving the strip footing corner with no pier."""
    import pymupdf
    from app import pdf as P
    pg = pymupdf.open().new_page(width=1190, height=842)
    els = [_el("member", "SF1", 700, 352, 812, 352), _el("member", "SF1", 812, 214, 812, 352),
           _el("member", "B2", 812, 352, 812, 533),
           _el("pier", "P1", 812, 352), _el("pier", "P1", 812, 367), _el("column", "C2", 812, 367)]
    sh = _sheet(els, [("P1", "450 DIA BORED PIER"), ("SF1", "450W STRIP"), ("B2", "DECK BEARER")])
    out = P._pier_clashes(sh, pg, 100, "FOOTINGS")
    piers = sorted((round(e.start.x * 1190), round(e.start.y * 842)) for e in sh.elements if e.kind == "pier")
    assert piers == [(812, 352), (812, 367)], piers
    assert any("clash" in o for o in out), out



def test_ep2_reinforced_engaged_piers_over_1200():
    """Saw Mill (N3): engaged piers where the base wall is over 1.2 m high are EP2 - reinforced to
    AS 4773.1 Cl 6.7.2 with Table 6.3 centres; a point-load pier on that wall takes the EP2 tag."""
    import pymupdf
    from app import pdf as P
    from app.pipeline import ep2_spacing_m, ep2_text, office_notes
    from app.schemas import Point, SheetKind
    assert ep2_spacing_m("N3", 2.4) == 3.0 and ep2_spacing_m("N3", 2.7) == 2.4 and ep2_spacing_m("N4", 3.0) == 1.2
    assert ep2_spacing_m("C3", 2.4) is None and ep2_spacing_m("", 2.4) is None
    t = ep2_text("N3")
    assert "REINFORCED" in t and "6.7.2" in t and "3.0 M TO 2.4 M HIGH, 2.4 M TO 2.7 M, 1.8 M TO 3.0 M" in t
    pg = pymupdf.open().new_page(width=1190, height=842)
    W, H = 1190, 842
    s = _sheet([_el("member", "SF1", 100, 200, 600, 200), _el("member", "SF1", 100, 500, 600, 500),
                _el("pier", "EP2", 400, 200), _el("pier", "EP1", 400, 500)],
               [("EP1", "ENGAGED PIER"), ("EP2", "REINFORCED ENGAGED PIER")])
    pts = [Point(x=250 / W, y=200 / H), Point(x=250 / W, y=500 / H)]
    P._engaged_piers_at_openings(s, pg, 0, (0, pts), "FOOTINGS")
    added = {(round(e.start.y * H), e.tag) for e in s.elements if e.kind == "pier" and round(e.start.x * W) == 250}
    assert added == {(200, "EP2"), (500, "EP1")}
    office_notes(SheetKind.FOOTINGS, s, [], "N3")
    sched = {i.tag: i.text for i in s.schedule}
    assert "TABLE 6.3" in sched["EP2"] and "REINFORCED" not in sched["EP1"]


def test_office_pier_notation_on_the_sheets():
    """Office notation: BP = bored pier, MP = masonry (brick) pier, EP = engaged pier."""
    from app.pdf import office_pier_tags
    t = ("P1: 450 DIA BORED PIER. BP1: 230x230 BRICK PIER ON P1. BP2: ... ON P2 600 DIA. "
         "EP1 / EP2 ENGAGED PIER. NCC P2.1.1. SP1")
    assert office_pier_tags(t) == ("BP1: 450 DIA BORED PIER. MP1: 230x230 BRICK PIER ON BP1. MP2: ... ON BP2 600 DIA. "
                                   "EP1 / EP2 ENGAGED PIER. NCC P2.1.1. SP1")


def test_tags_have_no_leader_lines():
    """Office practice: tags sit beside what they name with no small leader line (callouts keep theirs)."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Box, MarkupSheet, Point, SheetKind
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    els = [_el("member", "B1", 300 + 20 * i, 300, 300 + 20 * i, 500) for i in range(12)]
    els += [_el("pier", "P1", 300 + 20 * i, 300 + 25 * j) for i in range(12) for j in range(9)]
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=els,
                                    schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                    legend_title="")
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {SheetKind.FOOTINGS: s}, calc_sheet=False)
    assert not [a for a in pymupdf.open(stream=out)[0].annots() if a.info.get("subject") == "Tag Leader"]


def test_detail_title_text_arete():
    from app.pdf import detail_title_text
    assert detail_title_text("C1 base plate detail 1:5") == ("C1 BASE PLATE DETAIL", "1 : 5")
    assert detail_title_text("Floor level change section") == ("FLOOR LEVEL CHANGE SECTION", "N.T.S.")
    assert detail_title_text("tie down") == ("TIE DOWN DETAIL", "N.T.S.")


def test_callouts_arete_leaders():
    """Arete notes: no box, 8 pt, a fine leader from a shoulder at the text to a small filled
    arrowhead, grouped with the note."""
    import pymupdf
    from app import pdf as P
    from app.schemas import Box, MarkupSheet, SheetKind
    src = pymupdf.open()
    src.new_page(width=1190.55, height=841.89)
    els = [_el("member", "B1", 300, 300, 700, 300), _el("callout", "", 500, 300).model_copy(update={"text": "B1 2/240X45 F7 TP BEARERS. TYPICAL."})]
    s = MarkupSheet.model_construct(source_page_number=1, plan_region=Box(x1=0, y1=0, x2=1, y2=1), elements=els,
                                    schedule=[], legend=[], notes=[], classification="", schedule_title="",
                                    legend_title="")
    out, _ = P.build_markup_pdf(src.tobytes(), "1 TEST ST", None, None, {SheetKind.FOOTINGS: s}, calc_sheet=False)
    doc = pymupdf.open(stream=out)
    page = doc[0]
    notes = [a for a in page.annots() if a.info.get("subject") == "Call-out"]
    leaders = [a for a in page.annots() if a.info.get("subject") == "Call-out Leader"]
    assert len(notes) == 1 and "/Helv 8" in doc.xref_object(notes[0].xref)
    assert notes[0].border.get("width", 0) == 0 and "/CL [" not in doc.xref_object(notes[0].xref)  # no box, own leader
    kinds = sorted(a.type[1] for a in leaders)
    assert kinds == ["PolyLine", "Polygon"]  # leader with shoulder + filled arrowhead
    assert all(f"/IRT {notes[0].xref} 0 R" in doc.xref_object(a.xref) for a in leaders)
    line = next(a for a in leaders if a.type[1] == "PolyLine")
    assert abs(line.border["width"] - P.LW_LEADER) < 0.01
