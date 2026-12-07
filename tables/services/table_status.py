"""Inactivate / Activate a table. Inactive tables keep all data, stay listed (marked Inactive),
are read-only for non-admins and send no reminder/alert mails."""
from django.utils import timezone


def set_table_active(table, active, user):
    if table.is_active == active:
        return table
    table.is_active = active
    table.status_changed_by = user
    table.status_changed_at = timezone.now()
    table.save(update_fields=["is_active", "status_changed_by", "status_changed_at", "updated_at"])
    return table
