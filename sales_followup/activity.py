"""Sales people's own activity tables (Sales Executive - Eva / Lia, Sales Leader - Dika ...): every row with an
enquiry number also shows in that enquiry's follow-up history. Rows without an enquiry number stay activities only
(they appear in the weekly report)."""
import logging
import re
from datetime import date, datetime

from django.db import transaction

logger = logging.getLogger(__name__)

ENQ_COL = ("ENQUIRY_NUMBER", "ENQUIRY_NO", "ENQUIRY NUMBER")
ENQ_RE = re.compile(r"ENQ\s*[/\-]?\s*(\d{4})\s*[/\-]\s*(\d{1,2})\s*[/\-]\s*(\d+)", re.I)


def norm_enq(v):
    """' enq / 2026/12/2843 ' -> 'ENQ/2026/12/2843'; '-' or junk -> ''."""
    m = ENQ_RE.search(str(v or ""))
    if not m:
        return ""
    return f"ENQ/{m.group(1)}/{int(m.group(2)):02d}/{m.group(3)}"


def _date(v):
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def activity_tables():
    """Active Sales tables that have an enquiry number column."""
    from tables.models import Table
    out = []
    for t in Table.objects.filter(job_type="SALES", is_active=True).prefetch_related("columns"):
        if any(c.name.strip().upper() in ENQ_COL for c in t.columns.all()):
            out.append(t)
    return out


def row_values(row):
    return {c.column.name.strip().upper(): c.value for c in row.cells.all()}


def activity_rows(tables=None, since=None, until=None, user=None):
    """[(row, values)] of the activity tables (not archived), optionally by date range / created_by."""
    from tables.models import Row
    tables = tables if tables is not None else activity_tables()
    qs = Row.objects.filter(table__in=tables, is_archived=False).select_related("table", "created_by") \
        .prefetch_related("cells__column")
    if user is not None:
        qs = qs.filter(created_by=user)
    out = []
    for r in qs:
        v = row_values(r)
        d = _date(v.get("DATE")) or _date(v.get("FOLLOW_UP_DATE"))
        if since and (not d or d < since):
            continue
        if until and (not d or d > until):
            continue
        v["_date"] = d
        out.append((r, v))
    return out


def _find(enq, table):
    from .models import SalesFollowup
    rows = list(SalesFollowup.objects.filter(enquiry_no__iexact=enq))
    if len(rows) > 1:          # same number in FFI and FFE: use the company the table is about
        want = "FFE" if "FFE" in table.name.upper() or "ENGINEERING" in table.name.upper() else "FFI"
        rows = [r for r in rows if r.company == want] or rows
    return rows[0] if rows else None


@transaction.atomic
def sync():
    """Bring the enquiry histories in step with the activity tables (adds, updates and removes copied rows)."""
    from .models import FollowupEntry, SalesFollowup
    from . import services
    wanted = {}
    for row, v in activity_rows():
        enq = norm_enq(next((v[k] for k in ENQ_COL if v.get(k)), ""))
        if not enq or not v["_date"]:
            continue
        fu = _find(enq, row.table)
        if not fu:
            continue
        action = str(v.get("ACTION_TAKEN") or "").strip()
        extra = [str(v.get(k) or "").strip() for k in ("STATUS", "ENQUIRY/PROJECT") if str(v.get(k) or "").strip() not in ("", "-")]
        text = action + (f" ({', '.join(extra)})" if extra else "")
        nxt = _date(v.get("FOLLOW_UP_DATE"))
        wanted[row.id] = dict(followup=fu, date=v["_date"],
                              contacted=(str(v.get("ACTIVITY_TYPE") or "").strip() or "Activity")[:255],
                              channel="OTHER", update_text=f"[{row.table.name}] {text}".strip(),
                              status=SalesFollowup.STATUS_ACTIVITY,
                              next_date=nxt if nxt and nxt > v["_date"] else None, created_by=row.created_by)
    touched = set()
    existing = {e.source_row_id: e for e in FollowupEntry.objects.filter(source=FollowupEntry.SOURCE_TABLE)}
    added = changed = removed = 0
    for rid, data in wanted.items():
        e = existing.pop(rid, None)
        if e is None:
            FollowupEntry.objects.create(source=FollowupEntry.SOURCE_TABLE, source_row_id=rid, **data)
            added += 1
            touched.add(data["followup"].id)
            continue
        diff = {k: val for k, val in data.items()
                if (getattr(e, k + "_id") if k in ("followup", "created_by") else getattr(e, k)) !=
                (val.id if hasattr(val, "id") else val)}
        if diff:
            touched.update({e.followup_id, data["followup"].id})
            for k, val in diff.items():
                setattr(e, k, val)
            e.save()
            changed += 1
    for e in existing.values():          # row deleted / archived / enquiry number removed
        touched.add(e.followup_id)
        e.delete()
        removed += 1
    for fu in SalesFollowup.objects.filter(id__in=touched):
        services.recompute(fu)
    return {"added": added, "changed": changed, "removed": removed}
