"""Engineer Site Visit tables: new column set (start/end date and time, report due, report no., report files),
no mail-flag columns, every column an ordinary renamable column found by its role."""
from django.db import migrations

SPEC = [
    ("S_NO", "NUMBER", False, None, "s_no", ["S_NO"]),
    ("ENTRY_DATE", "DATE", False, None, "entry_date", ["DATE"]),
    ("PID", "TEXT", False, None, "pid", []),
    ("CUSTOMER_NAME", "TEXT", True, None, "customer", []),
    ("SITE_LOCATION", "TEXT", True, None, "site", []),
    ("SALES_PIC", "USER", False, None, "sales_pic", []),
    ("VISIT_TEAM", "TEXT", False, None, "team", []),
    ("VISIT_START_DATE", "DATE", True, None, "visit_start", ["VISIT_DATE"]),
    ("VISIT_START_TIME", "TIME", False, None, "visit_start_time", ["VISIT_TIME"]),
    ("VISIT_END_DATE", "DATE", False, None, "visit_end", []),
    ("VISIT_END_TIME", "TIME", False, None, "visit_end_time", []),
    ("VISIT_PURPOSE", "DROPDOWN", False, "Survey,Installation,SAT,Commissioning,Service,Warranty,Meeting", "purpose", []),
    ("WORK_DONE", "TEXT", False, None, "work_done", []),
    ("PENDING_ACTION", "TEXT", False, None, "pending_action", []),
    ("REPORT_DUE_DATE", "DATE", False, None, "report_due", []),
    ("REPORT_NO", "TEXT", False, None, "report_no", []),
    ("REPORT", "FILE", False, None, "report", []),
    ("NEXT_VISIT_DATE", "DATE", False, None, "next_visit", []),
    ("STATUS", "DROPDOWN", False, "Planned,Visited,Report pending,Closed", "status", []),
    ("REMARKS", "TEXT", False, None, "remarks", []),
]


def forward(apps, schema_editor):
    Table = apps.get_model("tables", "Table")
    Column = apps.get_model("tables", "Column")
    CellValue = apps.get_model("tables", "CellValue")
    for t in Table.objects.filter(job_type="SITE_VISIT"):
        cols = {c.name.upper(): c for c in Column.objects.filter(table=t)}
        for drop in ("INITIAL_MAIL", "ALERT_MAIL"):
            if drop in cols:
                cols.pop(drop).delete()
        used = set()
        for pos, (name, dtype, mand, opts, role, aliases) in enumerate(SPEC, 1):
            c = next((cols[n] for n in [name] + aliases if n in cols and cols[n].id not in used), None)
            if c is None:
                c = Column(table=t)
            elif dtype in ("TIME", "FILE") and c.data_type != dtype and CellValue.objects.filter(column=c).exclude(value=None).exclude(value="").exists():
                dtype = c.data_type          # keep old values readable
            c.name, c.data_type, c.is_mandatory, c.options, c.role = name, dtype, mand, opts, role
            c.is_system_column, c.position = False, pos
            c.save()
            used.add(c.id)
        n = len(SPEC)
        for c in Column.objects.filter(table=t).exclude(id__in=used).order_by("position", "id"):
            n += 1
            c.position, c.is_system_column = n, False
            c.save(update_fields=["position", "is_system_column"])


class Migration(migrations.Migration):
    dependencies = [("tables", "0020_column_role_file_cells")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
