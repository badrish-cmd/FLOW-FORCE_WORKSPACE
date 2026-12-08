"""LIST PID: S_NO counts PIDs (all items of a PID share one number), in the current order."""
from django.db import migrations


def renumber(apps, schema_editor):
    from tables.pid_layout import renumber_s_no
    Table = apps.get_model("tables", "Table")
    CellValue = apps.get_model("tables", "CellValue")
    Row = apps.get_model("tables", "Row")
    for table in Table.objects.filter(job_type="LIST_PID"):
        renumber_s_no(table, CellValue=CellValue, Row=Row)


class Migration(migrations.Migration):

    dependencies = [("tables", "0018_simplify_ppic_columns")]

    operations = [migrations.RunPython(renumber, migrations.RunPython.noop)]
