"""Tools logs: the ISSUED_BY column is now ISSUED_TO (the person the tool is given to)."""
from django.db import migrations


def forward(apps, schema_editor):
    Column = apps.get_model("tables", "Column")
    for c in Column.objects.filter(table__job_type="LOGS", name="ISSUED_BY"):
        if not Column.objects.filter(table_id=c.table_id, name="ISSUED_TO").exists():
            c.name = "ISSUED_TO"
            c.save(update_fields=["name"])


def backward(apps, schema_editor):
    Column = apps.get_model("tables", "Column")
    Column.objects.filter(table__job_type="LOGS", name="ISSUED_TO").update(name="ISSUED_BY")


class Migration(migrations.Migration):
    dependencies = [("tables", "0022_cellfile_nas")]
    operations = [migrations.RunPython(forward, backward)]
