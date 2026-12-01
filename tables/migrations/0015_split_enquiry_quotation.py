"""LIST PID tables: split the combined column 'ENQUIRY_NO/QUOTATION_NO' into 'ENQUIRY_NO' and 'QUOTATION_NO'.

Old values are sorted automatically: ENQ/... -> ENQUIRY_NO, FFI_/FFE_/2x000xxx quotation numbers -> QUOTATION_NO.
Anything not recognised stays in ENQUIRY_NO, so nothing is lost.
"""
from django.db import migrations

OLD = "ENQUIRY_NO/QUOTATION_NO"


def split(apps, schema_editor):
    from tables.enq_split import split_enquiry_quotation
    Column = apps.get_model("tables", "Column")
    CellValue = apps.get_model("tables", "CellValue")
    ColumnAccess = apps.get_model("tables", "ColumnAccess")
    for old in Column.objects.filter(name=OLD):
        table_cols = Column.objects.filter(table_id=old.table_id)
        if table_cols.filter(name__in=["ENQUIRY_NO", "QUOTATION_NO"]).exists():
            continue
        for c in table_cols.filter(position__gt=old.position).order_by("-position"):
            c.position += 1
            c.save(update_fields=["position"])
        new = Column.objects.create(table_id=old.table_id, name="QUOTATION_NO", data_type="TEXT",
                                    is_mandatory=False, is_system_column=old.is_system_column,
                                    position=old.position + 1, is_filterable=old.is_filterable)
        old.name = "ENQUIRY_NO"
        old.save(update_fields=["name"])
        for a in ColumnAccess.objects.filter(column=old):
            ColumnAccess.objects.get_or_create(column=new, user_id=a.user_id, defaults={"access_level": a.access_level})
        changed, created = [], []
        for cell in CellValue.objects.filter(column=old).iterator():
            if cell.value is None:
                continue
            enq, quo = split_enquiry_quotation(cell.value)
            if quo:
                created.append(CellValue(row_id=cell.row_id, column=new, value=quo, updated_by_id=cell.updated_by_id))
            if enq != cell.value:
                cell.value = enq
                changed.append(cell)
        CellValue.objects.bulk_update(changed, ["value"], batch_size=500)
        CellValue.objects.bulk_create(created, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("tables", "0014_update_existing_general_columns")]
    operations = [migrations.RunPython(split, migrations.RunPython.noop)]
