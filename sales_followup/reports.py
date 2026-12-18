"""Daily reminder mail (8 AM Jakarta, Mon-Fri) and the weekly sales report (Excel, Friday 5 PM Jakarta)."""
import io
import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone
from django.utils.html import escape

from . import services
from .models import FollowupEntry, SalesFollowup, SalesOwner

logger = logging.getLogger(__name__)
COMPANIES = ("FFI", "FFE")


def sales_people():
    """Workspace users that handle CRM deal owners, with {company: [crm owner names]}."""
    out = {}
    for so in SalesOwner.objects.select_related("user").filter(user__is_active=True):
        out.setdefault(so.user, {}).setdefault(so.company, []).append(so.crm_owner)
    return out


def enquiries_of(user, company):
    """Their CRM deals, plus enquiries owned by someone else (e.g. Marketing) that they have worked on
    (a row in their own sales table or a follow-up they logged)."""
    return services.enquiries_of(user, company)


def needs_action(qs, today):
    """Open enquiries that are due / overdue or have had no follow-up for STALE_DAYS days."""
    out = []
    for fu in qs.exclude(status__in=SalesFollowup.CLOSED).order_by("next_followup_date", "-crm_created"):
        due = fu.next_followup_date and fu.next_followup_date <= today
        stale = services.is_stale(fu, today)
        if due or stale:
            out.append((fu, "Overdue" if due and fu.next_followup_date < today else "Due today" if due else
                        f"No follow-up for {(today - services.last_activity(fu)).days} days"))
    return out


def _site(path):
    return getattr(settings, "SITE_URL", "https://flowforceworkspace.cloud").rstrip("/") + path


def _send(to, subject, text, html, attachments=()):
    msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, to)
    msg.attach_alternative(html, "text/html")
    for name, data, mime in attachments:
        msg.attach(name, data, mime)
    msg.send()


# ---------------------------------------------------------------- daily mail

def send_daily_reminders(today=None):
    """One mail per sales person: their enquiries to follow up today (nothing sent when there are none)."""
    today = today or timezone.localdate()
    try:
        from . import activity
        activity.sync()
    except Exception as e:
        logger.exception("activity sync before reminders failed: %s", e)
    sent = 0
    for user, companies in sales_people().items():
        if not user.email:
            continue
        blocks, total = [], 0
        for company in COMPANIES:
            if company not in companies:
                continue
            recent = enquiries_of(user, company).filter(        # older backlog stays on the page only
                crm_created__gte=today - timedelta(days=getattr(settings, "SALES_REMINDER_MAX_AGE_DAYS", 90)))
            items = needs_action(recent, today)
            if items:
                total += len(items)
                blocks.append((company, items))
        if not total:
            continue
        rows_html, rows_text = [], []
        for company, items in blocks:
            url = _site("/sales-followup/my/" + ("ffe/" if company == "FFE" else ""))
            rows_html.append(f'<h3 style="margin:18px 0 6px;font-size:15px">{company} &middot; '
                             f'<a href="{url}">open My Enquiries {company}</a></h3>'
                             '<table cellpadding="6" style="border-collapse:collapse;font-size:13px;width:100%">'
                             '<tr style="background:#f1f5f9;text-align:left"><th>Enquiry</th><th>Customer</th>'
                             '<th>Last update</th><th>Why</th></tr>')
            for fu, why in items:
                last = fu.entries.first()
                rows_html.append(f'<tr style="border-top:1px solid #e2e8f0"><td><b>{escape(fu.enquiry_no)}</b></td>'
                                 f'<td>{escape(fu.customer_name)}</td>'
                                 f'<td>{escape((last.update_text if last else "-")[:120])}</td>'
                                 f'<td style="color:#dc2626">{why}</td></tr>')
                rows_text.append(f"{company} {fu.enquiry_no} - {fu.customer_name} - {why}")
            rows_html.append("</table>")
        name = user.full_name or user.email
        html = (f'<div style="font-family:Arial,sans-serif;color:#0f172a"><p>Dear {escape(name)},</p>'
                f'<p>Please follow up these <b>{total}</b> enquiries today and log each follow-up in '
                f'Flow-Force Workspace (Sales Follow-up &rsaquo; My Enquiries &rsaquo; <b>Log</b>).</p>'
                + "".join(rows_html) +
                '<p style="color:#64748b;font-size:12px;margin-top:18px">Sent automatically every working day at '
                '8:00 AM. Only enquiries from the last 3 months are listed here; older open ones are on the '
                'My Enquiries page. Enquiries marked Won or Lost are no longer included.</p></div>')
        text = f"Dear {name},\n\nPlease follow up these enquiries today and log them in Workspace:\n\n" + \
               "\n".join(rows_text) + f"\n\n{_site('/sales-followup/my/')}"
        try:
            _send([user.email], f"Sales follow-ups for today - {total} enquir{'y' if total == 1 else 'ies'}",
                  text, html)
            sent += 1
        except Exception as e:
            logger.exception("daily sales reminder to %s failed: %s", user.email, e)
    return sent


# ---------------------------------------------------------------- weekly report

def week_of(day):
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def person_week(user, companies, start, end, activities):
    """Everything for one sales person in a week."""
    data = {"user": user, "companies": {}, "activities": activities.get(user.id, [])}
    for company in COMPANIES:
        if company not in companies:
            continue
        qs = enquiries_of(user, company)
        entries = list(FollowupEntry.objects.filter(followup__in=qs, date__range=(start, end))
                       .select_related("followup", "created_by").order_by("date", "created_at"))
        touched = {e.followup_id for e in entries}
        open_qs = qs.exclude(status__in=SalesFollowup.CLOSED)
        form = [e for e in entries if e.source == FollowupEntry.SOURCE_FORM]
        data["companies"][company] = {
            "entries": entries,
            "open": open_qs.count(),
            "quoted": open_qs.filter(quote_made=True).count(),
            "followed": len(touched),
            "logged": len(form),
            "won": sum(1 for e in form if e.status == SalesFollowup.STATUS_WON),
            "lost": sum(1 for e in form if e.status == SalesFollowup.STATUS_LOST),
            "untouched": [fu for fu in open_qs.order_by("-crm_created") if fu.id not in touched],
            "stale_now": sum(1 for fu in open_qs if services.is_stale(fu)),
        }
    return data


def build_week(day=None, only_user=None):
    from . import activity
    start, end = week_of(day or timezone.localdate())
    acts = {}
    for row, v in activity.activity_rows(since=start, until=end):
        if row.created_by_id:
            acts.setdefault(row.created_by_id, []).append((row, v))
    people = []
    for user, companies in sorted(sales_people().items(), key=lambda kv: (kv[0].full_name or kv[0].email).lower()):
        if only_user is not None and user.id != only_user.id:
            continue
        people.append(person_week(user, companies, start, end, acts))
    return start, end, people


def excel(start, end, people):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="1E293B")
    red = Font(color="DC2626", bold=True)
    wrap = Alignment(wrap_text=True, vertical="top")

    def header(ws, row, cols):
        for i, c in enumerate(cols, 1):
            cell = ws.cell(row=row, column=i, value=c)
            cell.font, cell.fill = head, fill

    def widths(ws, w):
        for i, x in enumerate(w, 1):
            ws.column_dimensions[get_column_letter(i)].width = x

    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = f"Weekly sales follow-up report: {start:%d %b %Y} - {end:%d %b %Y}"
    ws["A1"].font = Font(bold=True, size=14)
    r = 3
    for company in COMPANIES:
        ws.cell(row=r, column=1, value=f"{company}").font = Font(bold=True, size=12)
        r += 1
        header(ws, r, ["Sales person", "Open enquiries", "Enquiries followed up", "Follow-ups logged",
                       "Won", "Lost", "Open with no follow-up this week", f"No follow-up {services.STALE_DAYS}+ days (now)"])
        r += 1
        for p in people:
            c = p["companies"].get(company)
            if not c:
                continue
            vals = [p["user"].full_name or p["user"].email, c["open"], c["followed"], c["logged"], c["won"],
                    c["lost"], len(c["untouched"]), c["stale_now"]]
            for i, v in enumerate(vals, 1):
                ws.cell(row=r, column=i, value=v)
            if c["untouched"]:
                ws.cell(row=r, column=7).font = red
            r += 1
        r += 1
    ws.cell(row=r, column=1, value="Other activities (from each person's own sales table)").font = Font(bold=True, size=12)
    r += 1
    header(ws, r, ["Sales person", "Activities logged this week"])
    r += 1
    for p in people:
        ws.cell(row=r, column=1, value=p["user"].full_name or p["user"].email)
        ws.cell(row=r, column=2, value=len(p["activities"]))
        r += 1
    widths(ws, [28, 16, 20, 18, 8, 8, 30, 24])

    for p in people:
        name = (p["user"].full_name or p["user"].email)[:28]
        ws = wb.create_sheet(name.replace("/", "-").replace(":", "-")[:31])
        ws["A1"] = f"{p['user'].full_name or p['user'].email} - week {start:%d %b} to {end:%d %b %Y}"
        ws["A1"].font = Font(bold=True, size=13)
        r = 3
        for company, c in p["companies"].items():
            ws.cell(row=r, column=1, value=f"{company} - follow-ups on enquiries").font = Font(bold=True, size=12)
            r += 1
            header(ws, r, ["Date", "Enquiry", "Customer", "Spoke to / activity", "Update", "Status", "Next follow-up"])
            r += 1
            if not c["entries"]:
                ws.cell(row=r, column=1, value="No follow-ups this week").font = red
                r += 1
            for e in c["entries"]:
                vals = [e.date, e.followup.enquiry_no, e.followup.customer_name, e.contacted, e.update_text,
                        e.get_status_display(), e.next_date]
                for i, v in enumerate(vals, 1):
                    cell = ws.cell(row=r, column=i, value=v)
                    cell.alignment = wrap
                    if isinstance(v, type(start)):
                        cell.number_format = "DD-MMM-YYYY"
                r += 1
            r += 1
            ws.cell(row=r, column=1, value=f"{company} - open enquiries with NO follow-up this week "
                                           f"({len(c['untouched'])})").font = red
            r += 1
            header(ws, r, ["Enquiry", "Customer", "Deal", "Last follow-up", "Status"])
            r += 1
            for fu in c["untouched"]:
                for i, v in enumerate([fu.enquiry_no, fu.customer_name, fu.deal_name, fu.last_followup_date,
                                       fu.get_status_display()], 1):
                    cell = ws.cell(row=r, column=i, value=v)
                    cell.alignment = wrap
                    if isinstance(v, type(start)):
                        cell.number_format = "DD-MMM-YYYY"
                r += 1
            r += 1
        ws.cell(row=r, column=1, value="Other activities (own sales table)").font = Font(bold=True, size=12)
        r += 1
        header(ws, r, ["Date", "Customer", "Enquiry", "Activity type", "Action taken", "Status", "Table"])
        r += 1
        if not p["activities"]:
            ws.cell(row=r, column=1, value="No activities this week")
            r += 1
        for row, v in sorted(p["activities"], key=lambda x: x[1]["_date"]):
            vals = [v["_date"], v.get("CUSTOMER_NAME"), v.get("ENQUIRY_NUMBER") or v.get("ENQUIRY_NO"),
                    v.get("ACTIVITY_TYPE"), v.get("ACTION_TAKEN"), v.get("STATUS"), row.table.name]
            for i, x in enumerate(vals, 1):
                cell = ws.cell(row=r, column=i, value=str(x).strip() if x not in (None, "") and i > 1 else x)
                cell.alignment = wrap
                if i == 1:
                    cell.number_format = "DD-MMM-YYYY"
            r += 1
        widths(ws, [14, 20, 32, 24, 60, 26, 16])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def send_weekly_report(day=None):
    """Full report to the managers; each sales person gets only their own part."""
    first = getattr(settings, "SALES_REPORT_FIRST_DATE", "2026-12-25")     # first automatic report: Fri 25 Dec 2026
    if day is None and first and timezone.localdate().isoformat() < first:
        return 0
    try:
        from . import activity
        activity.sync()
    except Exception as e:
        logger.exception("activity sync before weekly report failed: %s", e)
    start, end, people = build_week(day)
    if not people:
        return 0
    fname = f"Sales follow-up report {start:%d %b} - {end:%d %b %Y}.xlsx"
    rows = "".join(
        f"<tr style='border-top:1px solid #e2e8f0'><td>{escape(p['user'].full_name or p['user'].email)}</td>"
        + "".join(f"<td>{c['followed']} / {c['open']}</td><td style='color:#dc2626'>{len(c['untouched'])}</td>"
                  if (c := p['companies'].get(co)) else "<td>-</td><td>-</td>" for co in COMPANIES)
        + f"<td>{len(p['activities'])}</td></tr>" for p in people)
    html = ("<div style='font-family:Arial,sans-serif;color:#0f172a'><p>Dear Sir,</p>"
            f"<p>Attached is the weekly sales follow-up report for <b>{start:%d %b} - {end:%d %b %Y}</b> "
            "(summary sheet plus one sheet per sales person).</p>"
            "<table cellpadding='6' style='border-collapse:collapse;font-size:13px'>"
            "<tr style='background:#f1f5f9;text-align:left'><th>Sales person</th><th>FFI followed / open</th>"
            "<th>FFI not followed</th><th>FFE followed / open</th><th>FFE not followed</th><th>Other activities</th></tr>"
            + rows + "</table><p style='color:#64748b;font-size:12px'>Sent automatically every Friday at 5:00 PM "
            "from Flow-Force Workspace.</p></div>")
    to = list(getattr(settings, "SALES_REPORT_RECIPIENTS",
                      ["umapathi@flow-force.com", "operations@flow-force.com", "automation@flow-force.com"]))
    sent = 0
    try:
        _send(to, f"Weekly sales follow-up report {start:%d %b} - {end:%d %b %Y}",
              "The weekly sales follow-up report is attached.", html, [(fname, excel(start, end, people), XLSX)])
        sent += 1
    except Exception as e:
        logger.exception("weekly sales report failed: %s", e)
    for p in people:
        u = p["user"]
        if not u.email or u.email.lower() in {x.lower() for x in to}:
            continue
        try:
            _send([u.email], f"Your weekly follow-up report {start:%d %b} - {end:%d %b %Y}",
                  "Your weekly follow-up report is attached.",
                  f"<p>Dear {escape(u.full_name or u.email)},</p><p>Attached is your follow-up report for "
                  f"{start:%d %b} - {end:%d %b %Y}, for the weekly sales meeting. Please check the enquiries "
                  f"with no follow-up this week.</p>",
                  [(f"My follow-up report {start:%d %b} - {end:%d %b %Y}.xlsx", excel(start, end, [p]), XLSX)])
            sent += 1
        except Exception as e:
            logger.exception("weekly report to %s failed: %s", u.email, e)
    return sent
