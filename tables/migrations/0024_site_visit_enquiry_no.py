"""Engineer Site Visit: compulsory ENQUIRY_NO column before PID (PID may be empty)."""
from django.db import migrations


def forward(apps, schema_editor):
    Table = apps.get_model("tables", "Table")
    Column = apps.get_model("tables", "Column")
    for t in Table.objects.filter(job_type="SITE_VISIT"):
        if Column.objects.filter(table=t, role="enquiry").exists():
            continue
        pid = Column.objects.filter(table=t, role="pid").first()
        pos = pid.position if pid else 3
        Column.objects.filter(table=t, position__gte=pos).update(position=models_F("position") + 1)
        name = "ENQUIRY_NO" if not Column.objects.filter(table=t, name="ENQUIRY_NO").exists() else "ENQUIRY_NO_"
        Column.objects.create(table=t, name=name, data_type="TEXT", is_mandatory=True, is_system_column=False,
                              position=pos, role="enquiry")


def models_F(f):
    from django.db.models import F
    return F(f)


class Migration(migrations.Migration):
    dependencies = [("tables", "0023_logs_issued_to")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
