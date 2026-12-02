import logging

from celery import shared_task
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)
User = get_user_model()
MAX_ATTACH_BYTES = 15 * 1024 * 1024


@shared_task
def issue_work_order(wo_id):
    """After GM approval: make the PDF, then email the assigned employees with the PDF, images and files."""
    from tasks.models import EmailLog
    from . import services
    from .models import WorkOrder
    wo = WorkOrder.objects.select_related("team", "created_by", "approved_by").filter(pk=wo_id).first()
    if not wo or not wo.number:
        return
    pdf = services.generate_pdf(wo)
    url = services._site() + reverse("work_orders:detail", args=[wo.id])
    files, linked, total = [], [], len(pdf)
    for a in wo.attachments.filter(by_assignee=False):
        try:
            size = a.file.size
            if total + size > MAX_ATTACH_BYTES:
                linked.append(a.filename)
                continue
            with a.file.open("rb") as fh:
                files.append((a.filename, fh.read()))
            total += size
        except Exception as e:
            logger.warning("attachment %s: %s", a.file.name, e)
    title = f"Work Order {wo.number}"
    message = (f"{wo.approved_by.full_name if wo.approved_by else 'GM'} approved this work order for you "
               f"({wo.pid_label}, {wo.type_label + ' - all departments' if wo.is_project else wo.team.name}). "
               f"The work order PDF and the files are attached."
               + (" Tick your tasks in the workspace as you finish them." if wo.is_project else ""))
    assignees = list(wo.assignees.filter(is_active=True))
    stage_lines, relay_lines = {}, {}
    if wo.is_project:
        from .project_services import stage_mail_on_issue
        stage_lines, relay_lines = stage_mail_on_issue(wo)
        # an employee responsible for people without email gets the work order even if he isn't on it himself
        extra = [u for u in User.objects.filter(pk__in=relay_lines.keys(), is_active=True) if u not in assignees]
        assignees += extra
    services.notify(assignees, f"New work order: {wo.number}", message, wo)
    subject = (f"[Flow-Force] Work Order {wo.number} - Internal - {wo.reference}" if wo.is_internal
               else f"[Flow-Force] Work Order {wo.number} - PID {wo.pid} - {wo.customer_name}")[:255]
    recipients = [(u.email, u.full_name or u.email, message, stage_lines.get(u.id, []), relay_lines.get(u.id, []))
                  for u in assignees if u.email]
    sent_to = {r[0].lower() for r in recipients}
    for email in getattr(settings, "WORK_ORDER_COPY_EMAILS", []):
        if email.lower() not in sent_to:      # a copy of every work order (records)
            recipients.append((email, "", f"For your records: work order {wo.number} ({wo.pid_label}) was approved "
                                          f"and issued. The work order PDF and the files are attached.", [], []))
            sent_to.add(email.lower())
    for email, name, msg_text, own, relay in recipients:
        html = render_to_string("work_orders/email.html", {"name": name, "title": title,
                                                           "message": msg_text, "wo": wo, "url": url,
                                                           "files": [n for n, _ in files], "linked": linked,
                                                           "lines": own, "lines_title": "Your stages on this work order:",
                                                           "relay": relay})
        log = EmailLog.objects.create(recipient_email=email, subject=subject, body=html,
                                      email_type="WORK_ORDER_MAIL", status="PENDING", max_retries=1)
        try:
            msg = EmailMultiAlternatives(subject, f"{title}\n\n{msg_text}\n\nOpen: {url}", settings.DEFAULT_FROM_EMAIL, [email])
            msg.attach_alternative(html, "text/html")
            msg.attach(f"{wo.number}.pdf", pdf, "application/pdf")
            for name, data in files:
                msg.attach(name, data)
            msg.send(fail_silently=False)
            log.status, log.sent_at = "SENT", timezone.now()
        except Exception as e:
            logger.exception("work order mail to %s failed", email)
            log.status, log.error_message = "FAILED", str(e)[:1000]
        log.save()
    services.event(wo, "issued", f"PDF made and emailed to {', '.join(r[1] or r[0] for r in recipients) or 'nobody'}", None)


@shared_task
def send_overdue_alerts():
    from .project_services import overdue_alerts
    return overdue_alerts()
