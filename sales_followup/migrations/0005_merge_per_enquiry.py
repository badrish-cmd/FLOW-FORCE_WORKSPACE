from django.db import migrations


def merge_per_enquiry(apps, schema_editor):
    """Old rows were one per approved quote; keep one row per enquiry and move the follow-ups onto it."""
    from datetime import timedelta
    SF = apps.get_model("sales_followup", "SalesFollowup")
    Entry = apps.get_model("sales_followup", "FollowupEntry")
    Log = apps.get_model("sales_followup", "FollowupLog")
    groups = {}
    for f in SF.objects.select_related("quote__enquiry").order_by("id"):
        company = (f.quote.enquiry.company if f.quote_id and f.quote.enquiry_id else "FFI") or "FFI"
        if f.company != company:
            f.company = company
            f.save(update_fields=["company"])
        groups.setdefault((company, f.enquiry_no), []).append(f)
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda r: (-Entry.objects.filter(followup=r).count(), r.status in ("CANCELLED",), r.id))
        keep, others = rows[0], rows[1:]
        for o in others:
            Entry.objects.filter(followup=o).update(followup=keep)
            Log.objects.filter(followup=o).update(followup=keep)
            o.delete()
        entries = list(Entry.objects.filter(followup=keep).order_by("-date", "-created_at"))
        keep.followup_count = len(entries)
        if entries:
            keep.last_followup_date = entries[0].date
            if keep.status != "CANCELLED":
                keep.status = entries[0].status
            keep.next_followup_date = entries[0].next_date or (entries[0].date + timedelta(days=1))
        keep.save()


class Migration(migrations.Migration):

    dependencies = [("sales_followup", "0004_crm_deals")]

    operations = [migrations.RunPython(merge_per_enquiry, migrations.RunPython.noop)]
