from datetime import datetime
import re
from zoneinfo import ZoneInfo
from html import escape
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()


def _cbe_helpers():
    from app.new_ui import _db, _school_session, _msa_require_school_admin, _audit
    return _db, _school_session, _msa_require_school_admin, _audit


def _cbe_existing_columns(cur, table_name):
    if not str(table_name or "").replace("_","").isalnum():
        return set()
    columns=set()
    savepoint="cbe_cols_"+str(table_name)
    try:
        cur.execute("SAVEPOINT "+savepoint)
        rows=cur.execute("PRAGMA table_info(%s)"%table_name).fetchall()
        cur.execute("RELEASE SAVEPOINT "+savepoint)
        columns={str(row["name"]) for row in rows}
    except Exception:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT "+savepoint)
            cur.execute("RELEASE SAVEPOINT "+savepoint)
        except Exception:
            pass
    if not columns:
        try:
            cur.execute("SAVEPOINT "+savepoint+"_info")
            rows=cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=?",(table_name,)).fetchall()
            cur.execute("RELEASE SAVEPOINT "+savepoint+"_info")
            columns={str(row["column_name"]) for row in rows}
        except Exception:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT "+savepoint+"_info")
                cur.execute("RELEASE SAVEPOINT "+savepoint+"_info")
            except Exception:
                pass
    return columns


def _cbe_schema(cur):
    required_config={"school_id","assessment_type","points","grade","sort_order","active","updated_at"}
    required_results={"school_id","assessment_type","exam_year","exam_name","candidate_no","candidate_name",
        "student_id","gender","class_id","class_name","stream_name","subject_id","subject_name",
        "teacher_id","teacher_name","class_teacher_id","class_teacher_name","points","official_grade","recorded_at"}
    if required_config.issubset(_cbe_existing_columns(cur,"cbe_grade_points_config")) and required_results.issubset(_cbe_existing_columns(cur,"cbe_external_results")):
        return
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
            class_teacher_id INTEGER,
            class_teacher_name TEXT NOT NULL DEFAULT '',
            points REAL NOT NULL,
            official_grade TEXT NOT NULL,
            recorded_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (school_id, assessment_type, exam_year, exam_name, candidate_no, subject_name)
        )
    """)
    # Safe additive migration for databases that already created the first CBE schema.
    existing_columns = _cbe_existing_columns(cur,"cbe_external_results")
    for column_name, definition in (
        ("student_id", "INTEGER"),
        ("class_id", "INTEGER"),
        ("subject_id", "INTEGER"),
        ("teacher_id", "INTEGER"),
        ("teacher_name", "TEXT NOT NULL DEFAULT ''"),
        ("class_teacher_id", "INTEGER"),
        ("class_teacher_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column_name not in existing_columns:
            cur.execute("ALTER TABLE cbe_external_results ADD COLUMN %s %s" % (column_name, definition))
            existing_columns.add(column_name)


def _cbe_cohort_student_ids(cur, school_id, class_id, class_name, stream_name, exam_year):
    """Resolve the correct class cohort for an external assessment year."""
    year_text=str(exam_year or "").strip()
    year_value=int(year_text) if year_text.isdigit() else 0
    latest_year=0
    try:
        latest=cur.execute("SELECT MAX(CAST(year AS INTEGER)) AS latest_year FROM exams WHERE school_id=?",(school_id,)).fetchone()
        latest_year=int(latest["latest_year"] or 0) if latest and latest["latest_year"] else 0
    except Exception:
        latest_year=0
    if not year_text.isdigit() or not latest_year or year_value>=latest_year:
        try:
            cur.execute("SAVEPOINT cbe_current_roster_lookup")
            current=cur.execute("""SELECT id FROM students
                WHERE school_id=? AND class_id=? AND lower(coalesce(status,'active'))='active'
                  AND NOT EXISTS (SELECT 1 FROM student_graduations sg
                                  WHERE sg.school_id=students.school_id AND sg.student_id=students.id)""",
                (school_id,class_id)).fetchall()
            cur.execute("RELEASE SAVEPOINT cbe_current_roster_lookup")
        except Exception:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT cbe_current_roster_lookup")
                cur.execute("RELEASE SAVEPOINT cbe_current_roster_lookup")
            except Exception:
                pass
            current=cur.execute("""SELECT id FROM students
                WHERE school_id=? AND class_id=? AND lower(coalesce(status,'active'))='active'""",
                (school_id,class_id)).fetchall()
        return {int(row["id"]) for row in current}
    from app.new_ui import _msa_historical_roster
    group_key=(str(class_name or "Unassigned"),str(stream_name or "No stream"))
    roster=_msa_historical_roster(cur,school_id,[{
        "class_id":class_id,"student_id":0,"exam_year":str(year_value),
        "class_name":group_key[0],"stream":group_key[1]
    }])
    return set(roster.get("by_exam_group",{}).get((year_value,group_key),set()))


def _cbe_guard(request):
    _db, _school_session, _msa_require_school_admin, _audit = _cbe_helpers()
    sid = _school_session(request)
    if not sid:
        return None, RedirectResponse("/", status_code=303)
    if not _msa_require_school_admin(request, sid):
        return None, HTMLResponse("External examination analysis is available to the School Admin only.", 403)
    return sid, None


def _cbe_page(request, title, content, hide_navigation=False, hide_dashboard_link=False):
    page_navigation = "" if hide_navigation else '''<nav class="external-cbe-nav" aria-label="External examination workspaces">
<a href="/app/academics/external-analysis">Home</a><a href="/app/academics/external-analysis/cbe/analysis/school">Whole School</a>
<a href="/app/academics/external-analysis/cbe/analysis/teacher">Teacher</a><a href="/app/academics/external-analysis/cbe/analysis/stream">Stream</a>
<a href="/app/academics/external-analysis/cbe/analysis/comparative">Comparative</a><a href="/app/academics/external-analysis/cbe/entry">Enter Results</a><a href="/app/academics/external-analysis/cbe/marksheet">MarkSheet</a></nav>'''
    portal_body = """<div class="external-cbe-page">
<style>
.external-cbe-page{width:100%;max-width:100%;min-width:0;color:#20382b;font:14px/1.5 Arial,Helvetica,sans-serif}
.external-cbe-nav{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:0 0 18px;padding:10px 12px;background:#fff;border:1px solid #dce8df;border-radius:12px}
.external-cbe-nav a{display:inline-flex;align-items:center;padding:7px 10px;border-radius:8px;color:#315b3e;text-decoration:none;font-size:11px;font-weight:800;white-space:nowrap}
.external-cbe-nav a:hover{background:#edf6ef}
.external-cbe-content{width:100%;max-width:100%;min-width:0}
.external-cbe-content .hero{padding:24px 26px;border-radius:16px;background:linear-gradient(120deg,#145b38,#23824d);color:#fff}
.external-cbe-content .hero h1{margin:0 0 5px;font-size:clamp(23px,3vw,32px)}
.external-cbe-content .hero p{margin:0;color:#e0f1e5}
.external-cbe-content .actions,.external-cbe-content .row-actions{display:flex;gap:9px;flex-wrap:wrap;margin:15px 0}
.external-cbe-content .btn{border:0;border-radius:9px;background:#176b3a;color:white;padding:11px 15px;font-weight:800;text-decoration:none;cursor:pointer;display:inline-flex;align-items:center;justify-content:center}
.external-cbe-content .btn.alt{background:white;color:#176b3a;border:1px solid #d4e3d8}
.external-cbe-content .btn.dark{background:#254b35}
.external-cbe-content .panel{background:#fff;border:1px solid #e0e9e2;border-radius:14px;padding:18px;margin:14px 0;box-shadow:0 4px 16px #173a2508}
.external-cbe-content .panel h2{margin:0 0 12px;font-size:17px;color:#1d442d}
.external-cbe-content .muted,.external-cbe-content .crumb{color:#718077;font-size:12px}
.external-cbe-content .tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.external-cbe-content .tile{border:1px solid #dce9df;border-radius:12px;padding:17px;background:linear-gradient(145deg,#fff,#f6fbf7)}
.external-cbe-content .tile h3{margin:0 0 4px;color:#195c36}
.external-cbe-content .tile p{margin:0 0 12px;color:#6b7a70;font-size:12px}
.external-cbe-content .table-wrap{max-width:100%;overflow:auto;border:1px solid #e2e9e4;border-radius:10px;-webkit-overflow-scrolling:touch}
.external-cbe-content table{width:100%;border-collapse:collapse;min-width:600px}
.external-cbe-content th,.external-cbe-content td{padding:10px;border:1px solid #e2e9e4;text-align:left;font-size:12px}
.external-cbe-content th{background:#f3f7f4;color:#31553d}
.external-cbe-content td{background:#fff}
.external-cbe-content .filters{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
/* Keep the CBE Assessment Details panel in the agreed two-column layout. */
.external-cbe-content #cbeEntryForm .filters{grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 16px}
.external-cbe-content label{display:flex;flex-direction:column;gap:5px;font-size:11px;font-weight:800;color:#496151}
.external-cbe-content input,.external-cbe-content select{width:100%;min-width:0;min-height:40px;border:1px solid #d5e1d8;border-radius:8px;padding:9px 10px;background:#fff;color:#20382b;font:inherit}
.external-cbe-content .status,.external-cbe-content .note{padding:10px 12px;border-radius:9px;background:#edf7ef;color:#205b35;font-size:12px;margin:12px 0}

/* EXTERNAL EXAMINATION MODAL REDESIGN */
.external-cbe-page dialog{
  width:min(920px,calc(100vw - 48px));
  max-width:calc(100vw - 48px);
  max-height:min(88vh,900px);
  margin:auto;
  padding:0;
  overflow:auto;
  border:1px solid #b9d1bf;
  border-radius:20px;
  background:linear-gradient(135deg,#f2f8f2 0%,#e4f0e6 48%,#d7e8da 100%);
  color:#203b2a;
  box-shadow:0 24px 70px rgba(24,63,39,.28);
}
.external-cbe-page dialog::backdrop{
  background:rgba(18,39,27,.52);
  backdrop-filter:blur(4px);
}
.external-cbe-page dialog>form{
  display:flex;
  flex-direction:column;
  width:100%;
  min-width:0;
  margin:0;
}
.external-cbe-page dialog .modal-head{
  position:relative;
  display:flex;
  align-items:center;
  min-height:88px;
  padding:20px 76px 18px 26px;
  border-bottom:1px solid rgba(76,119,86,.22);
  background:linear-gradient(112deg,#dcecdf 0%,#c8dfcd 52%,#b8d4be 100%);
}
.external-cbe-page dialog .modal-head h3{
  margin:0;
  color:#174a2d;
  font-size:clamp(18px,2vw,22px);
  line-height:1.25;
  font-weight:900;
  letter-spacing:-.35px;
}
.external-cbe-page dialog .close{
  position:absolute;
  top:16px;
  right:18px;
  display:grid;
  place-items:center;
  width:42px;
  height:42px;
  min-width:42px;
  padding:0;
  border:1px solid #a9c5af;
  border-radius:12px;
  background:rgba(255,255,255,.82);
  color:#245638;
  font-size:23px;
  font-weight:700;
  line-height:1;
  cursor:pointer;
  box-shadow:0 3px 10px rgba(25,70,40,.08);
}
.external-cbe-page dialog .close:hover{
  background:#fff;
  border-color:#6e9c79;
  color:#123d25;
  transform:translateY(-1px);
}
.external-cbe-page dialog .modal-body{
  display:block;
  padding:24px 26px 20px;
  background:linear-gradient(135deg,rgba(248,252,248,.72),rgba(226,240,229,.58));
}
.external-cbe-page dialog .filters{
  display:grid;
  grid-template-columns:repeat(3,minmax(0,1fr));
  gap:18px 16px;
}
.external-cbe-page dialog label{
  gap:8px;
  color:#315b3d;
  font-size:12px;
  font-weight:800;
}
.external-cbe-page dialog input,
.external-cbe-page dialog select{
  min-height:46px;
  padding:11px 13px;
  border:1px solid #b9cfbd;
  border-radius:10px;
  background:rgba(255,255,255,.9);
  color:#203b2a;
  font-size:13px;
  box-shadow:inset 0 1px 2px rgba(26,65,39,.035);
}
.external-cbe-page dialog input:focus,
.external-cbe-page dialog select:focus{
  outline:3px solid rgba(92,145,105,.2);
  border-color:#6f9d79;
}
.external-cbe-page dialog .modal-foot{
  display:flex;
  justify-content:flex-end;
  align-items:center;
  gap:10px;
  flex-wrap:wrap;
  padding:17px 26px 22px;
  border-top:1px solid rgba(76,119,86,.2);
  background:rgba(211,230,215,.72);
}
.external-cbe-page dialog .modal-foot .btn{
  min-width:132px;
  min-height:43px;
  padding:11px 18px;
  border-radius:10px;
  font-size:12px;
}
.external-cbe-page dialog .modal-foot .btn.alt{
  background:rgba(255,255,255,.84);
  border:1px solid #a9c5af;
  color:#28583a;
}
@media(max-width:760px){
  .external-cbe-page dialog{
    width:calc(100vw - 28px);
    max-width:calc(100vw - 28px);
    max-height:90vh;
    border-radius:16px;
  }
  .external-cbe-page dialog .filters{
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:14px 12px;
  }
  .external-cbe-page dialog .modal-head{min-height:76px;padding:17px 66px 15px 18px}
  .external-cbe-page dialog .close{top:13px;right:13px;width:38px;height:38px;min-width:38px}
  .external-cbe-page dialog .modal-body{padding:19px 18px}
  .external-cbe-page dialog .modal-foot{padding:14px 18px 18px}
}
@media(max-width:480px){
  .external-cbe-page dialog .filters{grid-template-columns:minmax(0,1fr)}
  .external-cbe-page dialog .modal-head h3{font-size:17px}
  .external-cbe-page dialog .modal-foot{justify-content:stretch}
  .external-cbe-page dialog .modal-foot .btn{flex:1 1 100%;width:100%}
}
/* END EXTERNAL EXAMINATION MODAL REDESIGN */

@media(max-width:760px){.external-cbe-nav{flex-wrap:nowrap;max-width:100%;overflow-x:auto;overflow-y:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain;touch-action:pan-x}.external-cbe-nav a{flex:0 0 auto}.external-cbe-content .hero{padding:18px}.external-cbe-content .panel{padding:13px}.external-cbe-content .tiles,.external-cbe-content .filters{grid-template-columns:1fr}.external-cbe-content .actions .btn{flex:1}.external-cbe-content table{min-width:680px}}
</style>
__PAGE_NAVIGATION__
<div class="external-cbe-content">__PAGE_CONTENT__</div></div>"""
    portal_body = portal_body.replace("__PAGE_NAVIGATION__", page_navigation).replace("__PAGE_CONTENT__", content)
    from app.new_ui import _school_page
    return _school_page(request, title, portal_body)


def _cbe_portalize_legacy_response(request, response, title="External Examination"):
    """Place the retained legacy entry/import view inside the standard school portal."""
    if not isinstance(response, HTMLResponse) or response.status_code >= 400:
        return response
    document = response.body.decode("utf-8", errors="replace")
    body_match = re.search(r"<body\b[^>]*>(.*?)</body\s*>", document, re.IGNORECASE | re.DOTALL)
    if not body_match:
        return response
    head_match = re.search(r"<head\b[^>]*>(.*?)</head\s*>", document, re.IGNORECASE | re.DOTALL)
    head_styles = re.findall(r"<style\b[^>]*>.*?</style\s*>", head_match.group(1), re.IGNORECASE | re.DOTALL) if head_match else []
    fragment = body_match.group(1)
    fragment = re.sub(
        r"<header\b(?=[^>]*class=['\"][^'\"]*ee-system-top)[^>]*>.*?</header\s*>",
        "", fragment, flags=re.IGNORECASE | re.DOTALL
    )
    from app.new_ui import _school_page
    return _school_page(request, title, "".join(head_styles) + fragment)


@router.get("/app/academics/external-analysis")
def cbe_external_examination_home(request: Request, assessment_type: str = "", year: str = "", exam_name: str = ""):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    # Preserve all legacy external-exam filters, entry/import views and save notices.
    if request.query_params.get("exam_type") or request.query_params.get("view") or request.query_params.get("notice"):
        from app.new_ui import external_exam_analysis_page
        legacy_response = external_exam_analysis_page(
            request, request.query_params.get("exam_type", ""),
            request.query_params.get("year", ""), request.query_params.get("exam_name", ""),
            request.query_params.get("view", "")
        )
        return _cbe_portalize_legacy_response(request, legacy_response)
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
    assessment_type = assessment_type if assessment_type in ("KJSEA", "KSSEA", "KCBE") else ""
    assessment_types = ("KJSEA", "KSSEA", "KCBE")
    years = sorted({str(r.get("exam_year") or "") for r in all_rows}, reverse=True)
    names = sorted({str(r.get("exam_name") or "") for r in all_rows if not assessment_type or r.get("assessment_type") == assessment_type})
    filtered = [r for r in all_rows if (not assessment_type or r["assessment_type"] == assessment_type)
                and (not year or r["exam_year"] == year) and (not exam_name or r["exam_name"] == exam_name)]
    candidates = len({(r["assessment_type"], r["exam_year"], r["exam_name"], r["candidate_no"]) for r in filtered})
    subjects = len({r["subject_name"] for r in filtered})
    assessments = len({(r["assessment_type"], r["exam_year"], r["exam_name"]) for r in filtered})
    scheme_map = {str(r["assessment_type"]): int(r["rules"] or 0) for r in schemes}
    type_opts = "".join("<option %s value='%s'>%s</option>" % ("selected" if assessment_type == t else "", t, t) for t in assessment_types)
    year_opts = "<option value=''>All years</option>" + "".join("<option %s value='%s'>%s</option>" % ("selected" if year == y else "", escape(y), escape(y)) for y in years)
    name_opts = "<option value=''>All assessments</option>" + "".join("<option %s value='%s'>%s</option>" % ("selected" if exam_name == n else "", escape(n), escape(n)) for n in names)
    active_filter = " · ".join(x for x in (
        assessment_type,
        year,
        exam_name
    ) if x) or "All external assessments"
    saved_notice = (
        "<div class='home-notice'><span class='notice-mark'>✓</span><span>Successfully saved %s external result row(s).</span></div>"
        % escape(request.query_params.get("saved", ""))
        if request.query_params.get("saved", "").isdigit() else ""
    )
    body = f"""
<style>
.home-shell{{display:grid;gap:22px}}
.home-hero{{position:relative;overflow:hidden;padding:30px 32px;border-radius:22px;background:linear-gradient(120deg,#123f2c 0%,#17623d 55%,#258052 100%);color:#fff;box-shadow:0 16px 38px #123f2c20}}
.home-hero:after{{content:"";position:absolute;width:340px;height:340px;border:1px solid #ffffff20;border-radius:50%;right:-95px;top:-180px;box-shadow:0 0 0 34px #ffffff09,0 0 0 72px #ffffff07}}
.home-eyebrow{{display:inline-flex;align-items:center;gap:8px;padding:6px 10px;border:1px solid #ffffff35;border-radius:30px;background:#ffffff12;color:#e4f5e9;font-size:10px;font-weight:900;letter-spacing:1.3px}}
.home-hero h1{{margin:13px 0 7px;font-size:clamp(27px,3.5vw,39px);letter-spacing:-1px;line-height:1.1}}
.home-hero p{{max-width:690px;margin:0;color:#d9eee0;font-size:14px;line-height:1.7}}
.hero-bottom{{display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-top:22px}}
.hero-actions{{display:flex;gap:9px;flex-wrap:wrap}}
.home-btn{{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:11px 16px;border-radius:10px;text-decoration:none;font-size:12px;font-weight:900;transition:transform .16s,box-shadow .16s}}
.home-btn:hover{{transform:translateY(-2px);box-shadow:0 8px 18px #102b1c20}}
.home-btn.primary{{background:#fff;color:#165b38}}
.home-btn.ghost{{border:1px solid #ffffff55;background:#ffffff10;color:#fff}}
.home-filter-note{{font-size:11px;color:#d8eee0}}
.home-metrics{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}}
.metric-card{{position:relative;overflow:hidden;background:#fff;border:1px solid #e1ebe3;border-radius:15px;padding:16px 17px;box-shadow:0 5px 18px #173a2507}}
.metric-card:after{{content:"";position:absolute;width:65px;height:65px;border-radius:50%;right:-24px;top:-26px;background:#edf6ef}}
.metric-label{{color:#738178;font-size:10px;font-weight:900;letter-spacing:.7px;text-transform:uppercase}}
.metric-value{{margin-top:6px;color:#194d31;font-size:27px;line-height:1.15;font-weight:900;font-variant-numeric:tabular-nums}}
.metric-foot{{margin-top:4px;color:#89958d;font-size:10px}}
.home-section-head{{display:flex;align-items:end;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px}}
.home-section-head h2{{margin:0;color:#1d442d;font-size:18px;letter-spacing:-.3px}}
.home-section-head p{{margin:3px 0 0;color:#78867d;font-size:11px}}
.home-link{{color:#1b7042;text-decoration:none;font-size:11px;font-weight:900}}
.assessment-grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
.assessment-card{{position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between;gap:17px;min-height:190px;padding:20px;border:1px solid #dfeae1;border-radius:17px;background:linear-gradient(145deg,#fff 0%,#f7fbf8 100%);box-shadow:0 7px 20px #173a2508}}
.assessment-card:after{{content:"";position:absolute;width:125px;height:125px;border-radius:50%;right:-48px;top:-58px;background:#eaf4ec}}
.assessment-top{{position:relative;z-index:1;display:flex;justify-content:space-between;align-items:flex-start;gap:12px}}
.assessment-code{{display:inline-flex;align-items:center;justify-content:center;width:42px;height:42px;border-radius:12px;background:#e9f4ec;color:#17613a;font-size:12px;font-weight:900;letter-spacing:.2px}}
.assessment-badge{{padding:5px 8px;border-radius:30px;background:#edf6ef;color:#286642;font-size:9px;font-weight:900;text-transform:uppercase;letter-spacing:.5px}}
.assessment-card h3{{margin:10px 0 5px;color:#194d31;font-size:21px;letter-spacing:-.4px}}
.assessment-card p{{max-width:440px;margin:0;color:#68796e;font-size:12px;line-height:1.6}}
.assessment-foot{{position:relative;z-index:1;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}}
.assessment-count{{color:#77857b;font-size:10px;font-weight:700}}
.assessment-launch{{display:inline-flex;align-items:center;gap:7px;padding:9px 12px;border-radius:9px;background:#176b3a;color:#fff;text-decoration:none;font-size:11px;font-weight:900}}
.analysis-panel{{padding:19px;background:#fff;border:1px solid #e0e9e2;border-radius:17px;box-shadow:0 7px 20px #173a2507}}
.analysis-grid{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}}
.analysis-card{{display:flex;flex-direction:column;gap:9px;min-height:112px;padding:14px;border:1px solid #e4ece6;border-radius:12px;background:#fbfdfb;text-decoration:none;transition:transform .16s,border-color .16s,background .16s}}
.analysis-card:hover{{transform:translateY(-2px);border-color:#b9d6c1;background:#f4faf5}}
.analysis-icon{{display:flex;align-items:center;justify-content:center;width:31px;height:31px;border-radius:9px;background:#eaf4ec;color:#1d7042;font-size:15px;font-weight:900}}
.analysis-card strong{{color:#244c33;font-size:12px}}
.analysis-card span{{color:#78867d;font-size:10px;line-height:1.45}}
.programme-summary{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}}\n+.programme-summary>div{{display:flex;flex-direction:column;gap:4px;padding:14px 16px;border:1px solid #e4ece6;border-radius:11px;background:#fbfdfb}}\n+.programme-summary strong{{color:#245238;font-size:14px}}\n+.programme-summary span{{color:#78867d;font-size:11px}}\n+.workflow-strip{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}}
.workflow-step{{display:flex;align-items:flex-start;gap:11px;padding:14px;border-radius:12px;background:#f7faf7;border:1px solid #e5ece6}}
.workflow-number{{flex:0 0 27px;height:27px;display:grid;place-items:center;border-radius:9px;background:#e5f1e8;color:#1c6940;font-size:11px;font-weight:900}}
.workflow-step strong{{display:block;color:#2c4e37;font-size:11px}}
.workflow-step span{{display:block;margin-top:3px;color:#78867d;font-size:10px;line-height:1.45}}
.home-notice{{display:flex;align-items:center;gap:9px;padding:11px 14px;border:1px solid #d7eadb;border-radius:11px;background:#f0f8f1;color:#285f3a;font-size:12px;font-weight:800}}
.notice-mark{{display:grid;place-items:center;width:22px;height:22px;border-radius:50%;background:#dcefe0}}
#filterModal .modal-body{{display:grid;gap:12px}}
@media(max-width:850px){{.home-metrics{{grid-template-columns:repeat(2,minmax(0,1fr))}}.analysis-grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
@media(max-width:620px){{.home-hero{{padding:22px 19px;border-radius:17px}}.hero-bottom{{align-items:flex-start}}.hero-actions{{width:100%}}.hero-actions .home-btn{{flex:1}}.assessment-grid{{grid-template-columns:1fr}}.programme-summary{{grid-template-columns:1fr}}.workflow-strip{{grid-template-columns:1fr}}.home-metrics{{gap:8px}}.metric-card{{padding:13px}}.metric-value{{font-size:23px}}.analysis-panel{{padding:14px}}}}
</style>
<div class="home-shell">
  <section class="home-hero">
    <div class="home-eyebrow">✦ &nbsp; EXTERNAL ASSESSMENT INTELLIGENCE</div>
    <h1>External Examination Centre</h1>
    <p>A dedicated workspace for managing KJSEA and KSSEA assessment records, capturing learner achievement points, and turning external results into clear academic insight.</p>
    <div class="hero-bottom">
      <div class="home-filter-note">Current view: {escape(active_filter)}</div>
      <div class="hero-actions">
        <button type="button" class="home-btn primary" onclick="document.getElementById('filterModal').showModal()">Filter external assessments <span aria-hidden="true">⌄</span></button>
      </div>
    </div>
  </section>
  {saved_notice}
  <section class="home-metrics" aria-label="External assessment summary">
    <article class="metric-card"><div class="metric-label">Learners assessed</div><div class="metric-value">{candidates:,}</div><div class="metric-foot">Unique candidates in this view</div></article>
    <article class="metric-card"><div class="metric-label">Subject areas</div><div class="metric-value">{subjects:,}</div><div class="metric-foot">Distinct subjects represented</div></article>
    <article class="metric-card"><div class="metric-label">Assessments</div><div class="metric-value">{assessments:,}</div><div class="metric-foot">Assessment sittings represented</div></article>
    <article class="metric-card"><div class="metric-label">Result entries</div><div class="metric-value">{len(filtered):,}</div><div class="metric-foot">Saved learner-subject records</div></article>
  </section>
  <section class="analysis-panel">
    <div class="home-section-head"><div><h2>A simple assessment workflow</h2><p>From recording points to understanding achievement.</p></div></div>
    <div class="workflow-strip">
      <div class="workflow-step"><div class="workflow-number">01</div><div><strong>Select assessment</strong><span>Choose KJSEA or KSSEA to open the relevant entry workspace.</span></div></div>
      <div class="workflow-step"><div class="workflow-number">02</div><div><strong>Record learner points</strong><span>Enter subject points and save the external assessment results.</span></div></div>
      <div class="workflow-step"><div class="workflow-number">03</div><div><strong>Review performance</strong><span>Use school, teacher, stream and comparative analysis.</span></div></div>
    </div>
  </section>
</div>
<dialog id="filterModal"><form method="get" action="/app/academics/external-analysis"><div class="modal-head"><h3>Filter external assessments</h3><button type="button" class="close" onclick="this.closest('dialog').close()">✕</button></div>
<div class="modal-body"><div class="filters"><label>Assessment type<select name="assessment_type"><option value="">All CBE types</option>{type_opts}</select></label>
<label>Year<select name="year">{year_opts}</select></label><label>Assessment name<select name="exam_name">{name_opts}</select></label></div></div>
<div class="modal-foot"><a class="btn alt" href="/app/academics/external-analysis">Clear</a><button class="btn" type="submit">Apply filters</button></div></form></dialog>
"""
    return _cbe_page(request, "External Examination", body)

@router.get("/app/academics/external-analysis/legacy")
def cbe_legacy_external_page(request: Request, exam_type: str = "", year: str = "", exam_name: str = "", view: str = ""):
    from app.new_ui import external_exam_analysis_page
    response = external_exam_analysis_page(request, exam_type, year, exam_name, view)
    if isinstance(response, HTMLResponse):
        page = response.body.decode("utf-8").replace(
            "action='/app/academics/external-analysis'",
            "action='/app/academics/external-analysis/legacy'"
        )
        response = HTMLResponse(page, status_code=response.status_code)
    return _cbe_portalize_legacy_response(request, response)


@router.get("/app/academics/external-analysis/cbe/config")
def cbe_grade_points_page(request: Request, assessment_type: str = "KJSEA"):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if assessment_type not in ("KJSEA", "KSSEA", "KCBE"):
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
<div class="actions"><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=KJSEA">KJSEA</a><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=KSSEA">KSSEA</a><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=KCBE">KCBE</a></div>
<section class="panel"><h2>%s grade scheme</h2><p class="muted">Each points value must map to one grade. Updating this scheme affects future entry only; previously saved grades remain unchanged.</p>
<form method="post" action="/app/academics/external-analysis/cbe/config/save" class="filters">
<label>Assessment type<input name="assessment_type" value="%s" readonly></label><label>Points<input name="points" type="number" step="0.01" min="0" required></label><label>Official grade / level<input name="grade" required placeholder="Enter official KNEC grade"></label>
<div class="row-actions" style="grid-column:1/-1"><button class="btn" type="submit">Save grade mapping</button></div></form>
<div class="table-wrap" style="margin-top:15px"><table style="min-width:400px"><thead><tr><th>Points</th><th>Grade / Level</th><th>Action</th></tr></thead><tbody>%s</tbody></table></div></section>
""" % (assessment_type, assessment_type, rows or "<tr><td colspan='3'>No grade mappings configured yet. Add the official scheme before entering results.</td></tr>")
    return _cbe_page(request, "CBE Grade Configuration", body)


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
    if assessment_type not in ("KJSEA", "KSSEA", "KCBE") or not grade or points < 0:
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
    if assessment_type not in ("KJSEA", "KSSEA", "KCBE"):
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
    if assessment_type not in ("KJSEA", "KSSEA", "KCBE"):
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
        teachers = cur.execute("SELECT id,name FROM teachers WHERE school_id=? AND lower(coalesce(role,'')) LIKE '%%teacher%%' ORDER BY name", (sid,)).fetchall()
        selected_class = None
        selected_class_rows = []
        selected_subject = None
        students = []
        combined_mode = str(class_id or "").startswith("grade:")
        combined_grade = str(class_id or "")[6:] if combined_mode else ""
        def _grade_group_key(row):
            name = str(row["name"] or "").strip()
            stream_value = str(row["stream"] or "").strip()
            if stream_value:
                return name
            match = re.match(r"^(.*?\d)\s*[A-Za-z]$", name)
            return match.group(1).strip() if match else name
        cid = int(class_id) if str(class_id).isdigit() else 0
        subid = int(subject_id) if str(subject_id).isdigit() else 0
        if combined_mode:
            selected_class_rows = [r for r in classes if _grade_group_key(r).strip().lower() == combined_grade.strip().lower()]
        elif cid:
            selected_class_rows = [r for r in classes if int(r["id"]) == cid]
        selected_class = selected_class_rows[0] if selected_class_rows else None
        if selected_class_rows:
            cid = int(selected_class_rows[0]["id"])
        if subid:
            selected_subject = cur.execute("SELECT id,name FROM subjects WHERE id=? AND school_id=?", (subid, sid)).fetchone()
        roster_class_by_student = {}
        if selected_class_rows and selected_subject:
            for class_row in selected_class_rows:
                try:
                    cohort_ids = _cbe_cohort_student_ids(cur,sid,int(class_row["id"]),class_row["name"],class_row["stream"],year)
                except Exception as roster_exc:
                    print("MABALE_ICT CBE HISTORICAL ROSTER WARNING:",repr(roster_exc),flush=True)
                    cohort_ids = set()
                for learner_id in cohort_ids:
                    roster_class_by_student[int(learner_id)] = class_row
            roster_ids = sorted(roster_class_by_student)
            if roster_ids:
                placeholders=",".join("?" for _ in roster_ids)
                students=cur.execute("""SELECT id,admission_no,assessment_no,name,gender
                    FROM students WHERE school_id=? AND id IN (%s) ORDER BY name"""%placeholders,
                    tuple([sid]+roster_ids)).fetchall()
        saved_by_candidate = {}
        saved_by_student = {}
        selected_class_teacher_id = ""
        selected_class_teacher_name = "Not recorded"
        if selected_class and not combined_mode:
            try:
                from app.new_ui import _ensure_class_teacher_assignments_table
                _ensure_class_teacher_assignments_table(cur)
                latest_exam=cur.execute("SELECT MAX(CAST(year AS INTEGER)) AS latest_year FROM exams WHERE school_id=?",(sid,)).fetchone()
                latest_year=int(latest_exam["latest_year"] or 0) if latest_exam and latest_exam["latest_year"] else 0
                if not str(year).isdigit() or not latest_year or int(year)>=latest_year:
                    current_teacher=cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                        FROM class_teacher_assignments a LEFT JOIN teachers t
                          ON t.id=a.teacher_id AND t.school_id=a.school_id
                        WHERE a.school_id=? AND a.class_id=? ORDER BY a.id DESC LIMIT 1""",(sid,cid)).fetchone()
                    if current_teacher:
                        selected_class_teacher_id=str(current_teacher["teacher_id"] or "")
                        selected_class_teacher_name=str(current_teacher["teacher_name"] or "Not recorded")
            except Exception as class_teacher_exc:
                print("MABALE_ICT CBE ENTRY CLASS TEACHER WARNING:",repr(class_teacher_exc),flush=True)
        if selected_class_rows and selected_subject and str(year).isdigit() and exam_name.strip():
            for selected_row in selected_class_rows:
                saved_rows = cur.execute("""SELECT student_id,candidate_no,candidate_name,points,official_grade,
                        class_teacher_id,class_teacher_name
                    FROM cbe_external_results WHERE school_id=? AND assessment_type=?
                      AND exam_year=? AND exam_name=? AND class_id=? AND subject_id=?""",
                    (sid,assessment_type,str(year),str(exam_name).strip(),int(selected_row["id"]),subid)).fetchall()
                for saved_row in saved_rows:
                    saved_record = dict(saved_row)
                    if saved_record.get("student_id") is not None:
                        saved_by_student[int(saved_record["student_id"])] = saved_record
                    saved_by_candidate[str(saved_record["candidate_no"])] = saved_record
            saved_teacher=next((r for r in saved_by_student.values() if r.get("class_teacher_id") or r.get("class_teacher_name")),None)
            if saved_teacher and not combined_mode:
                selected_class_teacher_id=str(saved_teacher.get("class_teacher_id") or "")
                selected_class_teacher_name=str(saved_teacher.get("class_teacher_name") or "Not recorded")
    finally:
        con.close()
    import json
    option_data = json.dumps([{"points": str(r["points"]), "grade": str(r["grade"])} for r in rules]).replace("<", "\\u003c")
    setup_note = "" if rules else "<div class='status'>No grade-and-points mappings are configured for %s yet. Configure the official scheme before entering results.</div>" % assessment_type
    grade_groups = {}
    for class_option_row in classes:
        grade_key = _grade_group_key(class_option_row)
        if grade_key:
            grade_groups.setdefault(grade_key.lower(), {"name": grade_key, "ids": []})
            grade_groups[grade_key.lower()]["ids"].append(int(class_option_row["id"]))
    combined_options = []
    for group in sorted(grade_groups.values(), key=lambda item: item["name"].lower()):
        if len(group["ids"]) >= 2:
            selected = combined_mode and group["name"].strip().lower() == combined_grade.strip().lower()
            combined_options.append("<option value='grade:%s' %s>%s — All Streams</option>" % (
                escape(group["name"]), "selected" if selected else "", escape(group["name"])))
    class_options = "<option value=''>Select class / streams</option>" + "".join(combined_options) + "".join(
        "<option value='%s' %s>%s %s</option>" % (r["id"], "selected" if (not combined_mode and selected_class and int(r["id"]) == int(selected_class["id"])) else "",
        escape(str(r["name"] or "")), escape(str(r["stream"] or ""))) for r in classes)
    subject_options = "<option value=''>Select subject</option>" + "".join(
        "<option value='%s' %s>%s</option>" % (r["id"], "selected" if selected_subject and int(r["id"]) == int(selected_subject["id"]) else "",
        escape(str(r["name"] or ""))) for r in subjects)
    class_teacher_options = "<option value=''>Select class teacher</option>" + "".join(
        "<option value='%s' %s>%s</option>"%(r["id"],"selected" if str(r["id"])==selected_class_teacher_id else "",escape(str(r["name"] or ""))) for r in teachers)
    if selected_class_teacher_id and not any(str(r["id"])==selected_class_teacher_id for r in teachers):
        class_teacher_options += "<option value='%s' selected>%s</option>"%(escape(selected_class_teacher_id,quote=True),escape(selected_class_teacher_name))
    class_label = ((combined_grade + " — All Streams") if combined_mode else
                   (str(selected_class["name"] or "") + (" " + str(selected_class["stream"] or "") if str(selected_class["stream"] or "").strip() else ""))) if selected_class else ""
    stream_snapshot = str(selected_class["stream"] or "") if selected_class and not combined_mode else ""
    subject_label = str(selected_subject["name"] or "") if selected_subject else ""
    entry_rows = ""
    if students and selected_class and selected_subject:
        for student in students:
            candidate_no = str(student["assessment_no"] or student["admission_no"] or "")
            saved = saved_by_student.get(int(student["id"])) or saved_by_candidate.get(candidate_no, {})
            student_class = roster_class_by_student.get(int(student["id"])) or selected_class
            saved_points = str(saved.get("points") if saved.get("points") is not None else "")
            saved_grade = str(saved.get("official_grade") or "")
            entry_rows += """<tr>
<td><input type="hidden" name="student_id" value="%s"><input type="hidden" name="row_class_id" value="%s"><input class="grid-input" name="candidate_no" value="%s" readonly required></td>
<td><input class="grid-input" name="candidate_name" value="%s" readonly required></td>
<td><input class="grid-input" name="stream_name" value="%s" readonly></td>
<td><input class="grid-input" name="subject_name" value="%s" readonly required></td>
<td><select class="point-input cbe-point-select" name="points" data-saved-points="%s" data-saved-grade="%s"><option value="">Select</option></select></td>
<td class="grade-preview">%s</td></tr>""" % (int(student["id"]), int(student_class["id"]), escape(candidate_no), escape(str(saved.get("candidate_name") or student["name"] or "")),
          escape(str(student_class["stream"] or "")), escape(subject_label), escape(saved_points), escape(saved_grade), escape(saved_grade or "—"))
    selection_note = ("<div class='status'>Loaded %s learner(s) · %s · %s</div>" %
                      (len(students), escape(class_label), escape(subject_label))) if selected_class and selected_subject else \
                     "<div class='note'>Use Select Filters to choose the assessment name, year, class and subject, then load the learner roster from that popup.</div>"
    if str(request.query_params.get("saved") or "").isdigit():
        saved_count=str(request.query_params.get("saved"))
        rejected_count=str(request.query_params.get("rejected") or "0")
        selection_note="<div class='status'>Saved %s CBE result row(s). Skipped %s invalid row(s). Saved points and grades have been reloaded below.</div>"%(saved_count,rejected_count)+selection_note
    manual_button = ""  # Learner identity and subject rows come from the selected school roster.
    body = """
<style>.cbe-entry-tools{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px 12px;align-items:center;margin:10px 0;padding:10px;border:1px solid #e1eae3;border-radius:10px;background:#fbfdfb}.cbe-entry-tools label{font-size:11px;font-weight:700;color:#526b59}.cbe-entry-tools input{grid-column:1/-1;width:100%%;padding:9px 11px;border:1px solid #d6e2d9;border-radius:8px;font:inherit}.cbe-entry-tools>span{font-size:11px;color:#607365}.grid-input[readonly],.grid-input[readonly]:focus{caret-color:transparent;cursor:default;outline:none;box-shadow:none}.cbe-entry-pager{display:flex;align-items:center;gap:7px;font-size:11px}.cbe-entry-pager .btn{padding:6px 10px;font-size:11px}.cbe-entry-pager button:disabled{opacity:.4;cursor:not-allowed}@media(max-width:650px){.cbe-entry-tools{grid-template-columns:1fr}.cbe-entry-pager{justify-content:space-between}}</style>
<section class="hero"><div class="crumb" style="color:#dcefe2">POINTS-BASED ENTRY</div><h1>%s MarkSheet</h1><p>Choose a class and subject, load the learner roster, enter points only and let Mabale_ICT resolve each grade.</p></section>
<div class="actions"><a class="btn alt" href="/app/academics/external-analysis/cbe/config?assessment_type=%s">Configure grade points</a>
<button class="btn" type="button" onclick="document.getElementById('cbeFilterModal').showModal()">Select Filters</button></div>
%s
<section class="panel"><h2>Assessment details</h2><form method="post" action="/app/academics/external-analysis/cbe/save" id="cbeEntryForm" data-native-post="1">
<input type="hidden" name="assessment_type" value="%s"><input type="hidden" name="class_name" value="%s">
<input type="hidden" name="class_id" value="%s"><input type="hidden" name="subject_id" value="%s">
<div class="filters">
<label>Assessment name<input value="%s" readonly></label>
<label>Assessment year<input name="exam_year" inputmode="numeric" pattern="[0-9]{4}" value="%s" readonly required></label>
<input type="hidden" name="exam_name" value="%s">
<label>Class / Stream<input value="%s" readonly placeholder="Choose from Select Filters"></label>
<label>Subject<input value="%s" readonly placeholder="Choose from Select Filters"></label>
<label>Class teacher<select name="class_teacher_id">%s</select></label>
</div>
<div class="note">For previous cohorts, select the class teacher who was responsible in that assessment year. The selected name is saved as a historical snapshot.</div>
<div class="note">Enter KNEC points only; grades are resolved automatically. Leave a learner's points blank when a result is not yet available. This independent CBE MarkSheet does not write to internal marks, grading rules or report cards.</div>
%s
<h2 style="margin-top:20px">Learner subject entries</h2>
<div class="cbe-entry-tools"><label for="cbeEntrySearch">Search learner or candidate number</label><input id="cbeEntrySearch" type="search" placeholder="Type a name or admission number"><span id="cbeEntryCount" aria-live="polite"></span><div class="cbe-entry-pager"><button type="button" class="btn alt" id="cbeEntryPrev">Previous</button><span id="cbeEntryPage">Page 1</span><button type="button" class="btn alt" id="cbeEntryNext">Next</button></div></div>
<div class="table-wrap"><table id="cbeEntryTable"><thead><tr><th>ADM NO</th><th>Learner name</th><th>Stream</th><th>Subject</th><th>Points</th><th>Auto grade</th></tr></thead><tbody id="cbeEntryRows">%s</tbody></table></div>
<div class="actions">%s<button class="btn" type="submit" %s>Save CBE results</button></div>
</form></section>
<dialog id="cbeFilterModal"><form method="get" action="/app/academics/external-analysis/cbe/entry">
<div class="modal-head"><h3>Select CBE MarkSheet Filters</h3><button type="button" class="close" onclick="this.closest('dialog').close()">✕</button></div>
<div class="modal-body"><div class="filters">
<label>Assessment name<select name="assessment_type" onchange="this.form.elements.exam_name.value=this.value"><option value="KJSEA" %s>KJSEA</option><option value="KSSEA" %s>KSSEA</option><option value="KCBE" %s>KCBE</option></select></label><input type="hidden" name="exam_name" value="%s">
<label>Assessment year<input name="year" inputmode="numeric" pattern="[0-9]{4}" placeholder="2026" value="%s"></label>

<label>Class<select name="class_id">%s</select></label>
<label>Subject<select name="subject_id">%s</select></label>
</div></div><div class="modal-foot"><button class="btn alt" type="button" onclick="this.closest('dialog').close()">Cancel</button><button class="btn" type="submit">Load learners</button></div></form></dialog>
<script>
const cbeOptions = __CBE_OPTIONS__;
const cbeDefaultStream = __CBE_STREAM__;
const cbeDefaultSubject = __CBE_SUBJECT__;
const tbody=document.getElementById('cbeEntryRows');
function wireCbeSelect(select){
 cbeOptions.forEach(function(item){const option=document.createElement('option');option.value=item.points;option.textContent=item.points+' points';option.dataset.grade=item.grade;select.appendChild(option);});
 const savedPoints=select.dataset.savedPoints||'';
 if(savedPoints && !Array.from(select.options).some(function(o){return o.value===savedPoints;})){
   const savedOption=document.createElement('option');savedOption.value=savedPoints;savedOption.textContent=savedPoints+' points (saved)';savedOption.dataset.grade=select.dataset.savedGrade||'';select.appendChild(savedOption);
 }
 if(savedPoints){select.value=savedPoints;select.closest('tr').querySelector('.grade-preview').textContent=select.selectedOptions[0].dataset.grade||select.dataset.savedGrade||'—';}
 select.addEventListener('change',function(){select.closest('tr').querySelector('.grade-preview').textContent=select.selectedOptions[0].dataset.grade||'—';});
}
document.querySelectorAll('.cbe-point-select').forEach(wireCbeSelect);
const entrySearch=document.getElementById('cbeEntrySearch'),entryCount=document.getElementById('cbeEntryCount'),entryPage=document.getElementById('cbeEntryPage'),entryPrev=document.getElementById('cbeEntryPrev'),entryNext=document.getElementById('cbeEntryNext');let entryPageIndex=0;const entryPageSize=30;
function renderEntryRows(){const all=Array.from(tbody.querySelectorAll('tr')),term=(entrySearch?entrySearch.value:'').trim().toLowerCase();const matched=all.filter(function(row){const no=row.querySelector('[name="candidate_no"]'),name=row.querySelector('[name="candidate_name"]');return !term||((no?no.value:'')+' '+(name?name.value:'')+' '+row.textContent).toLowerCase().includes(term);});const pages=Math.max(1,Math.ceil(matched.length/entryPageSize));entryPageIndex=Math.min(entryPageIndex,pages-1);const offset=entryPageIndex*entryPageSize;all.forEach(function(row){row.style.display='none';});matched.forEach(function(row,index){if(index>=offset&&index<offset+entryPageSize)row.style.display='';});if(entryCount)entryCount.textContent='Showing '+(matched.length?offset+1:0)+'–'+Math.min(offset+entryPageSize,matched.length)+' of '+matched.length+' matching learners · '+all.length+' total';if(entryPage)entryPage.textContent='Page '+(entryPageIndex+1)+' of '+pages;if(entryPrev)entryPrev.disabled=entryPageIndex===0;if(entryNext)entryNext.disabled=entryPageIndex>=pages-1;}
if(entrySearch)entrySearch.addEventListener('input',function(){entryPageIndex=0;renderEntryRows();});if(entryPrev)entryPrev.addEventListener('click',function(){if(entryPageIndex>0){entryPageIndex--;renderEntryRows();}});if(entryNext)entryNext.addEventListener('click',function(){entryPageIndex++;renderEntryRows();});
function addCbeRow(){const tr=document.createElement('tr');tr.innerHTML='<td><input type="hidden" name="student_id" value=""><input class="grid-input" name="candidate_no" readonly required></td><td><input class="grid-input" name="candidate_name" readonly required></td><td><input class="grid-input" name="stream_name" readonly></td><td><input class="grid-input" name="subject_name" readonly required></td><td><select class="point-input cbe-point-select" name="points"><option value="">Select</option></select></td><td class="grade-preview">—</td>';tr.querySelector('[name="stream_name"]').value=cbeDefaultStream;tr.querySelector('[name="subject_name"]').value=cbeDefaultSubject;wireCbeSelect(tr.querySelector('select'));tbody.appendChild(tr);renderEntryRows();}
const addButton=document.getElementById('addCbeRow');if(addButton)addButton.addEventListener('click',addCbeRow);if(!tbody.children.length&&addButton)addCbeRow();renderEntryRows();
</script>
""" % (assessment_type, assessment_type, selection_note, assessment_type, escape(class_label),
       (str(class_id) if combined_mode else (str(int(selected_class["id"])) if selected_class else "")), str(int(selected_subject["id"])) if selected_subject else "",
       escape(assessment_type), escape(year), escape(assessment_type), escape(class_label), escape(subject_label), class_teacher_options, setup_note, entry_rows,
       manual_button, "disabled" if not rules else "", "selected" if assessment_type=="KJSEA" else "", "selected" if assessment_type=="KSSEA" else "", "selected" if assessment_type=="KCBE" else "", escape(assessment_type), escape(year),
       class_options, subject_options)
    body = body.replace("__CBE_OPTIONS__", option_data)
    body = body.replace("__CBE_STREAM__", json.dumps(stream_snapshot).replace("<", "\\u003c"))
    body = body.replace("__CBE_SUBJECT__", json.dumps(subject_label).replace("<", "\\u003c"))
    return _cbe_page(request, "CBE MarkSheet", body)


@router.post("/app/academics/external-analysis/cbe/save")
async def cbe_results_save(request: Request):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    form = await request.form()
    assessment_type = str(form.get("assessment_type") or "").strip().upper()
    exam_year = str(form.get("exam_year") or "").strip()
    exam_name = str(form.get("exam_name") or "").strip()
    class_teacher_id_text = str(form.get("class_teacher_id") or "").strip()
    try:
        raw_class_selection = str(form.get("class_id") or "").strip()
        combined_mode = raw_class_selection.startswith("grade:")
        combined_grade = raw_class_selection[6:] if combined_mode else ""
        class_id = 0 if combined_mode else int(raw_class_selection)
        subject_id = int(str(form.get("subject_id") or ""))
    except (TypeError, ValueError):
        return HTMLResponse("Select a valid class and subject before saving CBE results.", 400)
    if assessment_type not in ("KJSEA", "KSSEA", "KCBE") or not (exam_year.isdigit() and len(exam_year) == 4) or not exam_name:
        return HTMLResponse("Enter a valid assessment type, four-digit year and assessment name.", 400)
    candidate_nos = form.getlist("candidate_no")
    candidate_names = form.getlist("candidate_name")
    student_ids = form.getlist("student_id")
    row_class_ids = form.getlist("row_class_id")
    streams = form.getlist("stream_name")
    subjects = form.getlist("subject_name")
    point_values = form.getlist("points")
    row_count = max(map(len, (candidate_nos, candidate_names, student_ids, row_class_ids, streams, subjects, point_values)), default=0)
    if not row_count:
        return HTMLResponse("Add at least one learner subject result.", 400)
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        if combined_mode:
            selected_class_rows = cur.execute("SELECT id,name,stream FROM classes WHERE school_id=? ORDER BY name,stream", (sid,)).fetchall()
            def _save_grade_group_key(row):
                name = str(row["name"] or "").strip()
                stream_value = str(row["stream"] or "").strip()
                if stream_value:
                    return name
                match = re.match(r"^(.*?\d)\s*[A-Za-z]$", name)
                return match.group(1).strip() if match else name
            selected_class_rows = [r for r in selected_class_rows if _save_grade_group_key(r).strip().lower() == combined_grade.strip().lower()]
        else:
            selected_class_rows = cur.execute("SELECT id,name,stream FROM classes WHERE id=? AND school_id=?", (class_id, sid)).fetchall()
        selected_class_map = {int(r["id"]): r for r in selected_class_rows}
        subject_row = cur.execute("SELECT id,name FROM subjects WHERE id=? AND school_id=?", (subject_id, sid)).fetchone()
        if not selected_class_rows or not subject_row:
            con.rollback()
            return HTMLResponse("The selected class or subject does not belong to this school.", 400)
        subject_name = str(subject_row["name"] or "")
        allowed_student_ids_by_class = {}
        for selected_id, selected_row in selected_class_map.items():
            try:
                allowed_student_ids_by_class[selected_id] = _cbe_cohort_student_ids(
                    cur,sid,selected_id,selected_row["name"],selected_row["stream"],exam_year)
            except Exception as roster_exc:
                print("MABALE_ICT CBE SAVE COHORT VALIDATION WARNING:",repr(roster_exc),flush=True)
                allowed_student_ids_by_class[selected_id] = set()
        class_id = int(selected_class_rows[0]["id"])
        class_name = str(selected_class_rows[0]["name"] or "")
        stream_snapshot = str(selected_class_rows[0]["stream"] or "")
        scheme_rows = cur.execute("SELECT points,grade FROM cbe_grade_points_config WHERE school_id=? AND assessment_type=? AND active=1",
                                  (sid, assessment_type)).fetchall()
        grade_map = {float(r["points"]): str(r["grade"]) for r in scheme_rows}
        # Resolve the teacher against the assessment year and retain a snapshot.
        # Historical allocations take precedence over the current allocation.
        latest_internal_year = 0
        teacher_id = None
        teacher_name = "Unassigned"
        try:
            cur.execute("SAVEPOINT cbe_teacher_history_lookup")
            history = cur.execute("""SELECT h.teacher_id,
                    COALESCE(NULLIF(TRIM(h.teacher_name),''),t.name,'Unassigned') AS teacher_name
                FROM teacher_allocation_history h
                LEFT JOIN teachers t ON t.id=h.teacher_id AND t.school_id=h.school_id
                WHERE h.school_id=? AND h.class_id=? AND h.subject_id=?
                  AND CAST(h.cycle_year AS INTEGER)>=?
                ORDER BY CAST(h.cycle_year AS INTEGER),h.recorded_at LIMIT 1""",
                (sid, class_id, subject_id, int(exam_year))).fetchone()
            cur.execute("RELEASE SAVEPOINT cbe_teacher_history_lookup")
            if history and history["teacher_id"]:
                teacher_id = int(history["teacher_id"])
                teacher_name = str(history["teacher_name"] or "Unassigned")
        except Exception as history_exc:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT cbe_teacher_history_lookup")
                cur.execute("RELEASE SAVEPOINT cbe_teacher_history_lookup")
            except Exception:
                pass
            print("MABALE_ICT CBE HISTORICAL TEACHER LOOKUP WARNING:", repr(history_exc), flush=True)
        if not teacher_id:
            latest_internal_year=0
            try:
                latest_internal=cur.execute("SELECT MAX(CAST(year AS INTEGER)) AS latest_year FROM exams WHERE school_id=?",(sid,)).fetchone()
                latest_internal_year=int(latest_internal["latest_year"] or 0) if latest_internal and latest_internal["latest_year"] else 0
            except Exception:
                latest_internal_year=0
            # Never attribute an old cohort to today's allocation merely because
            # no historical subject-teacher record exists for that year.
            if not latest_internal_year or int(exam_year)>=latest_internal_year:
                try:
                    cur.execute("SAVEPOINT cbe_teacher_current_lookup")
                    assigned = cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                        FROM teacher_allocations a JOIN teachers t
                          ON t.id=a.teacher_id AND t.school_id=a.school_id
                        WHERE a.school_id=? AND a.class_id=? AND a.subject_id=?
                        LIMIT 1""", (sid, class_id, subject_id)).fetchone()
                    cur.execute("RELEASE SAVEPOINT cbe_teacher_current_lookup")
                    if assigned:
                        teacher_id = int(assigned["teacher_id"])
                        teacher_name = str(assigned["teacher_name"] or "Unassigned")
                except Exception as allocation_exc:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT cbe_teacher_current_lookup")
                        cur.execute("RELEASE SAVEPOINT cbe_teacher_current_lookup")
                    except Exception:
                        pass
                    print("MABALE_ICT CBE CURRENT TEACHER LOOKUP WARNING:", repr(allocation_exc), flush=True)
        class_teacher_id = None
        class_teacher_name = "Not recorded"
        if class_teacher_id_text:
            if not class_teacher_id_text.isdigit():
                con.rollback()
                return HTMLResponse("Select a valid class teacher.",400)
            selected_teacher=cur.execute("SELECT id,name FROM teachers WHERE id=? AND school_id=?",
                (int(class_teacher_id_text),sid)).fetchone()
            if not selected_teacher:
                con.rollback()
                return HTMLResponse("The selected class teacher is not a valid teacher in this school.",400)
            class_teacher_id=int(selected_teacher["id"])
            class_teacher_name=str(selected_teacher["name"] or "Not recorded")
        else:
            latest_exam_year=0
            try:
                latest_exam=cur.execute("SELECT MAX(CAST(year AS INTEGER)) AS latest_year FROM exams WHERE school_id=?",(sid,)).fetchone()
                latest_exam_year=int(latest_exam["latest_year"] or 0) if latest_exam and latest_exam["latest_year"] else 0
            except Exception:
                latest_exam_year=0
            if not latest_exam_year or int(exam_year)>=latest_exam_year:
                try:
                    from app.new_ui import _ensure_class_teacher_assignments_table
                    _ensure_class_teacher_assignments_table(cur)
                    current_class_teacher=cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                        FROM class_teacher_assignments a LEFT JOIN teachers t
                          ON t.id=a.teacher_id AND t.school_id=a.school_id
                        WHERE a.school_id=? AND a.class_id=? ORDER BY a.id DESC LIMIT 1""",
                        (sid,class_id)).fetchone()
                    if current_class_teacher and current_class_teacher["teacher_id"]:
                        class_teacher_id=int(current_class_teacher["teacher_id"])
                        class_teacher_name=str(current_class_teacher["teacher_name"] or "Not recorded")
                except Exception as current_class_teacher_exc:
                    print("MABALE_ICT CBE CURRENT CLASS TEACHER SNAPSHOT WARNING:",repr(current_class_teacher_exc),flush=True)
        now = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%Y-%m-%d %H:%M:%S")
        saved = 0
        rejected = 0
        for i in range(row_count):
            candidate_no = str(candidate_nos[i] if i < len(candidate_nos) else "").strip()
            candidate_name = str(candidate_names[i] if i < len(candidate_names) else "").strip()
            student_id_text = str(student_ids[i] if i < len(student_ids) else "").strip()
            row_class_id_text = str(row_class_ids[i] if i < len(row_class_ids) else "").strip()
            try:
                row_class_id = int(row_class_id_text)
            except (TypeError, ValueError):
                rejected += 1
                continue
            row_class = selected_class_map.get(row_class_id)
            if not row_class:
                rejected += 1
                continue
            class_name = str(row_class["name"] or "")
            stream = str(streams[i] if i < len(streams) else row_class["stream"] or "").strip()
            entered_subject = str(subjects[i] if i < len(subjects) else subject_name).strip()
            try:
                points = float(str(point_values[i] if i < len(point_values) else "").strip())
            except (TypeError, ValueError):
                rejected += 1
                continue
            grade = grade_map.get(points)
            # Preserve a previously saved official grade snapshot when the same
            # points are re-submitted after an administrator changes the scheme.
            existing_result=cur.execute("""SELECT points,official_grade FROM cbe_external_results
                WHERE school_id=? AND assessment_type=? AND exam_year=? AND exam_name=?
                  AND candidate_no=? AND subject_name=?""",
                (sid,assessment_type,exam_year,exam_name,candidate_no,subject_name)).fetchone()
            if existing_result:
                try:
                    if abs(float(existing_result["points"])-points)<0.0000001:
                        grade=str(existing_result["official_grade"] or grade or "")
                except (TypeError,ValueError):
                    pass
            if not all((candidate_no, candidate_name)) or entered_subject.casefold() != subject_name.casefold() or grade is None:
                rejected += 1
                continue
            student_id = None
            gender = ""
            if student_id_text.isdigit():
                student_id = int(student_id_text)
                if student_id not in allowed_student_ids_by_class.get(row_class_id, set()):
                    rejected += 1
                    continue
                learner = cur.execute("""SELECT id,gender FROM students
                    WHERE id=? AND school_id=?""", (student_id, sid)).fetchone()
                if not learner:
                    rejected += 1
                    continue
                gender = str(learner["gender"] or "")
            row_teacher_id = None
            row_teacher_name = "Unassigned"
            try:
                history = cur.execute("""SELECT h.teacher_id,
                        COALESCE(NULLIF(TRIM(h.teacher_name),''),t.name,'Unassigned') AS teacher_name
                    FROM teacher_allocation_history h
                    LEFT JOIN teachers t ON t.id=h.teacher_id AND t.school_id=h.school_id
                    WHERE h.school_id=? AND h.class_id=? AND h.subject_id=?
                      AND CAST(h.cycle_year AS INTEGER)>=?
                    ORDER BY CAST(h.cycle_year AS INTEGER),h.recorded_at LIMIT 1""",
                    (sid,row_class_id,subject_id,int(exam_year))).fetchone()
                if history and history["teacher_id"]:
                    row_teacher_id=int(history["teacher_id"])
                    row_teacher_name=str(history["teacher_name"] or "Unassigned")
                elif not latest_internal_year or int(exam_year)>=latest_internal_year:
                    assigned = cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                        FROM teacher_allocations a JOIN teachers t
                          ON t.id=a.teacher_id AND t.school_id=a.school_id
                        WHERE a.school_id=? AND a.class_id=? AND a.subject_id=? LIMIT 1""",
                        (sid,row_class_id,subject_id)).fetchone()
                    if assigned:
                        row_teacher_id=int(assigned["teacher_id"])
                        row_teacher_name=str(assigned["teacher_name"] or "Unassigned")
            except Exception as row_teacher_exc:
                print("MABALE_ICT CBE PER-STREAM TEACHER LOOKUP WARNING:",repr(row_teacher_exc),flush=True)
            row_class_teacher_id = class_teacher_id if class_teacher_id_text else None
            row_class_teacher_name = class_teacher_name if class_teacher_id_text else "Not recorded"
            if not row_class_teacher_id and (not latest_exam_year or int(exam_year)>=latest_exam_year):
                try:
                    from app.new_ui import _ensure_class_teacher_assignments_table
                    _ensure_class_teacher_assignments_table(cur)
                    current_ct = cur.execute("""SELECT a.teacher_id,t.name AS teacher_name
                        FROM class_teacher_assignments a LEFT JOIN teachers t
                          ON t.id=a.teacher_id AND t.school_id=a.school_id
                        WHERE a.school_id=? AND a.class_id=? ORDER BY a.id DESC LIMIT 1""",
                        (sid,row_class_id)).fetchone()
                    if current_ct and current_ct["teacher_id"]:
                        row_class_teacher_id=int(current_ct["teacher_id"])
                        row_class_teacher_name=str(current_ct["teacher_name"] or "Not recorded")
                except Exception as row_ct_exc:
                    print("MABALE_ICT CBE PER-STREAM CLASS TEACHER WARNING:",repr(row_ct_exc),flush=True)
            cur.execute("""INSERT INTO cbe_external_results
                (school_id,assessment_type,exam_year,exam_name,candidate_no,candidate_name,
                 student_id,gender,class_id,class_name,stream_name,subject_id,subject_name,
                 teacher_id,teacher_name,class_teacher_id,class_teacher_name,points,official_grade,recorded_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(school_id,assessment_type,exam_year,exam_name,candidate_no,subject_name)
                DO UPDATE SET candidate_name=excluded.candidate_name,student_id=excluded.student_id,
                    gender=excluded.gender,class_id=excluded.class_id,class_name=excluded.class_name,
                    stream_name=excluded.stream_name,subject_id=excluded.subject_id,
                    teacher_id=excluded.teacher_id,teacher_name=excluded.teacher_name,
                    class_teacher_id=excluded.class_teacher_id,class_teacher_name=excluded.class_teacher_name,points=excluded.points,
                    official_grade=excluded.official_grade,recorded_at=excluded.recorded_at""",
                (sid,assessment_type,exam_year,exam_name,candidate_no,candidate_name,student_id,gender,
                 row_class_id,class_name,stream,subject_id,subject_name,row_teacher_id,row_teacher_name,row_class_teacher_id,row_class_teacher_name,points,grade,now))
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
    return RedirectResponse("/app/academics/external-analysis/cbe/entry?assessment_type=%s&year=%s&exam_name=%s&class_id=%s&subject_id=%s&saved=%s&rejected=%s" %
                            (assessment_type, quote(exam_year, safe=""), quote(exam_name, safe=""),
                             quote(raw_class_selection, safe=""), subject_id, saved, rejected), 303)





def _cbe_filtered_rows(cur, school_id, request):
    rows = cur.execute("""SELECT assessment_type,exam_year,exam_name,candidate_no,candidate_name,
        student_id,gender,class_id,class_name,stream_name,subject_id,subject_name,
        teacher_id,teacher_name,class_teacher_name,points,official_grade,recorded_at
        FROM cbe_external_results WHERE school_id=?
        ORDER BY assessment_type,exam_year,exam_name,class_name,stream_name,subject_name,candidate_name""",
        (school_id,)).fetchall()
    all_rows = [dict(row) for row in rows]
    filters = {
        "assessment_type": str(request.query_params.get("assessment_type") or "").strip(),
        "year": str(request.query_params.get("year") or "").strip(),
        "exam_name": str(request.query_params.get("exam_name") or "").strip(),
        "years": [str(value).strip() for value in request.query_params.getlist("years") if str(value).strip()],
        "exam_names": [str(value).strip() for value in request.query_params.getlist("exam_names") if str(value).strip()],
        "class_id": str(request.query_params.get("class_id") or "").strip(),
        "stream": str(request.query_params.get("stream") or "").strip(),
        "teacher_id": str(request.query_params.get("teacher_id") or "").strip(),
        "subject_id": str(request.query_params.get("subject_id") or "").strip(),
    }
    selected = []
    for row in all_rows:
        if filters["assessment_type"] and row["assessment_type"] != filters["assessment_type"]:
            continue
        if filters["year"] and str(row["exam_year"]) != filters["year"]:
            continue
        if filters["exam_name"] and row["exam_name"] != filters["exam_name"]:
            continue
        if filters["years"] and str(row.get("exam_year") or "") not in filters["years"]:
            continue
        if filters["exam_names"] and str(row.get("exam_name") or "") not in filters["exam_names"]:
            continue
        if filters["class_id"] and str(row.get("class_id") or "") != filters["class_id"]:
            continue
        if filters["stream"] and str(row.get("stream_name") or "No stream") != filters["stream"]:
            continue
        if filters["teacher_id"] and str(row.get("teacher_id") or "0") != filters["teacher_id"]:
            continue
        if filters["subject_id"] and str(row.get("subject_id") or "") != filters["subject_id"]:
            continue
        selected.append(row)
    return all_rows, selected, filters


def _cbe_analysis_groups(rows, section, benchmark_rows=None):
    grouped = {}
    for row in rows:
        atype = str(row.get("assessment_type") or "")
        subject = str(row.get("subject_name") or "Unknown subject")
        class_name = str(row.get("class_name") or "Unspecified class")
        stream = str(row.get("stream_name") or "No stream")
        teacher = str(row.get("teacher_name") or "Unassigned")
        teacher_id = str(row.get("teacher_id") or "0")
        if section == "teacher" and teacher_id == "0":
            continue
        if section == "school":
            key = (atype, subject)
        elif section == "teacher":
            key = (atype, teacher_id, teacher, str(row.get("class_id") or ""), class_name, stream, subject)
        elif section == "stream":
            key = (atype, str(row.get("class_id") or ""), class_name, stream, subject)
        else:
            key = (atype, str(row.get("exam_year") or ""), str(row.get("exam_name") or ""), subject)
        grouped.setdefault(key, []).append(row)
    results = []
    for key, items in grouped.items():
        by_candidate = {}
        grade_counts = {}
        for item in items:
            candidate = str(item.get("candidate_no") or item.get("candidate_name") or "")
            try:
                by_candidate.setdefault(candidate, []).append(float(item.get("points")))
            except (TypeError, ValueError):
                continue
            grade = str(item.get("official_grade") or "—")
            grade_counts[grade] = grade_counts.get(grade, 0) + 1
        learner_means = [sum(values)/len(values) for values in by_candidate.values() if values]
        mean = sum(learner_means)/len(learner_means) if learner_means else None
        class_teacher_by_year={}
        for item in items:
            cohort_year=str(item.get("exam_year") or "")
            cohort_teacher=str(item.get("class_teacher_name") or "Not assigned")
            existing_cohort_teacher=class_teacher_by_year.get(cohort_year)
            if not existing_cohort_teacher or existing_cohort_teacher in ("Not assigned","Not recorded") and cohort_teacher not in ("Not assigned","Not recorded"):
                class_teacher_by_year[cohort_year]=cohort_teacher
        result = {
            "key": key, "items": items, "assessment_type": key[0],
            "learners": len(by_candidate), "entries": len(items),
            "mean": mean, "highest": max(learner_means) if learner_means else None,
            "lowest": min(learner_means) if learner_means else None,
            "grade_counts": grade_counts,"class_teacher_by_year":class_teacher_by_year,
        }
        if section == "school":
            result.update({"subject": key[1]})
        elif section == "teacher":
            result.update({"teacher_id": key[1], "teacher": key[2], "class_id": key[3], "class_name": key[4], "stream": key[5], "subject": key[6]})
        elif section == "stream":
            result.update({"class_id": key[1], "class_name": key[2], "stream": key[3], "subject": key[4]})
        else:
            result.update({"year": key[1], "exam_name": key[2], "subject": key[3]})
        results.append(result)
    # Build benchmarks from one learner-subject result per candidate and assessment.
    exam_candidate_values = {}
    for row in (benchmark_rows if benchmark_rows is not None else rows):
        candidate = str(row.get("candidate_no") or row.get("candidate_name") or "")
        try:
            points = float(row.get("points"))
        except (TypeError, ValueError):
            continue
        key = (str(row.get("assessment_type") or ""), str(row.get("exam_year") or ""),
               str(row.get("exam_name") or ""), str(row.get("subject_name") or ""),
               str(row.get("class_id") or ""), candidate)
        exam_candidate_values.setdefault(key, []).append(points)
    school_subject_values = {}
    class_subject_values = {}
    exam_subject_values = {}
    for (atype, year, exam_name, subject, class_id, candidate), values in exam_candidate_values.items():
        candidate_mean = sum(values)/len(values) if values else None
        if candidate_mean is None:
            continue
        school_subject_values.setdefault((atype,subject),[]).append(candidate_mean)
        class_subject_values.setdefault((atype,class_id,subject),[]).append(candidate_mean)
        exam_subject_values.setdefault((atype,year,exam_name,subject),[]).append(candidate_mean)
    school_benchmarks = {key:sum(values)/len(values) for key,values in school_subject_values.items() if values}
    class_benchmarks = {key:sum(values)/len(values) for key,values in class_subject_values.items() if values}
    comparative_groups = {}
    for result in results:
        if section == "teacher":
            benchmark = school_benchmarks.get((result["assessment_type"],result["subject"]))
            result["benchmark"] = benchmark
            result["gap"] = (result["mean"]-benchmark) if result["mean"] is not None and benchmark is not None else None
        elif section == "stream":
            benchmark = class_benchmarks.get((result["assessment_type"],str(result["class_id"]),result["subject"]))
            result["benchmark"] = benchmark
            result["gap"] = (result["mean"]-benchmark) if result["mean"] is not None and benchmark is not None else None
        elif section == "comparative":
            comparative_groups.setdefault((result["assessment_type"],result["subject"]),[]).append(result)
    for comparison_rows in comparative_groups.values():
        comparison_rows.sort(key=lambda x:(x["year"],x["exam_name"]))
        previous = None
        for result in comparison_rows:
            result["previous_mean"] = previous
            result["gap"] = (result["mean"]-previous) if result["mean"] is not None and previous is not None else None
            previous = result["mean"]
    if section == "comparative":
        results.sort(key=lambda x:(x["assessment_type"],x["year"],x["exam_name"],x["subject"]))
    else:
        results.sort(key=lambda x:(x["assessment_type"],-(x["mean"] if x["mean"] is not None else -1),x.get("teacher",""),x.get("class_name",""),x.get("subject","")))
    rank_by_subject = {}
    for result in results:
        subject_key = ((result["assessment_type"],) if section == "school"
                       else (result["assessment_type"], result.get("subject","")))
        rank_by_subject.setdefault(subject_key, []).append(result)
    for groups in rank_by_subject.values():
        ranked = sorted(groups, key=lambda x: x["mean"] if x["mean"] is not None else -1, reverse=True)
        for rank, result in enumerate(ranked, 1):
            result["rank"] = rank
    comparison_groups=results
    if section in ("teacher","stream") and benchmark_rows:
        comparison_groups = _cbe_analysis_groups(benchmark_rows,section,[])
        comparison_ranks = {group["key"]:group["rank"] for group in comparison_groups}
        for result in results:
            result["rank"] = comparison_ranks.get(result["key"],"—")
    overall_source={}
    for group in comparison_groups:
        overall_source.setdefault(group["assessment_type"],[]).append(group)
    overall_ranks={}
    overall_rank_totals={}
    for assessment,assessment_groups in overall_source.items():
        ranked_overall=sorted(assessment_groups,key=lambda item:item["mean"] if item["mean"] is not None else -1,reverse=True)
        overall_rank_totals[assessment]=len(ranked_overall)
        for overall_rank,group in enumerate(ranked_overall,1):
            overall_ranks[group["key"]]=overall_rank
    for result in results:
        assessment=str(result.get("assessment_type") or "")
        rank=overall_ranks.get(result["key"])
        total=overall_rank_totals.get(assessment,0)
        result["overall_rank"]="%s/%s"%(rank,total) if rank is not None and total else "—"
    return results


def _cbe_candidate_summaries(rows):
    grouped={}
    for row in rows or []:
        key=(str(row.get("assessment_type") or ""),str(row.get("exam_year") or ""),
             str(row.get("exam_name") or ""),str(row.get("candidate_no") or ""),
             str(row.get("candidate_name") or ""),str(row.get("gender") or "Not specified"),
             str(row.get("class_name") or ""),str(row.get("stream_name") or "No stream"))
        try: points=float(row.get("points"))
        except (TypeError,ValueError): continue
        item=grouped.setdefault(key,{"points":[],"subjects":set()})
        item["points"].append(points)
        item["subjects"].add(str(row.get("subject_name") or ""))
    by_assessment={}
    for key,value in grouped.items():
        mean=sum(value["points"])/len(value["points"]) if value["points"] else None
        atype,year,exam,candidate_no,candidate_name,gender,class_name,stream=key
        by_assessment.setdefault((atype,year,exam),[]).append({
            "assessment_type":atype,"year":year,"exam_name":exam,"candidate_no":candidate_no,
            "candidate_name":candidate_name,"gender":gender,"class_name":class_name,"stream":stream,
            "mean":mean,"subjects":len(value["subjects"])
        })
    ranked=[]
    for assessment_key,items in by_assessment.items():
        items.sort(key=lambda item:(-(item["mean"] if item["mean"] is not None else -1),item["candidate_name"].casefold()))
        for rank,item in enumerate(items,1):
            item["rank"]=rank
            ranked.append(item)
    ranked.sort(key=lambda item:(item["assessment_type"],item["year"],item["exam_name"],item["rank"]))
    return ranked


def _cbe_person_initials(value):
    """Return complete learner and teacher names in external analysis views and exports."""
    return str(value or "—").strip() or "—"


def _cbe_analysis_html_table(headers, rows, empty="No external examination results match these filters.", compact=False):
    head = "<thead><tr>" + "".join("<th title='%s'>%s</th>" % (escape(str(value),quote=True),escape(str(value))) for value in headers) + "</tr></thead>"
    body = "".join("<tr>" + "".join("<td title='%s'>%s</td>" % (escape(str(value if value is not None else "—"),quote=True),escape(str(value if value is not None else "—"))) for value in row) + "</tr>" for row in rows)
    if not body:
        body = "<tr><td colspan='%s'>%s</td></tr>" % (len(headers), escape(empty))
    css_class="cbe-compact-table" if compact else ""
    return "<div class='table-wrap %s'><table>%s<tbody>%s</tbody></table></div>" % (css_class,head,body)


def _cbe_benchmark_scope(all_rows, filters):
    return [row for row in all_rows
        if (not filters.get("assessment_type") or row.get("assessment_type")==filters["assessment_type"])
        and (not filters.get("year") or str(row.get("exam_year"))==filters["year"])
        and (not filters.get("exam_name") or row.get("exam_name")==filters["exam_name"])
        and (not filters.get("years") or str(row.get("exam_year") or "") in filters["years"])
        and (not filters.get("exam_names") or str(row.get("exam_name") or "") in filters["exam_names"])
        and (not filters.get("subject_id") or str(row.get("subject_id") or "")==filters["subject_id"])]


def _cbe_analysis_page(request, section):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if section not in ("school", "teacher", "stream", "comparative"):
        return HTMLResponse("External examination analysis section not found.", 404)
    _db, _, _, _ = _cbe_helpers()
    con = _db()
    try:
        cur = con.cursor()
        _cbe_schema(cur)
        all_rows, rows, filters = _cbe_filtered_rows(cur, sid, request)
        config_rows = cur.execute("""SELECT assessment_type,points,grade FROM cbe_grade_points_config
            WHERE school_id=? AND active=1 ORDER BY assessment_type,points DESC""", (sid,)).fetchall()
        analysis_subject_initials = _cbe_subject_initials(cur,sid,all_rows)
    finally:
        con.close()
    grades_by_type = {}
    for item in config_rows:
        grades_by_type.setdefault(str(item["assessment_type"]), []).append(str(item["grade"]))
    groups = _cbe_analysis_groups(rows, section, _cbe_benchmark_scope(all_rows,filters))
    title = {"school":"Whole School External Analysis","teacher":"External Teacher Analysis",
             "stream":"External Stream Analysis","comparative":"External Comparative Analysis"}[section]
    types = sorted({str(r.get("assessment_type") or "") for r in all_rows})
    years = sorted({str(r.get("exam_year") or "") for r in all_rows}, reverse=True)
    exams = sorted({str(r.get("exam_name") or "") for r in all_rows})
    classes = {}
    for r in all_rows:
        if r.get("class_id") is not None:
            classes[str(r["class_id"])] = str(r.get("class_name") or "")
    streams = sorted({str(r.get("stream_name") or "No stream") for r in all_rows})
    teachers = {}
    for r in all_rows:
        teacher_key=str(r.get("teacher_id") or "0")
        if teacher_key != "0":
            teachers[teacher_key] = str(r.get("teacher_name") or "Unassigned")
    subjects = {}
    for r in all_rows:
        subjects[str(r.get("subject_id") or "")] = str(r.get("subject_name") or "Unknown subject")
    def short_subject(value):
        for row in all_rows:
            if str(row.get("subject_name") or "")==str(value):
                return analysis_subject_initials.get(str(row.get("subject_id") or ""),str(value))
        return str(value or "—")
    def short_teacher(value):
        return _cbe_person_initials(value)
    def options(values, selected, all_label):
        return "<option value=''>%s</option>" % escape(all_label) + "".join(
            "<option value='%s' %s>%s</option>" % (escape(str(k), quote=True),
            "selected" if str(k)==str(selected) else "", escape(str(v))) for k,v in values
        )
    type_opts = options([(x,x) for x in types], filters["assessment_type"], "All assessment types")
    year_opts = options([(x,x) for x in years], filters["year"], "All years")
    exam_opts = options([(x,x) for x in exams], filters["exam_name"], "All examinations")
    def multi_options(values, selected):
        selected_values=set(selected or [])
        return "".join("<option value='%s' %s>%s</option>"%(escape(str(value),quote=True),
            "selected" if str(value) in selected_values else "",escape(str(value))) for value in values)
    years_multi_opts=multi_options(years,filters["years"])
    exams_multi_opts=multi_options(exams,filters["exam_names"])
    class_opts = options(sorted(classes.items(), key=lambda x:x[1]), filters["class_id"], "All classes")
    stream_opts = options([(x,x) for x in streams], filters["stream"], "All streams")
    teacher_opts = options(sorted(teachers.items(), key=lambda x:x[1]), filters["teacher_id"], "All teachers")
    subject_opts = options(sorted(subjects.items(), key=lambda x:x[1]), filters["subject_id"], "All subjects")
    active_count = sum(bool(v) for v in filters.values())
    filter_dialog = """<button class='btn alt' type='button' onclick="document.getElementById('cbeAnalysisFilters').showModal()">Refine analysis · %s filters</button>
    <dialog id='cbeAnalysisFilters'><form method='get'><div class='modal-head'><h3>Filter external analysis</h3><button class='close' type='button' onclick="this.closest('dialog').close()">✕</button></div>
    <div class='modal-body'><div class='filters'>
    <label>Assessment type<select name='assessment_type'>%s</select></label><label>Year<select name='year'>%s</select></label>
    <label>Examination<select name='exam_name'>%s</select></label><label>Compare years (multi-select)<select name='years' multiple size='4'>%s</select></label>
    <label>Compare examinations (multi-select)<select name='exam_names' multiple size='4'>%s</select></label>
    <label>Class<select name='class_id'>%s</select></label><label>Stream<select name='stream'>%s</select></label>
    <label>Teacher<select name='teacher_id'>%s</select></label><label>Subject<select name='subject_id'>%s</select></label></div>
    <p class='muted'>Leave the multi-select fields empty to include every year and examination in the current scope.</p></div>
    <div class='modal-foot'><a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/%s'>Clear</a><button class='btn' type='submit'>Apply filters</button></div></form></dialog>""" % (
        active_count,type_opts,year_opts,exam_opts,years_multi_opts,exams_multi_opts,class_opts,stream_opts,teacher_opts,subject_opts,section)
    # Comparative is a focused workspace: omit section/home navigation and
    # retain only its filter control and report export actions.
    nav = "" if section in ("school", "teacher", "stream", "comparative") else ""
    export_query = request.url.query
    export_links = """<a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/%s/csv?%s'>Download CSV</a>
    <a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/%s/pdf?%s'>Download PDF</a>
    <a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/%s/pdf?%s' target='_blank' rel='noopener'>Print report</a>""" % (
        section,export_query,section,export_query,section,export_query)
    if section == "school":
        export_links += "<a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/school/executive-pdf?%s'>Executive PDF</a>" % export_query
    if section == "stream":
        export_links = """<a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/stream/csv?%s'>Export Stream CSV</a>
        <a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/stream/pdf?%s'>Download Stream PDF</a>
        <a class='btn alt' href='/app/academics/external-analysis/cbe/analysis/stream/pdf?%s' target='_blank' rel='noopener'>Print Stream Report</a>""" % (export_query,export_query,export_query)
    if section == "school":
        headers = ["Assessment","Subject","Learners assessed","Entries","Mean points","Highest","Lowest","Rank"]
        display_rows = [[g["assessment_type"],short_subject(g["subject"]),g["learners"],g["entries"],
            "%.2f" % g["mean"] if g["mean"] is not None else "—",
            "%.2f" % g["highest"] if g["highest"] is not None else "—",
            "%.2f" % g["lowest"] if g["lowest"] is not None else "—",g["rank"]] for g in groups]
    elif section == "teacher":
        headers = ["Assessment","Teacher","Subject","Class","Stream","Learners","Mean points","School mean","Vs school mean","Highest","Lowest","Subject rank","Overall rank"]
        display_rows = [[g["assessment_type"],short_teacher(g["teacher"]),short_subject(g["subject"]),g["class_name"],g["stream"],
            g["learners"],"%.2f" % g["mean"] if g["mean"] is not None else "—",
            "%.2f" % g["benchmark"] if g.get("benchmark") is not None else "—",
            "%+.2f" % g["gap"] if g.get("gap") is not None else "—",
            "%.2f" % g["highest"] if g["highest"] is not None else "—",
            "%.2f" % g["lowest"] if g["lowest"] is not None else "—",g["rank"],g["overall_rank"]] for g in groups]
    elif section == "stream":
        headers = ["Assessment","Class","Stream","Class teacher by cohort","Subject","Learners","Mean points","Class mean","Vs class mean","Highest","Lowest","Subject rank","Overall rank"]
        display_rows = [[g["assessment_type"],g["class_name"],g["stream"],
            " | ".join("%s: %s"%(year,_cbe_person_initials(name)) for year,name in sorted(g.get("class_teacher_by_year",{}).items())),
            short_subject(g["subject"]),g["learners"],
            "%.2f" % g["mean"] if g["mean"] is not None else "—",
            "%.2f" % g["benchmark"] if g.get("benchmark") is not None else "—",
            "%+.2f" % g["gap"] if g.get("gap") is not None else "—",
            "%.2f" % g["highest"] if g["highest"] is not None else "—",
            "%.2f" % g["lowest"] if g["lowest"] is not None else "—",g["rank"],g["overall_rank"]] for g in groups]
    else:
        headers = ["Assessment type","Year","Examination","Subject","Learners","Entries","Mean points","Previous mean","Change","Highest","Lowest","Subject rank","Overall rank"]
        display_rows = [[g["assessment_type"],g["year"],g["exam_name"],short_subject(g["subject"]),g["learners"],g["entries"],
            "%.2f" % g["mean"] if g["mean"] is not None else "—",
            "%.2f" % g["previous_mean"] if g.get("previous_mean") is not None else "—",
            "%+.2f" % g["gap"] if g.get("gap") is not None else "—",
            "%.2f" % g["highest"] if g["highest"] is not None else "—",
            "%.2f" % g["lowest"] if g["lowest"] is not None else "—",g["rank"],g["overall_rank"]] for g in groups]
    candidate_summaries=_cbe_candidate_summaries(rows)
    gender_groups={}
    for candidate in candidate_summaries:
        gender= candidate["gender"].strip().title() or "Not specified"
        gender_groups.setdefault((candidate["assessment_type"],gender),[]).append(candidate["mean"])
    gender_rows=[]
    for (assessment,gender),values in sorted(gender_groups.items()):
        clean=[value for value in values if value is not None]
        gender_rows.append([assessment,gender,len(values),"%.2f"%(sum(clean)/len(clean)) if clean else "—"])
    trend_groups={}
    for candidate in candidate_summaries:
        key=(candidate["assessment_type"],candidate["year"],candidate["exam_name"])
        trend_groups.setdefault(key,[]).append(candidate["mean"])
    trend_rows=[]
    for (assessment,year,exam),values in sorted(trend_groups.items()):
        clean=[value for value in values if value is not None]
        trend_rows.append([assessment,year,exam,len(values),"%.2f"%(sum(clean)/len(clean)) if clean else "—"])
    top_candidates=[]
    seen_assessments=set()
    for candidate in candidate_summaries:
        assessment_key=(candidate["assessment_type"],candidate["year"],candidate["exam_name"])
        if assessment_key not in seen_assessments and candidate["rank"]<=10:
            top_candidates.append(candidate)
            # Up to ten leading candidates for each assessment, retained in rank order.
        elif candidate["rank"]<=10:
            top_candidates.append(candidate)
        if candidate["rank"]>10:
            seen_assessments.add(assessment_key)
    top_rows=[[c["assessment_type"],c["year"],c["exam_name"],c["rank"],c["candidate_no"],_cbe_person_initials(c["candidate_name"]),
               c["class_name"],c["stream"],c["subjects"],"%.2f"%c["mean"] if c["mean"] is not None else "—"] for c in top_candidates]
    total_candidates = len({(r.get("assessment_type"),r.get("exam_year"),r.get("exam_name"),r.get("candidate_no")) for r in rows})
    selected_types={str(r.get("assessment_type") or "") for r in rows}
    candidate_means={}
    if len(selected_types)==1:
        for r in rows:
            candidate_key=(str(r.get("exam_year") or ""),str(r.get("exam_name") or ""),str(r.get("candidate_no") or r.get("candidate_name") or ""))
            try: candidate_means.setdefault(candidate_key,[]).append(float(r.get("points")))
            except (TypeError,ValueError): pass
    mean_value=(sum(sum(values)/len(values) for values in candidate_means.values())/len(candidate_means)) if candidate_means else None
    mean_label=("%.2f"%mean_value) if mean_value is not None else "—"
    grade_totals = {}
    for r in rows:
        grade_key=(str(r.get("assessment_type") or ""),str(r.get("official_grade") or "—"))
        grade_totals[grade_key] = grade_totals.get(grade_key,0)+1
    grade_summary = " · ".join("%s %s: %s" % (escape(k[0]),escape(k[1]),v) for k,v in sorted(grade_totals.items())) or "No grade entries"
    grade_columns = []
    for assessment in sorted({str(r.get("assessment_type") or "") for r in rows}):
        for grade in grades_by_type.get(assessment, []):
            pair=(assessment,grade)
            if pair not in grade_columns:
                grade_columns.append(pair)
    for row in rows:
        pair=(str(row.get("assessment_type") or ""),str(row.get("official_grade") or "—"))
        if pair not in grade_columns:
            grade_columns.append(pair)
    distribution_headers = (["Assessment","Subject"] if section == "school" else
        ["Assessment","Teacher","Subject","Class","Stream"] if section == "teacher" else
        ["Assessment","Class","Stream","Subject"] if section == "stream" else
        ["Assessment","Year","Examination","Subject"])
    distribution_headers += [str(grade) for _atype,grade in grade_columns] + ["Total"]
    distribution_rows = []
    for g in groups:
        if section == "school": identity=[g["assessment_type"],short_subject(g["subject"])]
        elif section == "teacher": identity=[g["assessment_type"],short_teacher(g["teacher"]),short_subject(g["subject"]),g["class_name"],g["stream"]]
        elif section == "stream": identity=[g["assessment_type"],g["class_name"],g["stream"],short_subject(g["subject"])]
        else: identity=[g["assessment_type"],g["year"],g["exam_name"],short_subject(g["subject"])]
        distribution_rows.append(identity+[g["grade_counts"].get(grade,0) if g["assessment_type"]==atype else 0 for atype,grade in grade_columns]+[g["entries"]])
    distribution_table = _cbe_analysis_html_table(distribution_headers,distribution_rows,
        "No grade distribution is available for the selected filters.",compact=True)
    chart_items = sorted(groups,key=lambda x:x["mean"] if x["mean"] is not None else -1,reverse=True)[:12]
    chart_max_by_type={}
    for group in chart_items:
        atype=group["assessment_type"]
        chart_max_by_type[atype]=max(chart_max_by_type.get(atype,0),group["mean"] or 0)
    chart_max=max(chart_max_by_type.values() or [1])
    bar_parts = []
    for g in chart_items:
        if section == "teacher":
            label = "%s · %s · %s" % (short_teacher(g.get("teacher","")),short_subject(g.get("subject","")),g.get("class_name",""))
        elif section == "stream":
            label = "%s · %s · %s" % (g.get("class_name",""),g.get("stream",""),short_subject(g.get("subject","")))
        elif section == "comparative":
            label = "%s · %s · %s" % (g.get("year",""),g.get("exam_name",""),short_subject(g.get("subject","")))
        else:
            label = "%s · %s" % (g.get("assessment_type",""),short_subject(g.get("subject","")))
        bar_parts.append("<div class='bar-row'><span>%s</span><div><i style='width:%.1f%%'></i></div><b>%.2f pts</b></div>" % (
            escape(label)[:90],max(0,min(100,(g["mean"] or 0)*100/(chart_max_by_type.get(g["assessment_type"]) or chart_max or 1))),g["mean"] or 0))
    bars = "".join(bar_parts)
    # Home-level navigation is already provided by the shared header. Keep
    # Stream, Whole School and Teacher as focused workspaces without duplicate
    # KPI tiles or secondary candidate/gender/trend panels.
    assessment_sittings = {(str(r.get("assessment_type") or ""), str(r.get("exam_year") or ""), str(r.get("exam_name") or "")) for r in rows}
    focused_sections = ("stream", "school", "teacher")
    summary_tiles = "" if section in focused_sections else """<section class='tiles'><div class='tile'><h3>%s</h3><p>Distinct candidates in this selection</p></div>
    <div class='tile'><h3>%s</h3><p>Mean points within the selected assessment scale</p></div>
    <div class='tile'><h3>%s</h3><p>Subject / analysis groups</p></div><div class='tile'><h3>%s</h3><p>Examination sittings compared</p></div></section>""" % (
        total_candidates,mean_label,len(groups),len(assessment_sittings))
    candidate_panel = "" if section in focused_sections else "<section class='panel'><h2>Candidate Performance and Ranking</h2>%s</section>" % _cbe_analysis_html_table(
        ["Assessment","Year","Examination","Rank","Candidate No.","Learner","Class","Stream","Subjects","Mean points"],top_rows)
    gender_panel = "" if section in focused_sections else "<section class='panel'><h2>Gender Performance Summary</h2>%s</section>" % _cbe_analysis_html_table(
        ["Assessment","Gender","Candidates","Mean points"],gender_rows)
    trend_panel = "" if section in focused_sections else "<section class='panel'><h2>Assessment Performance Trend</h2>%s</section>" % _cbe_analysis_html_table(
        ["Assessment","Year","Examination","Candidates","Mean points"],trend_rows)
    if section == "comparative":
        body = """<div class='comparative-workspace'>
        <section class='hero comparative-hero'><div class='crumb' style='color:#dcefe2'>EXTERNAL EXAMINATION INTELLIGENCE · PERFORMANCE OVER TIME</div><h1>Comparative External Analysis</h1>
        <p>Compare learner achievement across assessment years and examinations, track subject-level movement, and review grade distributions in one focused workspace.</p></section>
        <div class='actions comparative-actions'>%s%s</div>
        %s
        <section class='panel comparative-panel comparative-overview'><div class='comparative-heading'><div><span class='comparative-kicker'>PERFORMANCE MOVEMENT</span><h2>Assessment performance overview</h2><p>Mean points across the selected examinations and subjects.</p></div></div><div class='bars'>%s</div></section>
        <section class='panel comparative-panel'><div class='comparative-heading'><div><span class='comparative-kicker'>SUBJECT COMPARISON</span><h2>Comparative results register</h2><p>Previous mean and change show movement against the preceding examination in sequence.</p></div></div>%s</section>
        %s%s%s
        <section class='panel comparative-panel'><div class='comparative-heading'><div><span class='comparative-kicker'>GRADE PROFILE</span><h2>Grade distribution by subject and examination</h2><p>Achievement grades across the selected assessment periods.</p></div></div>%s</section>
        <style>
        .comparative-workspace{display:grid;gap:17px;width:100%%;max-width:100%%;min-width:0}.comparative-workspace>*{min-width:0;max-width:100%%}.comparative-workspace .cbe-compact-table{width:100%%;max-width:100%%;min-width:0;overflow-x:auto;overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain;touch-action:pan-x pan-y}.comparative-workspace .cbe-compact-table table{width:max-content;min-width:820px;max-width:none}.comparative-workspace .comparative-panel{min-width:0;overflow:hidden}
        .comparative-hero{padding:27px 30px;border-radius:19px;background:linear-gradient(120deg,#123f2c 0%%,#17623d 58%%,#258052 100%%);box-shadow:0 12px 30px #123f2c18}
        .comparative-hero h1{font-size:clamp(25px,3vw,35px);letter-spacing:-.7px;margin:12px 0 7px}
        .comparative-hero p{max-width:760px;font-size:13px;line-height:1.65;color:#e0efe4}
        .comparative-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap;padding:12px 14px;background:#fff;border:1px solid #e1ebe3;border-radius:13px}
        .comparative-actions .btn{min-height:37px;display:inline-flex;align-items:center;justify-content:center}
        .comparative-panel{margin:0;padding:18px;border:1px solid #e1eae3;border-radius:15px;box-shadow:0 5px 18px #173a2506;background:#fff}
        .comparative-heading{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:13px}
        .comparative-heading h2{margin:4px 0;color:#214a31;font-size:17px;letter-spacing:-.2px}
        .comparative-heading p{margin:0;color:#78867d;font-size:11px}
        .comparative-kicker{font-size:9px;font-weight:900;letter-spacing:1px;color:#398052}
        .comparative-workspace .tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:0}
        .comparative-workspace .tile{padding:15px;border:1px solid #e3ece5;border-radius:12px;background:linear-gradient(145deg,#fff,#f7fbf8)}
        .comparative-workspace .tile h3{margin:0 0 5px;color:#194d31;font-size:23px;font-weight:900}
        .comparative-workspace .tile p{margin:0;color:#7a887e;font-size:10px;line-height:1.4}
        .comparative-workspace .bars{display:grid;gap:10px}
        .comparative-workspace .bar-row{display:grid;grid-template-columns:minmax(130px,220px) minmax(70px,1fr) 75px;gap:11px;align-items:center;font-size:11px}
        .comparative-workspace .bar-row>div{height:11px;border-radius:20px;background:#edf3ee;overflow:hidden}
        .comparative-workspace .bar-row i{display:block;height:100%%;background:linear-gradient(90deg,#267647,#86b992);border-radius:20px}
        .comparative-workspace .bar-row b{text-align:right;color:#245c39;font-variant-numeric:tabular-nums}
        .comparative-workspace .cbe-compact-table{max-height:480px;overflow:auto;border:1px solid #e7eee8;border-radius:10px}
        .comparative-workspace .cbe-compact-table table{min-width:820px;table-layout:fixed;margin:0}
        .comparative-workspace .cbe-compact-table th,.comparative-workspace .cbe-compact-table td{padding:8px 9px;font-size:10px;line-height:1.35}
        .comparative-workspace .cbe-compact-table thead th{position:sticky;top:0;z-index:2}
        .comparative-workspace .cbe-compact-table tbody tr:nth-child(even) td{background:#f7faf8}
        .comparative-workspace .cbe-compact-table tbody tr:hover td{background:#edf6ef}
        @media(max-width:760px){.wrap{width:100%%;max-width:100%%;min-width:0;padding:12px}.comparative-workspace{width:100%%;min-width:0}.comparative-hero{padding:21px 18px}.comparative-actions{justify-content:stretch}.comparative-actions .btn{flex:1 1 42%%;font-size:11px;padding:8px}.comparative-workspace .tiles{grid-template-columns:repeat(2,minmax(0,1fr))}.comparative-panel{padding:12px}.comparative-heading h2{font-size:15px}.comparative-workspace .bar-row{grid-template-columns:minmax(90px,125px) 1fr 55px;gap:7px;font-size:10px}.comparative-workspace .bar-row b{font-size:10px}.comparative-workspace .cbe-compact-table{max-height:390px}.comparative-workspace .cbe-compact-table table{min-width:760px}}
        </style></div>""" % (filter_dialog,export_links,summary_tiles,bars,
            _cbe_analysis_html_table(headers,display_rows,compact=True),candidate_panel,gender_panel,trend_panel,
            distribution_table)
    else:
        body = """<section class='hero'><div class='crumb' style='color:#dcefe2'>EXTERNAL EXAMINATION INTELLIGENCE</div><h1>%s</h1>
        <p>Independent points-and-grade analysis for KJSEA and KSSEA. Internal marks and report-card calculations are not used.</p></section>
        <div class='actions'>%s%s%s</div>
        %s
        <section class='panel'><h2>Performance overview</h2><div class='bars'>%s</div></section>
        <section class='panel'><h2>%s register</h2>%s</section>
        %s%s%s
        <section class='panel'><h2>Grade Distribution Analysis per Subject and Assigned Group</h2>%s</section>
        <style>.bars{display:grid;gap:9px}.bar-row{display:grid;grid-template-columns:minmax(100px,190px) 1fr 80px;gap:10px;align-items:center;font-size:11px}.bar-row>div{height:12px;border-radius:20px;background:#edf3ee;overflow:hidden}.bar-row i{display:block;height:100%%;background:linear-gradient(90deg,#267647,#86b992);border-radius:20px}.bar-row b{text-align:right;color:#245c39}.tile h3{font-size:21px}.btn.dark{background:#176b3a}
        .actions{align-items:center}.actions .btn{min-height:38px}.panel{margin:10px 0;padding:13px}.panel h2{margin-bottom:9px;font-size:15px}
        .cbe-compact-table{max-height:470px;overflow:auto}.cbe-compact-table table{min-width:760px;table-layout:fixed}.cbe-compact-table th,.cbe-compact-table td{padding:6px 7px;font-size:10px;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.cbe-compact-table thead th{position:sticky;top:0;z-index:2}.cbe-compact-table tbody tr:nth-child(even) td{background:#f8fbf8}
        .bars{gap:7px}.bar-row{grid-template-columns:minmax(100px,170px) 1fr 66px;gap:7px}.bar-row>span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.bar-row>div{height:9px}
        @media(max-width:700px){.bar-row{grid-template-columns:minmax(80px,112px) 1fr 56px;font-size:10px}.bar-row b{font-size:10px}.actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}.actions .btn{font-size:11px;padding:8px}.panel{padding:10px}.cbe-compact-table{max-height:390px}.cbe-compact-table table{min-width:700px}.hero{padding:16px 18px}.hero p{font-size:12px}}</style>
        """ % (title,nav,filter_dialog,export_links,summary_tiles,bars,title,
               _cbe_analysis_html_table(headers,display_rows,compact=True),candidate_panel,gender_panel,trend_panel,
               distribution_table)
    return _cbe_page(request, title, body, hide_dashboard_link=(section == "comparative"))


@router.get("/app/academics/external-analysis/cbe/analysis/{section}")
def cbe_analysis_page(request: Request, section: str):
    return _cbe_analysis_page(request,section)


@router.get("/app/academics/external-analysis/cbe/analysis/{section}/csv")
def cbe_analysis_csv(request: Request, section: str):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if section not in ("school","teacher","stream","comparative"):
        return HTMLResponse("External analysis section not found.",404)
    import csv
    from io import StringIO
    _db,_,_,_ = _cbe_helpers()
    con=_db()
    try:
        cur=con.cursor()
        _cbe_schema(cur)
        _all,rows,_filters=_cbe_filtered_rows(cur,sid,request)
    finally:
        con.close()
    groups=_cbe_analysis_groups(rows,section,_cbe_benchmark_scope(_all,_filters))
    output=StringIO()
    writer=csv.writer(output)
    if section=="school": writer.writerow(["Assessment","Subject","Learners assessed","Entries","Mean points","Highest","Lowest","Rank"])
    elif section=="teacher": writer.writerow(["Assessment","Teacher","Subject","Class","Stream","Learners","Mean points","School mean","Vs school mean","Highest","Lowest","Subject rank","Overall rank"])
    elif section=="stream": writer.writerow(["Assessment","Class","Stream","Class teacher by cohort","Subject","Learners","Mean points","Class mean","Vs class mean","Highest","Lowest","Subject rank","Overall rank"])
    else: writer.writerow(["Assessment type","Year","Examination","Subject","Learners","Entries","Mean points","Previous mean","Change","Highest","Lowest","Subject rank","Overall rank"])
    for g in groups:
        if section=="school": row=[g["assessment_type"],g["subject"],g["learners"],g["entries"],g["mean"],g["highest"],g["lowest"],g["rank"]]
        elif section=="teacher": row=[g["assessment_type"],g["teacher"],g["subject"],g["class_name"],g["stream"],g["learners"],g["mean"],g.get("benchmark"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]]
        elif section=="stream": row=[g["assessment_type"],g["class_name"],g["stream"]," | ".join("%s: %s"%(year,name) for year,name in sorted(g.get("class_teacher_by_year",{}).items())),g["subject"],g["learners"],g["mean"],g.get("benchmark"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]]
        else: row=[g["assessment_type"],g["year"],g["exam_name"],g["subject"],g["learners"],g["entries"],g["mean"],g.get("previous_mean"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]]
        writer.writerow(row)
    from fastapi.responses import Response
    return Response(content="\ufeff"+output.getvalue(),media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":'attachment; filename="Mabale_ICT_External_%s_Analysis.csv"'%section.title()})


@router.get("/app/academics/external-analysis/cbe/analysis/{section}/pdf")
def cbe_analysis_pdf(request: Request, section: str):
    sid, denied = _cbe_guard(request)
    if denied:
        return denied
    if section not in ("school","teacher","stream","comparative"):
        return HTMLResponse("External analysis section not found.",404)
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4,landscape
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,PageBreak,KeepInFrame
    from reportlab.graphics.shapes import Drawing,Rect,String,Line,Circle
    _db,_,_,_=_cbe_helpers()
    con=_db()
    try:
        cur=con.cursor()
        _cbe_schema(cur)
        all_rows,rows,filters=_cbe_filtered_rows(cur,sid,request)
        school=cur.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone()
        grade_config_rows=cur.execute("""SELECT assessment_type,points,grade
            FROM cbe_grade_points_config
            WHERE school_id=? AND active=1
            ORDER BY assessment_type,sort_order,points DESC""",(sid,)).fetchall()
        export_subject_initials=_cbe_subject_initials(cur,sid,all_rows)
    finally:
        con.close()
    groups=_cbe_analysis_groups(rows,section,_cbe_benchmark_scope(all_rows,filters))
    export_subject_labels={str(item.get("subject_name") or ""):export_subject_initials.get(str(item.get("subject_id") or ""),str(item.get("subject_name") or "—")) for item in all_rows}
    def short_export_subject(value):
        return export_subject_labels.get(str(value or ""),str(value or "—"))
    historical_class_teachers={}
    current_class_teachers={}
    selected_years=sorted({int(str(item.get("exam_year") or "")) for item in rows if str(item.get("exam_year") or "").isdigit()})
    latest_selected_year=max(selected_years) if selected_years else None
    latest_school_exam_year=0
    if section=="stream":
        teacher_con=_db()
        try:
            teacher_cur=teacher_con.cursor()
            try:
                teacher_cur.execute("SAVEPOINT cbe_latest_school_exam_year")
                latest_row=teacher_cur.execute("SELECT MAX(CAST(year AS INTEGER)) AS latest_year FROM exams WHERE school_id=?",(sid,)).fetchone()
                teacher_cur.execute("RELEASE SAVEPOINT cbe_latest_school_exam_year")
                latest_school_exam_year=int(latest_row["latest_year"] or 0) if latest_row and latest_row["latest_year"] else 0
            except Exception:
                try:
                    teacher_cur.execute("ROLLBACK TO SAVEPOINT cbe_latest_school_exam_year")
                    teacher_cur.execute("RELEASE SAVEPOINT cbe_latest_school_exam_year")
                except Exception:
                    pass
            try:
                teacher_cur.execute("SAVEPOINT cbe_current_class_teacher")
                current_rows=teacher_cur.execute("""SELECT a.class_id,a.teacher_id,t.name AS teacher_name
                    FROM class_teacher_assignments a LEFT JOIN teachers t
                      ON t.id=a.teacher_id AND t.school_id=a.school_id
                    WHERE a.school_id=? ORDER BY a.id DESC""",(sid,)).fetchall()
                teacher_cur.execute("RELEASE SAVEPOINT cbe_current_class_teacher")
                for item in current_rows:
                    current_class_teachers.setdefault(int(item["class_id"]),str(item["teacher_name"] or "Not assigned"))
            except Exception as current_exc:
                try:
                    teacher_cur.execute("ROLLBACK TO SAVEPOINT cbe_current_class_teacher")
                    teacher_cur.execute("RELEASE SAVEPOINT cbe_current_class_teacher")
                except Exception:
                    pass
                print("MABALE_ICT CBE CURRENT CLASS TEACHER WARNING:",repr(current_exc),flush=True)
        finally:
            teacher_con.close()
    if section=="teacher" and not filters["teacher_id"]:
        packets=[]
        seen=set()
        for g in groups:
            teacher_key=(g["teacher_id"],g["teacher"])
            if teacher_key not in seen:
                seen.add(teacher_key);packets.append(teacher_key)
        # The report is a multi-sheet packet: one independently headed sheet per teacher.
    elif section=="stream" and not (filters["class_id"] and filters["stream"]):
        packets=[]
        seen=set()
        for g in groups:
            stream_key=(g["class_id"],g["class_name"],g["stream"])
            if stream_key not in seen:
                seen.add(stream_key);packets.append(stream_key)
    else:
        packets=[]
    buffer=BytesIO()
    doc=SimpleDocTemplate(buffer,pagesize=landscape(A4),rightMargin=(11 if section in ("teacher","stream") else 8)*mm,leftMargin=(11 if section in ("teacher","stream") else 8)*mm,topMargin=(6 if section in ("teacher","stream") else 8)*mm,bottomMargin=(16 if section in ("teacher","stream") else 11)*mm)
    styles=getSampleStyleSheet()
    styles.add(ParagraphStyle(name="CBEHead",parent=styles["Title"],fontSize=16,leading=19,alignment=1,textColor=colors.HexColor("#205a36"),spaceAfter=2))
    styles.add(ParagraphStyle(name="CBESub",parent=styles["Normal"],fontSize=8,leading=10,alignment=1,textColor=colors.HexColor("#526b59")))
    styles.add(ParagraphStyle(name="CBESection",parent=styles["Heading2"],fontSize=10,leading=12,textColor=colors.HexColor("#205a36"),spaceBefore=6,spaceAfter=4))
    styles.add(ParagraphStyle(name="CBECell",parent=styles["BodyText"],fontSize=6,leading=7,spaceAfter=0,wordWrap="CJK"))
    styles.add(ParagraphStyle(name="CBECellHead",parent=styles["BodyText"],fontName="Helvetica-Bold",fontSize=6.2,leading=7,spaceAfter=0,wordWrap="CJK"))
    story=[]
    # Teacher and stream exports deliberately mirror the internal examination
    # workspace sheet: identical landscape page geometry, header hierarchy,
    # KPI strip, grade-distribution register, paired charts and one-page fit.
    styles.add(ParagraphStyle(name="CBEExportSchool",parent=styles["Title"],alignment=1,
        fontSize=17,leading=20,textColor=colors.HexColor("#205a36"),spaceAfter=2))
    styles.add(ParagraphStyle(name="CBEExportSub",parent=styles["Normal"],alignment=1,
        fontSize=7.5,leading=9,textColor=colors.HexColor("#617468")))
    styles.add(ParagraphStyle(name="CBEExportExam",parent=styles["Normal"],alignment=1,
        fontName="Helvetica-Bold",fontSize=8.4,leading=10,textColor=colors.HexColor("#315342")))
    styles.add(ParagraphStyle(name="CBEExportPerson",parent=styles["Normal"],alignment=1,
        fontName="Helvetica-Bold",fontSize=15,leading=18,textColor=colors.HexColor("#205a36"),underline=1,spaceAfter=2))
    styles.add(ParagraphStyle(name="CBEExportTitle",parent=styles["Normal"],alignment=1,
        fontName="Helvetica-Bold",fontSize=11.5,leading=14,textColor=colors.HexColor("#205a36"),spaceAfter=2))
    styles.add(ParagraphStyle(name="CBEExportStream",parent=styles["Normal"],alignment=1,
        fontSize=8.2,leading=11,textColor=colors.HexColor("#315342"),spaceAfter=2))
    styles.add(ParagraphStyle(name="CBEExportSection",parent=styles["Heading2"],
        fontSize=10.5,leading=13,textColor=colors.HexColor("#205a36"),spaceBefore=7,spaceAfter=5))
    styles.add(ParagraphStyle(name="CBEExportCell",parent=styles["BodyText"],
        fontSize=6.3,leading=7.6,textColor=colors.HexColor("#28372d"),wordWrap="CJK"))
    styles.add(ParagraphStyle(name="CBEExportHead",parent=styles["BodyText"],fontName="Helvetica-Bold",
        fontSize=6.2,leading=7.4,textColor=colors.HexColor("#244631"),wordWrap="CJK"))
    styles.add(ParagraphStyle(name="CBEExportKPI",parent=styles["BodyText"],
        fontSize=6.3,leading=7.6,textColor=colors.HexColor("#28372d"),alignment=1))
    school_name=str(school["name"] or "Mabale_ICT") if school else "Mabale_ICT"
    school_contact_parts=[]
    if school:
        postal_address=str(school["postal_address"] or "").strip() if "postal_address" in school.keys() else ""
        postal_code=str(school["postal_code"] or "").strip() if "postal_code" in school.keys() else ""
        email=str(school["email"] or "").strip() if "email" in school.keys() else ""
        phone=str(school["phone"] or "").strip() if "phone" in school.keys() else ""
        if postal_address or postal_code:
            school_contact_parts.append("P.O. Box %s %s"%(postal_address,postal_code))
        if email: school_contact_parts.append(email)
        if phone: school_contact_parts.append(phone)
    school_contact_line="   ·   ".join(school_contact_parts)
    # Internal Stream Analysis uses clean white report tables with full borders.
    table_header_fill=colors.white if section=="stream" else colors.HexColor("#edf4ee")
    table_header_text=colors.black if section=="stream" else colors.HexColor("#254b35")
    def add_sheet(sheet_title,sheet_groups):
        sheet_story=[]
        if section in ("teacher","stream"):
            # Keep the external report's data source and calculations, while
            # using the same page structure and information hierarchy as the
            # internal teacher/stream export.
            sheet_rows=[item for group in sheet_groups for item in group["items"]]
            unique_candidates={
                (str(item.get("assessment_type") or ""),str(item.get("exam_year") or ""),
                 str(item.get("exam_name") or ""),
                 str(item.get("candidate_no") or item.get("candidate_name") or ""))
                for item in sheet_rows
            }
            unique_subjects={str(group.get("subject") or "") for group in sheet_groups}
            unique_groups={
                (str(group.get("class_id") or ""),str(group.get("class_name") or ""),
                 str(group.get("stream") or "No stream")) for group in sheet_groups
            }
            mean_values=[float(group["mean"]) for group in sheet_groups if group.get("mean") is not None]
            overall_mean=sum(mean_values)/len(mean_values) if mean_values else 0.0
            entry_count=sum(int(group.get("entries") or 0) for group in sheet_groups)
            exam_details=sorted({
                "%s ◆ %s ◆ %s"%(str(item.get("assessment_type") or ""),
                    str(item.get("exam_year") or ""),str(item.get("exam_name") or ""))
                for item in sheet_rows
            })
            exam_label="   ◆   ".join(exam_details) or "No examination selected"
            sheet_story.append(Paragraph(escape(school_name),styles["CBEExportSchool"]))
            if school_contact_line:
                sheet_story.append(Paragraph(escape(school_contact_line),styles["CBEExportSub"]))
            sheet_story.append(Spacer(1,2*mm))
            if section=="teacher":
                teacher_label=_cbe_person_initials(sheet_groups[0]["teacher"]) if sheet_groups else str(sheet_title)
                sheet_story.append(Paragraph("<u><b>Teacher:</b> "+escape(teacher_label)+"</u>",styles["CBEExportPerson"]))
                sheet_story.append(Paragraph("<b>EXAMINATIONS;</b> "+escape(exam_label),styles["CBEExportExam"]))
            else:
                class_label=(sheet_groups[0]["class_name"] if sheet_groups else str(sheet_title))
                stream_label=(sheet_groups[0]["stream"] if sheet_groups else "No stream")
                stream_heading=class_label+(
                    " "+stream_label if stream_label.casefold() not in ("no stream","none","unstreamed") else ""
                )
                sheet_story.append(Paragraph("<u><b>Stream:</b> "+escape(stream_heading)+"</u>",styles["CBEExportPerson"]))
                class_teacher_details=[]
                teacher_map=sheet_groups[0].get("class_teacher_by_year",{}) if sheet_groups else {}
                for selected_year in selected_years:
                    class_teacher=teacher_map.get(str(selected_year))
                    if class_teacher in (None,"","Not assigned","Not recorded"):
                        class_teacher=historical_class_teachers.get((int(sheet_groups[0]["class_id"] or 0),selected_year))
                    if not class_teacher and (not latest_school_exam_year or selected_year>=latest_school_exam_year):
                        class_teacher=current_class_teachers.get(int(sheet_groups[0]["class_id"] or 0),"Not assigned")
                    class_teacher_details.append("%s: %s"%(selected_year,_cbe_person_initials(class_teacher or "Not assigned")))
                teacher_line="   ◆   ".join(class_teacher_details) or "Not assigned"
                sheet_story.append(Paragraph(
                    "<b>Examination:</b> "+escape(exam_label)+"  ◆  <b>Class Teacher:</b> "+escape(teacher_line),
                    styles["CBEExportStream"]
                ))
            sheet_story.append(Spacer(1,3*mm))
            kpi_labels=["Learners assessed","Subjects analysed","Analysis groups","Mean group performance","Recorded results"]
            kpi_values=[str(len(unique_candidates)),str(len(unique_subjects)),str(len(unique_groups)),
                "%.2f"%overall_mean,str(entry_count)]
            kpi_widths=[doc.width/5]*5
            kpi_widths[-1]+=doc.width-sum(kpi_widths)
            kpi=Table([
                [Paragraph("<b>%s</b>"%escape(label),styles["CBEExportKPI"]) for label in kpi_labels],
                [Paragraph("<b>%s</b>"%escape(value),styles["CBEExportKPI"]) for value in kpi_values]
            ],colWidths=kpi_widths,hAlign="LEFT")
            kpi.setStyle(TableStyle([
                ("BACKGROUND",(0,0),(-1,-1),colors.HexColor("#f1f7f2")),
                ("BOX",(0,0),(-1,-1),.5,colors.HexColor("#d4e5d8")),
                ("INNERGRID",(0,0),(-1,-1),.35,colors.HexColor("#dce8df")),
                ("ALIGN",(0,0),(-1,-1),"CENTER"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("TOPPADDING",(0,0),(-1,-1),7),("BOTTOMPADDING",(0,0),(-1,-1),7)
            ]))
            sheet_story.append(kpi)
            sheet_story.append(Spacer(1,3*mm))

            grade_pairs=[]
            if section in ("teacher","stream"):
                # The main performance table must use the same complete configured
                # grade bands as the MarkSheet distribution, not only observed grades.
                configured_grades_by_type={}
                for item in grade_config_rows:
                    assessment=str(item["assessment_type"] or "")
                    grade=str(item["grade"] or "").strip()
                    if grade and grade not in configured_grades_by_type.setdefault(assessment,[]):
                        configured_grades_by_type[assessment].append(grade)
                for assessment in dict.fromkeys(str(group.get("assessment_type") or "") for group in sheet_groups):
                    configured=configured_grades_by_type.get(assessment,[])
                    if configured:
                        grade_pairs.extend((assessment,grade) for grade in configured)
                    else:
                        for group in sheet_groups:
                            if str(group.get("assessment_type") or "")==assessment:
                                for grade in group.get("grade_counts",{}):
                                    pair=(assessment,str(grade))
                                    if pair not in grade_pairs:
                                        grade_pairs.append(pair)
            else:
                for group in sheet_groups:
                    for grade in group.get("grade_counts",{}):
                        pair=(str(group.get("assessment_type") or ""),str(grade))
                        if pair not in grade_pairs:
                            grade_pairs.append(pair)
            def grade_count(group,grade):
                return int(group.get("grade_counts",{}).get(grade,0) or 0)
            configured_grades_by_type={}
            for item in grade_config_rows:
                assessment=str(item["assessment_type"] or "")
                grade=str(item["grade"] or "").strip()
                if grade:
                    configured_grades_by_type.setdefault(assessment,set()).add(grade)
            def grade_outcomes(group):
                counts=group.get("grade_counts",{})
                assessment=str(group.get("assessment_type") or "")
                configured=configured_grades_by_type.get(assessment,set())
                # External CBE grade schemes store points and grade labels only.
                # Apply the established CBE achievement bands to configured grades:
                # E/M = meeting expectations (pass); A/B/X = below expectations (fail).
                passed=failed=0
                for grade,count in counts.items():
                    if configured and grade not in configured:
                        continue
                    code=re.sub(r"[^A-Z0-9]","",str(grade).upper())
                    if code.startswith(("EE","ME")):
                        passed+=count
                    elif code.startswith(("AE","BE","A","B","X")):
                        failed+=count
                classified=passed+failed
                return (
                    "%.1f%%"%(passed*100/classified) if classified else "—",
                    "%.1f%%"%(failed*100/classified) if classified else "—"
                )
            grade_labels=[str(grade) for _atype,grade in grade_pairs]
            if section=="teacher":
                headers=["Class","Stream","Subject"]+grade_labels+[
                    "Pass Rate %","Fail Rate %","Entries","Mean points",
                    "School mean","Gap","Signal","Overall Rank","Highest","Lowest"
                ]
                values=[]
                for group in sheet_groups:
                    pass_rate,fail_rate=grade_outcomes(group)
                    gap=group.get("gap")
                    signal=("Above" if gap>0 else ("Below" if gap<0 else "At benchmark")) if gap is not None else "—"
                    values.append([
                        group.get("class_name","—"),group.get("stream","—"),short_export_subject(group.get("subject")),
                        *[grade_count(group,grade) if str(group.get("assessment_type") or "")==atype else 0
                          for atype,grade in grade_pairs],
                        pass_rate,fail_rate,group.get("entries",0),
                        "%.2f"%group["mean"] if group.get("mean") is not None else "—",
                        "%.2f"%group["benchmark"] if group.get("benchmark") is not None else "—",
                        "%+.2f"%gap if gap is not None else "—",signal,
                        group.get("overall_rank","—"),
                        "%.2f"%group["highest"] if group.get("highest") is not None else "—",
                        "%.2f"%group["lowest"] if group.get("lowest") is not None else "—"
                    ])
                fixed=[doc.width*.05,doc.width*.04,doc.width*.045]
                grade_w=doc.width*.295/max(1,len(grade_pairs))
                # Reallocate 2% of page width from each extreme-score column
                # to Mean points, keeping the overall table width unchanged.
                outcome_widths=[doc.width*.05,doc.width*.05,doc.width*.04,doc.width*.075]
                teacher_metrics=[doc.width*.06,doc.width*.055,doc.width*.07,doc.width*.09,doc.width*.04,doc.width*.04]
                widths=fixed+[grade_w for _ in grade_pairs]+outcome_widths+teacher_metrics
                table_title="TEACHER PERFORMANCE ANALYSIS"
            else:
                headers=["Subject"]+grade_labels+[
                    "Pass Rate %","Fail Rate %","Entries","Mean points",
                    "Class mean","Gap","Overall Rank","Highest","Lowest"
                ]
                values=[]
                for group in sheet_groups:
                    pass_rate,fail_rate=grade_outcomes(group)
                    gap=group.get("gap")
                    values.append([
                        short_export_subject(group.get("subject")),
                        *[grade_count(group,grade) if str(group.get("assessment_type") or "")==atype else 0
                          for atype,grade in grade_pairs],
                        pass_rate,fail_rate,group.get("entries",0),
                        "%.2f"%group["mean"] if group.get("mean") is not None else "—",
                        "%.2f"%group["benchmark"] if group.get("benchmark") is not None else "—",
                        "%+.2f"%gap if gap is not None else "—",group.get("overall_rank","—"),
                        "%.2f"%group["highest"] if group.get("highest") is not None else "—",
                        "%.2f"%group["lowest"] if group.get("lowest") is not None else "—"
                    ])
                fixed=[doc.width*.045]
                # Reallocate 2% of page width from each extreme-score column
                # to Mean points, keeping the overall table width unchanged.
                outcome_widths=[doc.width*.055,doc.width*.055,doc.width*.065,doc.width*.09]
                stream_metrics=[doc.width*.075,doc.width*.065,doc.width*.075,doc.width*.06,doc.width*.045]
                remaining=max(0.0,1.0-.045-sum(width/doc.width for width in outcome_widths+stream_metrics))
                grade_w=doc.width*remaining/max(1,len(grade_pairs))
                widths=fixed+[grade_w for _ in grade_pairs]+outcome_widths+stream_metrics
                table_title="STREAM PERFORMANCE ANALYSIS"
            total_width=sum(widths)
            widths=[width*doc.width/total_width for width in widths] if total_width else [doc.width/max(1,len(headers))]*len(headers)
            if widths:
                widths[-1]+=doc.width-sum(widths)
            table_data=[[Paragraph(escape(str(value)),styles["CBEExportHead"]) for value in headers]]
            for row in values:
                table_data.append([Paragraph(escape(str(value if value is not None else "—")),styles["CBEExportCell"]) for value in row])
            if not values:
                table_data.append([Paragraph("No recorded results match the selected filters.",styles["CBEExportCell"])]+[""]*(len(headers)-1))
            grade_table=Table(table_data,colWidths=widths,repeatRows=1,hAlign="LEFT",splitByRow=1)
            grade_table.setStyle(TableStyle([
                ("BACKGROUND",(0,0),(-1,0),colors.HexColor("#edf5ee")),
                ("GRID",(0,0),(-1,-1),.35,colors.HexColor("#d7e3d9")),
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("LEFTPADDING",(0,0),(-1,-1),4),("RIGHTPADDING",(0,0),(-1,-1),4),
                ("TOPPADDING",(0,0),(-1,-1),7 if section=="teacher" else 4),
                ("BOTTOMPADDING",(0,0),(-1,-1),7 if section=="teacher" else 4),
                ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fbf8")])
            ]))
            sheet_story.append(Paragraph(escape(table_title),styles["CBEExportSection"]))
            sheet_story.append(grade_table)
            sheet_story.append(Spacer(1,2*mm))

            grade_totals={pair:0 for pair in grade_pairs}
            for group in sheet_groups:
                for pair in grade_pairs:
                    if str(group.get("assessment_type") or "")==pair[0]:
                        grade_totals[pair]+=grade_count(group,pair[1])
            grade_chart_labels=[label for label in grade_labels]
            grade_chart_values=[grade_totals[pair] for pair in grade_pairs]
            candidate_summaries=_cbe_candidate_summaries(sheet_rows)
            trend_by_assessment={}
            for learner in candidate_summaries:
                key=(learner["assessment_type"],learner["year"],learner["exam_name"])
                trend_by_assessment.setdefault(key,[]).append(learner["mean"])
            exam_labels=[]
            exam_values=[]
            for key,score_values in sorted(trend_by_assessment.items(),key=lambda item:(item[0][1],item[0][0],item[0][2])):
                clean=[float(value) for value in score_values if value is not None]
                if clean:
                    exam_labels.append("%s %s"%(key[2],key[1]))
                    exam_values.append(sum(clean)/len(clean))
            def compact_chart(title,labels,values,kind="bar",height=150,maximum=None):
                width=doc.width/2-4
                drawing=Drawing(width,height)
                ink=colors.HexColor("#315342")
                grid=colors.HexColor("#e2ebe3")
                green=colors.HexColor("#32834e")
                drawing.add(String(7,height-12,str(title)[:64],fontName="Helvetica-Bold",fontSize=7.5,fillColor=ink))
                x0,y0,plot_w,plot_h=27,34,width-38,height-57
                ceiling=max(1.0,float(maximum if maximum is not None else (max(values or [1])*1.12)))
                step=max(1,int((ceiling+3.999999)//4))
                ceiling=float(step*4)
                for tick in range(5):
                    value=ceiling*tick/4
                    y=y0+plot_h*tick/4
                    drawing.add(Line(x0,y,x0+plot_w,y,strokeColor=grid,strokeWidth=.45))
                    drawing.add(String(1,y-2,"%.0f"%value,fontSize=5,fillColor=ink))
                clean=[(str(label),float(value)) for label,value in zip(labels or [],values or [])]
                def axis_parts(label):
                    tokens=[part for part in re.split(r"[\s·,/]+",str(label)) if part]
                    first=tokens[0][:7]+"…" if tokens and len(tokens[0])>8 else (tokens[0] if tokens else "")
                    second=" ".join(tokens[1:])
                    if len(second)>8: second=second[:7]+"…"
                    return first,second
                if kind=="line":
                    coords=[]
                    for index,(label,value) in enumerate(clean):
                        x=x0+plot_w*index/(len(clean)-1 if len(clean)>1 else 1)
                        y=y0+plot_h*max(0,min(ceiling,value))/ceiling
                        coords.append((x,y))
                        drawing.add(Circle(x,y,2.3,fillColor=green,strokeColor=green))
                        first,second=axis_parts(label)
                        drawing.add(String(x,13,first,fontSize=4.5,fillColor=ink,textAnchor="middle"))
                        if second: drawing.add(String(x,6,second,fontSize=4.5,fillColor=ink,textAnchor="middle"))
                    for index in range(1,len(coords)):
                        drawing.add(Line(coords[index-1][0],coords[index-1][1],coords[index][0],coords[index][1],strokeColor=green,strokeWidth=1.6))
                else:
                    slot=plot_w/max(1,len(clean))
                    bar_w=min(22,slot*.6)
                    for index,(label,value) in enumerate(clean):
                        x=x0+slot*index+(slot-bar_w)/2
                        bar_h=plot_h*max(0,min(ceiling,value))/ceiling
                        drawing.add(Rect(x,y0,bar_w,bar_h,fillColor=green,strokeColor=green))
                        drawing.add(String(x+bar_w/2,min(height-24,y0+bar_h+4),str(int(round(value))),
                            fontName="Helvetica-Bold",fontSize=6.4,fillColor=ink,textAnchor="middle"))
                        first,second=axis_parts(label)
                        drawing.add(String(x+bar_w/2,13,first,fontSize=4.5,fillColor=ink,textAnchor="middle"))
                        if second: drawing.add(String(x+bar_w/2,6,second,fontSize=4.5,fillColor=ink,textAnchor="middle"))
                return drawing
            chart_row=Table([[
                compact_chart("Grade entries across assessed subjects",grade_chart_labels,grade_chart_values,
                    "bar",150,max(10,max(grade_chart_values or [0]))*1.12),
                compact_chart("Examination performance trend",exam_labels,exam_values,"line",150)
            ]],colWidths=[doc.width/2,doc.width/2])
            chart_row.setStyle(TableStyle([
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("LEFTPADDING",(0,0),(-1,-1),2),
                ("RIGHTPADDING",(0,0),(-1,-1),2),("TOPPADDING",(0,0),(-1,-1),3),
                ("BOTTOMPADDING",(0,0),(-1,-1),3)
            ]))
            sheet_story.append(Paragraph("Visual performance dashboard",styles["CBEExportSection"]))
            sheet_story.append(chart_row)
            sheet_story.append(Spacer(1,2*mm))
            sheet_story.append(Paragraph(
                "Interpretation: means describe recorded learner outcomes within the selected external assessment scope. "
                "School and class benchmarks and overall ranks are calculated from the applicable external assessment groups. "
                "Grade bands use the official grades saved for each candidate result.",
                styles["CBEExportCell"]
            ))
            story.append(KeepInFrame(doc.width,doc.height,sheet_story,mode="shrink",hAlign="CENTER",vAlign="TOP"))
            return
        sheet_story.append(Paragraph(escape(school_name),styles["CBEHead"]))
        if section=="stream" and school_contact_line:
            sheet_story.append(Paragraph(escape(school_contact_line),styles["CBESub"]))
        sheet_story.append(Paragraph("EXTERNAL EXAMINATION ANALYSIS · %s"%escape(sheet_title.upper()),styles["CBESub"]))
        exam_summary=sorted({"%s ◇ %s ◇ %s"%(item["assessment_type"],item["exam_year"],item["exam_name"]) for g in sheet_groups for item in g["items"]})
        if section=="stream":
            sheet_story.append(Paragraph("<u>EXAMINATION DETAILS</u>",styles["CBESection"]))
        sheet_story.append(Paragraph(escape("   ◇   ".join(exam_summary)),styles["CBESub"]))
        sheet_story.append(Spacer(1,5))
        if section=="teacher" and sheet_groups:
            sheet_story.append(Paragraph("Teacher: "+escape(_cbe_person_initials(sheet_groups[0]["teacher"])),styles["CBESection"]))
        if section=="stream" and sheet_groups:
            sheet_story.append(Paragraph("Class / Stream: "+escape(sheet_groups[0]["class_name"]+" / "+sheet_groups[0]["stream"]),styles["CBESection"]))
            class_id=int(sheet_groups[0]["class_id"] or 0)
            class_teacher_details=[]
            saved_class_teacher_map=sheet_groups[0].get("class_teacher_by_year",{})
            for selected_year in selected_years:
                class_teacher=saved_class_teacher_map.get(str(selected_year))
                if class_teacher in (None,"","Not assigned","Not recorded"):
                    class_teacher=historical_class_teachers.get((class_id,selected_year))
                if not class_teacher and (not latest_school_exam_year or selected_year>=latest_school_exam_year):
                    class_teacher=current_class_teachers.get(class_id,"Not assigned")
                class_teacher_details.append("%s: %s"%(selected_year,_cbe_person_initials(class_teacher or "Not assigned")))
            if class_teacher_details:
                sheet_story.append(Paragraph("Class teacher by cohort: "+escape("   |   ".join(class_teacher_details)),styles["CBESub"]))
        if section=="school":
            headers=["Type","Subject","Learners","Entries","Mean","High","Low","Rank"]
            data=[[g["assessment_type"],short_export_subject(g["subject"]),g["learners"],g["entries"],g["mean"],g["highest"],g["lowest"],g["rank"]] for g in sheet_groups]
        elif section=="teacher":
            headers=["Subject","Class","Stream","Learners","Mean","School","Gap","High","Low","Subj. rank","Overall"]
            data=[[short_export_subject(g["subject"]),g["class_name"],g["stream"],g["learners"],g["mean"],g.get("benchmark"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]] for g in sheet_groups]
        elif section=="stream":
            headers=["Subject","Teacher by cohort","Learners","Mean","Class","Gap","High","Low","Subj. rank","Overall"]
            data=[[short_export_subject(g["subject"])," | ".join("%s: %s"%(year,_cbe_person_initials(name)) for year,name in sorted(g.get("class_teacher_by_year",{}).items())),g["learners"],g["mean"],g.get("benchmark"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]] for g in sheet_groups]
        else:
            headers=["Type","Year","Exam","Subject","Learners","Entries","Mean","Previous","Change","High","Low","Subj. rank","Overall"]
            data=[[g["assessment_type"],g["year"],g["exam_name"],short_export_subject(g["subject"]),g["learners"],g["entries"],g["mean"],g.get("previous_mean"),g.get("gap"),g["highest"],g["lowest"],g["rank"],g["overall_rank"]] for g in sheet_groups]
        section_heading={
            "school":"Whole-school external subject outcomes",
            "teacher":"Teacher-level subject outcomes and school benchmarks",
            "stream":"Stream-level subject outcomes and class benchmarks",
            "comparative":"Comparative external subject outcomes and trends",
        }[section]
        sheet_story.append(Paragraph("<u>%s</u>"%escape(section_heading),styles["CBESection"]))
        table_data=[[Paragraph(escape(str(h)),styles["CBECellHead"]) for h in headers]]
        for row in data:
            table_data.append([Paragraph(escape("—" if v is None else str(v)),styles["CBECell"]) for v in row])
        width_weights={
            "school":[1.0,0.9,0.65,0.6,0.65,0.55,0.55,0.55],
            "teacher":[0.9,0.75,0.65,0.55,0.6,0.65,0.5,0.55,0.5,0.6,0.6],
            "stream":[0.8,1.25,0.6,0.55,0.6,0.5,0.5,0.5,0.6,0.6],
            "comparative":[0.7,0.5,1.0,0.75,0.5,0.5,0.55,0.6,0.5,0.5,0.5,0.6,0.6],
        }.get(section,[1.0]*len(headers))
        weight_total=sum(width_weights)
        widths=[doc.width*weight/weight_total for weight in width_weights]
        table=Table(table_data,colWidths=widths,repeatRows=1,hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,0),table_header_fill),
            ("TEXTCOLOR",(0,0),(-1,0),table_header_text),
            ("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#9eafa2")),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
            ("LEFTPADDING",(0,0),(-1,-1),2.5),("RIGHTPADDING",(0,0),(-1,-1),2.5),
            ("TOPPADDING",(0,0),(-1,-1),2.5),("BOTTOMPADDING",(0,0),(-1,-1),2.5),
        ]))
        sheet_story.append(table)
        sheet_story.append(Spacer(1,5))
        chart_items=sorted(sheet_groups,key=lambda group:group["mean"] if group["mean"] is not None else -1,reverse=True)[:10]
        if chart_items:
            sheet_story.append(Paragraph("Visual Performance Dashboard · Mean Points",styles["CBESection"]))
            chart=Drawing(doc.width,76)
            maximum_by_type={}
            for group in chart_items:
                atype=group["assessment_type"]
                maximum_by_type[atype]=max(maximum_by_type.get(atype,0),float(group["mean"] or 0))
            label_width=min(90,doc.width*.24)
            plot_width=doc.width-label_width-42
            for chart_index,group in enumerate(chart_items):
                y=65-chart_index*7
                if section=="teacher": label="%s · %s"%( _cbe_person_initials(group["teacher"]),short_export_subject(group["subject"]))
                elif section=="stream": label="%s · %s"%(group["class_name"],short_export_subject(group["subject"]))
                elif section=="comparative": label="%s · %s"%(group["exam_name"],short_export_subject(group["subject"]))
                else: label="%s · %s"%(group["assessment_type"],short_export_subject(group["subject"]))
                chart.add(String(0,y,label[:26],fontName="Helvetica",fontSize=5.8,fillColor=colors.HexColor("#40594a")))
                bar_width=max(1,plot_width*float(group["mean"] or 0)/(maximum_by_type.get(group["assessment_type"]) or 1))
                chart.add(Rect(label_width,y-2,bar_width,4,fillColor=colors.HexColor("#398052"),strokeColor=None))
                chart.add(String(label_width+bar_width+4,y,str(round(float(group["mean"] or 0),2)),fontName="Helvetica",fontSize=5.8,fillColor=colors.HexColor("#40594a")))
            sheet_story.append(chart)
        sheet_story.append(Spacer(1,7))
        grade_columns=[]
        if section in ("teacher","stream"):
            # Use every active school-configured grade for each assessment type,
            # in the same descending-points order as the external MarkSheet grade
            # distribution analysis. A grade with no entries remains a zero column.
            configured_grades_by_type={}
            for item in grade_config_rows:
                assessment=str(item["assessment_type"] or "")
                grade=str(item["grade"] or "").strip()
                if grade and grade not in configured_grades_by_type.setdefault(assessment,[]):
                    configured_grades_by_type[assessment].append(grade)
            for assessment in dict.fromkeys(str(group.get("assessment_type") or "") for group in sheet_groups):
                configured=configured_grades_by_type.get(assessment,[])
                if configured:
                    grade_columns.extend((assessment,grade) for grade in configured)
                else:
                    # Preserve visibility for legacy assessment types without
                    # active configuration, while configured types remain exact.
                    for group in sheet_groups:
                        if str(group.get("assessment_type") or "")==assessment:
                            for grade in group.get("grade_counts",{}):
                                pair=(assessment,str(grade))
                                if pair not in grade_columns:
                                    grade_columns.append(pair)
        else:
            for group in sheet_groups:
                for grade in group["grade_counts"]:
                    pair=(group["assessment_type"],grade)
                    if pair not in grade_columns: grade_columns.append(pair)
        if grade_columns:
            sheet_story.append(Paragraph("Grade Distribution Analysis per Subject, Class and Stream",styles["CBESection"]))
            grade_headers=[str(grade) for _atype,grade in grade_columns]
            dist_data=[[Paragraph(escape(x),styles["CBECellHead"]) for x in (["Subject / Group"]+grade_headers+["Total"])]]
            for group in sheet_groups:
                subject_label=short_export_subject(group["subject"])
                if section=="school": descriptor=subject_label
                elif section=="teacher": descriptor=subject_label+" · "+group["class_name"]+" · "+group["stream"]
                elif section=="stream": descriptor=subject_label
                else: descriptor=group["year"]+" · "+group["exam_name"]+" · "+subject_label
                dist_data.append([Paragraph(escape(descriptor),styles["CBECell"])]+
                    [Paragraph(str(group["grade_counts"].get(grade,0) if group["assessment_type"]==atype else 0),styles["CBECell"]) for atype,grade in grade_columns]+
                    [Paragraph(str(group["entries"]),styles["CBECell"])])
            grade_col_width=min(14*mm,max(8*mm,(doc.width-58*mm)/max(1,len(grade_columns))))
            dist_widths=[48*mm]+[grade_col_width]*len(grade_columns)+[10*mm]
            dist_table=Table(dist_data,colWidths=dist_widths,repeatRows=1,hAlign="LEFT")
            dist_table.setStyle(TableStyle([
                ("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#9eafa2")),
                ("BACKGROUND",(0,0),(-1,0),table_header_fill),
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),
                ("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3),
            ]))
            sheet_story.append(dist_table)
        sheet_story.append(Spacer(1,7))
        grade_counts={}
        for g in sheet_groups:
            for grade,count in g["grade_counts"].items():
                grade_key=(g["assessment_type"],grade)
                grade_counts[grade_key]=grade_counts.get(grade_key,0)+count
        if grade_counts:
            sheet_story.append(Paragraph("Overall grade totals",styles["CBESection"]))
            grade_data=[[Paragraph("Assessment / Grade",styles["CBECellHead"]),Paragraph("Entries",styles["CBECellHead"])]]
            grade_data += [[Paragraph(escape(k[0]+" "+k[1]),styles["CBECell"]),Paragraph(str(v),styles["CBECell"])] for k,v in sorted(grade_counts.items())]
            gt=Table(grade_data,colWidths=[35*mm,25*mm])
            gt.setStyle(TableStyle([("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#9eafa2")),("BACKGROUND",(0,0),(-1,0),table_header_fill)]))
            sheet_story.append(gt)
        sheet_rows=[item for group in sheet_groups for item in group["items"]]
        learner_rankings=_cbe_candidate_summaries(sheet_rows)
        max_candidate_rank=5 if section in ("teacher","stream") else 10
        learner_rankings=[item for item in learner_rankings if item["rank"]<=max_candidate_rank]
        if section in ("teacher","stream"):
            learner_rankings=learner_rankings[:5]
        if learner_rankings:
            sheet_story.append(Spacer(1,6))
            sheet_story.append(Paragraph("Leading Learner Performance Register",styles["CBESection"]))
            learner_data=[[Paragraph(escape(x),styles["CBECellHead"]) for x in
                ["Assessment","Year","Rank","Candidate No.","Learner","Class / Stream","Subjects","Mean points"]]]
            for learner in learner_rankings:
                learner_data.append([Paragraph(escape(str(value)),styles["CBECell"]) for value in [
                    learner["assessment_type"],learner["year"],learner["rank"],learner["candidate_no"],
                    _cbe_person_initials(learner["candidate_name"]),learner["class_name"]+" / "+learner["stream"],
                    learner["subjects"],"%.2f"%learner["mean"] if learner["mean"] is not None else "—"
                ]])
            learner_table=Table(learner_data,colWidths=[18*mm,12*mm,10*mm,23*mm,32*mm,42*mm,12*mm,17*mm],repeatRows=1)
            learner_table.setStyle(TableStyle([
                ("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#9eafa2")),
                ("BACKGROUND",(0,0),(-1,0),table_header_fill),
                ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
                ("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),
                ("TOPPADDING",(0,0),(-1,-1),3),("BOTTOMPADDING",(0,0),(-1,-1),3),
            ]))
            sheet_story.append(learner_table)
        gender_summary={}
        for learner in _cbe_candidate_summaries(sheet_rows):
            key=(learner["assessment_type"],learner["gender"])
            gender_summary.setdefault(key,[]).append(learner["mean"])
        if gender_summary:
            sheet_story.append(Spacer(1,5))
            sheet_story.append(Paragraph("Gender Performance Summary",styles["CBESection"]))
            gender_data=[[Paragraph("Assessment",styles["CBECellHead"]),Paragraph("Gender",styles["CBECellHead"]),
                          Paragraph("Candidates",styles["CBECellHead"]),Paragraph("Mean points",styles["CBECellHead"])]]
            for (atype,gender),values in sorted(gender_summary.items()):
                clean=[value for value in values if value is not None]
                gender_data.append([Paragraph(escape(atype),styles["CBECell"]),Paragraph(escape(gender),styles["CBECell"]),
                    Paragraph(str(len(values)),styles["CBECell"]),
                    Paragraph("%.2f"%(sum(clean)/len(clean)) if clean else "—",styles["CBECell"])])
            gender_table=Table(gender_data,colWidths=[25*mm,22*mm,22*mm,25*mm],repeatRows=1)
            gender_table.setStyle(TableStyle([("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#9eafa2")),
                ("BACKGROUND",(0,0),(-1,0),table_header_fill)]))
            sheet_story.append(gender_table)
        if section == "school":
            sheet_story.append(Spacer(1,8))
            sheet_story.append(Paragraph("Declaration and Approvals",styles["CBESection"]))
            sheet_story.append(Paragraph(
                "This external examination analysis has been compiled from the learner results saved in the Mabale_ICT External Examination workspace. "
                "The points and achievement grades shown are retained as recorded for the selected assessment scope.",
                styles["CBECell"]
            ))
            approval_data=[
                [Paragraph("<b>Prepared by</b><br/><br/>Name: __________________________<br/>Signature: ______________________<br/>Date: __________________________",styles["CBECell"]),
                 Paragraph("<b>Verified by</b><br/><br/>Name: __________________________<br/>Signature: ______________________<br/>Date: __________________________",styles["CBECell"]),
                 Paragraph("<b>Approved by</b><br/><br/>Name: __________________________<br/>Signature: ______________________<br/>Date: __________________________",styles["CBECell"])]
            ]
            approval_table=Table(approval_data,colWidths=[doc.width/3]*3,rowHeights=[32*mm])
            approval_table.setStyle(TableStyle([
                ("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#9eafa2")),
                ("VALIGN",(0,0),(-1,-1),"TOP"),
                ("LEFTPADDING",(0,0),(-1,-1),7),("RIGHTPADDING",(0,0),(-1,-1),7),
                ("TOPPADDING",(0,0),(-1,-1),7),("BOTTOMPADDING",(0,0),(-1,-1),7),
            ]))
            sheet_story.append(approval_table)
        if section in ("teacher","stream"):
            story.append(KeepInFrame(doc.width,doc.height,sheet_story,mode="shrink",hAlign="CENTER",vAlign="TOP"))
        else:
            story.extend(sheet_story)
    if packets:
        for index,packet in enumerate(packets):
            if index: story.append(PageBreak())
            if section=="teacher":
                sheet_groups=[g for g in groups if (g["teacher_id"],g["teacher"])==packet]
                add_sheet(packet[1],sheet_groups)
            else:
                sheet_groups=[g for g in groups if (g["class_id"],g["class_name"],g["stream"])==packet]
                add_sheet(packet[1]+" "+packet[2],sheet_groups)
    else:
        add_sheet({"school":"Whole School","teacher":"Teacher Analysis","stream":"Stream Analysis","comparative":"Comparative Analysis"}[section],groups)
    school_logo_data = str(school["logo_data"] or "") if school and "logo_data" in school.keys() else ""
    def footer(canvas,document):
        canvas.saveState()
        page_width,page_height=landscape(A4)
        if section in ("teacher","stream") and school_logo_data:
            try:
                import base64
                from reportlab.lib.utils import ImageReader
                raw_logo=school_logo_data.split(",",1)[1] if school_logo_data.startswith("data:") and "," in school_logo_data else school_logo_data
                logo_reader=ImageReader(BytesIO(base64.b64decode(raw_logo)))
                logo_size=15*mm
                logo_y=page_height-21*mm
                canvas.drawImage(logo_reader,11*mm,logo_y,width=logo_size,height=logo_size,preserveAspectRatio=True,anchor="c",mask="auto")
                canvas.drawImage(logo_reader,page_width-11*mm-logo_size,logo_y,width=logo_size,height=logo_size,preserveAspectRatio=True,anchor="c",mask="auto")
            except Exception as logo_exc:
                print("MABALE_ICT CBE ANALYSIS LOGO WARNING:",repr(logo_exc),flush=True)
        canvas.setStrokeColor(colors.HexColor("#9aab9e"))
        canvas.setLineWidth(.65)
        canvas.rect(6*mm,6*mm,page_width-12*mm,page_height-12*mm,stroke=1,fill=0)
        canvas.setStrokeColor(colors.HexColor("#d7e3d9"))
        canvas.setLineWidth(.45)
        canvas.line(11*mm,11*mm,page_width-11*mm,11*mm)
        canvas.setFont("Helvetica",7)
        canvas.setFillColor(colors.HexColor("#617468"))
        canvas.drawString(11*mm,7*mm,"Mabale_ICT Software · Generated "+datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%d %B %Y"))
        canvas.drawRightString(page_width-11*mm,7*mm,"Page %s"%document.page)
        canvas.restoreState()
    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    from fastapi.responses import Response
    filename="Mabale_ICT_External_%s_Analysis.pdf"%section.title()
    return Response(content=buffer.getvalue(),media_type="application/pdf",
        headers={"Content-Disposition":'attachment; filename="%s"'%filename})





@router.get("/app/academics/external-analysis/cbe/analysis/school/executive-pdf")
def cbe_school_executive_pdf(request: Request):
    return cbe_analysis_pdf(request,"school")



def _cbe_marksheet_groups(rows, subject_order=None, merge_classes=False):
    subject_order=subject_order or {}
    groups={}
    for r in rows:
        class_id=str(r.get("class_id") or "")
        class_name=str(r.get("class_name") or "Unassigned")
        stream_name=str(r.get("stream_name") or "No stream")
        key=(str(r.get("assessment_type") or ""),str(r.get("exam_year") or ""),str(r.get("exam_name") or ""),"" if merge_classes else class_id,"All classes" if merge_classes else class_name,"All streams" if merge_classes else stream_name)
        g=groups.setdefault(key,{"subjects":{},"learners":{}})
        sk=str(r.get("subject_id") or r.get("subject_name") or "")
        g["subjects"][sk]=str(r.get("subject_name") or "Subject")
        lk=str(r.get("student_id") or r.get("candidate_no") or r.get("candidate_name") or "")
        learner=g["learners"].setdefault(lk,{"candidate_no":r.get("candidate_no") or "","candidate_name":r.get("candidate_name") or "","gender":r.get("gender") or "","class_name":class_name,"stream_name":stream_name,"results":{}})
        learner["results"][sk]={"points":r.get("points"),"grade":r.get("official_grade") or ""}
    out=[]
    for key,g in sorted(groups.items(),key=lambda x:x[0]):
        subjects=sorted(g["subjects"].items(),key=lambda x:(subject_order.get(str(x[0]),9999),x[1].casefold()))
        learners=sorted(g["learners"].values(),key=lambda x:x["candidate_name"].casefold())
        for learner in learners:
            vals=[]
            for sk,_ in subjects:
                try: vals.append(float(learner["results"].get(sk,{}).get("points")))
                except (TypeError,ValueError): pass
            learner["total_points"]=sum(vals) if vals else None
            learner["mean_points"]=sum(vals)/len(vals) if vals else None
        # Rank learners by total overall points, highest first; keep unscored
        # learners at the bottom and use name/ADM NO for deterministic ties.
        learners.sort(key=lambda learner: (
            learner["total_points"] is None,
            -(learner["total_points"] or 0),
            str(learner["candidate_name"] or "").casefold(),
            str(learner["candidate_no"] or "").casefold(),
        ))
        out.append((key,subjects,learners))
    return out


def _cbe_subject_initials(cur, school_id, rows):
    subject_ids=sorted({int(r.get("subject_id")) for r in rows if r.get("subject_id") is not None})
    if not subject_ids:
        return {}
    placeholders=",".join("?" for _ in subject_ids)
    records=cur.execute("SELECT id,name,initial FROM subjects WHERE school_id=? AND id IN (%s)" % placeholders,(school_id,*subject_ids)).fetchall()
    from app.new_ui import _subject_marksheet_label
    return {str(row["id"]):_subject_marksheet_label(row) for row in records}


def _cbe_subject_sort_order(cur, school_id, rows):
    subject_ids=sorted({int(r.get("subject_id")) for r in rows if r.get("subject_id") is not None})
    if not subject_ids:
        return {}
    placeholders=",".join("?" for _ in subject_ids)
    records=cur.execute("SELECT * FROM subjects WHERE school_id=? AND id IN (%s)" % placeholders,(school_id,*subject_ids)).fetchall()
    from app.new_ui import _marksheet_subject_order
    ordered=_marksheet_subject_order(records)
    return {str(subject["id"]):index for index,subject in enumerate(ordered)}


def _cbe_grade_rules(cur, school_id):
    records=cur.execute("SELECT assessment_type,points,grade,sort_order FROM cbe_grade_points_config WHERE school_id=? AND active=1 ORDER BY assessment_type,sort_order,points DESC",(school_id,)).fetchall()
    rules={}
    for row in records:
        rules.setdefault(str(row["assessment_type"]),[]).append((float(row["points"]),str(row["grade"] or ""),int(row["sort_order"] or 0)))
    return rules


def _cbe_overall_grade(mean_points, rules):
    if mean_points is None or not rules:
        return "—"
    _points,grade,_order=min(rules,key=lambda item:(abs(item[0]-mean_points),item[2],-item[0]))
    return grade or "—"


def _cbe_marksheet_school_header(school):
    name=escape(str(school["name"] or "Mabale_ICT")) if school else "Mabale_ICT"
    logo=str(school["logo_data"] or "") if school and "logo_data" in school.keys() else ""
    if logo:
        src=escape(logo,quote=True) if logo.startswith(("data:image/","http://","https://")) else "data:image/png;base64,"+logo
        img="<img class='cbe-school-logo' src='%s' alt='School logo'>"%src
    else: img="<span></span>"
    return "<header class='cbe-sheet-school'>%s<div><h2>%s</h2><b>EXTERNAL ASSESSMENT · LEARNER MARKSHEET</b></div>%s</header>"%(img,name,img)

@router.get("/app/academics/external-analysis/cbe/marksheet")
def cbe_marksheet_page(request: Request):
    sid,denied=_cbe_guard(request)
    if denied:return denied
    _db,_,_,_=_cbe_helpers()
    con=_db()
    try:
        cur=con.cursor();_cbe_schema(cur)
        all_rows,rows,filters=_cbe_filtered_rows(cur,sid,request)
        school=cur.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone()
        subject_initials=_cbe_subject_initials(cur,sid,all_rows)
        subject_order=_cbe_subject_sort_order(cur,sid,all_rows)
        grade_rules=_cbe_grade_rules(cur,sid)
    finally:con.close()
    def opts(items,selected,label):
        return "<option value=''>%s</option>"%escape(label)+"".join("<option value='%s' %s>%s</option>"%(escape(str(k),quote=True),"selected" if str(k)==str(selected) else "",escape(str(v))) for k,v in items)
    type_opts=opts([(x,x) for x in sorted({r["assessment_type"] for r in all_rows})],filters["assessment_type"],"All assessment types")
    year_opts=opts([(x,x) for x in sorted({r["exam_year"] for r in all_rows},reverse=True)],filters["year"],"All years")
    exam_opts=opts([(x,x) for x in sorted({r["exam_name"] for r in all_rows})],filters["exam_name"],"All examinations")
    classes={};subjects_map={};teachers={}
    for r in all_rows:
        if r.get("class_id") is not None:classes[str(r["class_id"])]=str(r.get("class_name") or "")
        if r.get("subject_id") is not None:subjects_map[str(r["subject_id"])]=str(r.get("subject_name") or "")
        if r.get("teacher_id") is not None:teachers[str(r["teacher_id"])]=str(r.get("teacher_name") or "")
    class_opts=opts(sorted(classes.items(),key=lambda x:x[1]),filters["class_id"],"All classes")
    subject_opts=opts(sorted(subjects_map.items(),key=lambda x:x[1]),filters["subject_id"],"All subjects")
    teacher_opts=opts(sorted(teachers.items(),key=lambda x:x[1]),filters["teacher_id"],"All subject teachers")
    stream_opts=opts([(v,v) for v in sorted({str(r.get("stream_name") or "No stream") for r in all_rows})],filters["stream"],"All streams")
    merge_all_classes=not bool(filters.get("class_id")) and not bool(filters.get("stream"))
    groups=_cbe_marksheet_groups(rows,subject_order,merge_classes=merge_all_classes)
    learners_total=sum(len(ls) for _,_,ls in groups)
    means=[l["mean_points"] for _,_,ls in groups for l in ls if l["mean_points"] is not None]
    types={k[0] for k,_,_ in groups}
    mean_label="%.2f"%(sum(means)/len(means)) if means and len(types)==1 else "—"
    sheets=[]
    distribution_sheets=[]
    for key,subs,learners in groups:
        atype,year,exam,_cid,class_name,stream=key
        top=["<th rowspan='2'>ADM NO.</th>","<th rowspan='2' class='learner-head' style='text-align:left'>LEARNER</th>","<th rowspan='2'>GENDER</th>"]
        bottom=[]
        colgroup=["<col class='adm-col' style='width:60px'><col class='learner-col' style='width:175px'><col class='gender-col' style='width:42px'>"]
        if merge_all_classes:
            top.append("<th rowspan='2'>STREAM</th>")
            colgroup.append("<col class='stream-col' style='width:42px'>")
        for sk,sname in subs:
            top.append("<th colspan='2' class='subject-head'>%s</th>"%escape(subject_initials.get(sk,sname)))
            bottom.extend(["<th class='subject-points-head'>PTS</th>","<th class='subject-grade-head'>GRD</th>"])
            colgroup.extend(["<col class='subject-points-col' style='width:50.4px'>","<col class='subject-grade-col' style='width:50.4px'>"])
        top.append("<th colspan='3' class='overall-head'>OVERALL</th>")
        bottom.extend(["<th>PTS</th>","<th>MEAN</th>","<th>GRD</th>"])
        colgroup.extend(["<col style='width:44px'>","<col style='width:44px'>","<col style='width:40px'>"])
        body=[]
        for learner in learners:
            gender_initial=str(learner["gender"] or "").strip()[:1].upper() or "—"
            overall_grade=_cbe_overall_grade(learner["mean_points"],grade_rules.get(atype,[]))
            cells=["<td>%s</td>"%escape(str(learner["candidate_no"] or "—")),"<td class='learner-cell'>%s</td>"%escape(str(learner["candidate_name"] or "—")),"<td>%s</td>"%escape(gender_initial)]
            if merge_all_classes:
                cells.append("<td class='stream-cell'>%s</td>"%escape(str(learner.get("stream_name") or "—").strip() or "—"))
            for sk,_ in subs:
                cell=learner["results"].get(sk,{})
                try:p="%g"%float(cell.get("points"))
                except (TypeError,ValueError):p="—"
                cells.extend(["<td class='subject-points-cell'>%s</td>"%escape(p),"<td class='subject-grade-cell'>%s</td>"%escape(str(cell.get("grade") or "—"))])
            cells.extend(["<td><b>%s</b></td>"%("%.2f"%learner["total_points"] if learner["total_points"] is not None else "—"),
                "<td><b>%s</b></td>"%("%.2f"%learner["mean_points"] if learner["mean_points"] is not None else "—"),
                "<td><b>%s</b></td>"%escape(overall_grade)])
            body.append("<tr data-cbe-row>%s</tr>"%"".join(cells))
        class_names=sorted({str(learner.get("class_name") or "").strip().upper() for learner in learners if str(learner.get("class_name") or "").strip()})
        class_detail=" / ".join(class_names) if merge_all_classes and class_names else ("ALL CLASSES" if merge_all_classes else str(class_name or "CLASS").strip().upper())
        stream_detail="ALL STREAMS" if merge_all_classes or not str(stream or "").strip() or str(stream).strip().lower()=="no stream" else str(stream).strip().upper()
        meta=" ◆ ".join(escape(v) for v in ("CLASS: "+class_detail,"STREAM: "+stream_detail,"ASSESSMENT: "+str(atype or "").upper(),"YEAR: "+str(year or "")))
        sheets.append("<section class='cbe-sheet-card'><div class='cbe-sheet-meta'>%s</div><div class='cbe-marksheet-scroll'><table class='cbe-marksheet'><colgroup>%s</colgroup><thead><tr>%s</tr><tr>%s</tr></thead><tbody>%s</tbody></table></div><div class='cbe-sheet-footer'><p class='cbe-sheet-count'>Learners: <b>%s</b> &nbsp; | &nbsp; Subjects: <b>%s</b></p><div class='cbe-roster-search'><input type='search' data-cbe-search placeholder='Search learner or admission number' aria-label='Search learners in this MarkSheet'><span data-cbe-count></span></div><div class='cbe-pager' data-cbe-pager><button type='button' class='btn alt' data-cbe-prev>Previous</button><span data-cbe-page-label>Page 1</span><button type='button' class='btn alt' data-cbe-next>Next</button></div></div></section>"%(meta,"".join(colgroup),"".join(top),"".join(bottom),"".join(body),len(learners),len(subs)))
        configured_grades=[str(item[1]).strip() for item in grade_rules.get(atype,[]) if str(item[1]).strip()]
        grade_order=list(dict.fromkeys(configured_grades))
        if not grade_order:
            grade_order=sorted({str(lr.get("grade") or "").strip() for learner in learners for lr in learner["results"].values() if str(lr.get("grade") or "").strip()})
        overall_counts={g:0 for g in grade_order}
        subject_rows=[]
        for sk,sname in subs:
            counts={g:0 for g in grade_order}
            points=[]
            for learner in learners:
                cell=learner["results"].get(sk,{})
                grade=str(cell.get("grade") or "").strip()
                if grade in counts: counts[grade]+=1
                try: points.append(float(cell.get("points")))
                except (TypeError,ValueError): pass
            subject_rows.append({"name":subject_initials.get(sk,sname),"counts":counts,"entries":sum(counts.values()),"mean":sum(points)/len(points) if points else None})
        for learner in learners:
            grade=_cbe_overall_grade(learner["mean_points"],grade_rules.get(atype,[]))
            if grade in overall_counts: overall_counts[grade]+=1
        subject_rows.sort(key=lambda item: (-(item["mean"] if item["mean"] is not None else -1),str(item["name"]).casefold()))
        subject_distribution_rows=[]
        for position,item in enumerate(subject_rows,1):
            subject_distribution_rows.append("<tr><td>%s</td>%s<td>%s</td><td>%s</td><td>%s</td></tr>"%(escape(str(item["name"])),"".join("<td>%s</td>"%item["counts"].get(g,0) for g in grade_order),item["entries"],("%.2f"%item["mean"]) if item["mean"] is not None else "—",position))
        subject_grade_pct=60/max(1,len(grade_order))
        subject_colgroup="<colgroup><col style='width:16%'>"+("<col style='width:%.4f%%'>" % subject_grade_pct)*len(grade_order)+"<col style='width:8%'><col style='width:9%'><col style='width:7%'></colgroup>"
        distribution_sheets.append("<section class='cbe-distribution-sheet'><div class='cbe-sheet-meta'>%s</div><h2>GRADE DISTRIBUTION ANALYSIS</h2><div class='cbe-dist-caption'>OVERALL LEARNER GRADE DISTRIBUTION</div><div class='cbe-marksheet-scroll'><table class='cbe-grade-table'><thead><tr><th>GRADE</th>%s<th>ENTRIES</th></tr></thead><tbody><tr><th>All learners</th>%s<td>%s</td></tr></tbody></table></div><div class='cbe-dist-caption'>GRADE DISTRIBUTION ANALYSIS PER SUBJECT</div><div class='cbe-marksheet-scroll'><table class='cbe-grade-table cbe-subject-grade-table'>%s<thead><tr><th>SUBJECT</th>%s<th>ENTRIES</th><th>MEAN PTS</th><th>POSITION</th></tr></thead><tbody>%s</tbody></table></div><p class='cbe-sheet-count'>Learners assessed: <b>%s</b> &nbsp; | &nbsp; Subjects: <b>%s</b></p></section>"%(meta,"".join("<th>%s</th>"%escape(g) for g in grade_order),"".join("<td>%s</td>"%overall_counts.get(g,0) for g in grade_order),sum(overall_counts.values()),subject_colgroup,"".join("<th>%s</th>"%escape(g) for g in grade_order),"".join(subject_distribution_rows),len(learners),len(subs)))
    sheet_html="".join(sheets) or "<section class='panel'><p>No saved CBE results match these filters. Save learner points first, then return here.</p></section>"
    distribution_html="".join(distribution_sheets)
    query=request.url.query
    ep={k:filters[k] for k in ("assessment_type","year","exam_name","class_id","subject_id") if filters.get(k)}
    edit=("<a class='btn alt' href='/app/academics/external-analysis/cbe/entry?%s'>Edit selected subject results</a>"%urlencode(ep)) if all(filters.get(k) for k in ("assessment_type","year","exam_name","class_id","subject_id")) else ""
    body="""<style>
    .cbe-entry-tools{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px 12px;align-items:center;margin:10px 0;padding:10px;border:1px solid #e1eae3;border-radius:10px;background:#fbfdfb}.cbe-entry-tools label{font-size:11px;font-weight:700;color:#526b59}.cbe-entry-tools input{grid-column:1/-1;width:100%%;padding:9px 11px;border:1px solid #d6e2d9;border-radius:8px;font:inherit}.cbe-entry-tools>span{font-size:11px;color:#607365}.cbe-entry-pager{display:flex;align-items:center;gap:7px;font-size:11px}.cbe-entry-pager .btn{padding:6px 10px;font-size:11px}.cbe-entry-pager button:disabled{opacity:.4;cursor:not-allowed}
    .cbe-roster-search{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin:8px 0}.cbe-roster-search input{min-width:210px;max-width:100%%;padding:8px 10px;border:1px solid #d6e2d9;border-radius:8px;font:inherit}.cbe-roster-search span{font-size:11px;color:#607365}
    .cbe-sheet-school{display:grid;grid-template-columns:70px 1fr 70px;align-items:center;gap:10px;text-align:center;margin:5px 0 12px;padding:8px 0;border-bottom:2px solid #176b3a}
    .cbe-sheet-school h2{font-size:19px;margin:0;color:#174d30;text-transform:uppercase}.cbe-sheet-school b{font-size:10px;letter-spacing:.7px;color:#526b59}.cbe-school-logo{width:62px;height:58px;object-fit:contain}
    .cbe-sheet-card,.cbe-distribution-sheet{background:#fff;border:1px solid #d7e2da;border-radius:12px;padding:12px;margin:8px 0}.cbe-sheet-meta{text-align:center;font-size:12px;font-weight:900;text-transform:uppercase;padding:7px 3px;margin-bottom:8px;border-top:1px solid #176b3a;border-bottom:1px solid #176b3a}.cbe-sheet-footer{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}.cbe-pager{display:flex;align-items:center;gap:8px;font-size:11px;font-weight:700;color:#496151}.cbe-pager .btn{padding:6px 10px;font-size:11px}.cbe-pager button:disabled{opacity:.4;cursor:not-allowed}.cbe-distribution-sheet h2{text-align:center;color:#174d30;font-size:17px;margin:0 0 12px}.cbe-dist-caption{font-weight:900;font-size:11px;color:#214d32;margin:14px 0 6px;padding:6px 8px;border-left:3px solid #176b3a;background:#f4f8f5} .cbe-grade-table{width:100%%;min-width:640px;border-collapse:collapse;table-layout:auto}.cbe-subject-grade-table{width:100%%;min-width:640px;table-layout:fixed}.cbe-subject-grade-table th:first-child,.cbe-subject-grade-table td:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.cbe-subject-grade-table th,.cbe-subject-grade-table td{padding:5px 3px;font-size:10px}.cbe-grade-table th,.cbe-grade-table td{border:1px solid #222;padding:7px 6px;text-align:center;font-size:11px;color:#111;background:#fff}.cbe-grade-table thead th{font-weight:900;background:#f4f7f4}.cbe-grade-table tbody th:first-child,.cbe-grade-table tbody td:first-child{text-align:left}
    .cbe-marksheet-scroll{width:100%%;overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid #111}
    table.cbe-marksheet{width:max-content;min-width:100%%;border-collapse:collapse;table-layout:fixed;font-family:Arial,sans-serif}
    .cbe-marksheet th,.cbe-marksheet td{border:1px solid #111;padding:7px 8px;text-align:center;font-size:12px;white-space:nowrap;background:#fff;color:#111}
    .cbe-marksheet thead th{font-weight:900;background:#f4f7f4}.cbe-marksheet .subject-head{text-transform:uppercase} .cbe-marksheet col.adm-col{width:60px!important;min-width:60px;max-width:60px}.cbe-marksheet col.learner-col{width:175px!important;min-width:175px;max-width:175px}.cbe-marksheet col.gender-col{width:42px!important;min-width:42px;max-width:42px}.cbe-marksheet col.subject-points-col,.cbe-marksheet col.subject-grade-col{width:50.4px!important;min-width:50.4px!important;max-width:50.4px!important}.cbe-marksheet th.subject-points-head,.cbe-marksheet td.subject-points-cell,.cbe-marksheet th.subject-grade-head,.cbe-marksheet td.subject-grade-cell{box-sizing:border-box!important;width:50.4px!important;min-width:50.4px!important;max-width:50.4px!important;padding-left:4px!important;padding-right:4px!important} .cbe-marksheet th:first-child,.cbe-marksheet td:first-child{width:60px;min-width:60px;max-width:60px;text-align:left}
    .cbe-marksheet .learner-head,.cbe-marksheet .learner-cell{text-align:left;min-width:175px}.cbe-marksheet tbody tr:nth-child(even) td{background:#fbfcfb}.cbe-sheet-count{text-align:right;font-size:11px;color:#526b59;margin:8px 0 0}
    @media(max-width:650px){.wrap{padding:9px}.hero{padding:12px 15px;border-radius:12px}.hero h1{font-size:20px}.hero p{font-size:12px;line-height:1.4}.actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:8px 0}.actions .btn{min-height:38px;padding:7px 8px;font-size:11px;flex:auto}.tiles{display:none}.cbe-sheet-card,.cbe-distribution-sheet{padding:8px;margin:7px 0}.cbe-sheet-school{grid-template-columns:38px 1fr 38px;margin:2px 0 6px}.cbe-sheet-school h2{font-size:13px}.cbe-sheet-school b{font-size:8px}.cbe-school-logo{width:34px;height:34px}.cbe-marksheet th,.cbe-marksheet td{font-size:11px;padding:7px}.cbe-sheet-footer{align-items:flex-start}.cbe-pager{width:100%%;justify-content:space-between}}
    @media print{@page{size:A4 landscape;margin:8mm}.top,.hero,.actions,.tiles,dialog,.cbe-pager,.cbe-roster-search,.cbe-entry-tools{display:none!important}.wrap{max-width:none;padding:0}.cbe-sheet-school{margin:0 0 5mm}.cbe-sheet-card,.cbe-distribution-sheet{box-shadow:none;border:0;border-radius:0;padding:0;margin:0;break-after:page;page-break-after:always}.cbe-distribution-sheet:last-child{break-after:auto;page-break-after:auto}.cbe-marksheet-scroll{overflow:visible}.cbe-marksheet{width:100%%;min-width:0;table-layout:auto}.cbe-marksheet th,.cbe-marksheet td{font-size:8px;padding:4px 3px}.cbe-marksheet .learner-head,.cbe-marksheet .learner-cell{min-width:100px}.cbe-sheet-meta{font-size:9px}.cbe-grade-table{min-width:0}.cbe-grade-table th,.cbe-grade-table td{font-size:8px;padding:5px 3px}.cbe-marksheet tbody tr[data-cbe-row]{display:table-row!important}}
    </style>
    <section class='hero'><div class='crumb' style='color:#dcefe2'>CBE RESULT SHEETS</div><h1>External Examination MarkSheet</h1><p>One learner per row, with each subject arranged in Points and Grade columns.</p></section>
    <div class='actions'>%s
    <button class='btn' type='button' onclick="document.getElementById('cbeMarksheetFilters').showModal()">Select Filters</button>
    <a class='btn alt' href='/app/academics/external-analysis/cbe/marksheet/csv?%s'>Download CSV</a><a class='btn alt' href='/app/academics/external-analysis/cbe/marksheet/pdf?%s'>Download PDF sheets</a><button class='btn alt' type='button' onclick='window.print()'>Print MarkSheet</button></div>
    %s%s%s
    
    <dialog id='cbeMarksheetFilters'><form method='get'><div class='modal-head'><h3>Filter MarkSheet records</h3><button type='button' class='close' onclick="this.closest('dialog').close()">✕</button></div><div class='modal-body'><div class='filters'>
    <label>Assessment type<select name='assessment_type'>%s</select></label><label>Year<select name='year'>%s</select></label><label>Examination<select name='exam_name'>%s</select></label>
    <label>Class<select name='class_id'>%s</select></label><label>Stream<select name='stream'>%s</select></label><label>Subject<select name='subject_id'>%s</select></label><label>Subject teacher<select name='teacher_id'>%s</select></label></div></div>
    <div class='modal-foot'><a class='btn alt' href='/app/academics/external-analysis/cbe/marksheet'>Clear</a><button class='btn' type='submit'>Apply filters</button></div></form></dialog>
    <script>
    (function(){
      document.querySelectorAll('.cbe-sheet-card').forEach(function(card){
        var rows=Array.from(card.querySelectorAll('tbody tr[data-cbe-row]')),pager=card.querySelector('[data-cbe-pager]'),search=card.querySelector('[data-cbe-search]'),count=card.querySelector('[data-cbe-count]');
        if(!pager)return;var page=0,size=30,label=pager.querySelector('[data-cbe-page-label]'),prev=pager.querySelector('[data-cbe-prev]'),next=pager.querySelector('[data-cbe-next]'),matched=rows.slice();
        function render(){var pages=Math.max(1,Math.ceil(matched.length/size));page=Math.min(page,pages-1);rows.forEach(function(row){row.style.display='none';});matched.forEach(function(row,index){if(index>=page*size&&index<(page+1)*size)row.style.display='';});var offset=page*size;if(count)count.textContent='Showing '+(matched.length?offset+1:0)+'–'+Math.min(offset+size,matched.length)+' of '+matched.length+' matching learners';label.textContent='Page '+(page+1)+' of '+pages;prev.disabled=page===0;next.disabled=page>=pages-1;pager.style.display=matched.length>size?'flex':'none';}
        if(search)search.addEventListener('input',function(){var term=search.value.trim().toLowerCase();matched=rows.filter(function(row){return !term||row.textContent.toLowerCase().includes(term);});page=0;render();});
        prev.addEventListener('click',function(){if(page>0){page--;render();}});next.addEventListener('click',function(){page++;render();});render();
      });
    })();
    </script>"""%(edit,query,query,_cbe_marksheet_school_header(school),sheet_html,distribution_html,type_opts,year_opts,exam_opts,class_opts,stream_opts,subject_opts,teacher_opts)
    return _cbe_page(request, "External Examination MarkSheet", body)




@router.get("/app/academics/external-analysis/cbe/marksheet/csv")
def cbe_marksheet_csv(request: Request):
    sid,denied=_cbe_guard(request)
    if denied:return denied
    import csv
    from io import StringIO
    _db,_,_,_=_cbe_helpers();con=_db()
    try:
        cur=con.cursor();_cbe_schema(cur);_all,rows,_filters=_cbe_filtered_rows(cur,sid,request)
        subject_initials=_cbe_subject_initials(cur,sid,rows)
        subject_order=_cbe_subject_sort_order(cur,sid,rows)
        grade_rules=_cbe_grade_rules(cur,sid)
    finally:con.close()
    output=StringIO();writer=csv.writer(output)
    school=cur.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone()
    school_name=str(school["name"] or "Mabale_ICT") if school else "Mabale_ICT"
    school_postal=" ".join(x for x in [("P.O. Box "+str(school["postal_address"])) if school and "postal_address" in school.keys() and school["postal_address"] else "",str(school["postal_code"]) if school and "postal_code" in school.keys() and school["postal_code"] else ""] if x)
    merge_all_classes=not bool(_filters.get("class_id")) and not bool(_filters.get("stream"))
    for i,(key,subs,learners) in enumerate(_cbe_marksheet_groups(rows,subject_order,merge_classes=merge_all_classes)):
        if i:writer.writerow([])
        atype,year,exam,_cid,class_name,stream=key
        writer.writerow([school_name.upper()])
        if school_postal:writer.writerow([school_postal])
        if school and school["email"]:writer.writerow(["Email: "+str(school["email"])])
        if school and school["phone"]:writer.writerow(["Phone: "+str(school["phone"])])
        writer.writerow(["STUDENT MARKSHEET"])
        class_names=sorted({str(learner.get("class_name") or "").strip().upper() for learner in learners if str(learner.get("class_name") or "").strip()})
        class_detail=" / ".join(class_names) if merge_all_classes and class_names else ("ALL CLASSES" if merge_all_classes else str(class_name or "CLASS").strip().upper())
        stream_detail="ALL STREAMS" if merge_all_classes or not str(stream or "").strip() or str(stream).strip().lower()=="no stream" else str(stream).strip().upper()
        writer.writerow(["CLASS",class_detail,"◆","STREAM",stream_detail,"◆","ASSESSMENT",str(atype or "").upper(),"YEAR",str(year or "").upper()])
        header_top=["ADM NO.","LEARNER","GENDER"]
        header_bottom=["","",""]
        if merge_all_classes:
            header_top.append("STREAM");header_bottom.append("")
        for sk,name in subs:
            label=subject_initials.get(sk,name)
            header_top.extend([label,label]);header_bottom.extend(["PTS","GRD"])
        header_top.extend(["OVERALL","OVERALL","OVERALL"])
        header_bottom.extend(["PTS","MEAN","GRD"])
        writer.writerow(header_top);writer.writerow(header_bottom)
        for learner in learners:
            overall_grade=_cbe_overall_grade(learner["mean_points"],grade_rules.get(atype,[]))
            values=[learner["candidate_no"],learner["candidate_name"],str(learner["gender"] or "").strip()[:1].upper()]
            if merge_all_classes: values.append(str(learner.get("stream_name") or "").strip() or "—")
            for sk,_name in subs:
                cell=learner["results"].get(sk,{});values.extend([cell.get("points",""),cell.get("grade","")])
            values.extend(["%.2f"%learner["total_points"] if learner["total_points"] is not None else "",
                "%.2f"%learner["mean_points"] if learner["mean_points"] is not None else "",overall_grade])
            writer.writerow(values)
    from fastapi.responses import Response
    return Response(content="\\ufeff"+output.getvalue(),media_type="text/csv; charset=utf-8",headers={"Content-Disposition":'attachment; filename="Mabale_ICT_External_MarkSheet.csv"'})


@router.get("/app/academics/external-analysis/cbe/marksheet/pdf")
def cbe_marksheet_pdf(request: Request):
    sid,denied=_cbe_guard(request)
    if denied:return denied
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4,landscape
    from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,PageBreak
    _db,_,_,_=_cbe_helpers();con=_db()
    try:
        cur=con.cursor();_cbe_schema(cur);_all,rows,_filters=_cbe_filtered_rows(cur,sid,request);school=cur.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone()
        subject_initials=_cbe_subject_initials(cur,sid,rows)
        subject_order=_cbe_subject_sort_order(cur,sid,rows)
        grade_rules=_cbe_grade_rules(cur,sid)
    finally:con.close()
    merge_all_classes=not bool(_filters.get("class_id")) and not bool(_filters.get("stream"))
    groups=_cbe_marksheet_groups(rows,subject_order,merge_classes=merge_all_classes);buffer=BytesIO()
    doc=SimpleDocTemplate(buffer,pagesize=landscape(A4),rightMargin=7*mm,leftMargin=7*mm,topMargin=10*mm,bottomMargin=13*mm)
    styles=getSampleStyleSheet()
    styles.add(ParagraphStyle(name="CBESheetTitle",parent=styles["Title"],fontSize=14,leading=16,alignment=1,textColor=colors.HexColor("#176B3A")))
    styles.add(ParagraphStyle(name="CBESheetMeta",parent=styles["Normal"],fontSize=8,leading=10,alignment=0,fontName="Helvetica-Bold",textColor=colors.HexColor("#172033")))
    styles.add(ParagraphStyle(name="CBESheetCell",parent=styles["BodyText"],fontSize=7,leading=8,alignment=1))
    styles.add(ParagraphStyle(name="CBESheetName",parent=styles["BodyText"],fontSize=7,leading=8))
    styles.add(ParagraphStyle(name="CBEDistTitle",parent=styles["Title"],fontSize=15,leading=18,alignment=1,textColor=colors.HexColor("#176B3A"),spaceAfter=8))
    styles.add(ParagraphStyle(name="CBEDistCaption",parent=styles["Normal"],fontSize=9,leading=11,fontName="Helvetica-Bold",textColor=colors.HexColor("#214D32"),spaceBefore=8,spaceAfter=5))
    styles.add(ParagraphStyle(name="CBEDistCell",parent=styles["BodyText"],fontSize=8,leading=10,alignment=1))
    styles.add(ParagraphStyle(name="CBEDistLabel",parent=styles["BodyText"],fontSize=8,leading=10,fontName="Helvetica-Bold",alignment=0))
    from reportlab.lib.styles import ParagraphStyle as _ParagraphStyle
    from reportlab.platypus import Table as _HeaderTable,TableStyle as _HeaderTableStyle
    from reportlab.lib.enums import TA_CENTER
    from app.new_ui import _pdf_school_header
    story=[]
    school_name=str(school["name"] or "Mabale_ICT") if school else "Mabale_ICT"
    for i,(key,subs,learners) in enumerate(groups):
        if i:story.append(PageBreak())
        atype,year,exam,_cid,class_name,stream=key
        class_names=sorted({str(learner.get("class_name") or "").strip().upper() for learner in learners if str(learner.get("class_name") or "").strip()})
        class_value=" / ".join(class_names) if merge_all_classes and class_names else ("ALL CLASSES" if merge_all_classes else str(class_name or "CLASS").strip().upper())
        class_label="CLASS: "+class_value
        stream_label="STREAM: "+("ALL STREAMS" if merge_all_classes or not str(stream or "").strip() or str(stream).strip().lower()=="no stream" else str(stream).strip().upper())
        from app.new_ui import _pdf_styles
        story.extend(_pdf_school_header(school,_pdf_styles(),"",""))
        story.append(Paragraph("STUDENT MARKSHEET",styles["CBESheetTitle"]))
        meta_style=_ParagraphStyle("CBEInternalMarkSheetMeta"+str(i),parent=styles["CBESheetMeta"],fontSize=8,leading=10)
        meta_width=landscape(A4)[0]-20*mm
        meta_cells=[[
            Paragraph("<b>%s</b>"%escape(class_label),meta_style),
            Paragraph("<b>◆</b>",meta_style),
            Paragraph("<b>%s</b>"%escape(stream_label),meta_style),
            Paragraph("<b>◆</b>",meta_style),
            Paragraph("<b>ASSESSMENT: %s</b>"%escape(str(atype or "").upper()),meta_style),
            Paragraph("<b>◆</b>",meta_style),
            Paragraph("<b>YEAR: %s</b>"%escape(str(year or "").upper()),meta_style),
        ]]
        meta_table=_HeaderTable(meta_cells,colWidths=[meta_width*.22,meta_width*.02,meta_width*.22,meta_width*.02,meta_width*.20,meta_width*.02,meta_width*.195])
        meta_table.setStyle(_HeaderTableStyle([
            ("ALIGN",(0,0),(-1,-1),"LEFT"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
            ("LEFTPADDING",(0,0),(-1,-1),2),("RIGHTPADDING",(0,0),(-1,-1),4),
            ("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5),
            ("LINEABOVE",(0,0),(-1,0),.6,colors.HexColor("#176B3A")),
            ("LINEBELOW",(0,0),(-1,0),.6,colors.HexColor("#176B3A")),
        ]))
        story.extend([meta_table,Spacer(1,7)])
        learner_head_style=_ParagraphStyle("CBESheetLearnerHead"+str(i),parent=styles["CBESheetCell"],alignment=0)
        data=[[Paragraph("ADM NO.",styles["CBESheetCell"]),Paragraph("LEARNER",learner_head_style),Paragraph("GENDER",styles["CBESheetCell"])],["","",""]]
        if merge_all_classes:
            data[0].append(Paragraph("STREAM",styles["CBESheetCell"]));data[1].append("")
        for sk,name in subs:
            data[0].extend([Paragraph(escape(subject_initials.get(sk,name)),styles["CBESheetCell"]),""])
            data[1].extend([Paragraph("PTS",styles["CBESheetCell"]),Paragraph("GRD",styles["CBESheetCell"])])
        overall_start=3+(1 if merge_all_classes else 0)+2*len(subs)
        data[0].extend([Paragraph("OVERALL",styles["CBESheetCell"]),"",""])
        data[1].extend([Paragraph("PTS",styles["CBESheetCell"]),Paragraph("MEAN",styles["CBESheetCell"]),Paragraph("GRD",styles["CBESheetCell"])])
        for learner in learners:
            overall_grade=_cbe_overall_grade(learner["mean_points"],grade_rules.get(atype,[]))
            gender_initial=str(learner["gender"] or "").strip()[:1].upper() or "—"
            vals=[Paragraph(escape(str(learner["candidate_no"] or "—")),styles["CBESheetCell"]),Paragraph(escape(str(learner["candidate_name"] or "—")),styles["CBESheetName"]),Paragraph(escape(gender_initial),styles["CBESheetCell"])]
            if merge_all_classes:
                vals.append(Paragraph(escape(str(learner.get("stream_name") or "").strip() or "—"),styles["CBESheetCell"]))
            for sk,_name in subs:
                cell=learner["results"].get(sk,{})
                vals.extend([Paragraph(escape(str(cell.get("points") if cell.get("points") is not None else "—")),styles["CBESheetCell"]),Paragraph(escape(str(cell.get("grade") or "—")),styles["CBESheetCell"])])
            vals.extend([Paragraph("%.2f"%learner["total_points"] if learner["total_points"] is not None else "—",styles["CBESheetCell"]),
                Paragraph("%.2f"%learner["mean_points"] if learner["mean_points"] is not None else "—",styles["CBESheetCell"]),
                Paragraph(escape(overall_grade),styles["CBESheetCell"])]);data.append(vals)
        fixed=[18*mm,43*mm,16*mm]+([16*mm] if merge_all_classes else []);page_table_width=landscape(A4)[0]-14*mm
        overall_widths=[11*mm,11*mm,10*mm]
        # Keep the results grid inset evenly from the page frame on both sides.
        # Do not impose a minimum subject width: that can make wide sheets overflow
        # the available page width and collide with the right-hand frame border.
        table_width=page_table_width-4*mm
        subject_width=(table_width-sum(fixed)-sum(overall_widths))/max(1,2*len(subs))
        widths=fixed+[subject_width]*(2*len(subs))+overall_widths
        table=Table(data,colWidths=widths,repeatRows=2,hAlign="CENTER")
        cmds=[("SPAN",(0,0),(0,1)),("SPAN",(1,0),(1,1)),("SPAN",(2,0),(2,1)),("SPAN",(overall_start,0),(overall_start+2,0)),("ALIGN",(1,0),(1,0),"LEFT"),("GRID",(0,0),(-1,-1),.65,colors.black),("BACKGROUND",(0,0),(-1,1),colors.HexColor("#f3f7f4")),("FONTNAME",(0,0),(-1,1),"Helvetica-Bold"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("ALIGN",(0,0),(-1,-1),"CENTER"),("LEFTPADDING",(0,0),(-1,-1),3),("RIGHTPADDING",(0,0),(-1,-1),3),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]
        if merge_all_classes:
            cmds.append(("SPAN",(3,0),(3,1)))
        for j in range(len(subs)):
            col=3+(1 if merge_all_classes else 0)+j*2;cmds.append(("SPAN",(col,0),(col+1,0)))
        table.setStyle(TableStyle(cmds));story.extend([table,Spacer(1,5),Paragraph("Learners represented: %s · Subjects: %s"%(len(learners),len(subs)),styles["CBESheetMeta"])])
        # Keep the dedicated grade-distribution page that is shown after each
        # on-screen MarkSheet in the exported PDF as well.
        story.append(PageBreak())
        story.extend(_pdf_school_header(school,_pdf_styles(),"",""))
        story.append(Paragraph("GRADE DISTRIBUTION ANALYSIS",styles["CBEDistTitle"]))
        dist_meta="%s  ◆  %s  ◆  %s  ◆  %s"%(class_label,stream_label,str(atype or "").upper(),"YEAR: "+str(year or "").upper())
        story.append(Paragraph(escape(dist_meta),styles["CBESheetMeta"]))
        configured_grades=[str(item[1]).strip() for item in grade_rules.get(atype,[]) if str(item[1]).strip()]
        grade_order=list(dict.fromkeys(configured_grades))
        if not grade_order:
            grade_order=sorted({str(lr.get("grade") or "").strip() for learner in learners for lr in learner["results"].values() if str(lr.get("grade") or "").strip()})
        overall_counts={grade:0 for grade in grade_order}
        subject_stats=[]
        for sk,subject_name in subs:
            counts={grade:0 for grade in grade_order}
            point_values=[]
            for learner in learners:
                result=learner["results"].get(sk,{})
                grade=str(result.get("grade") or "").strip()
                if grade in counts:
                    counts[grade]+=1
                try:
                    point_values.append(float(result.get("points")))
                except (TypeError,ValueError):
                    pass
            subject_stats.append({"name":subject_initials.get(sk,subject_name),"counts":counts,
                "entries":sum(counts.values()),"mean":sum(point_values)/len(point_values) if point_values else None})
        for learner in learners:
            resolved_grade=_cbe_overall_grade(learner["mean_points"],grade_rules.get(atype,[]))
            if resolved_grade in overall_counts:
                overall_counts[resolved_grade]+=1
        subject_stats.sort(key=lambda item:(-(item["mean"] if item["mean"] is not None else -1),str(item["name"]).casefold()))
        usable_width=landscape(A4)[0]-14*mm
        grade_col_width=max(7*mm,(usable_width-40*mm-56*mm)/max(1,len(grade_order)))
        overall_data=[[Paragraph("GRADE",styles["CBEDistCell"])]+[Paragraph(escape(g),styles["CBEDistCell"]) for g in grade_order]+[Paragraph("ENTRIES",styles["CBEDistCell"])],
            [Paragraph("All learners",styles["CBEDistLabel"])]+[Paragraph(str(overall_counts.get(g,0)),styles["CBEDistCell"]) for g in grade_order]+[Paragraph(str(sum(overall_counts.values())),styles["CBEDistCell"])]]
        overall_widths=[40*mm]+[grade_col_width]*len(grade_order)+[18*mm]
        overall_table=Table(overall_data,colWidths=overall_widths,hAlign="LEFT",repeatRows=1)
        overall_table.setStyle(TableStyle([
            ("GRID",(0,0),(-1,-1),.6,colors.black),("BACKGROUND",(0,0),(-1,0),colors.HexColor("#F3F7F4")),
            ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
            ("ALIGN",(0,0),(-1,-1),"CENTER"),("LEFTPADDING",(0,0),(-1,-1),4),
            ("RIGHTPADDING",(0,0),(-1,-1),4),("TOPPADDING",(0,0),(-1,-1),6),
            ("BOTTOMPADDING",(0,0),(-1,-1),6),("ALIGN",(0,1),(0,-1),"LEFT")
        ]))
        story.extend([Paragraph("OVERALL LEARNER GRADE DISTRIBUTION",styles["CBEDistCaption"]),overall_table,
            Paragraph("GRADE DISTRIBUTION ANALYSIS PER SUBJECT",styles["CBEDistCaption"])])
        subject_data=[[Paragraph("SUBJECT",styles["CBEDistCell"])]+[Paragraph(escape(g),styles["CBEDistCell"]) for g in grade_order]+[
            Paragraph("ENTRIES",styles["CBEDistCell"]),Paragraph("MEAN PTS",styles["CBEDistCell"]),Paragraph("POSITION",styles["CBEDistCell"])]]
        for position,item in enumerate(subject_stats,1):
            subject_data.append([Paragraph(escape(str(item["name"])),styles["CBEDistLabel"])]+
                [Paragraph(str(item["counts"].get(g,0)),styles["CBEDistCell"]) for g in grade_order]+[
                Paragraph(str(item["entries"]),styles["CBEDistCell"]),
                Paragraph("%.2f"%item["mean"] if item["mean"] is not None else "—",styles["CBEDistCell"]),
                Paragraph(str(position),styles["CBEDistCell"])])
        subject_grade_col_width=(usable_width-16*mm-56*mm)/max(1,len(grade_order))
        subject_widths=[16*mm]+[subject_grade_col_width]*len(grade_order)+[18*mm,20*mm,18*mm]
        subject_table=Table(subject_data,colWidths=subject_widths,hAlign="LEFT",repeatRows=1)
        subject_table.setStyle(TableStyle([
            ("GRID",(0,0),(-1,-1),.6,colors.black),("BACKGROUND",(0,0),(-1,0),colors.HexColor("#F3F7F4")),
            ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("VALIGN",(0,0),(-1,-1),"MIDDLE"),
            ("ALIGN",(0,0),(-1,-1),"CENTER"),("LEFTPADDING",(0,0),(-1,-1),4),
            ("RIGHTPADDING",(0,0),(-1,-1),4),("TOPPADDING",(0,0),(-1,-1),5),
            ("BOTTOMPADDING",(0,0),(-1,-1),5),("ALIGN",(0,1),(0,-1),"LEFT")
        ]))
        story.extend([subject_table,Spacer(1,6),Paragraph("Learners assessed: %s  ·  Subjects: %s"%(len(learners),len(subs)),styles["CBESheetMeta"])])
    if not story:story.append(Paragraph("No external examination results match the selected MarkSheet filters.",styles["CBESheetMeta"]))
    def footer(canvas,document):
        canvas.saveState();pw,ph=landscape(A4)
        canvas.setStrokeColor(colors.black);canvas.setLineWidth(.5);canvas.rect(5*mm,5*mm,pw-10*mm,ph-10*mm,stroke=1,fill=0)
        canvas.setFont("Helvetica",7);canvas.setFillColor(colors.HexColor("#526b59"))
        canvas.drawString(10*mm,6*mm,"Mabale_ICT Software · "+datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%d %B %Y"))
        canvas.drawRightString(pw-10*mm,6*mm,"Page %s"%document.page);canvas.restoreState()
    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    from fastapi.responses import Response
    return Response(content=buffer.getvalue(),media_type="application/pdf",headers={"Content-Disposition":'attachment; filename="Mabale_ICT_External_MarkSheet.pdf"'})

