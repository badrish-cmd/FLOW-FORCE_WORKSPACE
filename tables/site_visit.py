"""Engineer Site Visit tables.

Columns are ordinary (any name can be changed); the logic finds them by Column.role:
- the report is due the day after the visit end date (REPORT_DUE_DATE, filled in automatically, can be changed)
- mails: on the visit start date, then daily from the report due date while no report is uploaded
- the row's task is due on the report due date (or the visit start date until an end date is entered)
"""
import datetime

from django.utils import timezone

JOB_TYPE = "SITE_VISIT"
MANDATORY_ROLES = ("enquiry", "customer", "site", "visit_start")
CLOSED = ("CLOSED", "COMPLETED")


def is_site_visit(table):
    return getattr(table, "job_type", "") == JOB_TYPE


def columns_by_role(table):
    return {c.role: c for c in table.columns.all() if c.role}


def col(table, role):
    return columns_by_role(table).get(role)


def col_name(table, role, default=""):
    c = col(table, role)
    return c.name if c else default


def parse_date(v):
    if not v:
        return None
    if isinstance(v, datetime.date):
        return v
    try:
        return datetime.datetime.strptime(str(v).split("T")[0], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_time(v):
    """'09:30' / '9:30' / '09:30:00' -> '09:30'; '' -> ''; anything else -> None (invalid)."""
    v = str(v or "").strip()
    if not v:
        return ""
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.datetime.strptime(v.upper() if "M" in v.upper() else v, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return None


def _values(row):
    """{role: value} for the row."""
    out = {}
    for cell in row.cells.select_related("column").all():
        if cell.column.role:
            out[cell.column.role] = cell.value
    return out


def has_report(row):
    c = col(row.table, "report")
    return bool(c and row.files.filter(column=c).exists())


def _set(row, role, value, user=None):
    from .models import CellValue
    c = col(row.table, role)
    if c:
        CellValue.objects.update_or_create(row=row, column=c, defaults={"value": value, "updated_by": user})
    return c


def sync_row(row, user=None, changed_role=None):
    """After a change: fill the report due date (end date + 1 day) and keep the task's name/date in step."""
    if not is_site_visit(row.table):
        return
    vals = _values(row)
    if changed_role == "visit_end" or (vals.get("visit_end") and not vals.get("report_due")):
        end = parse_date(vals.get("visit_end"))
        due = (end + datetime.timedelta(days=1)).isoformat() if end else None
        _set(row, "report_due", due, user)
        vals["report_due"] = due
    task = getattr(row, "task", None)
    if not task:
        return
    fields = []
    due = parse_date(vals.get("report_due")) or parse_date(vals.get("visit_start"))
    if due and task.due_date != due:
        task.due_date, task.alert_mail_sent = due, False
        fields += ["due_date", "alert_mail_sent"]
    if changed_role == "status":
        st = str(vals.get("status") or "").strip().upper().replace(" ", "_")
        new = "COMPLETED" if st in CLOSED else ("PENDING" if task.status == "COMPLETED" else task.status)
        if new != task.status:
            task.status = new
            fields.append("status")
    if fields:
        task.save(update_fields=fields)


def alert_reasons(task, today=None):
    """Why a mail is due today for this site-visit row: [] when none."""
    today = today or timezone.localdate()
    row = task.row
    vals = {}
    for cell in row.cells.all():
        if cell.column.role:
            vals[cell.column.role] = cell.value
    if str(vals.get("status") or "").strip().upper().replace(" ", "_") in CLOSED:
        return []
    reasons = []
    start = parse_date(vals.get("visit_start"))
    if start == today:
        reasons.append("Site visit starts today")
    due = parse_date(vals.get("report_due"))
    if due and today >= due and not has_report(row):
        reasons.append("Visit report due today" if today == due else f"Visit report overdue (due {due:%d %b %Y})")
    return reasons


def creation_fields(table, cells_data):
    """(name column, date column, name, date string) for a new row; checks the compulsory columns."""
    by_role = columns_by_role(table)
    missing = [c.name for r, c in by_role.items()
               if (c.is_mandatory or r in MANDATORY_ROLES) and not str(cells_data.get(c.name) or "").strip()]
    name_c, date_c = by_role.get("customer"), by_role.get("visit_start")
    return ((name_c.name if name_c else "CUSTOMER_NAME"), (date_c.name if date_c else "VISIT_START_DATE"),
            missing)


def clean_value(column, value):
    """Validate a value for a TIME column; FILE cells are only changed by uploads."""
    if column.data_type == "TIME":
        t = parse_time(value)
        if t is None:
            raise ValueError("Use a time like 09:30")
        return t
    return value


def file_cell_value(row, column):
    return [{"id": f.id, "name": f.name, "url": f"/tables/files/{f.id}/",
             "nas": f.sync_status == "SYNCED", "waiting": f.sync_status in ("PENDING", "FAILED")}
            for f in row.files.filter(column=column)]


def refresh_file_cell(row, column, user=None):
    from .models import CellValue
    val = file_cell_value(row, column)
    CellValue.objects.update_or_create(row=row, column=column, defaults={"value": val, "updated_by": user})
    return val
