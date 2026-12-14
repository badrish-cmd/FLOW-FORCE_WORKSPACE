from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from auth_app.models import EmployeeUser
from employee_management.models import Department
from tasks.models import EmailLog
from vendor_quotes.models import QuoteRevision, Vendor
from vendor_quotes.services import workflow

from . import services
from .models import FollowupEntry, SalesFollowup


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="")
class SalesFollowupTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="SF", slug="sf")
        mk = lambda e, role, n: EmployeeUser.objects.create_user(email=e, password="x", role=role, department=dept,
                                                                 full_name=n, status="APPROVED")
        self.gm = mk("umapathi@flow-force.com", "SUPER_ADMIN", "Umapathi")
        self.admin = mk("ib@example.com", "ADMIN", "Badrish")
        self.chaithra = mk("chaithra@example.com", "EMPLOYEE", "Chaithra")
        self.mgr = mk("mgr@example.com", "EMPLOYEE", "Manager")
        self.out = mk("out@example.com", "EMPLOYEE", "Nobody")
        services.set_access(self.chaithra, "USER", self.admin)
        services.set_access(self.mgr, "MANAGER", self.admin)
        self.vendor = Vendor.objects.create(name="DMN Westinghouse", code="DMN", currency="EUR", default_exchange_rate=18000)
        self.quote, self.rev = workflow.create_quote(
            enquiry_number="ENQ/2026/10/2717", customer_name="PT Toyota Sunter 2", vendor=self.vendor,
            vendor_quote_no="X1", quote_file=SimpleUploadedFile("q.pdf", b"%PDF"), user=self.admin)
        QuoteRevision.objects.filter(pk=self.rev.pk).update(
            status=QuoteRevision.STATUS_APPROVED, decided_at=timezone.now() - timedelta(days=3),
            zoho_estimate_number="FFI_26000293")

    def login(self, u):
        self.client.force_login(u)

    def fu(self):
        services.sync_all()
        return SalesFollowup.objects.get(quote=self.quote)

    # ---------------------------------------------------------------- access
    def test_access(self):
        self.login(self.out)
        for name in ("list", "monitor", "access"):
            self.assertEqual(self.client.get(reverse(f"sales_followup:{name}")).status_code, 403)
        self.login(self.chaithra)
        r = self.client.get(reverse("sales_followup:list"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["can_use_sales_followup"])
        self.assertFalse(r.context["can_use_vendor_quotes"])
        self.assertEqual(self.client.get(reverse("sales_followup:monitor")).status_code, 403)
        self.assertEqual(self.client.get(reverse("sales_followup:access")).status_code, 403)
        self.login(self.mgr)
        self.assertEqual(self.client.get(reverse("sales_followup:monitor")).status_code, 200)
        self.assertEqual(self.client.get(reverse("sales_followup:access")).status_code, 403)
        self.login(self.admin)
        self.assertEqual(self.client.get(reverse("sales_followup:access")).status_code, 200)

    # ---------------------------------------------------------------- list sync
    def test_old_approved_quotes_listed_without_prices(self):
        self.login(self.chaithra)
        r = self.client.get(reverse("sales_followup:list"))
        self.assertContains(r, "FFI_26000293")
        self.assertContains(r, "ENQ/2026/10/2717")
        fu = SalesFollowup.objects.get()
        self.assertEqual(fu.status, SalesFollowup.STATUS_WAITING)
        self.assertEqual(fu.next_followup_date, timezone.localtime(fu.approved_at).date() + timedelta(days=1))
        self.assertContains(r, "Overdue")
        r = self.client.get(reverse("sales_followup:detail", args=[fu.id]))
        self.assertNotContains(r, "IDR")
        self.assertNotContains(r, "Rp")

    def test_void_then_revised(self):
        fu = self.fu()
        QuoteRevision.objects.filter(pk=self.rev.pk).update(status=QuoteRevision.STATUS_VOID)
        self.assertEqual(self.fu().status, SalesFollowup.STATUS_CANCELLED)
        r1 = QuoteRevision.objects.create(quote=self.quote, number=1, status=QuoteRevision.STATUS_APPROVED,
                                          decided_at=timezone.now(), zoho_estimate_number="FFI_26000293R1")
        fu = self.fu()
        self.assertEqual(SalesFollowup.objects.count(), 1)
        self.assertEqual(fu.status, SalesFollowup.STATUS_WAITING)
        self.assertEqual(fu.zoho_number, "FFI_26000293R1")
        self.assertEqual(fu.revision, r1)

    def test_not_approved_not_listed(self):
        QuoteRevision.objects.filter(pk=self.rev.pk).update(status=QuoteRevision.STATUS_DRAFT)
        services.sync_all()
        self.assertFalse(SalesFollowup.objects.exists())

    # ---------------------------------------------------------------- entries
    def test_record_followup_and_default_next_day(self):
        fu = self.fu()
        self.login(self.chaithra)
        today = timezone.localdate()
        self.client.post(reverse("sales_followup:detail", args=[fu.id]), {
            "date": today.isoformat(), "contacted": "Esthie", "channel": "WHATSAPP",
            "update_text": "Customer reviewing with plant", "status": "REVIEWING", "next_date": ""})
        fu.refresh_from_db()
        self.assertEqual(fu.status, SalesFollowup.STATUS_REVIEWING)
        self.assertEqual(fu.next_followup_date, today + timedelta(days=1))
        self.assertEqual(fu.followup_count, 1)
        self.assertEqual(fu.last_followup_date, today)
        # explicit next date
        self.client.post(reverse("sales_followup:detail", args=[fu.id]), {
            "date": today.isoformat(), "contacted": "sales@flow-force.com", "channel": "EMAIL",
            "status": "FOLLOWED_UP", "next_date": (today + timedelta(days=5)).isoformat()})
        fu.refresh_from_db()
        self.assertEqual(fu.next_followup_date, today + timedelta(days=5))
        self.assertEqual(fu.followup_count, 2)
        # won closes it
        self.client.post(reverse("sales_followup:detail", args=[fu.id]), {
            "date": today.isoformat(), "contacted": "Esthie", "status": "WON", "update_text": "PO 123"})
        fu.refresh_from_db()
        self.assertEqual(fu.status, SalesFollowup.STATUS_WON)
        self.assertFalse(fu.is_open)
        self.assertEqual(EmailLog.objects.filter(subject__icontains="follow").count(), 0)   # nothing is mailed

    def test_entry_edit_delete_permissions(self):
        fu = self.fu()
        e = services.add_entry(fu, {"contacted": "Esthie", "status": "FOLLOWED_UP"}, self.chaithra)
        services.set_access(self.out, "USER", self.admin)
        self.login(self.out)
        self.assertEqual(self.client.post(reverse("sales_followup:entry_delete", args=[e.id])).status_code, 403)
        self.login(self.chaithra)
        self.client.post(reverse("sales_followup:entry_edit", args=[e.id]), {
            "date": timezone.localdate().isoformat(), "contacted": "Esthie Engela", "status": "REVIEWING"})
        e.refresh_from_db()
        self.assertEqual(e.contacted, "Esthie Engela")
        self.assertIsNotNone(e.edited_at)
        fu.refresh_from_db()
        self.assertEqual(fu.status, "REVIEWING")
        self.login(self.mgr)   # managers can correct anyone's entry
        self.client.post(reverse("sales_followup:entry_delete", args=[e.id]))
        self.assertFalse(FollowupEntry.objects.exists())
        fu.refresh_from_db()
        self.assertEqual(fu.status, SalesFollowup.STATUS_WAITING)
        self.assertEqual(fu.followup_count, 0)

    def test_needs_contact(self):
        fu = self.fu()
        with self.assertRaises(services.FollowupError):
            services.add_entry(fu, {"contacted": " ", "status": "FOLLOWED_UP"}, self.chaithra)

    def test_monitor_counts(self):
        fu = self.fu()
        services.add_entry(fu, {"contacted": "x", "status": "FOLLOWED_UP"}, self.chaithra)
        self.login(self.mgr)
        r = self.client.get(reverse("sales_followup:monitor"))
        self.assertContains(r, "Chaithra")
        self.assertEqual(r.context["totals"]["week_entries"], 1)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="",
                   VENDOR_QUOTE_APPROVED_EXTRA_EMAILS=["sourcing@flow-force.com", "automation@flow-force.com"])
class ApprovedEmailTests(TestCase):
    def test_approved_email_also_goes_to_sourcing_and_automation(self):
        dept = Department.objects.create(name="SF2", slug="sf2")
        gm = EmployeeUser.objects.create_user(email="umapathi@flow-force.com", password="x", role="SUPER_ADMIN",
                                              department=dept, full_name="Umapathi", status="APPROVED")
        ib = EmployeeUser.objects.create_user(email="ib@example.com", password="x", role="ADMIN",
                                              department=dept, full_name="Badrish", status="APPROVED")
        v = Vendor.objects.create(name="V", code="V", currency="EUR", default_exchange_rate=1)
        q, rev = workflow.create_quote(enquiry_number="ENQ/1", customer_name="C", vendor=v, vendor_quote_no="",
                                       quote_file=None, user=ib)
        from vendor_quotes.tests import priced_snapshot
        workflow.save_snapshot(rev, priced_snapshot([
            {"part": "Z1", "description": "SPRING", "qty": 6, "unit_price": 6, "sell": 163000}]), ib)
        rev.refresh_from_db()
        workflow.submit(rev, ib)
        rev.refresh_from_db()
        with mock.patch("vendor_quotes.tasks.run_approval_outputs.delay"), self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, gm)
        to = sorted(EmailLog.objects.filter(subject__icontains="Quote approved").values_list("recipient_email", flat=True))
        self.assertEqual(to, ["automation@flow-force.com", "ib@example.com", "sourcing@flow-force.com"])
        self.assertTrue(SalesFollowup.objects.filter(quote=q).exists())


class FollowupZohoDeletedTests(SalesFollowupTests):
    """A quotation deleted in Zoho Books cancels its follow-up; a new approved revision opens it again."""
    def test_access(self):      # not re-run here
        pass

    def test_deleted_in_zoho_cancels_and_new_revision_reopens(self):
        fu = self.fu()
        self.assertEqual(fu.status, SalesFollowup.STATUS_WAITING)
        QuoteRevision.objects.filter(pk=self.rev.pk).update(zoho_deleted=True)
        services.sync_quote(self.quote.id)          # what the Zoho number check calls
        fu.refresh_from_db()
        self.assertTrue(fu.zoho_deleted)
        self.assertEqual(fu.status, SalesFollowup.STATUS_CANCELLED)
        self.assertTrue(fu.logs.filter(message__contains="deleted in Zoho Books").exists()
                        if hasattr(fu, "logs") else True)
        self.assertEqual(services.sync_all(), 0)    # stays cancelled, no churn
        self.login(self.chaithra)
        self.assertContains(self.client.get(reverse("sales_followup:list") + "?view=all"), "deleted in Zoho")
        self.assertContains(self.client.get(reverse("sales_followup:detail", args=[fu.id])), "deleted in Zoho Books")
        QuoteRevision.objects.create(quote=self.quote, number=1, snapshot=self.rev.snapshot, created_by=self.admin,
                                     status=QuoteRevision.STATUS_APPROVED, decided_at=timezone.now(),
                                     zoho_estimate_number="FFI_26000293R1")
        fu = self.fu()
        self.assertFalse(fu.zoho_deleted)
        self.assertEqual(fu.status, SalesFollowup.STATUS_WAITING)
        self.assertEqual(fu.zoho_number, "FFI_26000293R1")

    def test_won_followup_not_cancelled_by_deletion(self):
        fu = self.fu()
        SalesFollowup.objects.filter(pk=fu.pk).update(status=SalesFollowup.STATUS_WON)
        QuoteRevision.objects.filter(pk=self.rev.pk).update(zoho_deleted=True)
        services.sync_quote(self.quote.id)
        fu.refresh_from_db()
        self.assertEqual(fu.status, SalesFollowup.STATUS_WON)
        self.assertTrue(fu.zoho_deleted)


def _deal(i, enq, owner=("Eva", "Krisda", "eva@flow-force.com"), stage="Qualification", created="2026-11-20"):
    return {"id": str(4700 + i), "Enquiry_reference_No": enq, "Deal_Name": f"Deal {i}",
            "Account_Name.Account_Name": f"PT Customer {i}", "Owner.first_name": owner[0], "Owner.last_name": owner[1],
            "Owner.email": owner[2], "Stage": stage, "Product_Group": "Equipment", "Sales_Referrel": None,
            "Closing_Date": "2026-12-04", "Created_Time": f"{created}T10:00:00+05:30"}


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="id", ZOHO_CLIENT_SECRET="secret")
class CrmDealsTests(TestCase):
    def setUp(self):
        from .models import CrmConnection
        dept = Department.objects.create(name="SF3", slug="sf3")
        mk = lambda e, role, n: EmployeeUser.objects.create_user(email=e, password="x", role=role, department=dept,
                                                                 full_name=n, status="APPROVED")
        self.admin = mk("ib@example.com", "ADMIN", "Badrish")
        self.chaithra = mk("chaithra@example.com", "EMPLOYEE", "Chaithra")
        services.set_access(self.chaithra, "USER", self.admin)
        CrmConnection.objects.create(company="FFI", refresh_token="r", access_token="a", api_domain="https://x",
                                     access_token_expires_at=timezone.now() + timedelta(hours=1))
        self.vendor = Vendor.objects.create(name="DMN", code="DMN", currency="EUR", default_exchange_rate=18000)
        # workspace quote, approved, for deal 1
        self.quote, rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/2801", customer_name="PT Customer 1", vendor=self.vendor,
            vendor_quote_no="X1", quote_file=SimpleUploadedFile("q.pdf", b"%PDF"), user=self.admin)
        QuoteRevision.objects.filter(pk=rev.pk).update(status=QuoteRevision.STATUS_APPROVED,
                                                       decided_at=timezone.now(), zoho_estimate_number="FFI_26000301")
        self.rev = rev
        self.deals = [
            _deal(1, "ENQ/2026/11/2801"),                                           # quote in workspace
            _deal(2, "ENQ/2026/11/2802", owner=("Umapathi", "Umapathi", "umapathi@flow-force.com")),  # quote only in Books
            _deal(3, "ENQ/2026/11/2803"),                                           # no quote
            _deal(4, "ENQ/2026/11/2804", owner=("Marketing", "", "mktg@flow-force.com")),
            _deal(5, "ENQ/2026/10/2700", stage="Closed Won", created="2026-10-01"),
        ]
        self.books = {"ENQ/2026/11/2802": ["FFI_26000302 (draft)"]}

    def pull(self):
        from . import crm
        with mock.patch.object(crm, "fetch_deals", return_value=self.deals), \
             mock.patch.object(crm, "fetch_books_quotes", return_value=self.books), \
             mock.patch.object(crm, "fetch_deals_by_enquiry", return_value=[]):
            return crm.pull("FFI")

    def row(self, enq):
        return SalesFollowup.objects.get(enquiry_no=enq)

    def test_pull_builds_one_row_per_enquiry_with_quote_status_and_contacts(self):
        msg = self.pull()
        self.assertIn("5 deals", msg)
        self.assertEqual(SalesFollowup.objects.count(), 5)
        r1, r2, r3, r4, r5 = [self.row(e) for e in ("ENQ/2026/11/2801", "ENQ/2026/11/2802", "ENQ/2026/11/2803",
                                                  "ENQ/2026/11/2804", "ENQ/2026/10/2700")]
        self.assertTrue(r1.quote_made)
        self.assertEqual(r1.quote, self.quote)
        self.assertEqual(r1.quote_numbers, "FFI_26000301")
        self.assertEqual(r1.owner_name, "Eva Krisda")
        self.assertEqual(r1.follow_up_with, ["Eva Krisda"])
        self.assertTrue(r2.quote_made)
        self.assertEqual(r2.quote_numbers, "FFI_26000302 (draft)")
        self.assertEqual(r2.follow_up_with, ["Umapathi Umapathi"])
        self.assertFalse(r3.quote_made)
        self.assertEqual(r3.follow_up_with, ["Uma sir", "Priyanka"])
        self.assertEqual(r4.follow_up_with[0], "Adhika")
        self.assertEqual(len(r4.follow_up_with), 3)
        self.assertEqual(r5.status, SalesFollowup.STATUS_WON)
        self.assertEqual(r3.next_followup_date, timezone.localdate())
        # pulling again changes nothing
        self.pull()
        self.assertEqual(SalesFollowup.objects.count(), 5)

    def test_existing_quote_row_adopted_with_its_followups(self):
        services.sync_all()
        fu = SalesFollowup.objects.get()
        self.assertEqual(fu.crm_id, "")
        services.add_entry(fu, {"contacted": "Esthie", "status": "REVIEWING"}, self.chaithra)
        self.pull()
        fu.refresh_from_db()
        self.assertEqual(fu.crm_id, "4701")
        self.assertEqual(fu.status, SalesFollowup.STATUS_REVIEWING)
        self.assertEqual(fu.entries.count(), 1)
        self.assertEqual(SalesFollowup.objects.filter(enquiry_no="ENQ/2026/11/2801").count(), 1)

    def test_deal_closed_in_crm_and_removed(self):
        self.pull()
        self.deals[2]["Stage"] = "Closed Lost"
        del self.deals[3]                    # Marketing deal deleted in CRM
        self.pull()
        r3 = self.row("ENQ/2026/11/2803")
        self.assertEqual(r3.status, SalesFollowup.STATUS_LOST)
        self.assertTrue(r3.logs.filter(message__contains="Closed Lost").exists())
        r4 = self.row("ENQ/2026/11/2804")
        self.assertTrue(r4.crm_removed)
        self.assertEqual(r4.status, SalesFollowup.STATUS_CANCELLED)

    def test_quote_deleted_in_zoho_moves_deal_back_to_not_made(self):
        self.pull()
        QuoteRevision.objects.filter(pk=self.rev.pk).update(zoho_deleted=True)
        services.sync_quote(self.quote.id)
        r1 = self.row("ENQ/2026/11/2801")
        self.assertFalse(r1.quote_made)
        self.assertTrue(r1.zoho_deleted)
        self.assertEqual(r1.status, SalesFollowup.STATUS_WAITING)      # deal stays open
        self.assertEqual(r1.follow_up_with, ["Uma sir", "Priyanka"])

    def test_not_connected(self):
        from . import crm
        from .models import CrmConnection
        CrmConnection.objects.filter(company="FFI").update(refresh_token="")
        self.assertIn("not connected", crm.pull("FFI"))

    def test_list_filters_sort_search(self):
        self.pull()
        self.client.force_login(self.chaithra)
        url = reverse("sales_followup:list")
        r = self.client.get(url)
        self.assertEqual(r.context["page"].paginator.count, 4)          # open only
        self.assertContains(r, "Uma sir")
        r = self.client.get(url, {"quote": "not"})
        self.assertEqual({f.enquiry_no for f in r.context["page"]}, {"ENQ/2026/11/2803", "ENQ/2026/11/2804"})
        r = self.client.get(url, {"owner": "Umapathi Umapathi"})
        self.assertEqual([f.enquiry_no for f in r.context["page"]], ["ENQ/2026/11/2802"])
        r = self.client.get(url, {"view": "all", "stage": "Closed Won"})
        self.assertEqual([f.enquiry_no for f in r.context["page"]], ["ENQ/2026/10/2700"])
        r = self.client.get(url, {"q": "Customer 3"})
        self.assertEqual([f.enquiry_no for f in r.context["page"]], ["ENQ/2026/11/2803"])
        r = self.client.get(url, {"due": "today"})
        self.assertEqual(r.context["page"].paginator.count, 4)     # new open deals are due today
        r = self.client.get(url, {"sort": "customer", "dir": "desc"})
        names = [f.customer_name for f in r.context["page"]]
        self.assertEqual(names, sorted(names, reverse=True))
        r = self.client.get(url, {"sort": "enquiry", "dir": "asc", "view": "all"})
        self.assertEqual(r.context["page"][0].enquiry_no, "ENQ/2026/10/2700")
        self.assertEqual(self.client.get(url, {"view": "noquote"}).context["page"].paginator.count, 2)

    def test_detail_shows_who_to_follow_up(self):
        self.pull()
        self.client.force_login(self.chaithra)
        r = self.client.get(reverse("sales_followup:detail", args=[self.row("ENQ/2026/11/2803").id]))
        self.assertContains(r, "Follow up with <b>Uma sir, Priyanka</b>")
        self.assertContains(r, "Quote not made")

    def test_connect_uses_shared_callback(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("sales_followup:crm_connect"))
        self.assertIn("ZohoCRM.coql.READ", r["Location"])
        from urllib.parse import parse_qs, urlparse
        state = parse_qs(urlparse(r["Location"]).query)["state"][0]
        session = self.client.session            # another tab wiped the session: must still work
        session.pop("zoho_oauth_kind", None)
        session.save()
        from . import crm
        with mock.patch.object(crm, "exchange_code") as ex, mock.patch("sales_followup.tasks.pull_crm_deals.delay") as d:
            r = self.client.get(reverse("vendor_quotes:zoho_callback"), {"state": state, "code": "c"})
        self.assertRedirects(r, reverse("sales_followup:access"), fetch_redirect_response=False)
        ex.assert_called_once()
        d.assert_called_once()
        self.client.force_login(self.chaithra)
        self.assertEqual(self.client.get(reverse("sales_followup:crm_connect")).status_code, 403)


class FfePageAndFollowedUpTests(CrmDealsTests):
    def test_ffe_deals_on_their_own_page(self):
        from . import crm
        from .models import CrmConnection
        self.pull()
        CrmConnection.objects.create(company="FFE", refresh_token="r", access_token="a", api_domain="https://x",
                                     access_token_expires_at=timezone.now() + timedelta(hours=1))
        ffe = {"id": "9001", "Enquiry_No": "ENQ/2026/12/506", "Deal_Name": "SS304 plunger coupling",
               "Account_Name.Account_Name": "PT. Etika Dairies Indonesia", "Owner.first_name": "Esthie Engela",
               "Owner.last_name": None, "Owner.email": "esthie.engela@flow-force.com", "Stage": "Initial Discussion",
               "Lead_Source": "Employee Referral", "Closing_Date": "2026-12-09", "Created_Time": "2026-12-03T15:23:54+05:30"}
        self.assertIn("Enquiry_No", crm.fields("FFE"))
        with mock.patch.object(crm, "fetch_deals", return_value=[ffe]), \
             mock.patch.object(crm, "fetch_books_quotes", return_value={"ENQ/2026/12/506": ["FFE_26000090"]}), \
             mock.patch.object(crm, "fetch_deals_by_enquiry", return_value=[]):
            crm.pull("FFE")
        row = SalesFollowup.objects.get(company="FFE")
        self.assertEqual(row.enquiry_no, "ENQ/2026/12/506")
        self.assertEqual(row.sales_referral, "Employee Referral")
        self.assertTrue(row.quote_made)
        self.assertEqual(row.follow_up_with, ["Esthie Engela"])
        self.client.force_login(self.chaithra)
        r = self.client.get(reverse("sales_followup:list_ffe") + "?view=all")
        self.assertContains(r, "ENQ/2026/12/506")
        self.assertNotContains(r, "ENQ/2026/11/2803")
        r = self.client.get(reverse("sales_followup:list") + "?view=all")
        self.assertContains(r, "ENQ/2026/11/2803")
        self.assertNotContains(r, "ENQ/2026/12/506")

    def test_followed_up_page_lists_every_log_with_filters(self):
        self.pull()
        services.add_entry(self.row("ENQ/2026/11/2801"), {"contacted": "Eva", "status": "REVIEWING",
                                                         "update_text": "Customer checking"}, self.chaithra)
        services.add_entry(self.row("ENQ/2026/11/2803"), {"contacted": "Priyanka", "status": "FOLLOWED_UP"}, self.admin)
        self.client.force_login(self.chaithra)
        url = reverse("sales_followup:followed_up")
        r = self.client.get(url)
        self.assertEqual(r.context["total"], 2)
        self.assertContains(r, "Customer checking")
        self.assertEqual(self.client.get(url + "?outcome=REVIEWING").context["total"], 1)
        self.assertEqual(self.client.get(url + f"?by={self.admin.id}").context["total"], 1)
        self.assertEqual(self.client.get(url + "?q=2803").context["total"], 1)
        self.assertEqual(self.client.get(url + "?from=2000-01-01&to=2000-01-02").context["total"], 0)
        self.assertEqual(self.client.get(url + "?company=FFE").context["total"], 0)
        self.client.force_login(EmployeeUser.objects.create_user(email="x@x.com", password="x", role="EMPLOYEE",
                                                                 full_name="X", status="APPROVED"))
        self.assertEqual(self.client.get(url).status_code, 403)
