"""Timesheet Calendar — Report exports.

Five Excel report exports, one per report type. Two configurable pieces,
both finalized with the user before implementation:

  1. Timeline filter — each report has its OWN start_date/end_date range,
     independent of the other reports and of the Month filter elsewhere on
     the Timesheet Calendar page. No shared/common period control. Defaults
     to the current calendar month when omitted.
  2. Configurable columns — each report has its own fixed, small set of
     fields (REPORT_FIELDS below). Every field is independently
     included/excluded — fields never swap into another field's slot. The
     frontend sends `columns` as an ordered, comma-separated list of the
     field keys the user kept (fields toggled to "None" are simply omitted
     from the list — the backend never sees "None" itself). Output column
     order follows the list order. At least one field must be selected.

Mirrors the styling/streaming convention established in export.py
(openpyxl Workbook -> BytesIO -> StreamingResponse).

Other design notes (finalized earlier):
  - Individual Time Report: one row per WorkHours entry (not per calendar
    day), since a single day can have several entries across projects.
  - Overtime Report ("> 7h/day"): based on WORKED hours only (sum of
    hours_spent per user/day) — permission hours are intentionally excluded.
  - Leave / Permission Reports: Approved requests only.
  - Holiday Report: Date + Holiday Name only — Holiday rows aren't tied to
    an individual employee.
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from typing import Optional
from datetime import date as date_cls, timedelta, datetime as _dt
from io import BytesIO
import base64
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from pydantic import BaseModel

from app.db.database import get_db
from app.models.models import WorkHours, LeaveRequest, Permission, Holiday, User, Project, CustomMilestone, CustomTask, MilestoneReport
from app.core.deps import get_current_user
from app.services.email_service import send_report_email


# ── Bulk lookups (avoid one query per row) ───────────────────────────────────
def _project_names(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.query(Project.id, Project.name).filter(Project.id.in_(ids)).all())

def _user_names(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.query(User.id, User.name).filter(User.id.in_(ids)).all())

router = APIRouter(prefix="/timesheet/reports", tags=["Timesheet Reports"])

MIN_DAILY_HOURS = 7.0

# ── Colour palette for Individual Time Report rows ───────────────────────────
ROW_COLORS = {
    "Billable":     "E2EFDA",  # light green
    "Non-Billable": "FCE4D6",  # light peach
    "Training":     "DAE8FC",  # light blue
    "No Work":      "F2F2F2",  # light grey
    "R&D":          "DAD8F5",  # light lavender
    "BD":           "FFF0CC",  # light amber
    "Holiday":      "FFF2CC",  # gold
    "Leave":        "EDD9F7",  # light purple
    "Permission":   "FDE7E9",  # light pink
}
HOURS_LOW_FILL  = "FFCCCC"   # day total < 7h (warning)
HOURS_HIGH_FILL = "C6EFCE"   # day total ≥ 7h (ok)


# ── Per-report timeline filter ────────────────────────────────────────────────
# No shared/common period control — each report endpoint takes its own
# start_date/end_date directly. Defaults to the current calendar month when
# neither is given, so an export with no filters still returns something
# sensible.
def _resolve_range(start_date: Optional[str] = None, end_date: Optional[str] = None):
    today = date_cls.today()
    if not start_date and not end_date:
        return today.replace(day=1), today
    if not start_date or not end_date:
        raise HTTPException(400, "Both start_date and end_date are required")
    try:
        s = date_cls.fromisoformat(start_date)
        e = date_cls.fromisoformat(end_date)
    except ValueError:
        raise HTTPException(400, "start_date/end_date must be in YYYY-MM-DD format")
    if s > e:
        raise HTTPException(400, "start_date must be on or before end_date")
    return s, e


# ── Configurable columns ──────────────────────────────────────────────────────
# Per-report field keys -> column headers. Order here is just the default;
# actual output order/selection is driven by the `columns` query param.
REPORT_FIELDS = {
    "individual_time": [("date", "Date"), ("project", "Project"),
                         ("milestone", "Milestone"), ("task", "Task"), ("description", "Description"),
                         ("billable", "Billable / Non-Billable"), ("hours", "Number of Hours"),
                         ("notes", "Notes")],
    "leave": [("employee", "Employee Name"), ("leave_reason", "Leave Reason"),
              ("leave_start_date", "Leave Start Date"), ("leave_end_date", "Leave End Date"),
              ("leave_days", "Leave Days")],
    "overtime": [("employee", "Employee Name"), ("start_date", "Start Date"), ("end_date", "End Date"),
                 ("hours_worked", "Hours Worked"), ("overtime_hours", "Overtime Hours")],
    "holiday": [("start_date", "Start Date"), ("end_date", "End Date"), ("holiday_name", "Holiday Name")],
    "permission": [("employee", "Employee Name"), ("start_date", "Start Date"), ("end_date", "End Date"),
                    ("hours", "Hours"), ("permission_reason", "Permission Reason")],
}


def _resolve_columns(report_key: str, columns: Optional[str]):
    field_defs = REPORT_FIELDS[report_key]
    valid_keys = [k for k, _ in field_defs]
    label_of = dict(field_defs)

    if not columns:
        keys = valid_keys
    else:
        requested = [c.strip() for c in columns.split(",") if c.strip()]
        seen = set()
        keys = [k for k in requested if k in valid_keys and not (k in seen or seen.add(k))]

    if not keys:
        raise HTTPException(400, "Select at least one report field")
    return keys, [label_of[k] for k in keys]


# ── Shared xlsx builder ───────────────────────────────────────────────────────
def _xlsx_bytes(title: str, headers: list, rows: list, subtitle: str = "") -> BytesIO:
    """Build an xlsx workbook and return raw BytesIO (no HTTP response).
    Used by both download endpoints and the email attachment helper."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title[:31] or "Report"

    def fill(hex_c): return PatternFill("solid", fgColor=hex_c)
    def bdr():
        s = Side(style="thin", color="CCCCCC")
        return Border(left=s, right=s, top=s, bottom=s)

    HDR_FILL = fill("1F3864"); COL_FILL = fill("BDD7EE")
    EVEN_FILL = fill("EBF3FB"); ODD_FILL = fill("FFFFFF")

    ncols = len(headers)
    last_col_letter = chr(ord("A") + ncols - 1)

    ws.merge_cells(f"A1:{last_col_letter}1")
    c = ws["A1"]
    c.value = title
    c.font = Font(bold=True, color="FFFFFF", size=12, name="Calibri")
    c.fill = HDR_FILL; c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    if subtitle:
        ws.merge_cells(f"A2:{last_col_letter}2")
        c2 = ws["A2"]
        c2.value = subtitle
        c2.font = Font(italic=True, color="555555", size=9, name="Calibri")
        c2.fill = fill("D9E8F5"); c2.alignment = Alignment(horizontal="left")
        ws.row_dimensions[2].height = 16
        header_row = 4
    else:
        header_row = 3

    for col, h in enumerate(headers, 1):
        hc = ws.cell(header_row, col, h)
        hc.font = Font(bold=True, color="1F3864", size=9, name="Calibri")
        hc.fill = COL_FILL; hc.border = bdr()
        hc.alignment = Alignment(horizontal="center")
    ws.row_dimensions[header_row].height = 18

    row = header_row + 1
    for i, r in enumerate(rows):
        bg = EVEN_FILL if i % 2 == 0 else ODD_FILL
        for col, val in enumerate(r, 1):
            cell = ws.cell(row, col, val if val not in (None, "") else "—")
            cell.font = Font(size=9, name="Calibri")
            cell.fill = bg; cell.border = bdr()
        row += 1

    if not rows:
        ws.merge_cells(f"A{row}:{last_col_letter}{row}")
        ws.cell(row, 1, "No records for the selected filters").font = Font(italic=True, size=9, color="999999")

    for col_idx in range(1, ncols + 1):
        col_letter = chr(ord("A") + col_idx - 1)
        ws.column_dimensions[col_letter].width = 22

    output = BytesIO(); wb.save(output); output.seek(0)
    return output


def _build_xlsx(title: str, headers: list, rows: list, filename: str, subtitle: str = ""):
    """Build xlsx and return a streaming HTTP response (download)."""
    output = _xlsx_bytes(title, headers, rows, subtitle)
    return StreamingResponse(output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


# ── Individual Time Report — specialised 2-sheet builder ─────────────────────
def _build_individual_time_xlsx(
    headers: list, keys: list,
    all_rows: list,  # each: {values, row_type, entry_hours, day_total_hours, date}
    start: date_cls, end: date_cls, employee_name: str,
) -> BytesIO:
    """
    Sheet 1 — Summary: totals by work type, holiday/leave days, avg hours.
    Sheet 2 — Time Log: colour-coded rows + hours column highlights.
    Returns raw BytesIO so callers can either stream or attach to email.
    """
    wb = openpyxl.Workbook()

    def fill(hex_c): return PatternFill("solid", fgColor=hex_c)
    def bdr():
        s = Side(style="thin", color="CCCCCC")
        return Border(left=s, right=s, top=s, bottom=s)

    HDR_FILL = fill("1F3864")
    COL_FILL = fill("BDD7EE")

    # ── Sheet 1: Summary ─────────────────────────────────────────────────────
    ws_sum = wb.active
    ws_sum.title = "Summary"

    ws_sum.merge_cells("A1:D1")
    t = ws_sum["A1"]
    t.value = "Individual Time Report — Summary"
    t.font = Font(bold=True, color="FFFFFF", size=13, name="Calibri")
    t.fill = HDR_FILL; t.alignment = Alignment(horizontal="left", vertical="center")
    ws_sum.row_dimensions[1].height = 26

    meta = [("Employee", employee_name or "All Employees"),
            ("Period",   f"{start} → {end}"),
            ("Generated", _dt.utcnow().strftime("%Y-%m-%d %H:%M UTC"))]
    for i, (k, v) in enumerate(meta, 2):
        ws_sum.cell(i, 1).value = k
        ws_sum.cell(i, 1).font = Font(bold=True, size=9, color="444444", name="Calibri")
        ws_sum.cell(i, 2).value = v
        ws_sum.cell(i, 2).font = Font(size=9, name="Calibri")
        ws_sum.row_dimensions[i].height = 15

    shdr_row = len(meta) + 3   # row 6
    for col, h in enumerate(["Category", "Count / Days", "Hours"], 1):
        c = ws_sum.cell(shdr_row, col)
        c.value = h
        c.font = Font(bold=True, color="1F3864", size=9, name="Calibri")
        c.fill = COL_FILL; c.border = bdr()
        c.alignment = Alignment(horizontal="center")
    ws_sum.row_dimensions[shdr_row].height = 18

    # Compute stats
    from collections import defaultdict
    work_hrs: dict = defaultdict(float)
    holiday_dates: set = set()
    leave_dates: set = set()
    perm_hrs = 0.0
    for r in all_rows:
        t_type = r["row_type"]; eh = r.get("entry_hours", 0) or 0
        if t_type == "Holiday":      holiday_dates.add(r["date"])
        elif t_type == "Leave":      leave_dates.add(r["date"])
        elif t_type == "Permission": perm_hrs += eh
        else:                        work_hrs[t_type] += eh

    total_work_hours = sum(work_hrs.values())
    total_period_days = (end - start).days + 1
    # Count working days per employee (user_id, date) — dividing combined hours
    # of several people by distinct dates inflated the average (e.g. 15.7h/day).
    work_days_set = {(r.get("user_id"), r["date"]) for r in all_rows
                     if r["row_type"] not in ("Holiday", "Leave", "Permission")}
    avg_hours = round(total_work_hours / len(work_days_set), 1) if work_days_set else 0.0

    TYPE_COLOR_SUM = {
        "Billable Work":      "E2EFDA", "Non-Billable Work": "FCE4D6",
        "Training":           "DAE8FC", "No Work":           "F2F2F2",
        "R&D":                "DAD8F5", "BD":                "FFF0CC",
        "Public Holidays":    "FFF2CC", "Approved Leave":    "EDD9F7",
        "Permissions (hrs)":  "FDE7E9",
    }
    display_map = {
        "Billable": "Billable Work", "Non-Billable": "Non-Billable Work",
        "Training": "Training",      "No Work":      "No Work",
        "R&D":      "R&D",           "BD":           "BD",
    }
    sum_rows_data = [(display_map.get(k, k), "—", round(v, 2))
                     for k, v in work_hrs.items()]
    sum_rows_data += [
        ("Public Holidays",    len(holiday_dates), "—"),
        ("Approved Leave",     len(leave_dates),   "—"),
        ("Permissions (hrs)",  "—",                round(perm_hrs, 2)),
        ("Total Days in Period", total_period_days, "—"),
    ]

    for i, (cat, cnt, hrs) in enumerate(sum_rows_data, shdr_row + 1):
        bg = fill(TYPE_COLOR_SUM.get(cat, "FFFFFF"))
        for col, val in enumerate([cat, cnt, hrs], 1):
            cell = ws_sum.cell(i, col)
            cell.value = val; cell.fill = bg; cell.border = bdr()
            cell.font = Font(size=9, name="Calibri")
            if col > 1: cell.alignment = Alignment(horizontal="center")
        ws_sum.row_dimensions[i].height = 16

    tot_row = shdr_row + len(sum_rows_data) + 1
    for col, val in enumerate(["Total Hours Logged", "—", round(total_work_hours, 2)], 1):
        c = ws_sum.cell(tot_row, col)
        c.value = val; c.fill = fill("1F3864"); c.border = bdr()
        c.font = Font(bold=True, color="FFFFFF", size=9, name="Calibri")
        if col > 1: c.alignment = Alignment(horizontal="center")
    avg_row = tot_row + 1
    for col, val in enumerate(["Avg Hours / Working Day", "—", avg_hours], 1):
        c = ws_sum.cell(avg_row, col)
        c.value = val; c.fill = fill("2D5A8E"); c.border = bdr()
        c.font = Font(bold=True, color="FFFFFF", size=9, name="Calibri")
        if col > 1: c.alignment = Alignment(horizontal="center")

    # Colour legend in summary
    leg_row = avg_row + 2
    ws_sum.merge_cells(f"A{leg_row}:D{leg_row}")
    ws_sum.cell(leg_row, 1).value = "Colour Legend — Time Log sheet:"
    ws_sum.cell(leg_row, 1).font = Font(bold=True, size=8, color="444444", name="Calibri")
    legend_items = [
        ("Billable",     "E2EFDA"), ("Non-Billable", "FCE4D6"), ("Training", "DAE8FC"),
        ("No Work",      "F2F2F2"), ("R&D / BD",     "DAD8F5"), ("Holiday",  "FFF2CC"),
        ("Leave",        "EDD9F7"), ("Hours < 7h",   "FFCCCC"), ("Hours ≥ 7h","C6EFCE"),
    ]
    for li, (label, hex_c) in enumerate(legend_items):
        ri = leg_row + 1 + li
        ws_sum.cell(ri, 1).value = "  "; ws_sum.cell(ri, 1).fill = fill(hex_c)
        ws_sum.cell(ri, 1).border = bdr()
        ws_sum.cell(ri, 2).value = label
        ws_sum.cell(ri, 2).font = Font(size=8, name="Calibri")
        ws_sum.row_dimensions[ri].height = 14

    for col_letter, w in zip("ABCD", [28, 15, 15, 15]):
        ws_sum.column_dimensions[col_letter].width = w

    # ── Sheet 2: Time Log ─────────────────────────────────────────────────────
    # Multi-employee report → prepend an "Employee" column so rows from
    # different people on the same date are distinguishable.
    if any(r.get("employee") for r in all_rows):
        headers = ["Employee"] + list(headers)
        keys = ["employee"] + list(keys)
        all_rows = [{**r, "values": [r.get("employee") or "—"] + list(r["values"])}
                    for r in all_rows]

    ws = wb.create_sheet("Time Log")
    ncols = len(headers)
    last_col = chr(ord("A") + ncols - 1)

    ws.merge_cells(f"A1:{last_col}1")
    c = ws["A1"]
    c.value = "Individual Time Report — Time Log"
    c.font = Font(bold=True, color="FFFFFF", size=12, name="Calibri")
    c.fill = HDR_FILL; c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    ws.merge_cells(f"A2:{last_col}2")
    c2 = ws["A2"]
    c2.value = (f"Period: {start} → {end}" +
                (f"   |   Employee: {employee_name}" if employee_name else ""))
    c2.font = Font(italic=True, color="555555", size=9, name="Calibri")
    c2.fill = fill("D9E8F5"); c2.alignment = Alignment(horizontal="left")
    ws.row_dimensions[2].height = 16

    ws.merge_cells(f"A3:{last_col}3")
    ws.cell(3, 1).value = (
        "🟢 Billable   🟠 Non-Billable   🔵 Training   🟣 Leave   🟡 Holiday   "
        "⬜ No Work   🔴 Hours < 7h/day   🟩 Hours ≥ 7h/day"
    )
    ws.cell(3, 1).font = Font(size=7.5, italic=True, color="555555", name="Calibri")
    ws.cell(3, 1).fill = fill("F5F5F5")
    ws.row_dimensions[3].height = 13

    for col, h in enumerate(headers, 1):
        hc = ws.cell(4, col, h)
        hc.font = Font(bold=True, color="1F3864", size=9, name="Calibri")
        hc.fill = COL_FILL; hc.border = bdr()
        hc.alignment = Alignment(horizontal="center")
    ws.row_dimensions[4].height = 18

    hours_col_1b = (keys.index("hours") + 1) if "hours" in keys else None

    data_row = 5
    for r in all_rows:
        row_type = r["row_type"]
        row_hex  = ROW_COLORS.get(row_type, "FFFFFF")
        values   = r["values"]
        day_tot  = r.get("day_total_hours", 0) or 0
        for col, val in enumerate(values, 1):
            cell = ws.cell(data_row, col, val if val not in (None, "") else "—")
            cell.font = Font(size=9, name="Calibri"); cell.border = bdr()
            if hours_col_1b and col == hours_col_1b \
                    and row_type not in ("Holiday", "Leave", "Permission"):
                h_fill = HOURS_LOW_FILL if isinstance(day_tot, (int, float)) and day_tot < MIN_DAILY_HOURS else HOURS_HIGH_FILL
                cell.fill = fill(h_fill)
            else:
                cell.fill = fill(row_hex)
        data_row += 1

    if not all_rows:
        ws.merge_cells(f"A5:{last_col}5")
        ws.cell(5, 1).value = "No records for the selected filters."
        ws.cell(5, 1).font = Font(italic=True, size=9, color="999999", name="Calibri")

    col_widths = {"employee": 22, "date": 14, "project": 24, "milestone": 22, "task": 22,
                  "description": 30, "billable": 20, "hours": 14, "notes": 28}
    for i, k in enumerate(keys):
        ws.column_dimensions[chr(ord("A") + i)].width = col_widths.get(k, 20)

    output = BytesIO(); wb.save(output); output.seek(0)
    return output


def _period_label(start, end):
    return f"Period: {start}" if start == end else f"Period: {start} → {end}"


# ── 1. Individual Time Report ─────────────────────────────────────────────────

def _report_employee_name(db: Session, user_id: Optional[int], user_ids: Optional[str]) -> str:
    """Display name for the report header: one name, 'Multiple Employees', or ''."""
    if user_ids:
        ids = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]
        if len(ids) == 1:
            emp = db.query(User).filter_by(id=ids[0]).first()
            return emp.name if emp else ""
        return "Multiple Employees" if len(ids) > 1 else ""
    if user_id:
        emp = db.query(User).filter_by(id=user_id).first()
        return emp.name if emp else ""
    return ""


def _resolve_individual_time_rows(db: Session, start: date_cls, end: date_cls,
                                   user_id: Optional[int], project_id: Optional[int],
                                   work_type: Optional[str], is_billable: Optional[bool],
                                   keys: list,
                                   user_ids: Optional[str] = None) -> list:
    """
    Build the enriched row list for the individual time report.
    Returns a list of dicts: {values: [...], row_type: str, entry_hours: float,
                               day_total_hours: float, date: date_cls}
    Includes regular WorkHours entries + holiday rows + approved leave rows.
    user_ids (comma-sep string) takes precedence over single user_id for multi-select.
    """
    # Resolve user filter: multi-select string takes precedence
    _uid_list = None
    if user_ids:
        _uid_list = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]
    elif user_id:
        _uid_list = [user_id]

    # ── WorkHours entries ─────────────────────────────────────────────────────
    q = db.query(WorkHours).filter(WorkHours.date >= start, WorkHours.date <= end)
    if _uid_list:  q = q.filter(WorkHours.user_id.in_(_uid_list))
    if project_id: q = q.filter(WorkHours.project_id == project_id)
    if work_type:  q = q.filter(WorkHours.work_type == work_type)
    elif is_billable is not None: q = q.filter(WorkHours.is_billable == is_billable)
    entries = q.order_by(WorkHours.date).all()

    proj_names = _project_names(db, (w.project_id for w in entries))

    # Holiday dates — needed up front so redundant 0h "No Work" entries logged
    # on a holiday/weekend can be dropped (the Holiday row already covers them;
    # keeping both made every such date appear twice).
    hq = db.query(Holiday).filter(Holiday.date >= start, Holiday.date <= end)
    if project_id:
        hq = hq.filter((Holiday.project_id == project_id) | (Holiday.project_id == None))
    else:
        hq = hq.filter(Holiday.project_id == None)
    holidays = hq.all()
    holiday_date_set = {h.date for h in holidays}
    entries = [w for w in entries
               if not (w.date in holiday_date_set and not (w.hours_spent or 0))]

    # Which employees does this report cover? When it spans more than one,
    # rows are tagged with the employee name (an "Employee" column is added
    # by the xlsx builder) — otherwise rows from different people on the
    # same date look like duplicated dates.
    report_uids = sorted(set(_uid_list) if _uid_list else {w.user_id for w in entries})
    multi_employee = len(report_uids) > 1
    emp_names = _user_names(db, report_uids) if multi_employee else {}

    # Pre-compute daily totals PER EMPLOYEE to drive hours-cell colouring
    # (previously summed across everyone, so 3 people × 8h showed as 24h/day).
    from collections import defaultdict
    day_totals: dict = defaultdict(float)
    for w in entries:
        day_totals[(w.user_id, w.date)] += (w.hours_spent or 0)

    # Batch milestone/task lookups
    cm_ids = {w.custom_milestone_id for w in entries if w.custom_milestone_id}
    mr_ids = {w.milestone_report_id for w in entries if w.milestone_report_id}
    ct_ids = {w.custom_task_id for w in entries if w.custom_task_id}
    cm_map = {cm.id: cm for cm in db.query(CustomMilestone).filter(CustomMilestone.id.in_(cm_ids)).all()} if cm_ids else {}
    mr_map = {mr.id: mr for mr in db.query(MilestoneReport).filter(MilestoneReport.id.in_(mr_ids)).all()} if mr_ids else {}
    ct_map = {ct.id: ct for ct in db.query(CustomTask).filter(CustomTask.id.in_(ct_ids)).all()} if ct_ids else {}

    all_rows: list = []
    for w in entries:
        pname = proj_names.get(w.project_id) if w.project_id else None

        milestone_name = None; milestone_desc = None
        if w.custom_milestone_id and w.custom_milestone_id in cm_map:
            cm = cm_map[w.custom_milestone_id]
            milestone_name = cm.name; milestone_desc = cm.description
        if not milestone_name and w.milestone_report_id and w.milestone_report_id in mr_map:
            milestone_name = mr_map[w.milestone_report_id].report_name

        task_name = None
        if w.custom_task_id and w.custom_task_id in ct_map:
            task_name = ct_map[w.custom_task_id].name
        if not task_name and w.task_name:
            task_name = w.task_name

        wtype = w.work_type if w.work_type else ("Billable" if (w.is_billable if w.is_billable is not None else True) else "Non-Billable")

        val_map = {
            "date":        str(w.date),
            "project":     pname if pname is not None else "📋 General",
            "milestone":   milestone_name or "—",
            "task":        task_name or "",
            "description": milestone_desc or "—",
            "billable":    wtype,
            "hours":       w.hours_spent or 0,
            "notes":       w.notes or "",
        }
        all_rows.append({
            "date":            w.date,
            "user_id":         w.user_id,
            "employee":        emp_names.get(w.user_id, "—") if multi_employee else None,
            "values":          [val_map.get(k, "—") for k in keys],
            "row_type":        wtype,
            "entry_hours":     w.hours_spent or 0,
            "day_total_hours": day_totals[(w.user_id, w.date)],
        })

    # ── Holiday rows (global + project-specific) ───────────────────────────────
    # One row per date for a single-employee report; one per employee per date
    # when the report covers several people, so each person's block is complete.
    holiday_targets = report_uids if multi_employee else [None]
    for h in holidays:
        for huid in holiday_targets:
            val_map = {
                "date":        str(h.date),
                "project":     "🏖️ Public Holiday",
                "milestone":   "—",
                "task":        "—",
                "description": h.name or "Holiday",
                "billable":    "Holiday",
                "hours":       "—",
                "notes":       "Public Holiday",
            }
            all_rows.append({
                "date":            h.date,
                "user_id":         huid,
                "employee":        emp_names.get(huid, "—") if multi_employee else None,
                "values":          [val_map.get(k, "—") for k in keys],
                "row_type":        "Holiday",
                "entry_hours":     0,
                "day_total_hours": 0,
            })

    # ── Approved Leave rows ────────────────────────────────────────────────────
    if _uid_list:
        lq = db.query(LeaveRequest).filter(
            LeaveRequest.user_id.in_(_uid_list),
            LeaveRequest.date_from <= end,
            LeaveRequest.date_to >= start,
            LeaveRequest.status == "Approved",
        )
        for lv in lq.all():
            cur = max(lv.date_from, start)
            until = min(lv.date_to, end)
            while cur <= until:
                val_map = {
                    "date":        str(cur),
                    "project":     "🌴 Leave",
                    "milestone":   "—",
                    "task":        "—",
                    "description": lv.reason or "Approved Leave",
                    "billable":    "Leave",
                    "hours":       "—",
                    "notes":       f"Leave ({lv.leave_type or 'Approved'})",
                }
                all_rows.append({
                    "date":            cur,
                    "user_id":         lv.user_id,
                    "employee":        emp_names.get(lv.user_id, "—") if multi_employee else None,
                    "values":          [val_map.get(k, "—") for k in keys],
                    "row_type":        "Leave",
                    "entry_hours":     0,
                    "day_total_hours": 0,
                })
                cur += timedelta(days=1)

    # ── Approved Permission rows ───────────────────────────────────────────────
    if _uid_list:
        perm_q = db.query(Permission).filter(
            Permission.user_id.in_(_uid_list),
            Permission.date >= start,
            Permission.date <= end,
            Permission.status == "Approved",
        )
        for perm in perm_q.all():
            val_map = {
                "date":        str(perm.date),
                "project":     "⏱️ Permission",
                "milestone":   "—",
                "task":        "—",
                "description": perm.reason or "Permission",
                "billable":    "Permission",
                "hours":       perm.hours or "—",
                "notes":       "Permission approved",
            }
            all_rows.append({
                "date":            perm.date,
                "user_id":         perm.user_id,
                "employee":        emp_names.get(perm.user_id, "—") if multi_employee else None,
                "values":          [val_map.get(k, "—") for k in keys],
                "row_type":        "Permission",
                "entry_hours":     perm.hours or 0,
                "day_total_hours": 0,
            })

    # Sort: group by employee (multi-employee reports), then by date, then
    # work entries before Holiday/Leave/Permission rows on the same date.
    TYPE_ORDER = {"Holiday": 1, "Leave": 2, "Permission": 3}
    all_rows.sort(key=lambda r: (r.get("employee") or "", r["date"],
                                 TYPE_ORDER.get(r["row_type"], 0)))
    return all_rows


@router.get("/individual-time")
def individual_time_report(start_date: Optional[str] = None, end_date: Optional[str] = None,
                            user_id: Optional[int] = None, user_ids: Optional[str] = None,
                            project_id: Optional[int] = None,
                            work_type: Optional[str] = None, is_billable: Optional[bool] = None,
                            columns: Optional[str] = None,
                            db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    start, end = _resolve_range(start_date, end_date)
    keys, headers = _resolve_columns("individual_time", columns)

    employee_name = _report_employee_name(db, user_id, user_ids)

    # user_ids (multi-select from the Reports tab) was previously not accepted
    # here, so the employee filter was silently dropped and the download mixed
    # every employee's entries together — making dates/hours look duplicated.
    all_rows = _resolve_individual_time_rows(
        db, start, end, user_id, project_id, work_type, is_billable, keys,
        user_ids=user_ids)

    output = _build_individual_time_xlsx(headers, keys, all_rows, start, end, employee_name)
    filename = f"individual-time-report-{start}-to-{end}.xlsx"
    return StreamingResponse(output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


# ── Email request model + endpoint ────────────────────────────────────────────
import re as _re
_EMAIL_RE = _re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _split_emails(raw: Optional[str]) -> list:
    """'a@x.com, b@y.com; c@z.com' → unique, order-preserving list."""
    if not raw:
        return []
    seen, out = set(), []
    for part in _re.split(r"[,;\s]+", raw):
        e = part.strip()
        if e and e.lower() not in seen:
            seen.add(e.lower()); out.append(e)
    return out

class ReportEmailRequest(BaseModel):
    report_type: str          # "individual_time" only for now
    to_email: str                      # one or more addresses, comma/semicolon separated
    cc_email: Optional[str] = None     # optional CC — one or more addresses, comma/semicolon separated
    start_date: Optional[str] = None
    end_date:   Optional[str] = None
    user_id:    Optional[int] = None
    user_ids:   Optional[str] = None   # comma-separated list of user IDs (multi-select)
    project_id: Optional[int] = None
    work_type:  Optional[str] = None
    is_billable: Optional[bool] = None
    columns:    Optional[str] = None
    note:       Optional[str] = None   # optional personal message from sender


@router.post("/email")
def send_report_via_email(
    body: ReportEmailRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.report_type != "individual_time":
        raise HTTPException(400, "Only 'individual_time' report type supports email sending currently.")

    to_list = _split_emails(body.to_email)
    cc_list = [e for e in _split_emails(body.cc_email) if e.lower() not in {t.lower() for t in to_list}]
    bad = [e for e in to_list + cc_list if not _EMAIL_RE.match(e)]
    if bad:
        raise HTTPException(400, f"Invalid email address: {', '.join(bad)}")
    if not to_list:
        raise HTTPException(400, "Please enter at least one recipient email address.")

    start, end = _resolve_range(body.start_date, body.end_date)
    keys, headers = _resolve_columns("individual_time", body.columns)

    employee_name = _report_employee_name(db, body.user_id, body.user_ids)

    all_rows = _resolve_individual_time_rows(
        db, start, end, body.user_id, body.project_id, body.work_type, body.is_billable, keys,
        user_ids=body.user_ids)

    xlsx_bytes_io = _build_individual_time_xlsx(headers, keys, all_rows, start, end, employee_name)
    xlsx_bytes = xlsx_bytes_io.getvalue()

    filename = f"individual-time-report-{start}-to-{end}.xlsx"
    period = f"{start} to {end}"
    sender_name = current_user.name if current_user.name else current_user.email

    sent = send_report_email(
        to=to_list,
        cc=cc_list,
        report_name="Individual Time Report",
        period=period,
        employee_name=employee_name or sender_name,
        sender_name=sender_name,
        xlsx_bytes=xlsx_bytes,
        filename=filename,
        note=body.note,
    )
    if not sent:
        raise HTTPException(502, "Email could not be sent. Please try again or check the mail settings.")
    msg = f"Report emailed to {', '.join(to_list)}"
    if cc_list:
        msg += f" (CC: {', '.join(cc_list)})"
    return {"success": True, "message": msg, "to": to_list, "cc": cc_list}


# ── 2. Leave Report ────────────────────────────────────────────────────────────
@router.get("/leave")
def leave_report(start_date: Optional[str] = None, end_date: Optional[str] = None,
                  user_id: Optional[int] = None, user_ids: Optional[str] = None,
                  columns: Optional[str] = None,
                  db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    start, end = _resolve_range(start_date, end_date)
    keys, headers = _resolve_columns("leave", columns)

    q = db.query(LeaveRequest).filter(LeaveRequest.date_from <= end, LeaveRequest.date_to >= start,
                                       LeaveRequest.status == "Approved")
    if user_ids:
        _ids = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]
        if _ids: q = q.filter(LeaveRequest.user_id.in_(_ids))
    elif user_id: q = q.filter(LeaveRequest.user_id == user_id)
    leaves = q.order_by(LeaveRequest.date_from).all()

    names = _user_names(db, (l.user_id for l in leaves))
    rows = []
    for l in leaves:
        uname = names.get(l.user_id)
        days = (l.date_to - l.date_from).days + 1 if l.date_from and l.date_to else 0
        values = {
            "employee": uname if uname is not None else "—",
            "leave_reason": l.reason,
            "leave_start_date": str(l.date_from) if l.date_from else "—",
            "leave_end_date": str(l.date_to) if l.date_to else "—",
            "leave_days": days,
        }
        rows.append([values[k] for k in keys])

    return _build_xlsx("Leave Report", headers, rows,
                        f"leave-report-{start}-to-{end}.xlsx", _period_label(start, end) + " | Approved leave only")


# ── 3. Overtime Report ─────────────────────────────────────────────────────────
@router.get("/overtime")
def overtime_report(start_date: Optional[str] = None, end_date: Optional[str] = None,
                     user_id: Optional[int] = None, user_ids: Optional[str] = None,
                     project_id: Optional[int] = None, columns: Optional[str] = None,
                     db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    start, end = _resolve_range(start_date, end_date)
    keys, headers = _resolve_columns("overtime", columns)

    # Only the three columns needed — avoids building full ORM objects.
    q = db.query(WorkHours.user_id, WorkHours.date, WorkHours.hours_spent)\
        .filter(WorkHours.date >= start, WorkHours.date <= end)
    if user_ids:
        _ids = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]
        if _ids: q = q.filter(WorkHours.user_id.in_(_ids))
    elif user_id: q = q.filter(WorkHours.user_id == user_id)
    if project_id: q = q.filter(WorkHours.project_id == project_id)
    entries = q.all()

    # Worked-hours-only basis: sum hours_spent per (user, date), ignoring
    # permission hours, then flag any day over the 7h/day minimum.
    totals = {}
    for w in entries:
        key = (w.user_id, w.date)
        totals[key] = totals.get(key, 0) + (w.hours_spent or 0)

    names = _user_names(db, (uid for (uid, d), h in totals.items() if h > MIN_DAILY_HOURS))
    rows = []
    for (uid, d), hours in sorted(totals.items(), key=lambda kv: kv[0][1]):
        if hours > MIN_DAILY_HOURS:
            uname = names.get(uid)
            values = {
                "employee": uname if uname is not None else "—",
                "start_date": str(d), "end_date": str(d),
                "hours_worked": round(hours, 2),
                "overtime_hours": round(hours - MIN_DAILY_HOURS, 2),
            }
            rows.append([values[k] for k in keys])

    subtitle = _period_label(start, end) + f" | Threshold: >{MIN_DAILY_HOURS}h/day worked"
    return _build_xlsx("Overtime Report", headers, rows, f"overtime-report-{start}-to-{end}.xlsx", subtitle)


# ── 4. Holiday Report ──────────────────────────────────────────────────────────
@router.get("/holiday")
def holiday_report(start_date: Optional[str] = None, end_date: Optional[str] = None,
                    project_id: Optional[int] = None, holiday_name: Optional[str] = None,
                    columns: Optional[str] = None,
                    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    start, end = _resolve_range(start_date, end_date)
    keys, headers = _resolve_columns("holiday", columns)

    q = db.query(Holiday).filter(Holiday.date >= start, Holiday.date <= end)
    if project_id: q = q.filter((Holiday.project_id == project_id) | (Holiday.project_id.is_(None)))
    if holiday_name: q = q.filter(Holiday.name == holiday_name)
    holidays = q.order_by(Holiday.date).all()

    rows = []
    for h in holidays:
        values = {"start_date": str(h.date), "end_date": str(h.date), "holiday_name": h.name}
        rows.append([values[k] for k in keys])

    return _build_xlsx("Holiday Report", headers, rows, f"holiday-report-{start}-to-{end}.xlsx", _period_label(start, end))


# ── 5. Permission Report ───────────────────────────────────────────────────────
@router.get("/permission")
def permission_report(start_date: Optional[str] = None, end_date: Optional[str] = None,
                       user_id: Optional[int] = None, user_ids: Optional[str] = None,
                       columns: Optional[str] = None,
                       db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    start, end = _resolve_range(start_date, end_date)
    keys, headers = _resolve_columns("permission", columns)

    q = db.query(Permission).filter(Permission.date >= start, Permission.date <= end,
                                     Permission.status == "Approved")
    if user_ids:
        _ids = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]
        if _ids: q = q.filter(Permission.user_id.in_(_ids))
    elif user_id: q = q.filter(Permission.user_id == user_id)
    perms = q.order_by(Permission.date).all()

    names = _user_names(db, (p.user_id for p in perms))
    rows = []
    for p in perms:
        uname = names.get(p.user_id)
        values = {"employee": uname if uname is not None else "—", "start_date": str(p.date), "end_date": str(p.date),
                  "hours": p.hours or 0, "permission_reason": p.reason}
        rows.append([values[k] for k in keys])

    return _build_xlsx("Permission Report", headers, rows,
                        f"permission-report-{start}-to-{end}.xlsx", _period_label(start, end) + " | Approved permissions only")
