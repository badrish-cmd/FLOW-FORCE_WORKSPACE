"""PPIC kept simple: S_NO, DATE, PID, TASK_NAME, FOLLOW_UP_DATE, STATUS, REMARKS, INITIAL_MAIL, ALERT_MAIL.
Reshape PPIC tables made with the first (15-column) version; user-added columns are kept after these."""
from django.db import migrations

NEW = [
    ("S_NO", "NUMBER", True, None),
    ("DATE", "DATE", True, None),
    ("PID", "TEXT", False, None),
    ("TASK_NAME", "TEXT", True, None),
    ("FOLLOW_UP_DATE", "DATE", True, None),
    ("STATUS", "DROPDOWN", False, "Planning,In progress,On hold,Completed"),
    ("REMARKS", "TEXT", False, None),
    ("INITIAL_MAIL", "TEXT", True, None),
    ("ALERT_MAIL", "TEXT", True, None),
]
DROPPED = ["PROJECT_DESCRIPTION", "PLAN_START_DATE", "PLAN_END_DATE", "PIC", "SITE_VISIT", "DOCUMENTATION"]


def simplify(apps, schema_editor):
    Table = apps.get_model("tables", "Table")
    Column = apps.get_model("tables", "Column")
    for table in Table.objects.filter(job_type="PPIC"):
        cols = {c.name: c for c in Column.objects.filter(table=table)}
        for name in DROPPED:
            c = cols.pop(name, None)
            if c and c.is_system_column:
                c.delete()
        if "CUSTOMER_NAME" in cols and "TASK_NAME" not in cols:
            c = cols.pop("CUSTOMER_NAME")
            c.name = "TASK_NAME"
            c.save(update_fields=["name"])
            cols["TASK_NAME"] = c
        pos = 0
        for pos, (name, dtype, mandatory, opts) in enumerate(NEW, 1):
            c = cols.pop(name, None)
            if c is None:
                Column.objects.create(table=table, name=name, data_type=dtype, is_mandatory=mandatory,
                                      is_system_column=True, position=pos, options=opts)
            else:
                c.position, c.is_system_column, c.is_mandatory = pos, True, mandatory
                c.save(update_fields=["position", "is_system_column", "is_mandatory"])
        for c in sorted(cols.values(), key=lambda c: c.position):     # user-added columns after
            pos += 1
            c.position = pos
            c.save(update_fields=["position"])


class Migration(migrations.Migration):

    dependencies = [("tables", "0017_ppic_site_visit_inactive")]

    operations = [migrations.RunPython(simplify, migrations.RunPython.noop)]
