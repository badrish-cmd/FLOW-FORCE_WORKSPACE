from celery import shared_task


@shared_task
def pull_crm_deals():
    """07:00 IST every day: Zoho CRM deals + Zoho Books quotes into Sales Follow-up."""
    from . import crm
    return crm.pull_all()
