import logging
from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Case, Count, IntegerField, Max, Q, Value, When
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import crm, services
from .models import CrmConnection, FollowupAccess, FollowupAccessChange, FollowupEntry, SalesFollowup

logger = logging.getLogger(__name__)
User = get_user_model()
NO_ACCESS = "You don't have access to Sales Follow-up. Please ask an admin."
SALES_EMAILS = ["sales@flow-force.com", "sales@flowforceengineering.com"]


def _forbid(msg=NO_ACCESS):
    return HttpResponseForbidden(msg)


def _ctx(request, **extra):
    extra.update({"sf_is_manager": services.is_manager(request.user), "sf_is_admin": services.is_admin(request.user),
                  "statuses": SalesFollowup.STATUS_CHOICES, "entry_statuses": SalesFollowup.ENTRY_STATUSES,
                  "channels": FollowupEntry.CHANNEL_CHOICES, "today": timezone.localdate()})
    return extra



def _contacts(fu=None):
    """Names for the 'Followed up with' picker: the people to chase on this enquiry first."""
    from django.conf import settings
    first = list(fu.follow_up_with) if fu else []
    owners = SalesFollowup.objects.exclude(owner_name="").exclude(owner_name__istartswith="marketing") \
        .values_list("owner_name", flat=True).distinct()
    seen = FollowupEntry.objects.values_list("contacted", flat=True).distinct()[:200]
    rest = (set(owners) | set(seen) | set(settings.SALES_FOLLOWUP_NO_QUOTE_CONTACTS)
            | set(settings.SALES_FOLLOWUP_MARKETING_CONTACTS) | set(SALES_EMAILS)) - set(first)
    return first + sorted(rest, key=str.lower)


def _parse_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date() if s else None
    except ValueError:
        return None


def _entry_data(post):
    return {"date": _parse_date(post.get("date")) or timezone.localdate(), "contacted": post.get("contacted", ""),
            "channel": post.get("channel") or "OTHER", "update_text": post.get("update_text", ""),
            "status": post.get("status", ""), "next_date": _parse_date(post.get("next_date"))}


SORTS = {
    "next": "next_followup_date", "enquiry": "crm_created", "created": "crm_created", "customer": "customer_name",
    "owner": "owner_name", "closing": "closing_date", "last": "last_followup_date", "stage": "crm_stage",
}


def _sorted(qs, sort, direction):
    """Default: open first, then next follow-up date. Otherwise by the clicked column (empty values last)."""
    from django.db.models import F
    field = SORTS.get(sort)
    if not field:
        return qs.order_by("closed", F("next_followup_date").asc(nulls_last=True), "-crm_created", "-id")
    desc = direction == "desc"
    expr = F(field).desc(nulls_last=True) if desc else F(field).asc(nulls_last=True)
    tie = ("-enquiry_no" if desc else "enquiry_no") if sort in ("enquiry", "created") else "-crm_created"
    return qs.order_by(expr, tie, "-id")


COMPANY_NAMES = {"FFI": "PT. Flow Force Indonesia", "FFE": "PT. Flow Force Engineering"}


@login_required
def followup_list(request, company="FFI"):
    if not services.can_use(request.user):
        return _forbid()
    try:
        services.sync_all()
    except Exception as e:
        logger.exception("sales follow-up sync failed: %s", e)
    today = timezone.localdate()
    g = request.GET
    q = g.get("q", "").strip()
    view = g.get("view", "open")
    f_quote, f_owner, f_stage, f_due = g.get("quote", ""), g.get("owner", ""), g.get("stage", ""), g.get("due", "")
    sort, direction = g.get("sort", ""), ("asc" if g.get("dir") == "asc" else "desc") if g.get("dir") else ""
    if sort and not direction:
        direction = "asc" if sort in ("next", "customer", "owner", "closing", "stage") else "desc"

    base = SalesFollowup.objects.filter(company=company)
    if q:
        base = base.filter(Q(enquiry_no__icontains=q) | Q(customer_name__icontains=q) | Q(deal_name__icontains=q)
                           | Q(quote_numbers__icontains=q) | Q(zoho_number__icontains=q) | Q(vendor_name__icontains=q))
    if f_quote == "made":
        base = base.filter(quote_made=True)
    elif f_quote == "not":
        base = base.filter(quote_made=False)
    if f_owner == "-":
        base = base.filter(owner_name="")
    elif f_owner:
        base = base.filter(owner_name=f_owner)
    if f_stage:
        base = base.filter(crm_stage=f_stage)
    open_q = ~Q(status__in=SalesFollowup.CLOSED)
    if f_due == "today":
        base = base.filter(open_q, next_followup_date=today)
    elif f_due == "overdue":
        base = base.filter(open_q, next_followup_date__lt=today)
    elif f_due == "none":
        base = base.filter(open_q, next_followup_date__isnull=True)
    due_q = open_q & Q(next_followup_date__lte=today)
    cards = [
        ("open", "Open", base.filter(open_q).count(), "text-slate-900"),
        ("due", "Due today / overdue", base.filter(due_q).count(), "text-red-600"),
        ("noquote", "Quote not made", base.filter(open_q, quote_made=False).count(), "text-orange-600"),
        ("never", "No follow-up yet", base.filter(open_q, followup_count=0).count(), "text-amber-600"),
        ("WON", "Won", base.filter(status=SalesFollowup.STATUS_WON).count(), "text-emerald-600"),
        ("LOST", "Lost", base.filter(status=SalesFollowup.STATUS_LOST).count(), "text-slate-500"),
        ("all", "All", base.count(), "text-blue-700"),
    ]
    qs = base
    if view == "open":
        qs = qs.filter(open_q)
    elif view == "due":
        qs = qs.filter(due_q)
    elif view == "noquote":
        qs = qs.filter(open_q, quote_made=False)
    elif view == "never":
        qs = qs.filter(open_q, followup_count=0)
    elif view in dict(SalesFollowup.STATUS_CHOICES):
        qs = qs.filter(status=view)
    qs = qs.annotate(closed=Case(When(status__in=SalesFollowup.CLOSED, then=Value(1)), default=Value(0),
                                 output_field=IntegerField()))
    qs = _sorted(qs, sort, direction)
    page = Paginator(qs, 50).get_page(g.get("page"))

    keep = {k: v for k, v in {"view": view, "q": q, "quote": f_quote, "owner": f_owner, "stage": f_stage,
                                "due": f_due}.items() if v}
    from urllib.parse import urlencode
    filters_qs = urlencode(keep)
    sort_links = {}
    for key in SORTS:
        nxt = "asc" if (sort == key and direction == "desc") else "desc"
        if sort != key and key in ("next", "customer", "owner", "closing", "stage"):
            nxt = "asc"
        sort_links[key] = urlencode({**keep, "sort": key, "dir": nxt})
    owners = (SalesFollowup.objects.filter(company=company).exclude(owner_name="").values_list("owner_name", flat=True)
              .distinct().order_by("owner_name"))
    stages = (SalesFollowup.objects.filter(company=company).exclude(crm_stage="").values_list("crm_stage", flat=True)
              .distinct().order_by("crm_stage"))
    conn = CrmConnection.objects.filter(company=company).first()
    return render(request, "sales_followup/list.html", _ctx(
        request, company=company, company_name=COMPANY_NAMES.get(company, company), nav=f"list-{company}", page=page, q=q, view=view, cards=cards, f_quote=f_quote, f_owner=f_owner, f_stage=f_stage,
        f_due=f_due, sort=sort, direction=direction, owners=list(owners), stages=list(stages),
        filters_qs=filters_qs, page_qs=urlencode({**keep, **({"sort": sort, "dir": direction} if sort else {})}),
        sort_links=sort_links, conn=conn,
        card_qs=urlencode({**{k: v for k, v in keep.items() if k != "view"}, **({"sort": sort, "dir": direction} if sort else {})}),
        any_filter=bool(q or f_quote or f_owner or f_stage or f_due)))


@login_required
def followed_up(request):
    """Every follow-up logged (one row per log), newest first, with filters."""
    if not services.can_use(request.user):
        return _forbid()
    from urllib.parse import urlencode
    g = request.GET
    q, outcome, by, company = g.get("q", "").strip(), g.get("outcome", ""), g.get("by", ""), g.get("company", "")
    d_from, d_to = _parse_date(g.get("from")), _parse_date(g.get("to"))
    qs = FollowupEntry.objects.select_related("followup", "created_by")
    if company in COMPANY_NAMES:
        qs = qs.filter(followup__company=company)
    if q:
        qs = qs.filter(Q(followup__enquiry_no__icontains=q) | Q(followup__customer_name__icontains=q)
                       | Q(followup__deal_name__icontains=q) | Q(contacted__icontains=q) | Q(update_text__icontains=q))
    if outcome:
        qs = qs.filter(status=outcome)
    if by.isdigit():
        qs = qs.filter(created_by_id=int(by))
    if d_from:
        qs = qs.filter(date__gte=d_from)
    if d_to:
        qs = qs.filter(date__lte=d_to)
    qs = qs.order_by("-date", "-created_at")
    total = qs.count()
    enquiries = qs.values("followup_id").distinct().count()
    page = Paginator(qs, 50).get_page(g.get("page"))
    keep = {k: v for k, v in {"q": q, "outcome": outcome, "by": by, "company": company,
                                "from": g.get("from", ""), "to": g.get("to", "")}.items() if v}
    loggers = (User.objects.filter(pk__in=FollowupEntry.objects.values("created_by_id")).order_by("full_name", "email"))
    return render(request, "sales_followup/followed_up.html", _ctx(
        request, nav="done", page=page, total=total, enquiries=enquiries, q=q, outcome=outcome, by=by,
        company=company, d_from=g.get("from", ""), d_to=g.get("to", ""), loggers=loggers,
        companies=COMPANY_NAMES, page_qs=urlencode(keep), any_filter=bool(keep)))


@login_required
def followup_detail(request, pk):
    if not services.can_use(request.user):
        return _forbid()
    fu = get_object_or_404(SalesFollowup, pk=pk)
    if request.method == "POST":
        try:
            services.add_entry(fu, _entry_data(request.POST), request.user)
        except services.FollowupError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, "Follow-up recorded.")
            return redirect("sales_followup:detail", fu.pk)
    entries = fu.entries.select_related("created_by")
    return render(request, "sales_followup/detail.html", _ctx(
        request, fu=fu, entries=entries, contacts=_contacts(fu),
        can_change={e.id: services.can_change_entry(request.user, e) for e in entries},
        default_next=timezone.localdate() + timedelta(days=1),
        logs=fu.logs.select_related("user")[:30]))



@login_required
def entry_edit(request, entry_id):
    if not services.can_use(request.user):
        return _forbid()
    entry = get_object_or_404(FollowupEntry.objects.select_related("followup"), pk=entry_id)
    if not services.can_change_entry(request.user, entry):
        return _forbid("You can only change your own entries.")
    if request.method == "POST":
        try:
            services.edit_entry(entry, _entry_data(request.POST), request.user)
        except services.FollowupError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, "Entry updated.")
            return redirect("sales_followup:detail", entry.followup_id)
    return render(request, "sales_followup/entry_edit.html", _ctx(request, entry=entry, fu=entry.followup,
                                                                   contacts=_contacts(entry.followup)))


@login_required
@require_POST
def entry_delete(request, entry_id):
    if not services.can_use(request.user):
        return _forbid()
    entry = get_object_or_404(FollowupEntry, pk=entry_id)
    fu_id = entry.followup_id
    try:
        services.delete_entry(entry, request.user)
    except services.FollowupError as e:
        return _forbid(str(e))
    messages.success(request, "Entry deleted.")
    return redirect("sales_followup:detail", fu_id)


@login_required
def monitor(request):
    if not services.is_manager(request.user):
        return _forbid("Only managers can see the monitoring page.")
    services.sync_all()
    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    open_q = ~Q(status__in=SalesFollowup.CLOSED)
    by_user = (FollowupEntry.objects.values("created_by__full_name", "created_by__email")
               .annotate(today=Count("id", filter=Q(date=today)),
                         week=Count("id", filter=Q(date__gte=week_start)),
                         month=Count("id", filter=Q(date__gte=month_start)),
                         total=Count("id"), last=Max("created_at"))
               .order_by("-week"))
    totals = {
        "open": SalesFollowup.objects.filter(open_q).count(),
        "overdue": SalesFollowup.objects.filter(open_q, next_followup_date__lt=today).count(),
        "due_today": SalesFollowup.objects.filter(open_q, next_followup_date=today).count(),
        "never": SalesFollowup.objects.filter(open_q, followup_count=0).count(),
        "won": SalesFollowup.objects.filter(status=SalesFollowup.STATUS_WON).count(),
        "lost": SalesFollowup.objects.filter(status=SalesFollowup.STATUS_LOST).count(),
        "week_entries": FollowupEntry.objects.filter(date__gte=week_start).count(),
    }
    recent = FollowupEntry.objects.select_related("followup", "created_by")[:25]
    return render(request, "sales_followup/monitor.html", _ctx(
        request, by_user=by_user, totals=totals, recent=recent))


@login_required
def team_access(request):
    if not services.is_admin(request.user):
        return _forbid("Only Admins and Super Admins can manage access.")
    if request.method == "POST":
        target = get_object_or_404(User, pk=request.POST.get("user_id"))
        try:
            if services.set_access(target, request.POST.get("level", ""), request.user):
                messages.success(request, f"Access updated for {target.full_name or target.email}.")
        except services.FollowupError as e:
            messages.error(request, str(e))
        return redirect(reverse("sales_followup:access") + (f"?q={request.POST.get('q')}" if request.POST.get("q") else ""))
    q = request.GET.get("q", "").strip()
    users = User.objects.filter(is_active=True).order_by("full_name", "email")
    if q:
        users = users.filter(Q(full_name__icontains=q) | Q(email__icontains=q))
    access = {a.user_id: a for a in FollowupAccess.objects.select_related("granted_by")}
    rows = []
    for u in users:
        admin = services.is_admin(u)
        a = access.get(u.id)
        rows.append({"user": u, "admin": admin, "level": services.LEVEL_ADMIN if admin else (a.level if a else ""),
                     "granted_by": a.granted_by if a else None, "updated_at": a.updated_at if a else None})
    rows.sort(key=lambda r: (0 if r["admin"] else 1 if r["level"] else 2, (r["user"].full_name or r["user"].email).lower()))
    from vendor_quotes.services import zoho
    conns = [CrmConnection.get(c) for c in crm.companies()]
    return render(request, "sales_followup/access.html", _ctx(
        request, rows=rows, q=q, crm_conns=conns, zoho_configured=zoho.is_configured(), changes=FollowupAccessChange.objects.select_related("user", "changed_by")[:30]))


# ---------------------------------------------------------------- Zoho CRM connection (admins)

CRM_STATE_SALT = "sales-followup-crm-oauth"


def crm_state(request):
    """The signed state of a CRM connection ({'c': company, 'u': user id}) or None.
    Carried in the Zoho link itself, so it doesn't depend on the browser session."""
    from django.core import signing
    try:
        data = signing.loads(request.GET.get("state", ""), salt=CRM_STATE_SALT, max_age=1800)
    except signing.BadSignature:
        return None
    return data if isinstance(data, dict) and data.get("k") == "crm" else None


@login_required
def crm_connect(request):
    if not services.is_admin(request.user):
        return _forbid("Only Admins and Super Admins can connect Zoho CRM.")
    from django.core import signing
    from vendor_quotes.services import zoho
    if not zoho.is_configured():
        messages.error(request, "Add ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET to the server .env first.")
        return redirect("sales_followup:access")
    company = request.GET.get("company") if request.GET.get("company") in crm.companies() else crm.companies()[0]
    state = signing.dumps({"k": "crm", "c": company, "u": request.user.pk}, salt=CRM_STATE_SALT)
    request.session["zoho_oauth_kind"] = "crm"
    return redirect(crm.authorize_url(state))


def crm_callback(request):
    """Called from the shared Zoho callback URL when the connection was started here."""
    request.session.pop("zoho_oauth_kind", None)
    if not services.is_admin(request.user):
        return _forbid("Only Admins and Super Admins can connect Zoho CRM.")
    data = crm_state(request)
    if not data or data.get("u") != request.user.pk:
        messages.error(request, "Zoho connection expired or was started by someone else. Please click Connect Zoho CRM again.")
        return redirect("sales_followup:access")
    company = data.get("c") if data.get("c") in crm.companies() else "FFI"
    if request.GET.get("error"):
        messages.error(request, f"Zoho said: {request.GET['error']}")
        return redirect("sales_followup:access")
    try:
        crm.exchange_code(request.GET.get("code", ""), request.user, company)
    except crm.CrmError as e:
        messages.error(request, f"Couldn't connect Zoho CRM for {company}: {e}")
        return redirect("sales_followup:access")
    from .tasks import pull_crm_deals
    pull_crm_deals.delay()            # first pull now; afterwards every day at 07:00
    messages.success(request, f"Zoho CRM connected for {company}. The deals are being read now and then every day at 7:00 AM.")
    return redirect("sales_followup:access")


@login_required
@require_POST
def crm_disconnect(request):
    if not services.is_admin(request.user):
        return _forbid("Only Admins and Super Admins can disconnect Zoho CRM.")
    company = request.POST.get("company") if request.POST.get("company") in crm.companies() else "FFI"
    crm.disconnect(company)
    messages.success(request, f"Zoho CRM disconnected for {company}.")
    return redirect("sales_followup:access")
