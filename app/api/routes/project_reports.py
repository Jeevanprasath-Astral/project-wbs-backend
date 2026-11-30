"""Project-level Report exports.

Two Excel report exports spanning all projects (global scope):

  1. Budgeted vs Actual Hours Report — one row per CustomMilestone, with
     Budgeted Hours computed as SUM(subtask.estimated_hours) under the
     milestone and Actual Hours as SUM(work_hours.hours_spent) that reference
     this milestone's tree (milestone-level + task-level + subtask-level +
     activity-level work hours).

  2. Timeline Report — one row per CustomMilestone showing planned vs actual
     end dates and the free-text Schedule Variance Reason field, useful for
     identifying and explaining schedule deviations.

Both endpoints accept data-filter query params that narrow which milestones
appear in the output (project_id, assignee, team_id, status, start_date,
end_date). start_date/end_date filter on coalesce(actual_start, planned_start) /
coalesce(actual_end, planned_end) for the Budgeted report so milestones with no
actual dates still appear; the Timeline report filters on planned_end.

Mirrors the openpyxl → BytesIO → StreamingResponse convention from
timesheet_reports.py.
"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, case
from typing import Optional
from datetime import date as date_cls
from io import BytesIO
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

from app.db.database import get_db
from app.models.models import (CustomMilestone, CustomTask, CustomSubtask,
                                Activity, WorkHours, Project, User)
from app.core.deps import get_current_user

router = APIRouter(prefix="/project-reports", tags=["Project Reports"])


# ── Shared xlsx builder (same style as timesheet_reports.py) ─────────────────
def _build_xlsx(title: str, headers: list, rows: list, filename: str, subtitle: str = "",
                diff_col: int = None):
    """Build a styled xlsx file.

    diff_col — 1-based column index for a Difference column.  Positive values
    get a green fill, negative values get a red fill.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title[:31] or "Report"

    def fill(hex_c): return PatternFill("solid", fgColor=hex_c)
    def bdr():
        s = Side(style="thin", color="CCCCCC")
        return Border(left=s, right=s, top=s, bottom=s)

    HDR_FILL  = fill("1F3864"); COL_FILL  = fill("BDD7EE")
    EVEN_FILL = fill("EBF3FB"); ODD_FILL  = fill("FFFFFF")
    POS_FILL  = fill("C6EFCE")   # green  — positive Difference
    NEG_FILL  = fill("FFC7CE")   # red    — negative Difference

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
            cell.border = bdr()
            # Difference column: override fill based on sign
            if diff_col and col == diff_col and isinstance(val, (int, float)):
                cell.fill = POS_FILL if val >= 0 else NEG_FILL
                cell.font = Font(size=9, name="Calibri", bold=True,
                                 color="375623" if val >= 0 else "9C0006")
                cell.alignment = Alignment(horizontal="right")
            else:
                cell.fill = bg
        row += 1

    if not rows:
        ws.merge_cells(f"A{row}:{last_col_letter}{row}")
        ws.cell(row, 1, "No records for the selected filters").font = Font(italic=True, size=9, color="999999")

    for col_idx in range(1, ncols + 1):
        col_letter = chr(ord("A") + col_idx - 1)
        ws.column_dimensions[col_letter].width = 22

    output = BytesIO()
    wb.save(output); output.seek(0)
    return StreamingResponse(output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


def _fmt_dt(dt):
    """Return YYYY-MM-DD string or empty string."""
    if not dt:
        return ""
    try:
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return str(dt)[:10]


def _milestone_actual_hours(db: Session, ms_id: int) -> float:
    """Sum actual working hours (hours_spent − buffer_hours) across the full
    milestone hierarchy — matches what Milestone Configuration shows as
    'Total actual hrs'."""
    task_ids = [t.id for t in db.query(CustomTask.id).filter_by(milestone_id=ms_id).all()]
    subtask_ids = [s.id for s in db.query(CustomSubtask.id).filter(
        CustomSubtask.task_id.in_(task_ids)).all()] if task_ids else []
    activity_ids = [a.id for a in db.query(Activity.id).filter(
        Activity.subtask_id.in_(subtask_ids)).all()] if subtask_ids else []

    conditions = [WorkHours.custom_milestone_id == ms_id]
    if task_ids:     conditions.append(WorkHours.custom_task_id.in_(task_ids))
    if subtask_ids:  conditions.append(WorkHours.custom_subtask_id.in_(subtask_ids))
    if activity_ids: conditions.append(WorkHours.activity_id.in_(activity_ids))
    rows = db.query(WorkHours.hours_spent, WorkHours.buffer_hours).filter(
        or_(*conditions)).all()
    total = sum(max((h or 0.0) - (b or 0.0), 0.0) for h, b in rows)
    return round(total, 2)


def _milestone_budgeted_hours(db: Session, ms_id: int) -> float:
    """Sum CustomTask.estimated_hours for all tasks under this milestone.
    Matches what Milestone Configuration shows as 'Total estimated hrs'."""
    task_hrs = db.query(func.coalesce(func.sum(CustomTask.estimated_hours), 0.0))\
        .filter(CustomTask.milestone_id == ms_id).scalar()
    return round(float(task_hrs or 0), 2)


def _bulk_milestone_hours(db: Session, ms_ids):
    """Budgeted and actual hours for many milestones in a fixed number of
    queries (instead of 5 queries per milestone).

    Returns (budgeted, actual) dicts keyed by milestone id. Values match
    _milestone_budgeted_hours / _milestone_actual_hours exactly: each
    WorkHours row is counted once per milestone whose tree it belongs to.
    """
    ms_ids = list({i for i in ms_ids if i is not None})
    if not ms_ids:
        return {}, {}

    budgeted = {mid: 0.0 for mid in ms_ids}
    for mid, total in db.query(
            CustomTask.milestone_id,
            func.coalesce(func.sum(CustomTask.estimated_hours), 0.0))\
            .filter(CustomTask.milestone_id.in_(ms_ids))\
            .group_by(CustomTask.milestone_id).all():
        budgeted[mid] = round(float(total or 0), 2)

    # id -> milestone_id maps for each level of the hierarchy
    task_ms = dict(db.query(CustomTask.id, CustomTask.milestone_id)
                   .filter(CustomTask.milestone_id.in_(ms_ids)).all())
    sub_ms = dict(db.query(CustomSubtask.id, CustomTask.milestone_id)
                  .join(CustomTask, CustomSubtask.task_id == CustomTask.id)
                  .filter(CustomTask.milestone_id.in_(ms_ids)).all())
    act_ms = dict(db.query(Activity.id, CustomTask.milestone_id)
                  .join(CustomSubtask, Activity.subtask_id == CustomSubtask.id)
                  .join(CustomTask, CustomSubtask.task_id == CustomTask.id)
                  .filter(CustomTask.milestone_id.in_(ms_ids)).all())

    task_sq = db.query(CustomTask.id).filter(CustomTask.milestone_id.in_(ms_ids))
    sub_sq = db.query(CustomSubtask.id).join(
        CustomTask, CustomSubtask.task_id == CustomTask.id).filter(
        CustomTask.milestone_id.in_(ms_ids))
    act_sq = db.query(Activity.id).join(
        CustomSubtask, Activity.subtask_id == CustomSubtask.id).join(
        CustomTask, CustomSubtask.task_id == CustomTask.id).filter(
        CustomTask.milestone_id.in_(ms_ids))
    wh_rows = db.query(WorkHours.custom_milestone_id, WorkHours.custom_task_id,
                       WorkHours.custom_subtask_id, WorkHours.activity_id,
                       WorkHours.hours_spent, WorkHours.buffer_hours).filter(or_(
        WorkHours.custom_milestone_id.in_(ms_ids),
        WorkHours.custom_task_id.in_(task_sq.scalar_subquery()),
        WorkHours.custom_subtask_id.in_(sub_sq.scalar_subquery()),
        WorkHours.activity_id.in_(act_sq.scalar_subquery()),
    )).all()

    ms_set = set(ms_ids)
    actual_raw = {mid: 0.0 for mid in ms_ids}
    for cm_id, t_id, s_id, a_id, h, b in wh_rows:
        hrs = max((h or 0.0) - (b or 0.0), 0.0)
        targets = set()
        if cm_id in ms_set:  targets.add(cm_id)
        if t_id in task_ms:  targets.add(task_ms[t_id])
        if s_id in sub_ms:   targets.add(sub_ms[s_id])
        if a_id in act_ms:   targets.add(act_ms[a_id])
        for mid in targets:
            actual_raw[mid] += hrs
    actual = {mid: round(v, 2) for mid, v in actual_raw.items()}
    return budgeted, actual


def _user_role_map(db: Session) -> dict:
    """lower(name) -> role for every user, so the Team column needs no
    per-row query. Mirrors the old case-insensitive ILIKE lookup."""
    roles = {}
    for name, role in db.query(User.name, User.role).order_by(User.id).all():
        if name:
            roles.setdefault(name.lower(), role or "")
    return roles


def _team_of(role_map: dict, assignee: Optional[str]) -> str:
    if not assignee:
        return ""
    return role_map.get(assignee.strip().lower(), "")


def _parse_date(s: Optional[str]):
    if not s:
        return None
    try:
        return date_cls.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, f"Invalid date format '{s}' — use YYYY-MM-DD")


# ── 1. Budgeted vs Actual Hours Report ───────────────────────────────────────
@router.get("/budgeted-vs-actual")
def budgeted_vs_actual_report(
    project_id:  Optional[int] = None,
    assignee:    Optional[str] = None,
    team:        Optional[str] = None,
    status:      Optional[str] = None,
    start_date:  Optional[str] = None,
    end_date:    Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    start = _parse_date(start_date)
    end   = _parse_date(end_date)

    q = db.query(CustomMilestone)
    if project_id:
        q = q.filter(CustomMilestone.project_id == project_id)
    if assignee:
        q = q.filter(CustomMilestone.assignee.ilike(f"%{assignee}%"))
    if status:
        q = q.filter(CustomMilestone.status == status)
    # Filter on planned dates (Start Date and End Date columns show planned dates)
    if start:
        q = q.filter(CustomMilestone.planned_start >= start)
    if end:
        q = q.filter(CustomMilestone.planned_end <= end)

    milestones = q.order_by(CustomMilestone.project_id, CustomMilestone.num).all()

    # Team filter — resolve assignee → user → team name, then compare
    role_map = _user_role_map(db)
    if team:
        milestones = [
            ms for ms in milestones
            if _team_of(role_map, ms.assignee) == team
        ]

    project_ids = list({ms.project_id for ms in milestones})
    projects_map = {p.id: p for p in db.query(Project).filter(Project.id.in_(project_ids)).all()} if project_ids else {}
    budgeted_map, actual_map = _bulk_milestone_hours(db, [ms.id for ms in milestones])

    headers = ["Individual Name", "Project", "Team", "Start Date", "End Date",
               "Budgeted Hours", "Actual Hours", "Difference", "Status"]
    rows = []
    for ms in milestones:
        project = projects_map.get(ms.project_id)
        team_name = _team_of(role_map, ms.assignee)
        budgeted = budgeted_map.get(ms.id, 0.0)
        actual   = actual_map.get(ms.id, 0.0)
        difference = round(budgeted - actual, 2)
        rows.append([
            ms.assignee or "—",
            project.name if project else "—",
            team_name or "—",
            _fmt_dt(ms.planned_start),
            _fmt_dt(ms.planned_end),
            budgeted,
            actual,
            difference,
            ms.status or "—",
        ])

    subtitle_parts = []
    if start_date or end_date:
        subtitle_parts.append(f"Date range: {start_date or '—'} → {end_date or '—'}")
    if project_id:
        p = db.query(Project).filter_by(id=project_id).first()
        if p: subtitle_parts.append(f"Project: {p.name}")
    subtitle = " | ".join(subtitle_parts)

    return _build_xlsx("Budgeted vs Actual Hours Report", headers, rows,
                        "budgeted-vs-actual-report.xlsx", subtitle, diff_col=8)


def _assignee_team(db: Session, assignee: Optional[str]) -> str:
    """Look up the team name for a free-text assignee. Returns '' if not found."""
    if not assignee:
        return ""
    user = db.query(User).filter(User.name.ilike(assignee.strip())).first()
    if not user:
        return ""
    # User.role stores the role label directly ("Functional Consultant",
    # "Technical Team", etc.) — use that as the Team value, not team.name.
    return user.role or ""


# ── 2. Timeline Report ────────────────────────────────────────────────────────
@router.get("/timeline")
def timeline_report(
    project_id:  Optional[int] = None,
    status:      Optional[str] = None,
    start_date:  Optional[str] = None,
    end_date:    Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    start = _parse_date(start_date)
    end   = _parse_date(end_date)

    q = db.query(CustomMilestone)
    if project_id:
        q = q.filter(CustomMilestone.project_id == project_id)
    if status:
        q = q.filter(CustomMilestone.status == status)
    # Date filter on planned_end for the timeline report
    if start:
        q = q.filter(CustomMilestone.planned_end >= start)
    if end:
        q = q.filter(CustomMilestone.planned_end <= end)

    milestones = q.order_by(CustomMilestone.project_id, CustomMilestone.num).all()

    project_ids = list({ms.project_id for ms in milestones})
    projects_map = {p.id: p for p in db.query(Project).filter(Project.id.in_(project_ids)).all()} if project_ids else {}

    headers = ["Milestone", "Project", "Planned End Date", "Actual End Date",
               "Schedule Variance Reason", "Status"]
    rows = []
    for ms in milestones:
        project = projects_map.get(ms.project_id)
        rows.append([
            ms.name,
            project.name if project else "—",
            _fmt_dt(ms.planned_end),
            _fmt_dt(ms.actual_end),
            ms.schedule_variance_reason or "",
            ms.status or "—",
        ])

    subtitle_parts = []
    if start_date or end_date:
        subtitle_parts.append(f"Planned end range: {start_date or '—'} → {end_date or '—'}")
    if project_id:
        p = db.query(Project).filter_by(id=project_id).first()
        if p: subtitle_parts.append(f"Project: {p.name}")
    subtitle = " | ".join(subtitle_parts)

    return _build_xlsx("Timeline Report", headers, rows,
                        "timeline-report.xlsx", subtitle)


# ── 3. JSON preview endpoints (same filters, returns list[dict] not xlsx) ────
@router.get("/budgeted-vs-actual/data")
def budgeted_vs_actual_data(
    project_id:  Optional[int] = None,
    assignee:    Optional[str] = None,
    team:        Optional[str] = None,
    status:      Optional[str] = None,
    start_date:  Optional[str] = None,
    end_date:    Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the same rows as the xlsx export but as JSON — used for the
    in-page preview table so the user can see the data before exporting."""
    start = _parse_date(start_date)
    end   = _parse_date(end_date)

    q = db.query(CustomMilestone)
    if project_id:
        q = q.filter(CustomMilestone.project_id == project_id)
    if assignee:
        q = q.filter(CustomMilestone.assignee.ilike(f"%{assignee}%"))
    if status:
        q = q.filter(CustomMilestone.status == status)
    # Filter on planned dates (Start Date and End Date columns show planned dates)
    if start:
        q = q.filter(CustomMilestone.planned_start >= start)
    if end:
        q = q.filter(CustomMilestone.planned_end <= end)

    milestones = q.order_by(CustomMilestone.project_id, CustomMilestone.num).all()

    role_map = _user_role_map(db)
    if team:
        milestones = [ms for ms in milestones if _team_of(role_map, ms.assignee) == team]

    # Pre-fetch projects and all milestone hours in a fixed number of queries
    project_ids = list({ms.project_id for ms in milestones})
    projects_map = {p.id: p for p in db.query(Project).filter(Project.id.in_(project_ids)).all()} if project_ids else {}
    budgeted_map, actual_map = _bulk_milestone_hours(db, [ms.id for ms in milestones])

    rows = []
    for ms in milestones:
        proj = projects_map.get(ms.project_id)
        team_name = _team_of(role_map, ms.assignee)
        budgeted  = budgeted_map.get(ms.id, 0.0)
        actual    = actual_map.get(ms.id, 0.0)
        rows.append({
            "individual_name":  ms.assignee or "—",
            "project":          proj.name if proj else "—",
            "team":             team_name or "—",
            "start_date":       _fmt_dt(ms.planned_start),
            "end_date":         _fmt_dt(ms.planned_end),
            "budgeted_hours":   budgeted,
            "actual_hours":     actual,
            "difference":       round(budgeted - actual, 2),
            "status":           ms.status or "—",
        })
    return rows


@router.get("/timeline/data")
def timeline_data(
    project_id:  Optional[int] = None,
    status:      Optional[str] = None,
    start_date:  Optional[str] = None,
    end_date:    Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return Timeline report rows as JSON for in-page preview."""
    start = _parse_date(start_date)
    end   = _parse_date(end_date)

    q = db.query(CustomMilestone)
    if project_id:
        q = q.filter(CustomMilestone.project_id == project_id)
    if status:
        q = q.filter(CustomMilestone.status == status)
    if start:
        q = q.filter(CustomMilestone.planned_end >= start)
    if end:
        q = q.filter(CustomMilestone.planned_end <= end)

    milestones = q.order_by(CustomMilestone.project_id, CustomMilestone.num).all()

    project_ids = list({ms.project_id for ms in milestones})
    projects_map = {p.id: p for p in db.query(Project).filter(Project.id.in_(project_ids)).all()} if project_ids else {}

    rows = []
    for ms in milestones:
        proj = projects_map.get(ms.project_id)
        rows.append({
            "milestone":                 ms.name,
            "project":                   proj.name if proj else "—",
            "planned_end_date":          _fmt_dt(ms.planned_end),
            "actual_end_date":           _fmt_dt(ms.actual_end),
            "schedule_variance_reason":  ms.schedule_variance_reason or "",
            "status":                    ms.status or "—",
        })
    return rows


# ── Filter options (feed the frontend dropdowns) ─────────────────────────────
@router.get("/filter-options")
def filter_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return all distinct values used to populate the frontend filter dropdowns."""
    projects = db.query(Project).order_by(Project.name).all()

    # All active users — used to populate the Individual Name dropdown regardless
    # of whether they have been set as a milestone assignee yet.
    all_users = db.query(User).filter(User.is_active == True).order_by(User.name).all()

    statuses = (db.query(CustomMilestone.status)
                  .filter(CustomMilestone.status.isnot(None))
                  .distinct().order_by(CustomMilestone.status).all())

    # Build assignee list from all active users; include their role as "team"
    # so the frontend can auto-populate the Team field when one is selected.
    assignee_list = [
        {"name": u.name, "team": u.role or ""}
        for u in all_users
        if u.name
    ]

    return {
        "projects":  [{"id": p.id, "name": p.name} for p in projects],
        "assignees": assignee_list,
        "statuses":  [s[0] for s in statuses],
    }
