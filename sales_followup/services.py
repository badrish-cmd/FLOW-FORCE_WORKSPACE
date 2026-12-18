"""Access, syncing approved quotes and follow-up entries."""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import FollowupAccess, FollowupAccessChange, FollowupEntry, FollowupLog, SalesFollowup

logger = logging.getLogger(__name__)

ADMIN_ROLES = ("SUPER_ADMIN", "ADMIN")
LEVEL_ADMIN = "ADMIN"


class FollowupError(Exception):
    pass


# ---------------------------------------------------------------- access

def is_admin(user):
    return bool(user and user.is_authenticated and
                (user.is_superuser or getattr(user, "role", None) in ADMIN_ROLES))


def level(user):
    if not user or not user.is_authenticated:
        return None
    if not hasattr(user, "_sf_level"):
        if is_admin(user):
            user._sf_level = LEVEL_ADMIN
        else:
            row = FollowupAccess.objects.filter(user=user).only("level").first()
            user._sf_level = row.level if row else None
    return user._sf_level


def can_use(user):
    """The full Sales Follow-up (all enquiries)."""
    return level(user) is not None


STALE_DAYS = 3


def owned_names(user, company):
    """CRM deal owner names whose enquiries this user handles."""
    from .models import SalesOwner
    if not user or not user.is_authenticated:
        return []
    return list(SalesOwner.objects.filter(user=user, company=company).values_list("crm_owner", flat=True))


def is_sales_person(user):
    from .models import SalesOwner
    return bool(user and user.is_authenticated and SalesOwner.objects.filter(user=user).exists())


def can_use_any(user):
    """Sidebar / My Enquiries: full users or sales people (own enquiries only)."""
    return can_use(user) or is_sales_person(user)


def sees_all(user):
    """All enquiries: Admins, Managers and Users (Chaithra). Sales people (deal owners) see only their own,
    even if they also have the User level."""
    return is_manager(user) or (can_use(user) and not is_sales_person(user))


def owner_q(names):
    from django.db.models import Q
    q = Q(pk__in=[])
    for n in names:
        q |= Q(owner_name__iexact=n)
    return q


def enquiries_of(user, company):
    from django.db.models import Q
    names = owned_names(user, company)
    worked = FollowupEntry.objects.filter(created_by=user, followup__company=company).values("followup_id")
    return SalesFollowup.objects.filter(Q(owner_q(names)) | Q(id__in=worked), company=company).distinct()


def can_see_followup(user, fu):
    if sees_all(user):
        return True
    return (fu.owner_name.lower() in {n.lower() for n in owned_names(user, fu.company)}
            or fu.entries.filter(created_by=user).exists())


def handler_of(fu):
    """The Workspace user who handles this enquiry (by its CRM owner), or None."""
    from .models import SalesOwner
    so = SalesOwner.objects.filter(company=fu.company, crm_owner__iexact=fu.owner_name).select_related("user").first()
    return so.user if so else None


def last_activity(fu):
    return fu.last_followup_date or fu.crm_created or (timezone.localtime(fu.created_at).date() if fu.created_at else None)


def is_stale(fu, today=None):
    """Open and no follow-up for STALE_DAYS days (counted from the enquiry date when never followed up)."""
    today = today or timezone.localdate()
    if not fu.is_open:
        return False
    last = last_activity(fu)
    return bool(last and (today - last).days >= STALE_DAYS)


def is_manager(user):
    return level(user) in (LEVEL_ADMIN, FollowupAccess.LEVEL_MANAGER)


def can_change_entry(user, entry):
    if entry.source == FollowupEntry.SOURCE_TABLE:
        return False                 # change it in the sales table it came from
    return is_manager(user) or (can_use_any(user) and entry.created_by_id == user.id)


@transaction.atomic
def set_access(target, new_level, by):
    new_level = new_level or ""
    if new_level not in ("", FollowupAccess.LEVEL_USER, FollowupAccess.LEVEL_MANAGER):
        raise FollowupError("Unknown access level.")
    if is_admin(target):
        raise FollowupError(f"{target.full_name or target.email} is an Admin and always has full access.")
    row = FollowupAccess.objects.filter(user=target).first()
    old = row.level if row else ""
    if old == new_level:
        return False
    if new_level:
        FollowupAccess.objects.update_or_create(user=target, defaults={"level": new_level, "granted_by": by})
    elif row:
        row.delete()
    FollowupAccessChange.objects.create(user=target, changed_by=by, old_level=old, new_level=new_level)
    return True


def log(fu, message, user):
    FollowupLog.objects.create(followup=fu, label=str(fu) if fu else "", user=user, message=message)


# ---------------------------------------------------------------- workspace quotes -> follow-up rows

def _quote_info(quotes):
    """{(company, ENQ upper): info} from workspace quotes that have an approved or voided revision."""
    from vendor_quotes.models import QuoteRevision as QR
    info = {}
    for q in quotes:
        revs = list(q.revisions.all())
        approved = next((r for r in revs if r.status == QR.STATUS_APPROVED), None)
        voided = next((r for r in revs if r.status == QR.STATUS_VOID), None)
        rev = approved or voided
        if not rev:
            continue
        key = (q.enquiry.company or "FFI", q.enquiry.number.upper())
        i = info.setdefault(key, {"number": q.enquiry.number, "customer": q.enquiry.customer_name, "live": [],
                                  "deleted": [], "latest": None, "any_live": False})
        when = rev.decided_at or rev.updated_at
        number = rev.zoho_estimate_number or ""
        if approved and not approved.zoho_deleted:
            i["any_live"] = True
            i["live"].append(number or "(Zoho no. pending)")
        elif approved:
            i["deleted"].append(number)
        live_first = (bool(approved and not approved.zoho_deleted), when)
        if i["latest"] is None or live_first > i["latest"][0]:
            i["latest"] = (live_first, q, rev, when)
    return info


def _refresh(fu, inf, created):
    """Work out quote status, numbers and who to chase. Returns a log note or ''."""
    note = ""
    if inf:
        _, q, rev, when = inf["latest"]
        fu.quote, fu.revision, fu.vendor_name, fu.revision_label = q, rev, q.vendor.name, rev.label
        fu.zoho_number = rev.zoho_estimate_number or fu.zoho_number
        fu.approved_at = when
        if not fu.customer_name:
            fu.customer_name = inf["customer"]
    was_deleted = fu.zoho_deleted
    fu.zoho_deleted = bool(inf and not inf["any_live"] and inf["deleted"])
    numbers = list(inf["live"]) if inf else []
    for n in (x.strip() for x in fu.books_numbers.split(",")):
        base = n.split(" (")[0]
        if n and not any(base == m.split(" (")[0] for m in numbers):
            numbers.append(n)
    fu.quote_numbers = ", ".join(numbers)[:255]
    fu.quote_made = bool((inf and inf["any_live"]) or fu.books_numbers)
    if fu.zoho_deleted and not was_deleted:
        note = f"Quotation {fu.zoho_number} was deleted in Zoho Books"
    if fu.crm_id:
        # A CRM deal stays open when its quote is voided/deleted: it moves back to "quote not made".
        if fu.status == SalesFollowup.STATUS_CANCELLED and not fu.crm_removed:
            fu.status = SalesFollowup.STATUS_WAITING
    elif inf:
        if inf["any_live"]:
            if fu.status == SalesFollowup.STATUS_CANCELLED:
                fu.status = SalesFollowup.STATUS_WAITING          # voided / deleted, then revised and approved again
                if was_deleted:
                    note = f"New quotation {fu.zoho_number} - follow-up open again"
        elif fu.status not in (SalesFollowup.STATUS_WON, SalesFollowup.STATUS_LOST):
            if fu.zoho_deleted and fu.status != SalesFollowup.STATUS_CANCELLED:
                note += " - follow-up cancelled"
            fu.status = SalesFollowup.STATUS_CANCELLED
    if created and not fu.next_followup_date:
        base = timezone.localtime(fu.approved_at).date() if fu.approved_at else timezone.localdate() - timedelta(days=1)
        fu.next_followup_date = base + timedelta(days=1)
    return note


TRACKED = ("quote_id", "revision_id", "vendor_name", "revision_label", "zoho_number", "approved_at", "customer_name",
           "zoho_deleted", "quote_numbers", "quote_made", "status", "next_followup_date")


def sync_all(only=None):
    """Bring workspace quotes onto the enquiry rows (no Zoho calls - cheap enough for every page load).
    only: (company, enquiry_no) to refresh just that enquiry."""
    from django.db.models import Prefetch
    from vendor_quotes.models import QuoteRevision, VendorQuote
    revs = QuoteRevision.objects.order_by("-number").only(
        "id", "quote_id", "number", "status", "decided_at", "updated_at", "zoho_estimate_number", "zoho_deleted")
    quotes = (VendorQuote.objects.filter(revisions__status__in=[QuoteRevision.STATUS_APPROVED, QuoteRevision.STATUS_VOID])
              .distinct().select_related("enquiry", "vendor").prefetch_related(Prefetch("revisions", queryset=revs)))
    rows = SalesFollowup.objects.all()
    if only:
        quotes = quotes.filter(enquiry__company=only[0], enquiry__number__iexact=only[1])
        rows = rows.filter(company=only[0], enquiry_no__iexact=only[1])
    info = _quote_info(quotes)
    existing = {(f.company, f.enquiry_no.upper()): f for f in rows}
    changed = 0
    for key in set(info) | set(existing):
        fu = existing.get(key)
        created = fu is None
        if created:
            fu = SalesFollowup(company=key[0], enquiry_no=info[key]["number"])
        before = None if created else tuple(getattr(fu, k) for k in TRACKED)
        note = _refresh(fu, info.get(key), created)
        if created or before != tuple(getattr(fu, k) for k in TRACKED):
            fu.save()
            changed += 1
        if note:
            log(fu, note, None)
    return changed


def sync_quote(quote_id):
    from vendor_quotes.models import VendorQuote
    quote = VendorQuote.objects.select_related("enquiry").filter(pk=quote_id).first()
    if not quote:
        return None
    sync_all(only=(quote.enquiry.company or "FFI", quote.enquiry.number))
    return SalesFollowup.objects.filter(company=quote.enquiry.company or "FFI", enquiry_no__iexact=quote.enquiry.number).first()


# ---------------------------------------------------------------- entries

def recompute(fu):
    fu.refresh_from_db()
    entries = list(fu.entries.order_by("-date", "-created_at"))
    fu.followup_count = len(entries)
    if entries:
        last = entries[0]
        # status comes from the last real follow-up; activity rows from sales tables only count as contact
        status_entry = next((e for e in entries if e.source == FollowupEntry.SOURCE_FORM), None)
        fu.last_followup_date = last.date
        if fu.status != SalesFollowup.STATUS_CANCELLED:
            if status_entry:
                fu.status = status_entry.status
            elif fu.status in (SalesFollowup.STATUS_WAITING, SalesFollowup.STATUS_ACTIVITY):
                fu.status = SalesFollowup.STATUS_FOLLOWED_UP
        nxt = next((e.next_date for e in entries if e.next_date), None)
        fu.next_followup_date = None if fu.status in SalesFollowup.CLOSED else (nxt or (last.date + timedelta(days=1)))
    else:
        fu.last_followup_date = None
        if fu.status != SalesFollowup.STATUS_CANCELLED:
            fu.status = SalesFollowup.STATUS_WAITING
        base = timezone.localtime(fu.approved_at).date() if fu.approved_at else timezone.localdate()
        fu.next_followup_date = base + timedelta(days=1)
    fu.save(update_fields=["followup_count", "last_followup_date", "status", "next_followup_date", "updated_at"])
    return fu


def _clean(data):
    contacted = (data.get("contacted") or "").strip()
    if not contacted:
        raise FollowupError("Please write who you spoke to.")
    if not (data.get("update_text") or "").strip():
        raise FollowupError("Please write the update.")
    status = data.get("status") or ""
    if status not in dict(SalesFollowup.ENTRY_STATUSES):
        raise FollowupError("Pick a status.")
    date = data.get("date") or timezone.localdate()
    next_date = data.get("next_date") or None
    if status in (SalesFollowup.STATUS_WON, SalesFollowup.STATUS_LOST):
        next_date = None                              # closed: no next follow-up
    elif not next_date:
        raise FollowupError("Please pick the next follow-up date.")
    elif next_date < date:
        raise FollowupError("The next follow-up date can't be before today.")
    return {"date": date, "contacted": contacted[:255], "channel": data.get("channel") or "EMAIL",
            "update_text": (data.get("update_text") or "").strip(), "status": status, "next_date": next_date}


@transaction.atomic
def add_enquiry(company, data, owner, entry, user):
    """A sales person adds an enquiry missing from the CRM (with its first follow-up). When the deal appears in
    Zoho CRM later, the daily pull merges into this row by enquiry no. and keeps the follow-ups."""
    from .activity import norm_enq
    enq = norm_enq(data.get("enquiry_no"))
    if not enq:
        raise FollowupError("Enquiry no. must look like ENQ/2026/12/2850.")
    customer, deal = (data.get("customer_name") or "").strip(), (data.get("deal_name") or "").strip()
    if not customer or not deal:
        raise FollowupError("Please fill in the customer name and the deal name.")
    if SalesFollowup.objects.filter(company=company, enquiry_no__iexact=enq).exists():
        raise FollowupError(f"{enq} is already in Sales Follow-up {company} - search for it and log there.")
    names = owned_names(owner, company)
    fu = SalesFollowup.objects.create(
        company=company, enquiry_no=enq, customer_name=customer[:255], deal_name=deal[:255],
        owner_name=(names[0] if names else (owner.full_name or owner.email))[:120], owner_email=owner.email or "",
        crm_created=timezone.localdate(), status=SalesFollowup.STATUS_WAITING, added_by=user)
    log(fu, "Enquiry added by hand (not in Zoho CRM yet)", user)
    add_entry(fu, entry, user)
    return fu


@transaction.atomic
def add_entry(fu, data, user):
    if fu.status == SalesFollowup.STATUS_CANCELLED:
        raise FollowupError("This follow-up is cancelled - no follow-up needed.")
    e = FollowupEntry.objects.create(followup=fu, created_by=user, **_clean(data))
    log(fu, f"Follow-up recorded ({e.get_status_display()})", user)
    recompute(fu)
    return e


@transaction.atomic
def edit_entry(entry, data, user):
    if not can_change_entry(user, entry):
        raise FollowupError("You can only change your own entries.")
    for k, v in _clean(data).items():
        setattr(entry, k, v)
    entry.edited_at = timezone.now()
    entry.save()
    log(entry.followup, "Follow-up entry edited", user)
    recompute(entry.followup)
    return entry


@transaction.atomic
def delete_entry(entry, user):
    if not can_change_entry(user, entry):
        raise FollowupError("You can only delete your own entries.")
    fu = entry.followup
    log(fu, f"Follow-up entry of {entry.date:%d %b %Y} deleted", user)
    entry.delete()
    recompute(fu)
