"""
LIST PID layout: one PID can have several item rows. The PID-level details are the same for all its items,
so the grid shows them once (merged, like the PID cell) when all items of the PID have the same value,
S_NO counts PIDs (all items of a PID share one S_NO), and editing a merged cell updates every item.
"""
from django.db import transaction

# Column names (upper case) that belong to the PID, not to an item. Matched across the FFI, FFE Indonesia
# and FFE Singapore LIST PID tables.
PID_LEVEL_COLUMNS = {
    "S_NO", "YEAR", "ENQUIRY_NO", "QUOTATION_NO", "PID", "NEW_PID_NO", "SALES_ORDER",
    "CUSTOMER PO", "CUSTOMER_PO", "PO", "DATE", "DATE OF PO RECEIVED",
    "FFI/FFE", "FFE_SINGAPORE", "FLOW FORCE ENGINEERING", "COMPANY_NAME",
    "DUE_DATE_CUSTOMER", "DUE_DATE_FLOW_FORCE", "INVOICE_NO", "INVOICE_ADDRESS", "DELIVERY_ADDRESS",
}


def is_pid_level(name):
    return (name or "").strip().upper() in PID_LEVEL_COLUMNS


def pid_column(table):
    """The column that identifies the PID ("PID", else "NEW_PID_NO")."""
    names = {c.name.strip().upper(): c for c in table.columns.all()}
    return names.get("PID") or names.get("NEW_PID_NO")


def _norm(v):
    return "" if v is None else str(v).strip()


def _rows_with_pid(pcol, pid):
    """Row ids whose PID cell equals pid (values may be stored as text or numbers)."""
    from .models import CellValue
    return [rid for rid, v in CellValue.objects.filter(column=pcol).values_list("row_id", "value") if _norm(v) == pid]


def pid_value(row, pid_col):
    cell = row.cells.filter(column=pid_col).first()
    return _norm(cell.value if cell else "")


def s_no_for_pid(table, pid, exclude_row=None):
    """S_NO already used by this PID in the table, or None."""
    from .models import CellValue
    pid = _norm(pid)
    if table.job_type != "LIST_PID" or not pid or pid == "-":
        return None
    pcol = pid_column(table)
    scol = table.columns.filter(name="S_NO").first()
    if not pcol or not scol:
        return None
    qs = CellValue.objects.filter(column=scol, row_id__in=_rows_with_pid(pcol, pid))
    if exclude_row is not None:
        qs = qs.exclude(row_id=exclude_row.id)
    for v in qs.order_by("row_id").values_list("value", flat=True):
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return None


def group_rows(row, column):
    """Rows of the same PID whose value in `column` equals this row's (the cells shown merged)."""
    from .models import CellValue, Row
    table = row.table
    pcol = pid_column(table)
    if table.job_type != "LIST_PID" or not pcol or not is_pid_level(column.name):
        return [row]
    pid = pid_value(row, pcol)
    if not pid or pid == "-":
        return [row]
    ids = _rows_with_pid(pcol, pid)
    current = row.cells.filter(column=column).first()
    current = _norm(current.value if current else "")
    same = []
    values = dict(CellValue.objects.filter(column=column, row_id__in=ids).values_list("row_id", "value"))
    for r in Row.objects.filter(id__in=ids, table=table):
        if _norm(values.get(r.id)) == current:
            same.append(r)
    return same or [row]


@transaction.atomic
def update_pid_cell(row, column, value, user):
    """Edit a merged PID-level cell: the same change on every item of that PID that showed it."""
    from .services.cell_service import CellMutationService
    rows = group_rows(row, column)
    # the clicked row first, so permission errors surface before anything changes
    rows.sort(key=lambda r: r.id != row.id)
    for r in rows:
        CellMutationService.update_cell(row=r, column=column, value=value, user=user, check_permissions=True)
    return rows


@transaction.atomic
def create_pid_with_items(table, user, pid_cells, items):
    """'New PID' form: the PID details once + one row per item line."""
    from .services.row_service import RowService
    items = [i for i in (items or []) if any(_norm(v) for v in i.values())] or [{}]
    rows = []
    for item in items:
        cells = dict(pid_cells or {})
        cells.update({k: v for k, v in item.items() if not is_pid_level(k)})
        rows.append(RowService.create_row(table, user, cells))
    return rows


def renumber_s_no(table, CellValue=None, Row=None):
    """S_NO counts PIDs: walk the rows in their current order (S_NO, then id); every item of a PID gets
    the PID's number; rows without a PID get their own number. Returns how many numbers were used."""
    if CellValue is None:
        from .models import CellValue, Row
    cols = {c.name.strip().upper(): c for c in table.columns.all()}
    scol, pcol = cols.get("S_NO"), cols.get("PID") or cols.get("NEW_PID_NO")
    if not scol:
        return 0
    row_ids = list(Row.objects.filter(table=table).values_list("id", flat=True))
    s_vals = dict(CellValue.objects.filter(column=scol, row_id__in=row_ids).values_list("row_id", "value"))
    p_vals = dict(CellValue.objects.filter(column=pcol, row_id__in=row_ids).values_list("row_id", "value")) if pcol else {}

    def key(rid):
        try:
            return (0, float(s_vals.get(rid)), rid)
        except (TypeError, ValueError):
            return (1, 0, rid)

    numbers, n, new = {}, 0, {}
    for rid in sorted(row_ids, key=key):
        pid = _norm(p_vals.get(rid))
        if pid and pid != "-":
            if pid not in numbers:
                n += 1
                numbers[pid] = n
            new[rid] = numbers[pid]
        else:
            n += 1
            new[rid] = n
    existing = {c.row_id: c for c in CellValue.objects.filter(column=scol, row_id__in=row_ids)}
    changed = []
    for rid, num in new.items():
        c = existing.get(rid)
        if c is None:
            CellValue.objects.create(row_id=rid, column=scol, value=num)
        elif c.value != num:
            c.value = num
            changed.append(c)
    CellValue.objects.bulk_update(changed, ["value"], batch_size=500)
    return n
