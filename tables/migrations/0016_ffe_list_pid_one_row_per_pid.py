"""
One-off data fix (Dec 2026): LIST PID - PT FLOW FORCE ENGINEERING INDONESIA was imported on 29 Aug
with every item line of a PID as its own row, so the columns were shifted. Rebuild it as one row per PID
(001-076) from the owner's corrected Excel, and remove the split-off item-line rows.
Runs only on the production table it was made for; anywhere else it does nothing.
"""
import datetime
import json
from pathlib import Path

from django.db import migrations

DATA = Path(__file__).resolve().parent.parent / "data" / "ffe_list_pid_2026_12.json"


def _date(v):
    try:
        return datetime.datetime.strptime(str(v)[:10], "%Y-%m-%d").date() if v else None
    except ValueError:
        return None


def fix(apps, schema_editor):
    Table = apps.get_model("tables", "Table")
    Row = apps.get_model("tables", "Row")
    Column = apps.get_model("tables", "Column")
    CellValue = apps.get_model("tables", "CellValue")
    Task = apps.get_model("tasks", "Task")
    data = json.loads(DATA.read_text(encoding="utf-8"))
    table = Table.objects.filter(id=data["table_id"], name=data["table_name"]).first()
    if not table:
        return
    keep_ids = [rid for rid, _ in data["rows"]]
    if Row.objects.filter(table=table, id__in=keep_ids).count() != len(keep_ids):
        return                                    # not the table this fix was made for
    cols = {c.name: c for c in Column.objects.filter(table=table)}
    for name in ("PID", "UNIT_MEASUREMENT"):
        c = cols.get(name)
        if c and c.data_type != "TEXT":
            c.data_type = "TEXT"
            c.save(update_fields=["data_type"])
    for rid, cells in data["rows"]:
        for name, value in cells.items():
            col = cols.get(name)
            if col is None:
                continue
            CellValue.objects.update_or_create(row_id=rid, column=col, defaults={"value": value})
        due = _date(cells.get("DUE_DATE_FLOW_FORCE")) or _date(cells.get("DUE_DATE_CUSTOMER"))
        Task.objects.filter(row_id=rid).update(due_date=due)
    Row.objects.filter(table=table, id__in=data["delete"]).delete()
    try:
        from django.core.cache import cache
        from tables.services.statistics_service import TableStatisticsService
        cache.delete(TableStatisticsService.get_cache_key(table.id))
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ("tables", "0015_split_enquiry_quotation"),
        ("tasks", "0011_alter_emaillog_email_type"),
    ]

    operations = [migrations.RunPython(fix, migrations.RunPython.noop)]
