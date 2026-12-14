"""
Read-only Zoho CRM connection and the daily deal pull (07:00 IST, Celery beat).

Uses the same Zoho API client id/secret and redirect URI as Zoho Books (vendor_quotes);
the callback hands over to this module when the connection was started from Sales Follow-up.
"""
import logging
import re
import urllib.parse
from datetime import date, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from vendor_quotes.services import zoho

from .models import CrmConnection, SalesFollowup

logger = logging.getLogger(__name__)

SCOPES = ",".join([
    "ZohoCRM.coql.READ",
    "ZohoCRM.modules.deals.READ",
    "ZohoCRM.modules.accounts.READ",
    "ZohoCRM.users.READ",
])
# the two CRMs name two fields differently: {company: (enquiry no. field, referral field)}
CRM_FIELDS = {"FFI": ("Enquiry_reference_No", "Sales_Referrel"), "FFE": ("Enquiry_No", "Lead_Source")}


def enq_field(company):
    return CRM_FIELDS.get(company, CRM_FIELDS["FFI"])[0]


def fields(company="FFI"):
    enq, ref = CRM_FIELDS.get(company, CRM_FIELDS["FFI"])
    return (f"id, {enq}, Deal_Name, Account_Name.Account_Name, Owner.first_name, Owner.last_name, "
            f"Owner.email, Stage, Product_Group, {ref}, Closing_Date, Created_Time")


FIELDS = fields("FFI")
PAGE = 200
ENQ_RE = re.compile(r"ENQ/\d{4}/\d{1,2}/\d+", re.I)

CrmError = zoho.ZohoError


def deals_from():
    try:
        return datetime.strptime(getattr(settings, "SALES_FOLLOWUP_DEALS_FROM", "2026-01-01"), "%Y-%m-%d").date()
    except ValueError:
        return date(2026, 1, 1)


def companies():
    return list(getattr(settings, "SALES_FOLLOWUP_CRM_COMPANIES", ["FFI"]))


# ---------------------------------------------------------------- OAuth

def authorize_url(state):
    q = urllib.parse.urlencode({
        "scope": SCOPES, "client_id": zoho.cfg("ZOHO_CLIENT_ID"), "response_type": "code",
        "access_type": "offline", "prompt": "consent", "redirect_uri": zoho.redirect_uri(), "state": state,
    })
    return f"{zoho.accounts_url()}/oauth/v2/auth?{q}"


def exchange_code(code, user, company="FFI"):
    data = zoho._http("POST", f"{zoho.accounts_url()}/oauth/v2/token", {
        "grant_type": "authorization_code", "client_id": zoho.cfg("ZOHO_CLIENT_ID"),
        "client_secret": zoho.cfg("ZOHO_CLIENT_SECRET"), "redirect_uri": zoho.redirect_uri(), "code": code,
    })
    if "refresh_token" not in data:
        raise CrmError(data.get("error") or "Zoho did not return a refresh token. Try connecting again.")
    conn = CrmConnection.get(company)
    conn.refresh_token = data["refresh_token"]
    conn.access_token = data.get("access_token", "")
    conn.access_token_expires_at = timezone.now() + timedelta(seconds=int(data.get("expires_in", 3600)) - 120)
    conn.api_domain = data.get("api_domain") or "https://www.zohoapis.com"
    try:
        coql(conn, f"select id from Deals where Created_Time >= '{deals_from():%Y-%m-%d}T00:00:00+00:00' limit 0, 1")
    except CrmError as e:
        raise CrmError(f"This Zoho login can't read CRM deals: {e}. Sign in with the {company} CRM account.")
    conn.connected_by = user
    conn.connected_at = timezone.now()
    conn.save()
    return conn


def disconnect(company="FFI"):
    conn = CrmConnection.get(company)
    conn.refresh_token = conn.access_token = ""
    conn.access_token_expires_at = None
    conn.save()


def _token(conn):
    if not zoho.is_configured():
        raise zoho.ZohoNotConnected("Zoho API keys are not set on the server yet.")
    if not conn.is_connected:
        raise zoho.ZohoNotConnected(f"Zoho CRM ({conn.company}) is not connected yet. An admin needs to click "
                                    f"'Connect Zoho CRM' on the Sales Follow-up Team Access page.")
    if conn.access_token and conn.access_token_expires_at and conn.access_token_expires_at > timezone.now():
        return conn
    data = zoho._http("POST", f"{zoho.accounts_url()}/oauth/v2/token", {
        "grant_type": "refresh_token", "client_id": zoho.cfg("ZOHO_CLIENT_ID"),
        "client_secret": zoho.cfg("ZOHO_CLIENT_SECRET"), "refresh_token": conn.refresh_token,
    })
    if "access_token" not in data:
        raise CrmError(data.get("error") or "Could not refresh the Zoho CRM token. Reconnect Zoho CRM.")
    conn.access_token = data["access_token"]
    conn.access_token_expires_at = timezone.now() + timedelta(seconds=int(data.get("expires_in", 3600)) - 120)
    if data.get("api_domain"):
        conn.api_domain = data["api_domain"]
    conn.save(update_fields=["access_token", "access_token_expires_at", "api_domain"])
    return conn


def coql(conn, query):
    """Run one COQL query; returns (rows, more_records)."""
    if not conn.access_token or not conn.access_token_expires_at or conn.access_token_expires_at <= timezone.now():
        _token(conn)
    url = f"{(conn.api_domain or 'https://www.zohoapis.com').rstrip('/')}/crm/v5/coql"
    data = zoho._http("POST", url, {"select_query": query},
                      {"Authorization": f"Zoho-oauthtoken {conn.access_token}", "Content-Type": "application/json"})
    if data.get("status") == "error" or data.get("code") in ("INVALID_QUERY", "OAUTH_SCOPE_MISMATCH"):
        raise CrmError(data.get("message") or str(data.get("code")))
    return data.get("data") or [], bool((data.get("info") or {}).get("more_records"))


# ---------------------------------------------------------------- reading deals and quotes

def fetch_deals(conn, since):
    rows, offset = [], 0
    while True:
        batch, more = coql(conn, f"select {fields(conn.company)} from Deals where Created_Time >= '{since:%Y-%m-%d}T00:00:00+00:00' "
                                 f"order by Created_Time desc limit {offset}, {PAGE}")
        rows += batch
        offset += PAGE
        if not more or not batch or offset >= 20000:
            return rows


def fetch_deals_by_enquiry(conn, numbers):
    rows, numbers = [], sorted(set(numbers))
    for i in range(0, len(numbers), 50):
        chunk = ", ".join("'" + n.replace("'", "") + "'" for n in numbers[i:i + 50])
        batch, _ = coql(conn, f"select {fields(conn.company)} from Deals where {enq_field(conn.company)} in ({chunk}) limit 0, 200")
        rows += batch
    return rows


def fetch_books_quotes(company, since):
    """{ENQ no. (upper): ["FFI_26000302 (draft)", ...]} from the Zoho Books estimates of that company."""
    from vendor_quotes.company import using
    found = {}
    with using(company):
        page = 1
        while page <= 50:
            data = zoho.api("GET", "estimates", {"date_start": f"{since:%Y-%m-%d}", "per_page": 200, "page": page,
                                                 "sort_column": "created_time", "sort_order": "A"})
            for est in data.get("estimates", []):
                label = est.get("estimate_number", "")
                if est.get("status") and est["status"] not in ("approved", "sent", "accepted", "invoiced"):
                    label += f" ({est['status'].replace('_', ' ')})"
                for enq in ENQ_RE.findall(est.get("reference_number") or ""):
                    lst = found.setdefault(enq.upper(), [])
                    if label and label not in lst:
                        lst.append(label)
            if not (data.get("page_context") or {}).get("has_more_page"):
                break
            page += 1
    return found


# ---------------------------------------------------------------- applying deals

def _d(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def deal_values(d, company="FFI"):
    first, last = (d.get("Owner.first_name") or "").strip(), (d.get("Owner.last_name") or "").strip()
    return {
        "crm_id": str(d.get("id") or ""),
        "enquiry_no": str(d.get(enq_field(company)) or "").strip(),
        "deal_name": (d.get("Deal_Name") or "")[:255],
        "customer_name": (d.get("Account_Name.Account_Name") or "")[:255],
        "owner_name": " ".join(x for x in (first, last) if x)[:120],
        "owner_email": (d.get("Owner.email") or "")[:254],
        "crm_stage": (d.get("Stage") or "")[:60],
        "product_group": (d.get("Product_Group") or "")[:100],
        "sales_referral": str(d.get(CRM_FIELDS.get(company, CRM_FIELDS["FFI"])[1]) or "")[:60],
        "closing_date": _d(d.get("Closing_Date")),
        "crm_created": _d(d.get("Created_Time")),
    }


def stage_closed(stage):
    return (stage or "").lower().startswith("closed")


def stage_status(stage):
    return SalesFollowup.STATUS_WON if "won" in (stage or "").lower() else SalesFollowup.STATUS_LOST


def apply_deal(company, values, rows_by_crm, rows_by_enq, now):
    from . import services
    if not values["crm_id"]:
        return None
    enq = values["enquiry_no"] or f"CRM-{values['crm_id']}"
    values["enquiry_no"] = enq
    f = rows_by_crm.get(values["crm_id"]) or rows_by_enq.get(enq.upper())
    created = f is None
    if created:
        f = SalesFollowup(company=company, status=SalesFollowup.STATUS_WAITING)
    old_stage = f.crm_stage
    for k, v in values.items():
        if k == "customer_name" and not v:
            continue
        setattr(f, k, v)
    f.crm_removed = False
    f.pulled_at = now
    note = ""
    if stage_closed(f.crm_stage):
        if created:
            f.status = stage_status(f.crm_stage)
        elif f.is_open and old_stage != f.crm_stage:
            f.status = stage_status(f.crm_stage)
            note = f"Deal closed in Zoho CRM ({f.crm_stage})"
    elif created:
        f.next_followup_date = timezone.localdate()
    elif f.status == SalesFollowup.STATUS_CANCELLED and f.followup_count == 0 and not f.zoho_deleted:
        f.status = SalesFollowup.STATUS_WAITING
    f.save()
    rows_by_crm[f.crm_id] = f
    rows_by_enq[f.enquiry_no.upper()] = f
    if note:
        services.log(f, note, None)
    return f


def pull(company="FFI"):
    """Daily pull: deals of the company's CRM + its Zoho Books quotes. Returns a short message."""
    from . import services
    conn = CrmConnection.get(company)
    now = timezone.now()
    since = deals_from()
    if not conn.is_connected:
        conn.last_pull_at, conn.last_pull_ok = now, False
        conn.last_pull_message = "Zoho CRM is not connected."
        conn.save(update_fields=["last_pull_at", "last_pull_ok", "last_pull_message"])
        return conn.last_pull_message
    try:
        deals = fetch_deals(conn, since)
    except zoho.ZohoError as e:
        conn.last_pull_at, conn.last_pull_ok, conn.last_pull_message = now, False, f"CRM: {e}"[:1000]
        conn.save(update_fields=["last_pull_at", "last_pull_ok", "last_pull_message"])
        logger.warning("CRM pull failed for %s: %s", company, e)
        return conn.last_pull_message
    books, books_error = None, ""
    try:
        books = fetch_books_quotes(company, since - timedelta(days=60))
    except zoho.ZohoError as e:
        books_error = f" Zoho Books quotes not checked: {e}"
        logger.warning("Books quote check failed for %s: %s", company, e)

    with transaction.atomic():
        rows = list(SalesFollowup.objects.filter(company=company))
        by_crm = {f.crm_id: f for f in rows if f.crm_id}
        by_enq = {f.enquiry_no.upper(): f for f in rows}
        seen = set()
        for d in deals:
            f = apply_deal(company, deal_values(d, company), by_crm, by_enq, now)
            if f:
                seen.add(f.crm_id)
        # open quote rows whose deal is older than the pull window: look them up by enquiry no.
        leftovers = [f.enquiry_no for f in by_enq.values()
                     if not f.crm_id and f.is_open and ENQ_RE.fullmatch(f.enquiry_no or "")]
        if leftovers:
            try:
                for d in fetch_deals_by_enquiry(conn, leftovers):
                    f = apply_deal(company, deal_values(d, company), by_crm, by_enq, now)
                    if f:
                        seen.add(f.crm_id)
            except zoho.ZohoError as e:
                logger.warning("CRM lookup by enquiry failed: %s", e)
        # deals deleted in CRM
        for f in by_crm.values():
            if f.crm_id in seen or f.crm_removed or (f.crm_created and f.crm_created < since):
                continue
            f.crm_removed = True
            note = "Deal no longer found in Zoho CRM"
            if f.is_open and not f.quote_made:
                f.status = SalesFollowup.STATUS_CANCELLED
                note += " - follow-up cancelled"
            f.save(update_fields=["crm_removed", "status", "updated_at"])
            services.log(f, note, None)
        if books is not None:
            for f in SalesFollowup.objects.filter(company=company):
                want = ", ".join(books.get(f.enquiry_no.upper(), []))[:255]
                if f.books_numbers != want:
                    f.books_numbers = want
                    f.save(update_fields=["books_numbers", "updated_at"])
    services.sync_all()
    msg = f"{len(deals)} deals read from Zoho CRM." + books_error
    conn.last_pull_at, conn.last_pull_ok, conn.last_pull_message = now, not books_error, msg[:1000]
    conn.save(update_fields=["last_pull_at", "last_pull_ok", "last_pull_message"])
    return msg


def pull_all():
    return {c: pull(c) for c in companies()}
