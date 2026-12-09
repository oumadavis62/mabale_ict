from datetime import datetime
from zoneinfo import ZoneInfo
from html import escape
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()


def _cbe_helpers():
    from app.new_ui import _db, _school_session, _msa_require_school_admin, _audit
    return _db, _school_session, _msa_require_school_admin, _audit


def _cbe_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cbe_grade_points_config (
            school_id INTEGER NOT NULL,
            assessment_type TEXT NOT NULL,
            points REAL NOT NULL,
            grade TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (school_id, assessment_type, points)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cbe_external_results (
            school_id INTEGER NOT NULL,
            assessment_type TEXT NOT NULL,
            exam_year TEXT NOT NULL,
            exam_name TEXT NOT NULL,
            candidate_no TEXT NOT NULL,
            candidate_name TEXT NOT NULL,
            student_id INTEGER,
            gender TEXT NOT NULL DEFAULT '',
            class_id INTEGER,
            class_name TEXT NOT NULL DEFAULT '',
            stream_name TEXT NOT NULL DEFAULT '',
            subject_id INTEGER,
            subject_name TEXT NOT NULL,
            teacher_id INTEGER,
            teacher_name TEXT NOT NULL DEFAULT '',
            points REAL NOT NULL,
            official_grade TEXT NOT NULL,
            recorded_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (school_id, assessment_type, exam_year, exam_name, candidate_no, subject_name)
        )
    """)
    # Safe additive migration for databases that already created the first CBE schema.
    try:
        existing_columns = {
            str(row["name"]) for row in cur.execute("PRAGMA table_info(cbe_external_results)").fetchall()
        }
    except Exception:
        existing_columns = set()
    for column_name, definition in (
        ("student_id", "INTEGER"),
        ("class_id", "INTEGER"),
        ("subject_id", "INTEGER"),
        ("teacher_id", "INTEGER"),
        ("teacher_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column_name not in existing_columns:
            cur.execute("ALTER TABLE cbe_external_results ADD COLUMN %s %s" % (column_name, definition))


def _cbe_guard(request):
    _db, _school_session, _msa_require_school_admin, _audit = _cbe_helpers()
    sid = _school_session(request)
    if not sid:
        return None, RedirectResponse("/", status_code=303)
    if not _msa_require_school_admin(request, sid):
        return None, HTMLResponse("External examination analysis is available to the School Admin only.", 403)
    return sid, None


def _cbe_page(title, content):
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>%s | Mabale_ICT</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f8f5;color:#20382b;font:14px/1.5 Arial,Helvetica,sans-serif}
.top{background:#fff;border-bottom:1px solid #dce8df;padding:14px 24px;display:flex;justify-content:space-between;align-items:center}
.brand{font-weight:900;color:#176b3a;font-size:17px}.crumb{color:#718077;font-size:12px}
.wrap{max-width:1420px;margin:auto;padding:22px}.hero{padding:24px 26px;border-radius:16px;background:linear-gradient(120deg,#145b38,#23824d);color:#fff}
.hero h1{margin:0 0 5px;font-size:clamp(23px,3vw,32px)}.hero p{margin:0;color:#e0f1e5}
.actions{display:flex;gap:9px;flex-wrap:wrap;margin:15px 0}.btn{border:0;border-radius:9px;background:#176b3a;color:white;padding:11px 15px;font-weight:800;text-decoration:none;cursor:pointer;display:inline-flex;align-items:center;justify-content:center}
.btn.alt{background:white;color:#176b3a;border:1px solid #d4e3d8}.btn.dark{background:#254b35}
.panel{background:#fff;border:1px solid #e0e9e2;border-radius:14px;padding:18px;margin:14px 0;box-shadow:0 4px 16px #173a2508}
.panel h2{margin:0 0 12px;font-size:17px;color:#1d442d}.muted{color:#718077;font-size:12px}
.tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.tile{border:1px solid #dce9df;border-radius:12px;padding:17px;background:linear-gradient(145deg,#fff,#f6fbf7)}
.tile h3{margin:0 0 4px;color:#195c36}.tile p{margin:0 0 12px;color:#6b7a70;font-size:12px}
table{width:100%%;border-collapse:collapse;min-width:760px}th,td{padding:10px;border:1px solid #e2e9e4;text-align:left;font-size:12px}th{background:#f3f7f4;color:#31553d}td{background:#fff}
.table-wrap{overflow:auto;border:1px solid #e2e9e4;border-radius:10px}
.filters{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
label{display:flex;flex-direction:column;gap:5px;font-size:11px;font-weight:800;color:#496151}
input,select{width:100%%;min-height:40px;border:1px solid #d5e1d8;border-radius:8px;padding:9px 10px;background:#fff;color:#20382b;font:inherit}
dialog{border:0;border-radius:16px;padding:0;width:min(560px,calc(100%% - 24px));box-shadow:0 20px 70px #102b1c55}
dialog::backdrop{background:#14291d88}.modal-head{padding:17px 19px;border-bottom:1px solid #e3ebe5;display:flex;justify-content:space-between;align-items:center}
.modal-body{padding:18px}.modal-foot{padding:14px 18px;border-top:1px solid #e3ebe5;display:flex;justify-content:flex-end;gap:8px}
.modal-head h3{margin:0;color:#1d442d}.close{border:0;background:#f0f5f1;border-radius:8px;padding:7px 10px;cursor:pointer}
.row-actions{display:flex;gap:8px;flex-wrap:wrap}.status{padding:10px 12px;border-radius:9px;background:#edf7ef;color:#205b35;font-weight:700;margin:12px 0}
.grid-input{min-width:110px}.point-input{max-width:120px}.grade-preview{font-weight:900;color:#176b3a}
.note{padding:11px;border-radius:9px;background:#f5f8f5;color:#69796e;font-size:12px;margin-top:10px}
@media(max-width:700px){.wrap{padding:12px}.top{padding:12px}.tiles{grid-template-columns:1fr}.filters{grid-template-columns:1fr}.hero{padding:19px}.panel{padding:13px}.actions .btn{flex:1}}
</style></head><body><header class="top"><div><div class="brand">Mabale_ICT</div><div class="crumb">Academics / External Examination</div></div><a class="btn alt" href="/app">Back to dashboard</a></header>
<main class="wrap">%s</main></body></html>""" % (escape(title), content))


@router.get("/app/academics/external-analysis")
def cbe_external_examination_home(request: Request, assessment_type: str = "", year: str = "", exam_name: str = ""):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    # Preserve all legacy external-exam filters, entry/import views and save notices.
    if request.query_params.get("exam_type") or request.query_params.get("view") or request.query_params.get("notice"):
        from app.new_ui import external_exam_analysis_page
        return external_exam_analysis_page(
            request, request.query_params.get("exam_type", ""),
            request.query_params.get("year", ""), request.query_params.get("exam_name", ""),
            request.query_params.get("view", "")
        )
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        rows = cur.execute(
            "SELECT * FROM cbe_external_results WHERE school_id=? ORDER BY exam_year DESC, exam_name, candidate_name, subject_name",
            (sid,)
        ).fetchall()
        schemes = cur.execute(
            "SELECT assessment_type, COUNT(*) AS rules FROM cbe_grade_points_config WHERE school_id=? AND active=1 GROUP BY assessment_type",
            (sid,)
        ).fetchall()
    finally:
        con.close()
    all_rows = [dict(r) for r in rows]
    assessment_type = assessment_type if assessment_type in ("KJSEA", "KSSEA") else ""
    assessment_types = ("KJSEA", "KSSEA")
    years = sorted({str(r.get("exam_year") or "") for r in all_rows}, reverse=True)
    names = sorted({str(r.get("exam_name") or "") for r in all_rows if not assessment_type or r.get("assessment_type") == assessment_type})
    filtered = [r for r in all_rows if (not assessment_type or r["assessment_type"] == assessment_type)
                and (not year or r["exam_year"] == year) and (not exam_name or r["exam_name"] == exam_name)]
    candidates = len({(r["assessment_type"], r["exam_year"], r["exam_name"], r["candidate_no"]) for r in filtered})
    subjects = len({r["subject_name"] for r in filtered})
    scheme_map = {str(r["assessment_type"]): int(r["rules"] or 0) for r in schemes}
    type_opts = "".join("<option %s value='%s'>%s</option>" % ("selected" if assessment_type == t else "", t, t) for t in assessment_types)
    year_opts = "<option value=''>All years</option>" + "".join("<option %s value='%s'>%s</option>" % ("selected" if year == y else "", escape(y), escape(y)) for y in years)
    name_opts = "<option value=''>All assessments</option>" + "".join("<option %s value='%s'>%s</option>" % ("selected" if exam_name == n else "", escape(n), escape(n)) for n in names)
    body = """
<section class="hero"><div class="crumb" style="color:#dcefe2">EXTERNAL ASSESSMENT WORKSPACE</div><h1>External Examination</h1>
<p>Manage CBE achievement results separately from internal marks and legacy external examination records.</p></section>
%s
<div class="actions"><button class="btn" onclick="document.getElementById('filterModal').showModal()">Filter assessments</button>
<a class="btn alt" href="/app/academics/external-analysis/cbe/config">Grade &amp; points configuration</a>
<a class="btn dark" href="/app/academics/external-analysis/legacy">Legacy external results (KCSE / KCBE)</a></div>
<section class="tiles">
<div class="tile"><h3>KJSEA</h3><p>Enter learner subject points and automatically resolve the configured achievement grade.</p><div class="row-actions"><a class="btn" href="/app/academics/external-analysis/cbe/entry?assessment_type=KJSEA">Open KJSEA MarkSheet</a></div><p class="muted" style="margin-top:10px">Configured grade mappings: %s</p></div>
<div class="tile"><h3>KSSEA</h3><p>Use a separately configured grade-and-points scheme for this assessment.</p><div class="row-actions"><a class="btn" href="/app/academics/external-analysis/cbe/entry?assessment_type=KSSEA">Open KSSEA MarkSheet</a></div><p class="muted" style="margin-top:10px">Configured grade mappings: %s</p></div>
</section>
<section class="panel"><h2>Saved CBE results</h2><div class="muted">%s learner(s) · %s subject(s) in the current selection</div>
<div class="table-wrap" style="margin-top:12px"><table><thead><tr><th>Assessment</th><th>Year</th><th>Candidate No.</th><th>Learner</th><th>Class / Stream</th><th>Subject</th><th>Points</th><th>Grade</th></tr></thead><tbody>%s</tbody></table></div></section>
<dialog id="filterModal"><form method="get" action="/app/academics/external-analysis"><div class="modal-head"><h3>Filter external assessments</h3><button type="button" class="close" onclick="this.closest('dialog').close()">✕</button></div>
<div class="modal-body"><div class="filters"><label>Assessment type<select name="assessment_type"><option value="">All CBE types</option>%s</select></label>
<label>Year<select name="year">%s</select></label><label>Assessment name<select name="exam_name">%s</select></label></div></div>
<div class="modal-foot"><a class="btn alt" href="/app/academics/external-analysis">Clear</a><button class="btn" type="submit">Apply filters</button></div></form></dialog>
""" % (("<div class='status'>Saved %s CBE result row(s) successfully.</div>" % escape(request.query_params.get("saved", "")) if request.query_params.get("saved", "").isdigit() else ""),
       scheme_map.get("KJSEA", 0), scheme_map.get("KSSEA", 0), candidates, subjects,
       "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" %
       (escape(str(r.get("assessment_type") or "—")), escape(str(r.get("exam_year") or "—")),
        escape(str(r.get("candidate_no") or "—")), escape(str(r.get("candidate_name") or "—")),
        escape(" / ".join(x for x in (str(r.get("class_name") or "").strip(), str(r.get("stream_name") or "").strip()) if x) or "—"),
        escape(str(r.get("subject_name") or "—")), escape(str(r.get("points") if r.get("points") is not None else "—")),
        escape(str(r.get("official_grade") or "—"))) for r in filtered)
       if filtered else "<tr><td colspan='8'>No CBE results match this filter.</td></tr>",
       type_opts, year_opts, name_opts)
    return _cbe_page("External Examination", body)


@router.get("/app/academics/external-analysis/legacy")
def cbe_legacy_external_page(request: Request, exam_type: str = "", year: str = "", exam_name: str = "", view: str = ""):
    from app.new_ui import external_exam_analysis_page
    response = external_exam_analysis_page(request, exam_type, year, exam_name, view)
    if isinstance(response, HTMLResponse):
        page = response.body.decode("utf-8").replace(
            "action='/app/academics/external-analysis'",
            "action='/app/academics/external-analysis/legacy'"
        )
        return HTMLResponse(page, status_code=response.status_code)
    return response


@router.get("/app/academics/external-analysis/cbe/config")
def cbe_grade_points_page(request: Request, assessment_type: str = "KJSEA"):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if assessment_type not in ("KJSEA", "KSSEA"):
        assessment_type = "KJSEA"
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        rules = cur.execute("SELECT points,grade,sort_order FROM cbe_grade_points_config WHERE school_id=? AND assessment_type=? AND active=1 ORDER BY sort_order,points DESC",
                            (sid, assessment_type)).fetchall()
    finally:
        con.close()
    rows = "".join("<tr><td>%s</td><td>%s</td><td><form method='post' action='/app/academics/external-analysis/cbe/config/delete' onsubmit='return confirm(\"Remove this mapping?\")'><input type='hidden' name='assessment_type' value='%s'><input type='hidden' name='points' value='%s'><button class='btn alt' type='submit'>Remove</button></form></td></tr>" %
                   (escape(str(r["points"])), escape(str(r["grade"])), assessment_type, escape(str(r["points"]))) for r in rules)
    body = """
<section class="hero"><div class="crumb" style="color:#dcefe2">CBE SETTINGS</div><h1>Grade &amp; Points Configuration</h1><p>Configure the official points-to-grade lookup independently for each assessment type.</p></section>
<div class="actions"><a class="btn alt" href="/app/academics/external-analysis">← External Examination</a><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=KJSEA">KJSEA</a><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=KSSEA">KSSEA</a></div>
<section class="panel"><h2>%s grade scheme</h2><p class="muted">Each points value must map to one grade. Updating this scheme affects future entry only; previously saved grades remain unchanged.</p>
<form method="post" action="/app/academics/external-analysis/cbe/config/save" class="filters">
<label>Assessment type<input name="assessment_type" value="%s" readonly></label><label>Points<input name="points" type="number" step="0.01" min="0" required></label><label>Official grade / level<input name="grade" required placeholder="Enter official KNEC grade"></label>
<div class="row-actions" style="grid-column:1/-1"><button class="btn" type="submit">Save grade mapping</button></div></form>
<div class="table-wrap" style="margin-top:15px"><table style="min-width:400px"><thead><tr><th>Points</th><th>Grade / Level</th><th>Action</th></tr></thead><tbody>%s</tbody></table></div></section>
""" % (assessment_type, assessment_type, rows or "<tr><td colspan='3'>No grade mappings configured yet. Add the official scheme before entering results.</td></tr>")
    return _cbe_page("CBE Grade Configuration", body)


@router.post("/app/academics/external-analysis/cbe/config/save")
async def cbe_grade_points_save(request: Request):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    form = await request.form()
    assessment_type = str(form.get("assessment_type") or "").strip().upper()
    grade = str(form.get("grade") or "").strip().upper()
    try:
        points = float(str(form.get("points") or "").strip())
    except (TypeError, ValueError):
        return HTMLResponse("Enter a valid numeric points value.", 400)
    if assessment_type not in ("KJSEA", "KSSEA") or not grade or points < 0:
        return HTMLResponse("Invalid assessment type, points or grade.", 400)
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        now = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""INSERT INTO cbe_grade_points_config
            (school_id,assessment_type,points,grade,sort_order,active,updated_at)
            VALUES(?,?,?,?,0,1,?)
            ON CONFLICT(school_id,assessment_type,points)
            DO UPDATE SET grade=excluded.grade,active=1,updated_at=excluded.updated_at""",
            (sid, assessment_type, points, grade, now))
        _audit = _cbe_helpers()[3]
        _audit(cur, sid, request, "CBE_GRADE_POINTS_CONFIG", "Configured %s points %s as %s" % (assessment_type, points, grade))
        con.commit()
    except Exception as exc:
        con.rollback()
        print("MABALE_ICT CBE GRADE CONFIG SAVE FAILED:", repr(exc), flush=True)
        return HTMLResponse("Unable to save this grade mapping.", 500)
    finally:
        con.close()
    return RedirectResponse("/app/academics/external-analysis/cbe/config?assessment_type=%s" % assessment_type, 303)


@router.post("/app/academics/external-analysis/cbe/config/delete")
async def cbe_grade_points_delete(request: Request):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    form = await request.form()
    assessment_type = str(form.get("assessment_type") or "").strip().upper()
    try:
        points = float(str(form.get("points") or "").strip())
    except (TypeError, ValueError):
        return HTMLResponse("Invalid points value.", 400)
    if assessment_type not in ("KJSEA", "KSSEA"):
        return HTMLResponse("Invalid assessment type.", 400)
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        cur.execute("DELETE FROM cbe_grade_points_config WHERE school_id=? AND assessment_type=? AND points=?",
                    (sid, assessment_type, points))
        con.commit()
    finally:
        con.close()
    return RedirectResponse("/app/academics/external-analysis/cbe/config?assessment_type=%s" % assessment_type, 303)


@router.get("/app/academics/external-analysis/cbe/entry")
def cbe_entry_page(request: Request, assessment_type: str = "KJSEA", class_id: str = "",
                   subject_id: str = "", year: str = "", exam_name: str = ""):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if assessment_type not in ("KJSEA", "KSSEA"):
        assessment_type = "KJSEA"
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        rules = cur.execute("SELECT points,grade FROM cbe_grade_points_config WHERE school_id=? AND assessment_type=? AND active=1 ORDER BY points DESC",
                            (sid, assessment_type)).fetchall()
        classes = cur.execute("SELECT id,name,stream FROM classes WHERE school_id=? ORDER BY name,stream", (sid,)).fetchall()
        subjects = cur.execute("SELECT id,name FROM subjects WHERE school_id=? ORDER BY name", (sid,)).fetchall()
        selected_class = None
        selected_subject = None
        students = []
        try:
            cid = int(class_id) if str(class_id).isdigit() else 0
            subid = int(subject_id) if str(subject_id).isdigit() else 0
        except Exception:
            cid, subid = 0, 0
        if cid:
            selected_class = cur.execute("SELECT id,name,stream FROM classes WHERE id=? AND school_id=?", (cid, sid)).fetchone()
        if subid:
            selected_subject = cur.execute("SELECT id,name FROM subjects WHERE id=? AND school_id=?", (subid, sid)).fetchone()
        if selected_class and selected_subject:
            students = cur.execute("""SELECT s.id,s.admission_no,s.assessment_no,s.name,s.gender
                FROM students s WHERE s.school_id=? AND s.class_id=?
                  AND lower(coalesce(s.status,'active'))='active'
                  AND NOT EXISTS (SELECT 1 FROM student_graduations sg
                                  WHERE sg.school_id=s.school_id AND sg.student_id=s.id)
                ORDER BY s.name""", (sid, cid)).fetchall()
    finally:
        con.close()
    import json
    option_data = json.dumps([{"points": str(r["points"]), "grade": str(r["grade"])} for r in rules]).replace("<", "\\u003c")
    setup_note = "" if rules else "<div class='status'>No grade-and-points mappings are configured for %s yet. Configure the official scheme before entering results.</div>" % assessment_type
    class_options = "<option value=''>Select class</option>" + "".join(
        "<option value='%s' %s>%s %s</option>" % (r["id"], "selected" if selected_class and int(r["id"]) == int(selected_class["id"]) else "",
        escape(str(r["name"] or "")), escape(str(r["stream"] or ""))) for r in classes)
    subject_options = "<option value=''>Select subject</option>" + "".join(
        "<option value='%s' %s>%s</option>" % (r["id"], "selected" if selected_subject and int(r["id"]) == int(selected_subject["id"]) else "",
        escape(str(r["name"] or ""))) for r in subjects)
    class_label = (str(selected_class["name"] or "") + (" " + str(selected_class["stream"] or "") if str(selected_class["stream"] or "").strip() else "")) if selected_class else ""
    subject_label = str(selected_subject["name"] or "") if selected_subject else ""
    entry_rows = ""
    if students and selected_class and selected_subject:
        for student in students:
            candidate_no = str(student["assessment_no"] or student["admission_no"] or "")
            entry_rows += """<tr>
<td><input type="hidden" name="student_id" value="%s"><input class="grid-input" name="candidate_no" value="%s" required></td>
<td><input class="grid-input" name="candidate_name" value="%s" required></td>
<td><input class="grid-input" name="stream_name" value="%s"></td>
<td><input class="grid-input" name="subject_name" value="%s" required></td>
<td><select class="point-input cbe-point-select" name="points" required><option value="">Select</option></select></td>
<td class="grade-preview">—</td></tr>""" % (int(student["id"]), escape(candidate_no), escape(str(student["name"] or "")),
          escape(str(selected_class["stream"] or "")), escape(subject_label))
    selection_note = ("<div class='status'>Loaded %s learner(s) · %s · %s</div>" %
                      (len(students), escape(class_label), escape(subject_label))) if selected_class and selected_subject else \
                     "<div class='note'>Open Select Filters to choose the assessment year, examination, class and subject. The selected class roster will load automatically.</div>"
    manual_button = "" if students else "<button class='btn alt' type='button' id='addCbeRow'>＋ Add learner / subject manually</button>"
    body = """
<section class="hero"><div class="crumb" style="color:#dcefe2">POINTS-BASED ENTRY</div><h1>%s MarkSheet</h1><p>Choose a class and subject, load the learner roster, enter points only and let Mabale_ICT resolve each grade.</p></section>
<div class="actions"><a class="btn alt" href="/app/academics/external-analysis">← External Examination</a><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=%s">Configure grade points</a>
<button class="btn" type="button" onclick="document.getElementById('cbeFilterModal').showModal()">Select Filters</button></div>
%s
<section class="panel"><h2>Assessment details</h2><form method="post" action="/app/academics/external-analysis/cbe/save" id="cbeEntryForm">
<input type="hidden" name="assessment_type" value="%s"><input type="hidden" name="class_name" value="%s">
<input type="hidden" name="class_id" value="%s"><input type="hidden" name="subject_id" value="%s">
<div class="filters">
<label>Assessment year<input name="exam_year" inputmode="numeric" pattern="[0-9]{4}" placeholder="2026" value="%s" required></label>
<label>Assessment name<input name="exam_name" placeholder="e.g. KJSEA 2026" value="%s" required></label>
<label>Class / Stream<input value="%s" readonly placeholder="Choose from Select Filters"></label>
</div>
<div class="note">This CBE MarkSheet stores results independently. It does not write to internal marks, internal grading rules or report-card calculations.</div>
%s
<h2 style="margin-top:20px">Learner subject entries</h2>
<div class="table-wrap"><table id="cbeEntryTable"><thead><tr><th>Candidate / Assessment No.</th><th>Learner name</th><th>Stream</th><th>Subject</th><th>Points</th><th>Auto grade</th></tr></thead><tbody id="cbeEntryRows">%s</tbody></table></div>
<div class="actions">%s<button class="btn" type="submit" %s>Save CBE results</button></div>
</form></section>
<dialog id="cbeFilterModal"><form method="get" action="/app/academics/external-analysis/cbe/entry">
<div class="modal-head"><h3>Select CBE MarkSheet Filters</h3><button type="button" class="close" onclick="this.closest('dialog').close()">✕</button></div>
<div class="modal-body"><input type="hidden" name="assessment_type" value="%s"><div class="filters">
<label>Assessment year<input name="year" inputmode="numeric" pattern="[0-9]{4}" placeholder="2026" value="%s"></label>
<label>Assessment name<input name="exam_name" placeholder="e.g. KJSEA 2026" value="%s"></label>
<label>Class<select name="class_id">%s</select></label>
<label>Subject<select name="subject_id">%s</select></label>
</div></div><div class="modal-foot"><button class="btn alt" type="button" onclick="this.closest('dialog').close()">Cancel</button><button class="btn" type="submit">Load learners</button></div></form></dialog>
<script>
const cbeOptions = __CBE_OPTIONS__;
const tbody=document.getElementById('cbeEntryRows');
function wireCbeSelect(select){
 cbeOptions.forEach(function(item){const option=document.createElement('option');option.value=item.points;option.textContent=item.points+' points';option.dataset.grade=item.grade;select.appendChild(option);});
 select.addEventListener('change',function(){select.closest('tr').querySelector('.grade-preview').textContent=select.selectedOptions[0].dataset.grade||'—';});
}
document.querySelectorAll('.cbe-point-select').forEach(wireCbeSelect);
function addCbeRow(){
 const tr=document.createElement('tr');
 tr.innerHTML='<td><input type="hidden" name="student_id" value=""><input class="grid-input" name="candidate_no" required></td><td><input class="grid-input" name="candidate_name" required></td><td><input class="grid-input" name="stream_name"></td><td><input class="grid-input" name="subject_name" required></td><td><select class="point-input cbe-point-select" name="points" required><option value="">Select</option></select></td><td class="grade-preview">—</td>';
 wireCbeSelect(tr.querySelector('select'));tbody.appendChild(tr);
}
const addButton=document.getElementById('addCbeRow');if(addButton)addButton.addEventListener('click',addCbeRow);
if(!tbody.children.length && addButton)addCbeRow();
</script>
""" % (assessment_type, assessment_type, selection_note, assessment_type, escape(class_label),
       str(int(selected_class["id"])) if selected_class else "", str(int(selected_subject["id"])) if selected_subject else "",
       escape(year), escape(exam_name), escape(class_label), setup_note, entry_rows,
       manual_button, "disabled" if not rules else "", assessment_type, escape(year), escape(exam_name),
       class_options, subject_options)
    body = body.replace("__CBE_OPTIONS__", option_data)
    return _cbe_page("CBE MarkSheet", body)


@router.post("/app/academics/external-analysis/cbe/save")
async def cbe_results_save(request: Request):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    form = await request.form()
    assessment_type = str(form.get("assessment_type") or "").strip().upper()
    exam_year = str(form.get("exam_year") or "").strip()
    exam_name = str(form.get("exam_name") or "").strip()
    try:
        class_id = int(str(form.get("class_id") or ""))
        subject_id = int(str(form.get("subject_id") or ""))
    except (TypeError, ValueError):
        return HTMLResponse("Select a valid class and subject before saving CBE results.", 400)
    if assessment_type not in ("KJSEA", "KSSEA") or not (exam_year.isdigit() and len(exam_year) == 4) or not exam_name:
        return HTMLResponse("Enter a valid assessment type, four-digit year and assessment name.", 400)
    candidate_nos = form.getlist("candidate_no")
    candidate_names = form.getlist("candidate_name")
    student_ids = form.getlist("student_id")
    streams = form.getlist("stream_name")
    subjects = form.getlist("subject_name")
    point_values = form.getlist("points")
    row_count = max(map(len, (candidate_nos, candidate_names, student_ids, streams, subjects, point_values)), default=0)
    if not row_count:
        return HTMLResponse("Add at least one learner subject result.", 400)
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        class_row = cur.execute("SELECT id,name,stream FROM classes WHERE id=? AND school_id=?", (class_id, sid)).fetchone()
        subject_row = cur.execute("SELECT id,name FROM subjects WHERE id=? AND school_id=?", (subject_id, sid)).fetchone()
        if not class_row or not subject_row:
            con.rollback()
            return HTMLResponse("The selected class or subject does not belong to this school.", 400)
        class_name = str(class_row["name"] or "")
        stream_snapshot = str(class_row["stream"] or "")
        subject_name = str(subject_row["name"] or "")
        scheme_rows = cur.execute("SELECT points,grade FROM cbe_grade_points_config WHERE school_id=? AND assessment_type=? AND active=1",
                                  (sid, assessment_type)).fetchall()
        grade_map = {float(r["points"]): str(r["grade"]) for r in scheme_rows}
        # Resolve the teacher against the assessment year and retain a snapshot.
        # Historical allocations take precedence over the current allocation.
        teacher_id = None
        teacher_name = "Unassigned"
        try:
            history = cur.execute("""SELECT h.teacher_id,
                    COALESCE(NULLIF(TRIM(h.teacher_name),''),t.name,'Unassigned') AS teacher_name
                FROM teacher_allocation_history h
                LEFT JOIN teachers t ON t.id=h.teacher_id AND t.school_id=h.school_id
                WHERE h.school_id=? AND h.class_id=? AND h.subject_id=?
                  AND CAST(h.cycle_year AS INTEGER)>=?
                ORDER BY CAST(h.cycle_year AS INTEGER),h.recorded_at LIMIT 1""",
                (sid, class_id, subject_id, int(exam_year))).fetchone()
            if history and history["teacher_id"]:
                teacher_id = int(history["teacher_id"])
                teacher_name = str(history["teacher_name"] or "Unassigned")
        except Exception as history_exc:
            print("MABALE_ICT CBE HISTORICAL TEACHER LOOKUP WARNING:", repr(history_exc), flush=True)
        if not teacher_id:
            try:
                assigned = cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                    FROM teacher_allocations a JOIN teachers t
                      ON t.id=a.teacher_id AND t.school_id=a.school_id
                    WHERE a.school_id=? AND a.class_id=? AND a.subject_id=?
                    ORDER BY a.id DESC LIMIT 1""", (sid, class_id, subject_id)).fetchone()
                if assigned:
                    teacher_id = int(assigned["teacher_id"])
                    teacher_name = str(assigned["teacher_name"] or "Unassigned")
            except Exception as allocation_exc:
                print("MABALE_ICT CBE CURRENT TEACHER LOOKUP WARNING:", repr(allocation_exc), flush=True)
        now = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y-%m-%d %H:%M:%S")
        saved = 0
        rejected = 0
        for i in range(row_count):
            candidate_no = str(candidate_nos[i] if i < len(candidate_nos) else "").strip()
            candidate_name = str(candidate_names[i] if i < len(candidate_names) else "").strip()
            student_id_text = str(student_ids[i] if i < len(student_ids) else "").strip()
            stream = str(streams[i] if i < len(streams) else stream_snapshot).strip() or stream_snapshot
            entered_subject = str(subjects[i] if i < len(subjects) else subject_name).strip()
            try:
                points = float(str(point_values[i] if i < len(point_values) else "").strip())
            except (TypeError, ValueError):
                rejected += 1
                continue
            grade = grade_map.get(points)
            if not all((candidate_no, candidate_name)) or entered_subject.casefold() != subject_name.casefold() or grade is None:
                rejected += 1
                continue
            student_id = None
            gender = ""
            if student_id_text.isdigit():
                student_id = int(student_id_text)
                learner = cur.execute("""SELECT id,gender FROM students
                    WHERE id=? AND school_id=? AND class_id=?""", (student_id, sid, class_id)).fetchone()
                if not learner:
                    rejected += 1
                    continue
                gender = str(learner["gender"] or "")
            cur.execute("""INSERT INTO cbe_external_results
                (school_id,assessment_type,exam_year,exam_name,candidate_no,candidate_name,
                 student_id,gender,class_id,class_name,stream_name,subject_id,subject_name,
                 teacher_id,teacher_name,points,official_grade,recorded_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(school_id,assessment_type,exam_year,exam_name,candidate_no,subject_name)
                DO UPDATE SET candidate_name=excluded.candidate_name,student_id=excluded.student_id,
                    gender=excluded.gender,class_id=excluded.class_id,class_name=excluded.class_name,
                    stream_name=excluded.stream_name,subject_id=excluded.subject_id,
                    teacher_id=excluded.teacher_id,teacher_name=excluded.teacher_name,
                    points=excluded.points,official_grade=excluded.official_grade,recorded_at=excluded.recorded_at""",
                (sid,assessment_type,exam_year,exam_name,candidate_no,candidate_name,student_id,gender,
                 class_id,class_name,stream,subject_id,subject_name,teacher_id,teacher_name,points,grade,now))
            saved += 1
        if not saved:
            con.rollback()
            return HTMLResponse("No rows were saved. Check learner details, class/subject selection and the configured points scheme.", 400)
        _audit = _cbe_helpers()[3]
        _audit(cur, sid, request, "CBE_EXTERNAL_RESULTS_SAVE",
               "Saved %s %s result row(s) for %s; rejected %s invalid row(s)" % (assessment_type, saved, exam_name, rejected))
        con.commit()
    except Exception as exc:
        con.rollback()
        print("MABALE_ICT CBE RESULTS SAVE FAILED:", repr(exc), flush=True)
        return HTMLResponse("Unable to save the CBE results. Please verify the configured points scheme and try again.", 500)
    finally:
        con.close()
    return RedirectResponse("/app/academics/external-analysis?assessment_type=%s&year=%s&exam_name=%s&saved=%s" %
                            (assessment_type, quote(exam_year, safe=""), quote(exam_name, safe=""), saved), 303)


