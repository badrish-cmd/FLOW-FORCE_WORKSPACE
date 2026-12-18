from celery import shared_task


@shared_task
def pull_crm_deals():
    """07:00 IST every day: Zoho CRM deals + Zoho Books quotes into Sales Follow-up."""
    from . import crm
    return crm.pull_all()


@shared_task
def sync_activity_tables():
    """Every 15 minutes: rows with an enquiry number in the sales people's own tables -> enquiry history."""
    from . import activity
    return activity.sync()


@shared_task
def send_daily_sales_reminders():
    """08:00 Jakarta (06:30 IST), Monday-Friday."""
    from . import reports
    return reports.send_daily_reminders()


@shared_task
def send_weekly_sales_report():
    """Friday 17:00 Jakarta (15:30 IST)."""
    from . import reports
    return reports.send_weekly_report()
