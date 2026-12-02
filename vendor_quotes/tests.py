import io
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import openpyxl
from django.contrib.auth.models import Group
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from auth_app.models import EmployeeUser
from employee_management.models import Department, EmployeeActivityLog
from tasks.models import EmailLog, Notification

from .models import (AIBudgetNotification, AIRequestLog, Enquiry, MasterSheet, QuoteChange,
                     QuoteEvent, QuoteRevision, Vendor, VendorMasterFile, VendorQuote,
                     ZohoConnection)
from .services import sheet as sheet_svc
from .services import workflow, zoho
from .services.ai_extract import (AIExtractError, excel_to_text, extract_quote,
                                  validate_and_clean_data)
from .services.excel_io import append_to_master, import_master
from .tasks import read_vendor_quote_with_ai


def bos_like_workbook():
    """Small workbook shaped like the BOS master (Sheet106 style + an old sheet without ENQ)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A2"] = "Line"
    ws["B2"] = "JENCO Quote No."
    ws["E4"] = 1035
    ws["F4"] = "=E4*0.7"
    ws2 = wb.create_sheet("Sheet106")
    ws2["A1"] = "Quotation No. 20263557"
    ws2["A2"] = "Enquiry No. ENQ/2026/10/484"
    ws2["C5"] = "BOS Quote No.\xa0"
    ws2["C8"] = "20263557"
    ws2["D8"] = "Z115313"
    ws2["G8"] = 6
    ws2["I8"] = "=G8*(1-0.15)"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def priced_snapshot(lines):
    """Standard template with formula results filled in, like the browser saves it."""
    snap = sheet_svc.build_standard_snapshot(
        enquiry_no="ENQ/2026/11/1", customer="PT. Test", vendor_name="BOS", vendor_quote_no="123",
        currency="EUR", exchange_rate=22000, margin1=0.8, margin2=0.9, margin3=1,
        discount=0.15, lines=lines)
    sh = sheet_svc.first_sheet(snap)
    for i, ln in enumerate(lines):
        r = sheet_svc.FIRST_LINE_ROW + i
        sh["cellData"][str(r)]["20"]["v"] = ln["sell"]
    return snap


class SheetServiceTests(TestCase):
    def test_standard_template_formulas(self):
        snap = sheet_svc.build_standard_snapshot(
            enquiry_no="ENQ/2026/10/484", customer="PT. Indofood", vendor_name="BOS", vendor_quote_no="20263557",
            currency="EUR", exchange_rate=22000, margin1=0.8, margin2=0.9, margin3=1, discount=0.15)
        sh = sheet_svc.first_sheet(snap)
        self.assertEqual(sheet_svc.get_cell(sh, 1, 2)["v"], "ENQ/2026/10/484")
        self.assertEqual(sheet_svc.get_cell(sh, 1, 8)["v"], 22000.0)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 7)["f"], "=F11*(1-G11)")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 8)["f"], "=H11*$I$2")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 9)["f"], "=I11*D11")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 10)["f"], "=I11/$I$3")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 11)["f"], "=K11/$I$4")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 12)["f"], "=L11/$I$5")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 20)["f"], "=ROUNDUP(M11+Q11+S11+T11,-3)")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 21)["f"], "=U11*D11")
        self.assertEqual(sheet_svc.get_cell(sh, 9, 14)["v"], "Freight Ratio")

    def test_extract_lines_reads_computed_prices(self):
        snap = priced_snapshot([
            {"part": "Z115313", "description": "SPRING", "qty": 6, "unit_price": 6, "sell": 163000},
            {"part": "18210005", "description": "STUFFING BOX", "qty": 3, "unit_price": 545.5, "sell": 14168000},
        ])
        lines, problems = sheet_svc.extract_lines(snap)
        self.assertEqual(problems, [])
        self.assertEqual([(l["part"], l["qty"], l["rate"]) for l in lines],
                         [("Z115313", 6.0, 163000.0), ("18210005", 3.0, 14168000.0)])

    def test_extract_lines_flags_uncalculated(self):
        snap = sheet_svc.build_standard_snapshot(
            enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="", currency="EUR", exchange_rate=1,
            margin1=1, discount=0,
            lines=[{"part": "A", "description": "x", "qty": 1, "unit_price": 10}])
        sh = sheet_svc.first_sheet(snap)
        sh["cellData"][str(sheet_svc.FIRST_LINE_ROW)]["20"].pop("v")   # browser hasn't calculated it yet
        lines, problems = sheet_svc.extract_lines(snap)
        self.assertEqual(lines, [])
        self.assertIn("save it once", problems[0])

    def test_builder_fills_calculated_prices(self):
        # Rotolok INR: 608,500 x 200 / 0.7 / 0.9 / 0.9 = 214,638,448 + packing 9,800 x 200 = 216,598,448 -> 216,599,000
        snap = sheet_svc.build_standard_snapshot(
            enquiry_no="E", customer="C", vendor_name="Rotolok", vendor_quote_no="RV 399-26", currency="INR",
            exchange_rate=200, margin1=0.7, margin2=0.9, margin3=0.9, discount=0,
            lines=[{"part": "35RVCLSS2B0P0I", "description": "350mm RV", "qty": 4, "unit_price": 608500,
                    "packing_per_unit": 9800}],
            quote_total=4 * (608500 + 9800))
        sh = sheet_svc.first_sheet(snap)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 19)["v"], 1960000.0)       # packing per unit (IDR)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 20)["v"], 216599000.0)
        lines, problems = sheet_svc.extract_lines(snap)
        self.assertEqual(problems, [])
        self.assertEqual([(l["qty"], l["rate"]) for l in lines], [(4.0, 216599000.0)])   # packing is not a line
        self.assertEqual(sheet_svc.get_cell(sh, sheet_svc.FIRST_LINE_ROW + 2, 8)["v"], "OK")

    def test_charges_shared_by_freight_ratio_once(self):
        """Ratio uses line value (price after margin x qty) so charges are recovered exactly once."""
        snap = sheet_svc.build_standard_snapshot(
            enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="", currency="INR",
            exchange_rate=200, margin1=0.8,
            lines=[{"part": "A", "description": "valve", "qty": 4, "unit_price": 608500},
                   {"part": "B", "description": "venturi", "qty": 1, "unit_price": 50000}],
            charges={"Freight (Air / Sea)": 60000000, "Port Demurrage Charges": 2500000},
            lot_packing=1000, duty_pct=5)
        sh = sheet_svc.first_sheet(snap)
        total = sheet_svc.FIRST_LINE_ROW + 2
        self.assertAlmostEqual(sheet_svc.get_cell(sh, total, 14)["v"], 1.0)               # ratios add to 100%
        self.assertAlmostEqual(sheet_svc.get_cell(sh, total, 15)["v"], 62500000.0, 2)     # charges recovered once
        self.assertAlmostEqual(sheet_svc.get_cell(sh, total, 19)["v"], 200000.0, 2)       # lot packing (1000 INR)
        # duty = 5% x (vendor invoice in IDR [goods + packing] + total charges), recovered once
        invoice_idr = (608500 * 4 + 50000) * 200 + 1000 * 200
        duty = 0.05 * (invoice_idr + 60000000)        # freight only - demurrage is NOT in the base
        self.assertAlmostEqual(sheet_svc.get_cell(sh, 6, 8)["v"], duty, 2)
        self.assertAlmostEqual(sheet_svc.get_cell(sh, total, 17)["v"], duty, 2)
        self.assertEqual(sheet_svc.get_cell(sh, total, 9)["v"], (608500 * 4 + 50000) * 200)  # Total Cost column
        self.assertEqual(sheet_svc.read_settings(sh)["duty_pct"], 5.0)
        ratio_a = sheet_svc.get_cell(sh, 10, 14)["v"]
        self.assertAlmostEqual(ratio_a, (608500 * 4) / (608500 * 4 + 50000))
        self.assertEqual(sheet_svc.read_settings(sh)["charges"],
                         {"Freight (Air / Sea)": 60000000.0, "Port Demurrage Charges": 2500000.0})

    def test_zero_exchange_rate_is_flagged(self):
        snap = sheet_svc.build_standard_snapshot(
            enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="", currency="CHF", exchange_rate=0,
            margin1=1, discount=0,
            lines=[{"part": "A", "description": "x", "qty": 1, "unit_price": 10}])
        lines, problems = sheet_svc.extract_lines(snap)
        self.assertEqual(lines, [])
        self.assertIn("exchange rate", problems[0])

    def test_duty_cell_takes_plain_percent_and_reads_old_fraction(self):
        kw = dict(enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="", currency="EUR",
                  exchange_rate=20000, margin1=1, lines=[{"part": "A", "description": "x", "qty": 2, "unit_price": 100}],
                  charges={"Freight (Air / Sea)": 1000000})
        sh = sheet_svc.first_sheet(sheet_svc.build_standard_snapshot(duty_pct=5, **kw))
        self.assertEqual(sheet_svc.get_cell(sh, 5, 8)["v"], 5.0)                       # cell shows 5.00%
        self.assertIn("IF($I$6>=1,$I$6/100,$I$6)", sheet_svc.get_cell(sh, 6, 8)["f"])
        self.assertAlmostEqual(sheet_svc.get_cell(sh, 6, 8)["v"], 0.05 * (2 * 100 * 20000 + 1000000))
        # a sheet from the previous version held 0.05 in a % cell -> read back as 5
        old = sheet_svc.first_sheet(sheet_svc.build_standard_snapshot(**kw))
        old["cellData"]["5"]["5"]["v"] = "Import Duty % (empty = no duty)"
        old["cellData"]["5"]["8"]["v"] = 0.05
        self.assertEqual(sheet_svc.read_settings(old)["duty_pct"], 5.0)

    def test_rows_link_by_number_and_broken_sheet_is_rebuilt(self):
        lines = [{"part": f"P{i}", "description": f"item {i}", "qty": i + 1, "unit": "pcs", "unit_price": 100 + i,
                  "discount": 0.1, "packing_per_unit": 5 if i == 2 else 0} for i in range(4)]
        kw = dict(enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="Q", currency="EUR",
                  exchange_rate=20000, margin1=0.8, charges={"Freight (Air / Sea)": 1000000}, duty_pct=5)
        snap = sheet_svc.build_standard_snapshot(lines=lines, **kw)
        sh = sheet_svc.first_sheet(snap)
        # packing is looked up by item No. - no cell-to-cell links between rows
        self.assertIn("MATCH(A11,", sheet_svc.get_cell(sh, 10, 19)["f"])
        self.assertTrue(sheet_svc.is_current_layout(sh))
        self.assertFalse(sheet_svc.repair_standard_formulas(snap)[1])
        # simulate rows deleted in an older sheet: #REF! everywhere -> rebuilt from the typed inputs
        sh["cellData"]["6"]["8"] = {"f": "=#REF!", "v": "#REF!"}
        fixed, changed = sheet_svc.repair_standard_formulas(snap)
        self.assertTrue(changed)
        self.assertEqual(sheet_svc.formula_errors(fixed), [])
        ref = sheet_svc.build_standard_snapshot(lines=lines, **kw)
        self.assertEqual(sheet_svc.extract_lines(fixed)[0], sheet_svc.extract_lines(ref)[0])
        data = sheet_svc.read_sheet_inputs(sheet_svc.first_sheet(snap))
        self.assertEqual([l["packing_per_unit"] for l in data["lines"]], [0, 0, 5.0, 0])
        self.assertEqual((data["vendor_name"], data["vendor_quote_no"], data["duty_pct"]), ("V", "Q", 5.0))

    def test_import_duty_is_cost_packing_freight_only(self):
        """User's case: USD 2,022 x 18,500 + packing USD 100 + freight 18,500,000 at 10% = 5,775,700.
        Clearance is NOT in the base, and the duty cell takes 10 or 10% (0.1)."""
        kw = dict(enquiry_no="E", customer="C", vendor_name="V", vendor_quote_no="Q", currency="USD",
                  exchange_rate=18500, margin1=0.85,
                  lines=[{"part": "X", "description": "item", "qty": 1, "unit_price": 2022}], lot_packing=100,
                  charges={"Freight (Air / Sea)": 18500000, "Custom Clearance Processing": 3000000})
        for typed in (10, 0.1):
            sh = sheet_svc.first_sheet(sheet_svc.build_standard_snapshot(duty_pct=typed, **kw))
            self.assertAlmostEqual(sheet_svc.get_cell(sh, 6, 8)["v"], 5775700.0, 2)
            self.assertIn("$J$23)", sheet_svc.get_cell(sh, 6, 8)["f"])                    # J23 = Freight row
            self.assertEqual(sheet_svc.get_cell(sh, 22, 2)["v"], "Freight (Air / Sea)")
        # a sheet with the previous duty formula is rebuilt on open; "10%" stays 10%
        snap = sheet_svc.build_standard_snapshot(duty_pct=10, **kw)
        sh = sheet_svc.first_sheet(snap)
        sh["cellData"]["6"]["8"]["f"] = '=IF($I$6="",0,$I$6/100*(SUM(J11:J11)+$J$19+$J$29))'
        sh["cellData"]["5"]["8"]["v"] = 0.1
        fixed, changed = sheet_svc.repair_standard_formulas(snap)
        self.assertTrue(changed)
        fs = sheet_svc.first_sheet(fixed)
        self.assertEqual(sheet_svc.get_cell(fs, 5, 8)["v"], 10.0)
        self.assertAlmostEqual(sheet_svc.get_cell(fs, 6, 8)["v"], 5775700.0, 2)

    def test_currency_detection_helpers(self):
        self.assertEqual(sheet_svc.normalize_currency("Rs."), "INR")
        self.assertEqual(sheet_svc.normalize_currency("\u20b9"), "INR")
        self.assertEqual(sheet_svc.normalize_currency("us$"), "USD")
        self.assertEqual(sheet_svc.normalize_currency("\u20ac"), "EUR")
        self.assertEqual(sheet_svc.resolve_rate("INR"), 200.0)
        self.assertEqual(sheet_svc.resolve_rate("USD"), 18500.0)

    def test_diff_snapshots(self):
        a = priced_snapshot([{"part": "A", "description": "x", "qty": 1, "unit_price": 10, "sell": 100}])
        b = json.loads(json.dumps(a))
        sh = sheet_svc.first_sheet(b)
        sh["cellData"]["1"]["8"]["v"] = 21000
        changes = sheet_svc.diff_snapshots(a, b)
        self.assertEqual(changes, [("Price Table", "I2", "22000.0", "21000")])


class ExcelImportTests(TestCase):
    def test_import_master_reads_details_and_formulas(self):
        sheets = import_master(bos_like_workbook())
        self.assertEqual([s["name"] for s in sheets], ["Sheet1", "Sheet106"])
        old, new = sheets
        self.assertEqual(old["details"]["enquiry_no"], "")
        self.assertEqual(new["details"]["enquiry_no"], "ENQ/2026/10/484")
        self.assertEqual(new["details"]["quotation_no"], "20263557")
        self.assertEqual(new["details"]["vendor_quote_no"], "20263557")
        sh = sheet_svc.first_sheet(new["snapshot"])
        self.assertEqual(sheet_svc.get_cell(sh, 7, 8)["f"], "=G8*(1-0.15)")

    def test_append_to_master_keeps_formulas(self):
        snap = priced_snapshot([{"part": "A", "description": "x", "qty": 2, "unit_price": 10, "sell": 300000}])
        data, title, count = append_to_master(bos_like_workbook().getvalue(), snap, "ENQ 2026 11 1")
        self.assertEqual(count, 3)
        wb = openpyxl.load_workbook(io.BytesIO(data))
        self.assertEqual(wb.sheetnames, ["Sheet1", "Sheet106", "ENQ 2026 11 1"])
        ws = wb["ENQ 2026 11 1"]
        self.assertEqual(ws["U11"].value, "=ROUNDUP(M11+Q11+S11+T11,-3)")
        self.assertEqual(ws["B11"].value, "A")
        # same title again gets a unique name
        _data2, title2, _count2 = append_to_master(data, snap, "ENQ 2026 11 1")
        self.assertEqual(title2, "ENQ 2026 11 1 (2)")


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="")
class WorkflowTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="VQ Test Sales", slug="vq-test-sales")
        self.gm = EmployeeUser.objects.create_user(email="gm@example.com", password="x", role="SUPER_ADMIN",
                                                   department=dept, full_name="Umapathi", status="APPROVED")
        self.ibrahim = EmployeeUser.objects.create_user(email="ibrahim@example.com", password="x", role="ADMIN",
                                                        department=dept, full_name="Md Ibrahim", status="APPROVED")
        self.employee = EmployeeUser.objects.create_user(email="emp@example.com", password="x", role="EMPLOYEE",
                                                         department=dept, full_name="Emp", status="APPROVED")
        self.vendor = Vendor.objects.create(name="BOS Homogenisers", code="BOS", currency="EUR",
                                            default_exchange_rate=22000, default_discount=0.15)
        workflow.import_vendor_master(self.vendor, SimpleUploadedFile("Price_List_BOS.xlsx", bos_like_workbook().getvalue()), self.gm)

    def _quote(self):
        quote, rev = workflow.create_quote(enquiry_number="enq/2026/11/500", customer_name="PT. Indofood",
                                           vendor=self.vendor, vendor_quote_no="20263557", quote_file=None,
                                           user=self.ibrahim)
        workflow.save_snapshot(rev, priced_snapshot([
            {"part": "Z115313", "description": "SPRING", "qty": 6, "unit_price": 6, "sell": 163000}]), self.ibrahim)
        rev.refresh_from_db()
        return quote, rev

    def test_master_import_creates_past_sheets(self):
        self.assertEqual(self.vendor.master_sheets.count(), 2)
        self.assertEqual(self.vendor.master_sheets.filter(details_missing=True).count(), 1)

    def test_full_approval_flow_without_zoho(self):
        quote, rev = self._quote()
        self.assertEqual(quote.enquiry.number, "ENQ/2026/11/500")
        self.assertTrue(rev.changes.exists())
        workflow.submit(rev, self.ibrahim)
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_IN_REVIEW)
        self.assertTrue(Notification.objects.filter(user=self.gm, link__contains=f"/vendor-quotes/quotes/{quote.id}/").exists())
        self.assertTrue(EmailLog.objects.filter(recipient_email="gm@example.com", email_type="VENDOR_QUOTE_MAIL").exists())
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm, "ok")
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_APPROVED)
        self.assertEqual(rev.excel_status, QuoteRevision.OUTPUT_DONE, rev.excel_error)
        self.assertEqual(rev.master_sheet_name, "ENQ 2026 11 500")
        self.assertEqual(rev.zoho_status, QuoteRevision.OUTPUT_WAITING)
        new_master = self.vendor.current_master
        wb = openpyxl.load_workbook(new_master.file.path)
        self.assertIn("ENQ 2026 11 500", wb.sheetnames)
        self.assertEqual(VendorMasterFile.objects.filter(vendor=self.vendor).count(), 2)

    def test_employee_cannot_approve_or_edit(self):
        _quote, rev = self._quote()
        workflow.submit(rev, self.ibrahim)
        with self.assertRaises(workflow.WorkflowError):
            workflow.approve(rev, self.ibrahim)   # ADMIN is not an approver by default
        self.assertFalse(workflow.can_edit(self.employee))
        with self.assertRaises(workflow.WorkflowError):
            workflow.save_snapshot(rev, rev.snapshot, self.ibrahim)  # locked while in review

    def test_send_back_requires_comment_and_reopens(self):
        _quote, rev = self._quote()
        workflow.submit(rev, self.ibrahim)
        with self.assertRaises(workflow.WorkflowError):
            workflow.send_back(rev, self.gm, "")
        workflow.send_back(rev, self.gm, "Margin 0.85 please")
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_SENT_BACK)
        self.assertTrue(workflow.can_edit_revision(self.ibrahim, rev))

    @patch("vendor_quotes.services.zoho.create_draft_estimate")
    @patch("vendor_quotes.services.zoho.resolve_customer", return_value="cust1")
    def test_zoho_numbering_for_original_and_revision(self, _resolve, create):
        ZohoConnection.objects.create(pk=1, refresh_token="r")
        create.side_effect = [("est1", "FFI_26000278"), ("est2", "FFI_26000278R1")]
        quote, rev = self._quote()
        workflow.submit(rev, self.ibrahim)
        with self.settings(ZOHO_CLIENT_ID="id", ZOHO_CLIENT_SECRET="s"), self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm)
        rev.refresh_from_db()
        self.assertEqual(rev.zoho_estimate_number, "FFI_26000278")
        self.assertIsNone(create.call_args_list[0].kwargs["estimate_number"])
        self.assertEqual(create.call_args_list[0].kwargs["reference"], "ENQ/2026/11/500")
        self.assertEqual(create.call_args_list[0].kwargs["lines"][0]["rate"], 163000.0)

        r1 = workflow.revise(quote, self.ibrahim)
        self.assertEqual(r1.number, 1)
        workflow.save_snapshot(r1, priced_snapshot([
            {"part": "Z115313", "description": "SPRING", "qty": 6, "unit_price": 6, "sell": 150000}]), self.ibrahim)
        workflow.submit(r1, self.ibrahim)
        with self.settings(ZOHO_CLIENT_ID="id", ZOHO_CLIENT_SECRET="s"), self.captureOnCommitCallbacks(execute=True):
            workflow.approve(r1, self.gm)
        r1.refresh_from_db()
        self.assertEqual(create.call_args_list[1].kwargs["estimate_number"], "FFI_26000278R1")
        self.assertEqual(r1.master_sheet_name, "ENQ 2026 11 500 - R1")

    def test_revision_number_helper(self):
        self.assertEqual(zoho.revision_number_for("26000231", 1), "26000231R1")
        self.assertEqual(zoho.revision_number_for("FFI_26000278", 2), "FFI_26000278R2")
        self.assertEqual(zoho.revision_number_for("26000231R5", 6), "26000231R6")


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="")
class ViewTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="VQ Test Ops", slug="vq-test-ops")
        self.gm = EmployeeUser.objects.create_user(email="gm@example.com", password="x", role="SUPER_ADMIN",
                                                   department=dept, full_name="GM", status="APPROVED")
        self.emp = EmployeeUser.objects.create_user(email="e@example.com", password="x", role="EMPLOYEE",
                                                    department=dept, full_name="E", status="APPROVED")
        self.vendor = Vendor.objects.create(name="BOS", code="BOS", currency="EUR", default_exchange_rate=22000)

    def test_pages_and_create_flow(self):
        self.client.force_login(self.gm)
        for name in ["quote_list", "quote_create", "vendor_list", "zoho_settings"]:
            self.assertEqual(self.client.get(reverse(f"vendor_quotes:{name}")).status_code, 200, name)
        resp = self.client.post(reverse("vendor_quotes:quote_create"), {
            "enquiry_number": "ENQ/2026/11/9", "customer_name": "PT. A", "vendor": self.vendor.id,
            "vendor_quote_no": "1", "start": "standard",
            "quote_file": SimpleUploadedFile("q.pdf", b"%PDF-1.4 test", content_type="application/pdf")})
        self.assertEqual(resp.status_code, 302)
        quote = self.vendor.quotes.get()
        page = self.client.get(reverse("vendor_quotes:quote_detail", args=[quote.id]))
        self.assertContains(page, "sheet-data")
        self.assertContains(page, "Send for approval")
        rev = quote.revisions.get()
        save = self.client.post(reverse("vendor_quotes:revision_save", args=[rev.id]),
                                data=json.dumps({"snapshot": priced_snapshot([{"part": "A", "description": "d", "qty": 1, "unit_price": 1, "sell": 5000}])}),
                                content_type="application/json")
        self.assertEqual(save.json()["lines"], 1)
        self.assertEqual(self.client.get(reverse("vendor_quotes:quote_file", args=[quote.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse("vendor_quotes:revision_excel", args=[rev.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse("vendor_quotes:vendor_detail", args=[self.vendor.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse("vendor_quotes:enquiry_detail", args=[quote.enquiry.id])).status_code, 200)

    def test_employee_is_blocked(self):
        self.client.force_login(self.emp)
        self.assertEqual(self.client.get(reverse("vendor_quotes:quote_list")).status_code, 403)
        self.assertNotContains(self.client.get("/employee-dashboard/"), "Vendor Quotes")


class AIQuoteExtractionTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="VQ AI Sales", slug="vq-ai-sales")
        self.gm = EmployeeUser.objects.create_user(
            email="gm_ai@example.com", password="x", role="SUPER_ADMIN",
            department=dept, full_name="GM AI", status="APPROVED"
        )
        self.ibrahim = EmployeeUser.objects.create_user(
            email="ibrahim_ai@example.com", password="x", role="ADMIN",
            department=dept, full_name="Md Ibrahim AI", status="APPROVED"
        )
        self.emp = EmployeeUser.objects.create_user(
            email="emp_ai@example.com", password="x", role="EMPLOYEE",
            department=dept, full_name="Emp AI", status="APPROVED"
        )
        self.vendor = Vendor.objects.create(
            name="Alpha Supplies", code="ALPHA", currency="EUR",
            default_exchange_rate=20000, default_margin_factor=0.85,
            default_duty_factor=0.9, default_freight_factor=1.05,
            default_discount=0.1
        )

    @override_settings(GEMINI_API_KEY="")
    def test_missing_api_key_raises_error(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(AIExtractError) as cm:
                extract_quote(b"%PDF-dummy", "quote.pdf")
            self.assertIn("API key is not configured", str(cm.exception))

    @override_settings(GEMINI_API_KEY="dummy-key")
    def test_file_size_exceeded_raises_error(self):
        huge_bytes = b"0" * (20 * 1024 * 1024 + 1)
        with self.assertRaises(AIExtractError) as cm:
            extract_quote(huge_bytes, "quote.pdf")
        self.assertIn("exceeds the 20 MB limit", str(cm.exception))

    @override_settings(GEMINI_API_KEY="dummy-key")
    def test_unsupported_file_extension(self):
        with self.assertRaises(AIExtractError) as cm:
            extract_quote(b"word document content", "quote.docx")
        self.assertIn("Unsupported file format", str(cm.exception))

    def test_excel_to_text_conversion(self):
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Items"
        ws1.append(["Part No", "Description", "Qty", "Price"])
        ws1.append(["P-001", "Sensor Unit", 2, 150.5])
        ws2 = wb.create_sheet(title="Terms")
        ws2.append(["Freight", 50])
        buf = io.BytesIO()
        wb.save(buf)
        excel_bytes = buf.getvalue()

        text = excel_to_text(excel_bytes, "test.xlsx")
        self.assertIn("--- Sheet: Items ---", text)
        self.assertIn("P-001", text)
        self.assertIn("Sensor Unit", text)
        self.assertIn("--- Sheet: Terms ---", text)
        self.assertIn("Freight", text)

    def test_validation_and_clean_data(self):
        raw_data = {
            "vendor_quote_no": "VQ-100",
            "currency": "usd",
            "freight_or_courier": "75.5",
            "quote_total": "1200",
            "lines": [
                {"line_no": 1, "part_no": "A1", "description": "Good part", "qty": 10, "unit": "pcs", "unit_price": 50, "discount_percent": 15},
                {"line_no": 2, "part_no": "A2", "description": "Zero qty", "qty": 0, "unit": "pcs", "unit_price": 20},
                {"line_no": 3, "part_no": "A3", "description": "Negative price", "qty": 2, "unit": "pcs", "unit_price": -10},
                {"line_no": 4, "part_no": "", "description": "", "qty": 1, "unit": "pcs", "unit_price": 30},
                {"line_no": 5, "part_no": "A5", "description": "Over discount", "qty": 1, "unit": "pcs", "unit_price": 100, "discount_percent": 150},
            ],
            "warnings": ["Initial prompt warning"],
        }
        cleaned = validate_and_clean_data(raw_data)
        self.assertEqual(cleaned["currency"], "USD")
        self.assertEqual(cleaned["freight_or_courier"], 75.5)
        self.assertEqual(cleaned["quote_total"], 1200.0)
        self.assertEqual(len(cleaned["lines"]), 2)
        self.assertEqual(cleaned["lines"][0]["part_no"], "A1")
        self.assertEqual(cleaned["lines"][1]["part_no"], "A5")
        self.assertIsNone(cleaned["lines"][1]["discount_percent"])

        warning_texts = " ".join(cleaned["warnings"])
        self.assertIn("invalid quantity", warning_texts)
        self.assertIn("invalid unit price", warning_texts)
        self.assertIn("both part number and description are empty", warning_texts)
        self.assertIn("out of bounds", warning_texts)

    @override_settings(GEMINI_API_KEY="dummy-key")
    @patch("google.genai.Client")
    def test_extract_quote_pdf_mocked(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_response = MagicMock()
        mock_response.parsed = None
        mock_response.text = json.dumps({
            "vendor_quote_no": "VQ-PDF-999",
            "quote_date": "2026-11-09",
            "currency": "EUR",
            "freight_or_courier": 120.0,
            "quote_total": 2500.0,
            "lines": [
                {"line_no": 1, "part_no": "PART-1", "description": "Hydraulic Valve", "qty": 4, "unit": "pcs", "unit_price": 350.0, "discount_percent": 10.0, "notes": "standard"},
                {"line_no": 2, "part_no": "PART-2", "description": "Seal Kit", "qty": 10, "unit": "set", "unit_price": 45.0, "discount_percent": None, "notes": ""},
            ],
            "warnings": [],
        })
        mock_client.models.generate_content.return_value = mock_response

        res = extract_quote(b"%PDF-1.4 test binary stream", "vendor_quote.pdf")
        self.assertEqual(res["vendor_quote_no"], "VQ-PDF-999")
        self.assertEqual(res["currency"], "EUR")
        self.assertEqual(res["freight_or_courier"], 120.0)
        self.assertEqual(res["quote_total"], 2500.0)
        self.assertEqual(len(res["lines"]), 2)
        self.assertEqual(res["lines"][0]["part_no"], "PART-1")

    @override_settings(GEMINI_API_KEY="dummy-key")
    @patch("google.genai.Client")
    def test_extract_quote_excel_mocked(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_response = MagicMock()
        mock_response.parsed = None
        mock_response.text = json.dumps({
            "vendor_quote_no": "VQ-XLSX-123",
            "quote_date": "2026-11-09",
            "currency": "USD",
            "freight_or_courier": 0,
            "quote_total": 500.0,
            "lines": [
                {"line_no": 1, "part_no": "E-1", "description": "Filter", "qty": 2, "unit": "pcs", "unit_price": 250.0, "discount_percent": 5.0, "notes": ""},
            ],
            "warnings": [],
        })
        mock_client.models.generate_content.return_value = mock_response

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Part", "Price"])
        ws.append(["E-1", 250])
        buf = io.BytesIO()
        wb.save(buf)

        res = extract_quote(buf.getvalue(), "quote.xlsx")
        self.assertEqual(res["vendor_quote_no"], "VQ-XLSX-123")
        self.assertEqual(res["currency"], "USD")
        self.assertEqual(len(res["lines"]), 1)

    def test_packing_is_converted_to_per_unit(self):
        cleaned = validate_and_clean_data({"lines": [
            {"part_no": "RV", "description": "BL 300", "qty": 4, "unit_price": 27788,
             "packing_amount": 500, "packing_basis": "per_line"},
            {"part_no": "RV2", "description": "350mm", "qty": 4, "unit_price": 608500,
             "packing_amount": 9800, "packing_basis": "per_unit"},
            {"part_no": "ZSS", "description": "switch", "qty": 4, "unit_price": 53000},
        ], "packing_total": 0})
        self.assertEqual([l["packing_per_unit"] for l in cleaned["lines"]], [125.0, 9800.0, 0.0])
        self.assertIsNone(cleaned["packing_total"])

    def test_apply_ai_result_to_sheet_snapshot(self):
        quote, rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/700", customer_name="PT. Testing",
            vendor=self.vendor, vendor_quote_no="", quote_file=None,
            user=self.ibrahim
        )
        ai_data = {
            "vendor_quote_no": "EXTRACTED-777",
            "currency": "EUR",
            "freight_or_courier": 250.0,
            "quote_total": 4500.0,
            "lines": [
                {"line_no": 1, "part_no": "P-100", "description": "Pump Model A", "qty": 2, "unit": "pcs", "unit_price": 1000.0, "discount_percent": 20.0},
                {"line_no": 2, "part_no": "P-200", "description": "Pump Model B", "qty": 3, "unit": "pcs", "unit_price": 800.0, "discount_percent": None},
            ],
            "warnings": ["Skipped unpriced spare"],
        }
        n_lines = workflow.apply_ai_result(quote, rev, ai_data, self.ibrahim)
        self.assertEqual(n_lines, 2)
        quote.refresh_from_db()
        rev.refresh_from_db()

        self.assertEqual(quote.vendor_quote_no, "EXTRACTED-777")
        self.assertEqual(quote.currency, "EUR")

        sh = sheet_svc.first_sheet(rev.snapshot)
        self.assertEqual(sheet_svc.get_cell(sh, 1, 8)["v"], 20000.0)   # exchange rate
        self.assertEqual(sheet_svc.get_cell(sh, 2, 8)["v"], 0.85)      # margin 1
        self.assertEqual(sheet_svc.get_cell(sh, 3, 8)["v"], 0.9)       # margin 2
        self.assertEqual(sheet_svc.get_cell(sh, 4, 8)["v"], 1.05)      # margin 3
        self.assertEqual(sheet_svc.get_cell(sh, 7, 8)["v"], 4500.0)    # vendor quote total
        # freight from the vendor quote is NOT put into the sheet - charges are typed in IDR
        self.assertEqual(sheet_svc.read_settings(sh)["charges"], {})
        self.assertIn("enter the charges in IDR", quote.events.get(action="ai_filled").message)

        # Line 1 (Excel row 9, 0-based row 8)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 1)["v"], "P-100")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 2)["v"], "Pump Model A")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 3)["v"], 2.0)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 5)["v"], 1000.0)
        self.assertEqual(sheet_svc.get_cell(sh, 10, 6)["v"], 0.20)

        # Line 2 (Excel row 10, 0-based row 9)
        self.assertEqual(sheet_svc.get_cell(sh, 11, 1)["v"], "P-200")
        self.assertEqual(sheet_svc.get_cell(sh, 11, 2)["v"], "Pump Model B")
        self.assertEqual(sheet_svc.get_cell(sh, 11, 3)["v"], 3.0)
        self.assertEqual(sheet_svc.get_cell(sh, 11, 5)["v"], 800.0)
        self.assertEqual(sheet_svc.get_cell(sh, 11, 6)["v"], 0.1)

        self.assertTrue(rev.changes.exists())
        self.assertTrue(quote.events.filter(action="ai_filled").exists())

    def _rotolok(self, currency="INR", rate=0):
        return Vendor.objects.create(name="Rotolok Valves", code="ROTOLOK", currency=currency,
                                     default_exchange_rate=rate, default_margin_factor=0.7,
                                     default_duty_factor=0.9, default_freight_factor=0.9)

    def test_apply_ai_detects_inr_and_uses_inr_rate(self):
        vendor = self._rotolok(currency="EUR", rate=22000)   # vendor default is EUR, quote is in INR
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2668", customer_name="PT. X",
                                           vendor=vendor, vendor_quote_no="", quote_file=None, user=self.ibrahim)
        workflow.apply_ai_result(quote, rev, {
            "currency": "Rs.", "quote_total": 2473200,
            "lines": [{"part_no": "35RVCLSS2B0P0I", "description": "350mm RV", "qty": 4, "unit_price": 608500,
                       "packing_per_unit": 9800}],
        }, self.ibrahim)
        quote.refresh_from_db(); rev.refresh_from_db()
        self.assertEqual(quote.currency, "INR")
        sh = sheet_svc.first_sheet(rev.snapshot)
        self.assertEqual(sheet_svc.get_cell(sh, 1, 8)["v"], 200.0)
        self.assertEqual(sheet_svc.get_cell(sh, 5, 2)["v"], "INR")
        self.assertEqual(sheet_svc.get_cell(sh, 10, 20)["v"], 216599000.0)
        lines, problems = sheet_svc.extract_lines(rev.snapshot)
        self.assertEqual(problems, [])
        self.assertEqual(len(lines), 1)

    def test_apply_ai_detects_usd(self):
        vendor = self._rotolok(currency="INR", rate=200)
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2701", customer_name="PT. Y",
                                           vendor=vendor, vendor_quote_no="", quote_file=None, user=self.ibrahim)
        workflow.apply_ai_result(quote, rev, {
            "currency": "USD", "lines": [{"part_no": "20ECCSLSS2B0P0I", "description": "200mm RV", "qty": 6, "unit_price": 6750}],
        }, self.ibrahim)
        quote.refresh_from_db(); rev.refresh_from_db()
        self.assertEqual(quote.currency, "USD")
        sh = sheet_svc.first_sheet(rev.snapshot)
        self.assertEqual(sheet_svc.get_cell(sh, 1, 8)["v"], 18500.0)
        self.assertIn("USD", sheet_svc.get_cell(sh, 9, 5)["v"])

    def test_apply_ai_on_copied_master_sheet_ignores_its_cells(self):
        """A sheet copied from an old Rotolok master has other numbers in J1:J6 - they must not
        become the exchange rate / freight (this produced rate 0 and freight 178,392,857)."""
        vendor = self._rotolok(currency="INR", rate=0)
        master = {"sheetOrder": ["s"], "sheets": {"s": {"id": "s", "name": "Sheet49", "cellData": {
            "0": {"9": {"v": ""}}, "3": {"9": {"v": "margin 1"}},
            "4": {"9": {"v": 178392857.14}, "7": {"v": 0.7}}, "5": {"9": {"v": 99}}}}}}
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2669", customer_name="PT. Z",
                                           vendor=vendor, vendor_quote_no="", quote_file=None,
                                           user=self.ibrahim, start_from=master)
        workflow.apply_ai_result(quote, rev, {
            "currency": "INR", "lines": [{"part_no": "RV", "description": "RV", "qty": 1, "unit_price": 100000}],
        }, self.ibrahim)
        rev.refresh_from_db()
        sh = sheet_svc.first_sheet(rev.snapshot)
        settings = sheet_svc.read_settings(sh)
        self.assertEqual(settings["rate"], 200.0)
        self.assertEqual(settings["m1"], 0.7)
        self.assertEqual(settings["charges"], {})

    def _break_duty(self, rev):
        """Make the sheet look like one from the first duty version where the formula was typed over."""
        snap = rev.snapshot
        sh = sheet_svc.first_sheet(snap)
        sh["cellData"]["5"]["5"]["v"] = "Import Duty % (empty = no duty)"
        sh["cellData"]["5"]["8"] = {"v": 5, "s": "pctd"}
        sh["cellData"]["6"]["8"] = {"v": 0, "s": "tot"}
        return snap

    def test_duty_formula_repaired_when_page_opens_and_on_save(self):
        vendor = self._rotolok(currency="INR", rate=200)
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2671", customer_name="PT. D",
                                           vendor=vendor, vendor_quote_no="", quote_file=None, user=self.ibrahim)
        workflow.apply_ai_result(quote, rev, {"currency": "INR", "lines": [
            {"part_no": "RV", "description": "RV", "qty": 2, "unit_price": 100000}]}, self.ibrahim)
        rev.refresh_from_db()
        rev.snapshot = self._break_duty(rev)
        rev.save()
        # opening the page puts the formula back
        self.client.force_login(self.ibrahim)
        self.assertEqual(self.client.get(reverse("vendor_quotes:quote_detail", args=[quote.id])).status_code, 200)
        rev.refresh_from_db()
        sh = sheet_svc.first_sheet(rev.snapshot)
        self.assertIn("IF($I$6>=1,$I$6/100,$I$6)", sheet_svc.get_cell(sh, 6, 8)["f"])
        self.assertEqual(sheet_svc.get_cell(sh, 5, 8)["v"], 5)
        self.assertEqual(sheet_svc.get_cell(sh, 5, 5)["v"], sheet_svc.DUTY_LABEL)
        # typing over Import Duty and saving: formula restored, page told to reload
        broken = self._break_duty(rev)
        resp = self.client.post(reverse("vendor_quotes:revision_save", args=[rev.id]),
                                data=json.dumps({"snapshot": broken}), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["repaired"])
        rev.refresh_from_db()
        self.assertIn("IF($I$6>=1,$I$6/100,$I$6)", sheet_svc.get_cell(sheet_svc.first_sheet(rev.snapshot), 6, 8)["f"])
        # a correct sheet is not touched
        self.assertFalse(sheet_svc.repair_standard_formulas(rev.snapshot)[1])

    def test_formula_error_blocks_sending(self):
        vendor = self._rotolok(currency="INR", rate=200)
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2672", customer_name="PT. E",
                                           vendor=vendor, vendor_quote_no="", quote_file=None, user=self.ibrahim)
        workflow.apply_ai_result(quote, rev, {"currency": "INR", "lines": [
            {"part_no": "RV", "description": "RV", "qty": 2, "unit_price": 100000}]}, self.ibrahim)
        rev.refresh_from_db()
        snap = rev.snapshot
        sheet_svc.first_sheet(snap)["cellData"]["6"]["8"]["v"] = "#REF!"
        rev.snapshot = snap
        rev.save()
        self.assertEqual(sheet_svc.formula_errors(rev.snapshot), ["I7 shows #REF!"])
        lines, problems = sheet_svc.extract_lines(rev.snapshot)
        self.assertIn("I7 shows #REF!", problems[0])
        with self.assertRaises(workflow.WorkflowError) as e:
            workflow.submit(rev, self.ibrahim)
        self.assertIn("#REF!", str(e.exception))
        rev.refresh_from_db()
        self.assertEqual(rev.status, rev.STATUS_DRAFT)

    def test_ai_reread_keeps_typed_margins_and_charges(self):
        vendor = self._rotolok(currency="INR", rate=200)
        quote, rev = workflow.create_quote(enquiry_number="ENQ/2026/09/2670", customer_name="PT. K",
                                           vendor=vendor, vendor_quote_no="", quote_file=None, user=self.ibrahim)
        ai = {"currency": "INR", "lines": [{"part_no": "RV", "description": "RV", "qty": 2, "unit_price": 100000}]}
        workflow.apply_ai_result(quote, rev, ai, self.ibrahim)
        rev.refresh_from_db()
        # user types Margin 1 = 0.75 and a freight charge, then reads the quote again
        snap = rev.snapshot
        sh = sheet_svc.first_sheet(snap)
        self.assertNotIn("duty_pct", sheet_svc.read_settings(sh))     # duty starts empty
        sh["cellData"]["2"]["8"]["v"] = 0.75
        sh["cellData"]["5"]["8"]["v"] = 5                             # Import Duty % = 5 (typed as 5)
        for r, c, cell in sheet_svc.iter_cells(sh):
            if c == 2 and cell.get("v") == "Freight (Air / Sea)":
                sh["cellData"][str(r)]["9"]["v"] = 5000000
        workflow.save_snapshot(rev, snap, self.ibrahim)
        workflow.apply_ai_result(quote, rev, ai, self.ibrahim)
        rev.refresh_from_db()
        settings = sheet_svc.read_settings(sheet_svc.first_sheet(rev.snapshot))
        self.assertEqual(settings["m1"], 0.75)
        self.assertEqual(settings["charges"], {"Freight (Air / Sea)": 5000000.0})
        self.assertEqual(settings["duty_pct"], 5.0)

    def test_apply_ai_refuses_approved_revision(self):
        quote, rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/800", customer_name="PT. Approved",
            vendor=self.vendor, vendor_quote_no="", quote_file=None,
            user=self.ibrahim
        )
        workflow.save_snapshot(rev, priced_snapshot([
            {"part": "Z1", "description": "D1", "qty": 1, "unit_price": 10, "sell": 1000}
        ]), self.ibrahim)
        rev.refresh_from_db()
        workflow.submit(rev, self.ibrahim)
        rev.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm)
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_APPROVED)

        # Direct workflow call raises WorkflowError
        with self.assertRaises(workflow.WorkflowError):
            workflow.apply_ai_result(quote, rev, {"lines": []}, self.ibrahim)

        # Celery task fails gracefully
        quote.quote_file = SimpleUploadedFile("quote.pdf", b"%PDF-1.4 sample")
        quote.save()
        read_vendor_quote_with_ai(quote.id, self.ibrahim.id)
        quote.refresh_from_db()
        self.assertEqual(quote.ai_status, VendorQuote.AI_FAILED)
        self.assertIn("not editable", quote.ai_error)

    @override_settings(GEMINI_API_KEY="dummy-key")
    @patch("vendor_quotes.tasks.read_vendor_quote_with_ai.delay")
    def test_ai_read_and_status_views(self, mock_task_delay):
        quote, rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/900", customer_name="PT. ViewTest",
            vendor=self.vendor, vendor_quote_no="",
            quote_file=SimpleUploadedFile("vendor.pdf", b"%PDF-dummy-content"),
            user=self.ibrahim
        )

        # Block unauthorized employee
        self.client.force_login(self.emp)
        resp = self.client.post(reverse("vendor_quotes:quote_ai_read", args=[quote.id]))
        self.assertEqual(resp.status_code, 403)

        # Ibrahim (authorized) triggers AI read
        self.client.force_login(self.ibrahim)
        resp = self.client.post(reverse("vendor_quotes:quote_ai_read", args=[quote.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["ok"], True)
        self.assertEqual(resp.json()["status"], "RUNNING")
        mock_task_delay.assert_called_once_with(quote.id, self.ibrahim.id)

        # Check AI status view
        quote.ai_status = VendorQuote.AI_DONE
        quote.ai_result = {
            "quote_total": 1500.0,
            "lines": [{"part_no": "A", "qty": 1}],
            "warnings": ["Test warning"]
        }
        quote.save()

        status_resp = self.client.get(reverse("vendor_quotes:quote_ai_status", args=[quote.id]))
        self.assertEqual(status_resp.status_code, 200)
        data = status_resp.json()
        self.assertEqual(data["status"], "DONE")
        self.assertEqual(data["lines_count"], 1)
        self.assertEqual(data["quote_total"], 1500.0)
        self.assertEqual(data["warnings"], ["Test warning"])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="")
class DeleteAndVoidTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name="VQ Del Department", slug="vq-del-dept")
        self.gm = EmployeeUser.objects.create_user(
            email="gm_del@example.com", password="x", role="SUPER_ADMIN",
            department=self.dept, full_name="GM Approver", status="APPROVED"
        )
        self.ibrahim = EmployeeUser.objects.create_user(
            email="ibrahim_del@example.com", password="x", role="ADMIN",
            department=self.dept, full_name="Ibrahim Admin", status="APPROVED"
        )
        vq_group, _ = Group.objects.get_or_create(name="Vendor Quotes")
        self.editor = EmployeeUser.objects.create_user(
            email="editor_del@example.com", password="x", role="EMPLOYEE",
            department=self.dept, full_name="Editor Staff", status="APPROVED"
        )
        self.editor.groups.add(vq_group)
        self.emp = EmployeeUser.objects.create_user(
            email="unauth_del@example.com", password="x", role="EMPLOYEE",
            department=self.dept, full_name="Unauth Staff", status="APPROVED"
        )
        self.vendor = Vendor.objects.create(
            name="Vendor Del Test", code="VDT", currency="EUR",
            default_exchange_rate=22000, default_discount=0.15
        )

    def _create_quote_with_file(self, user=None, enq_num="ENQ/2026/11/100", filename="quote.pdf"):
        user = user or self.editor
        qfile = SimpleUploadedFile(filename, b"%PDF-1.4 dummy quote bytes")
        quote, rev = workflow.create_quote(
            enquiry_number=enq_num, customer_name="Customer Del",
            vendor=self.vendor, vendor_quote_no="Q-100",
            quote_file=qfile, user=user
        )
        workflow.save_snapshot(rev, priced_snapshot([
            {"part": "P1", "description": "Part 1", "qty": 2, "unit_price": 50, "sell": 150000}
        ]), user)
        rev.refresh_from_db()
        return quote, rev

    def test_rule1_delete_quote_allowed_and_cascades(self):
        quote, rev = self._create_quote_with_file(user=self.editor)
        file_path = quote.quote_file.name
        self.assertTrue(default_storage.exists(file_path))
        enq = quote.enquiry

        # Creator deletes draft quote
        self.assertTrue(workflow.can_delete_quote(quote, self.editor))
        workflow.delete_quote(quote, self.editor)

        # Quote and related records deleted
        self.assertFalse(VendorQuote.objects.filter(id=quote.id).exists())
        self.assertFalse(QuoteRevision.objects.filter(id=rev.id).exists())
        # File removed from storage
        self.assertFalse(default_storage.exists(file_path))
        # Enquiry auto-deleted since no other quotes remain
        self.assertFalse(Enquiry.objects.filter(id=enq.id).exists())
        # Activity log entry written
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains=enq.number
        ).exists())

    def test_rule1_delete_quote_keeps_enquiry_if_other_quotes_exist(self):
        q1, _r1 = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/200", filename="q1.pdf")
        enq = q1.enquiry
        v2 = Vendor.objects.create(name="Vendor 2", code="V2", currency="EUR")
        q2, _r2 = workflow.create_quote(
            enquiry_number=enq.number, customer_name="Customer Del",
            vendor=v2, vendor_quote_no="Q-200",
            quote_file=SimpleUploadedFile("q2.pdf", b"%PDF bytes"), user=self.editor
        )

        workflow.delete_quote(q1, self.editor)
        self.assertFalse(VendorQuote.objects.filter(id=q1.id).exists())
        self.assertTrue(Enquiry.objects.filter(id=enq.id).exists())
        self.assertTrue(VendorQuote.objects.filter(id=q2.id).exists())

    def test_rule1_delete_quote_in_review_permissions(self):
        quote, rev = self._create_quote_with_file(user=self.editor)
        workflow.submit(rev, self.editor)
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_IN_REVIEW)

        # Editor (creator) cannot delete quote while in review
        self.assertFalse(workflow.can_delete_quote(quote, self.editor))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_quote(quote, self.editor)

        # Approver CAN delete quote in review
        self.assertTrue(workflow.can_delete_quote(quote, self.gm))
        workflow.delete_quote(quote, self.gm)
        self.assertFalse(VendorQuote.objects.filter(id=quote.id).exists())

    def test_rule1_delete_quote_refused_if_approved_or_void(self):
        quote, rev = self._create_quote_with_file(user=self.editor)
        workflow.submit(rev, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm)
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_APPROVED)

        # Refused if approved
        self.assertFalse(workflow.can_delete_quote(quote, self.gm))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_quote(quote, self.gm)

        # Refused if void
        workflow.void_revision(rev, self.gm, "Voiding approved")
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_VOID)
        self.assertFalse(workflow.can_delete_quote(quote, self.gm))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_quote(quote, self.gm)

    def test_rule2_discard_revision_allowed_on_latest_unapproved(self):
        quote, r0 = self._create_quote_with_file(user=self.editor)
        workflow.submit(r0, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(r0, self.gm)

        r1 = workflow.revise(quote, self.editor)
        self.assertEqual(r1.number, 1)
        self.assertEqual(r1.status, QuoteRevision.STATUS_DRAFT)

        self.assertTrue(workflow.can_discard_revision(r1, self.editor))
        workflow.discard_revision(r1, self.editor)

        self.assertFalse(QuoteRevision.objects.filter(id=r1.id).exists())
        self.assertTrue(QuoteRevision.objects.filter(id=r0.id).exists())
        self.assertEqual(quote.latest_revision.id, r0.id)
        self.assertTrue(quote.events.filter(action="discard_revision").exists())
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains="Discarded revision R1"
        ).exists())

    def test_rule2_discard_revision_refused_on_r0_or_non_latest_or_unauthorized(self):
        quote, r0 = self._create_quote_with_file(user=self.editor)
        # Cannot discard R0
        self.assertFalse(workflow.can_discard_revision(r0, self.editor))
        with self.assertRaises(workflow.WorkflowError):
            workflow.discard_revision(r0, self.editor)

        # Disallow unauthorized employee
        with self.assertRaises(workflow.WorkflowError):
            workflow.discard_revision(r0, self.emp)

    def test_rule3_void_revision_flow(self):
        quote, rev = self._create_quote_with_file(user=self.editor)
        workflow.submit(rev, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm)
        rev.refresh_from_db()

        # Non-approver cannot void
        self.assertFalse(workflow.can_void_revision(rev, self.editor))
        with self.assertRaises(workflow.WorkflowError):
            workflow.void_revision(rev, self.editor, "test")

        # Empty comment refused
        self.assertTrue(workflow.can_void_revision(rev, self.gm))
        with self.assertRaises(workflow.WorkflowError):
            workflow.void_revision(rev, self.gm, "   ")

        # Approver voids revision
        workflow.void_revision(rev, self.gm, "Project cancelled by customer")
        rev.refresh_from_db()
        self.assertEqual(rev.status, QuoteRevision.STATUS_VOID)
        self.assertEqual(rev.decision_comment, "Project cancelled by customer")
        self.assertEqual(rev.decided_by, self.gm)
        self.assertTrue(quote.events.filter(action="void_revision").exists())
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="STATUS_CHANGE", description__icontains="Voided revision"
        ).exists())

    def test_rule3_revise_blocked_from_void_unless_approved_exists(self):
        quote, r0 = self._create_quote_with_file(user=self.editor)
        workflow.submit(r0, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(r0, self.gm)
        workflow.void_revision(r0, self.gm, "Pricing obsolete")
        r0.refresh_from_db()

        # Only revision is VOID: revising blocked
        with self.assertRaises(workflow.WorkflowError):
            workflow.revise(quote, self.editor)

        # Reset: R0 approved, R1 voided -> revising clones from R0 as R2
        quote2, q2_r0 = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/300")
        workflow.submit(q2_r0, self.editor)
        workflow.approve(q2_r0, self.gm)

        q2_r1 = workflow.revise(quote2, self.editor)
        workflow.save_snapshot(q2_r1, priced_snapshot([
            {"part": "P1", "description": "Part 1", "qty": 3, "unit_price": 50, "sell": 200000}
        ]), self.editor)
        workflow.submit(q2_r1, self.editor)
        workflow.approve(q2_r1, self.gm)
        workflow.void_revision(q2_r1, self.gm, "Customer rejected R1 terms")

        # Now revise quote2: should clone from last APPROVED (q2_r0) as R2
        q2_r2 = workflow.revise(quote2, self.editor)
        self.assertEqual(q2_r2.number, 2)
        self.assertEqual(q2_r2.status, QuoteRevision.STATUS_DRAFT)

    def test_rule4_delete_enquiry(self):
        quote, rev = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/400")
        enq = quote.enquiry
        qfile_path = quote.quote_file.name

        # Non-approver refused
        self.assertFalse(workflow.can_delete_enquiry(self.editor, enq))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_enquiry(enq, self.editor, enq.number)

        # Mismatched confirmation number refused
        self.assertTrue(workflow.can_delete_enquiry(self.gm, enq))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_enquiry(enq, self.gm, "WRONG/NUMBER")

        # Successful delete by approver with exact number
        workflow.delete_enquiry(enq, self.gm, enq.number)
        self.assertFalse(Enquiry.objects.filter(id=enq.id).exists())
        self.assertFalse(VendorQuote.objects.filter(id=quote.id).exists())
        self.assertFalse(default_storage.exists(qfile_path))
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains=enq.number
        ).exists())

    def test_rule4_delete_enquiry_refused_if_approved_or_void_quote(self):
        quote, rev = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/401")
        enq = quote.enquiry
        workflow.submit(rev, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(rev, self.gm)

        # Refused if approved
        self.assertFalse(workflow.can_delete_enquiry(self.gm, enq))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_enquiry(enq, self.gm, enq.number)

        # Refused if void
        workflow.void_revision(rev, self.gm, "Voided")
        self.assertFalse(workflow.can_delete_enquiry(self.gm, enq))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_enquiry(enq, self.gm, enq.number)

    def test_rule5_vendor_delete_and_deactivate(self):
        vendor_empty = Vendor.objects.create(name="Vendor Empty", code="VE", currency="EUR")
        mf = VendorMasterFile(vendor=vendor_empty, sheet_count=1, note="test")
        mf.file.save("test_master.xlsx", SimpleUploadedFile("test_master.xlsx", bos_like_workbook().getvalue()))
        MasterSheet.objects.create(vendor=vendor_empty, sheet_name="Sheet1", enquiry_no="ENQ/1", snapshot={})
        mf_path = mf.file.name

        # Non-admin cannot delete
        self.assertFalse(workflow.can_delete_vendor(vendor_empty, self.emp))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_vendor(vendor_empty, self.emp)

        # Approver / admin can delete empty vendor
        self.assertTrue(workflow.can_delete_vendor(vendor_empty, self.gm))
        workflow.delete_vendor(vendor_empty, self.gm)
        self.assertFalse(Vendor.objects.filter(id=vendor_empty.id).exists())
        self.assertFalse(default_storage.exists(mf_path))
        self.assertFalse(MasterSheet.objects.filter(vendor_id=vendor_empty.id).exists())
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains="Vendor Empty"
        ).exists())

        # Vendor with quotes cannot be deleted
        quote, _ = self._create_quote_with_file(user=self.editor)
        self.assertFalse(workflow.can_delete_vendor(self.vendor, self.gm))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_vendor(self.vendor, self.gm)

        # Deactivate / activate toggle
        workflow.toggle_vendor_active(self.vendor, self.gm)
        self.vendor.refresh_from_db()
        self.assertFalse(self.vendor.is_active)
        workflow.toggle_vendor_active(self.vendor, self.gm)
        self.vendor.refresh_from_db()
        self.assertTrue(self.vendor.is_active)

    def test_rule6_vendor_master_file_delete_and_restore(self):
        vendor = Vendor.objects.create(name="Vendor Master Test", code="VMT", currency="EUR")
        mf1 = VendorMasterFile(vendor=vendor, sheet_count=1, note="v1")
        mf1.file.save("master_v1.xlsx", SimpleUploadedFile("master_v1.xlsx", bos_like_workbook().getvalue()))
        mf2 = VendorMasterFile(vendor=vendor, sheet_count=2, note="v2")
        mf2.file.save("master_v2.xlsx", SimpleUploadedFile("master_v2.xlsx", bos_like_workbook().getvalue()))

        mf1_path = mf1.file.name
        self.assertEqual(vendor.current_master.id, mf2.id)

        # Current master cannot be deleted or restored
        self.assertFalse(workflow.can_delete_master_file(mf2, self.gm))
        self.assertFalse(workflow.can_restore_master_file(mf2, self.gm))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_master_file(mf2, self.gm)
        with self.assertRaises(workflow.WorkflowError):
            workflow.restore_master_file(mf2, self.gm)

        # Non-approver cannot delete or restore
        self.assertFalse(workflow.can_delete_master_file(mf1, self.editor))
        self.assertFalse(workflow.can_restore_master_file(mf1, self.editor))

        # Restore mf1 as newest version
        restored = workflow.restore_master_file(mf1, self.gm)
        self.assertIn("Restored from", restored.note)
        vendor.refresh_from_db()
        self.assertEqual(vendor.current_master.id, restored.id)
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="UPDATE", description__icontains="Restored master file version"
        ).exists())

        # Now mf1 is older and can be deleted
        self.assertTrue(workflow.can_delete_master_file(mf1, self.gm))
        workflow.delete_master_file(mf1, self.gm)
        self.assertFalse(VendorMasterFile.objects.filter(id=mf1.id).exists())
        self.assertFalse(default_storage.exists(mf1_path))
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains="Deleted master file version"
        ).exists())

    def test_rule7_master_sheet_delete_and_bulk_delete(self):
        s1 = MasterSheet.objects.create(vendor=self.vendor, sheet_name="S1", enquiry_no="ENQ/1", snapshot={})
        s2 = MasterSheet.objects.create(vendor=self.vendor, sheet_name="S2", enquiry_no="ENQ/2", snapshot={})
        s3 = MasterSheet.objects.create(vendor=self.vendor, sheet_name="S3", enquiry_no="ENQ/3", snapshot={})

        # Non-editor cannot delete
        self.assertFalse(workflow.can_delete_master_sheet(s1, self.emp))
        with self.assertRaises(workflow.WorkflowError):
            workflow.delete_master_sheet(s1, self.emp)

        # Editor deletes single sheet
        self.assertTrue(workflow.can_delete_master_sheet(s1, self.editor))
        workflow.delete_master_sheet(s1, self.editor)
        self.assertFalse(MasterSheet.objects.filter(id=s1.id).exists())
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains="Deleted past quote sheet 'S1'"
        ).exists())

        # Editor bulk deletes sheets
        count = workflow.bulk_delete_master_sheets(self.vendor, [s2.id, s3.id], self.editor)
        self.assertEqual(count, 2)
        self.assertFalse(MasterSheet.objects.filter(id__in=[s2.id, s3.id]).exists())
        self.assertTrue(EmployeeActivityLog.objects.filter(
            activity_type="DELETE", description__icontains="Deleted 2 past quote sheet(s)"
        ).exists())

    def test_rule8_views_delete_and_void_endpoints(self):
        # 1. Quote delete view
        q, _ = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/501")
        self.client.force_login(self.editor)
        resp = self.client.post(reverse("vendor_quotes:quote_delete", args=[q.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(VendorQuote.objects.filter(id=q.id).exists())

        # 2. Revision discard view
        q2, r0 = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/502")
        workflow.submit(r0, self.editor)
        with self.captureOnCommitCallbacks(execute=True):
            workflow.approve(r0, self.gm)
        r1 = workflow.revise(q2, self.editor)
        resp = self.client.post(reverse("vendor_quotes:revision_discard", args=[r1.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(QuoteRevision.objects.filter(id=r1.id).exists())

        # 3. Revision void view
        self.client.force_login(self.gm)
        resp = self.client.post(reverse("vendor_quotes:revision_void", args=[r0.id]), {
            "comment": "Voided via view test"
        })
        self.assertEqual(resp.status_code, 302)
        r0.refresh_from_db()
        self.assertEqual(r0.status, QuoteRevision.STATUS_VOID)

        # 4. Enquiry delete view
        q3, _ = self._create_quote_with_file(user=self.editor, enq_num="ENQ/2026/11/503")
        enq3 = q3.enquiry
        resp = self.client.post(reverse("vendor_quotes:enquiry_delete", args=[enq3.id]), {
            "confirm_number": enq3.number
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Enquiry.objects.filter(id=enq3.id).exists())

        # 5. Vendor delete and toggle active views
        v_test = Vendor.objects.create(name="Vendor View Test", code="VVT", currency="EUR")
        resp = self.client.post(reverse("vendor_quotes:vendor_toggle_active", args=[v_test.id]))
        self.assertEqual(resp.status_code, 302)
        v_test.refresh_from_db()
        self.assertFalse(v_test.is_active)

        resp = self.client.post(reverse("vendor_quotes:vendor_delete", args=[v_test.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Vendor.objects.filter(id=v_test.id).exists())

        # 6. Master file delete and restore views
        v_mf = Vendor.objects.create(name="Vendor MF View", code="VMF", currency="EUR")
        mf_old = VendorMasterFile(vendor=v_mf, sheet_count=1, note="v1")
        mf_old.file.save("v1.xlsx", SimpleUploadedFile("v1.xlsx", bos_like_workbook().getvalue()))
        mf_new = VendorMasterFile(vendor=v_mf, sheet_count=2, note="v2")
        mf_new.file.save("v2.xlsx", SimpleUploadedFile("v2.xlsx", bos_like_workbook().getvalue()))

        resp = self.client.post(reverse("vendor_quotes:master_file_restore", args=[mf_old.id]))
        self.assertEqual(resp.status_code, 302)
        v_mf.refresh_from_db()
        self.assertIn("Restored from", v_mf.current_master.note)

        resp = self.client.post(reverse("vendor_quotes:master_file_delete", args=[mf_old.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(VendorMasterFile.objects.filter(id=mf_old.id).exists())

        # 7. Master sheet delete and bulk delete views
        self.client.force_login(self.editor)
        ms1 = MasterSheet.objects.create(vendor=v_mf, sheet_name="MS1", enquiry_no="ENQ/1", snapshot={})
        ms2 = MasterSheet.objects.create(vendor=v_mf, sheet_name="MS2", enquiry_no="ENQ/2", snapshot={})
        resp = self.client.post(reverse("vendor_quotes:master_sheet_delete", args=[ms1.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(MasterSheet.objects.filter(id=ms1.id).exists())

        resp = self.client.post(reverse("vendor_quotes:master_sheets_bulk_delete", args=[v_mf.id]), {
            "selected_sheets": [ms2.id]
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(MasterSheet.objects.filter(id=ms2.id).exists())


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="", GEMINI_API_KEY="dummy-key")
class AIUsageTrackerTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name="VQ AI Dept", slug="vq-ai-dept")
        self.gm = EmployeeUser.objects.create_user(
            email="gm_ai_usage@example.com", password="x", role="SUPER_ADMIN",
            department=self.dept, full_name="GM Approver", status="APPROVED"
        )
        self.ibrahim = EmployeeUser.objects.create_user(
            email="ibrahim_ai_usage@example.com", password="x", role="ADMIN",
            department=self.dept, full_name="Ibrahim Admin", status="APPROVED"
        )
        vq_group, _ = Group.objects.get_or_create(name="Vendor Quotes")
        self.editor = EmployeeUser.objects.create_user(
            email="editor_ai_usage@example.com", password="x", role="EMPLOYEE",
            department=self.dept, full_name="Editor Staff", status="APPROVED"
        )
        self.editor.groups.add(vq_group)
        self.emp = EmployeeUser.objects.create_user(
            email="emp_ai_usage@example.com", password="x", role="EMPLOYEE",
            department=self.dept, full_name="Emp Staff", status="APPROVED"
        )
        self.vendor = Vendor.objects.create(
            name="AI Vendor", code="AIV", currency="EUR", default_exchange_rate=22000
        )
        self.quote, self.rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/AI-1", customer_name="Customer AI",
            vendor=self.vendor, vendor_quote_no="Q-AI",
            quote_file=SimpleUploadedFile("ai_quote.pdf", b"%PDF-dummy bytes"),
            user=self.editor
        )

    @override_settings(
        GEMINI_PRICE_INPUT_PER_M=Decimal("0.10"),
        GEMINI_PRICE_OUTPUT_PER_M=Decimal("0.40")
    )
    @patch("google.genai.Client")
    def test_ai_extract_success_creates_log_with_tokens_and_cost(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_response = MagicMock()
        mock_response.parsed = None
        mock_response.text = json.dumps({
            "vendor_quote_no": "VQ-AI-100",
            "currency": "EUR",
            "lines": [
                {"line_no": 1, "part_no": "A-1", "description": "Widget", "qty": 5, "unit_price": 20.0}
            ],
            "warnings": [],
        })
        mock_response.usage_metadata = MagicMock(
            prompt_token_count=1000,
            candidates_token_count=500,
            total_token_count=1500
        )
        mock_client.models.generate_content.return_value = mock_response

        res = extract_quote(b"%PDF content", "quote.pdf", user=self.editor, quote=self.quote)
        self.assertEqual(res["vendor_quote_no"], "VQ-AI-100")

        log = AIRequestLog.objects.filter(quote=self.quote).latest("created_at")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.user, self.editor)
        self.assertEqual(log.quote, self.quote)
        self.assertEqual(log.file_name, "quote.pdf")
        self.assertEqual(log.file_type, "pdf")
        self.assertEqual(log.input_tokens, 1000)
        self.assertEqual(log.output_tokens, 500)
        self.assertEqual(log.total_tokens, 1500)
        self.assertEqual(log.lines_extracted, 1)
        # Cost: 1000/1M * 0.10 + 500/1M * 0.40 = 0.000100 + 0.000200 = 0.000300
        self.assertEqual(log.estimated_cost_usd, Decimal("0.000300"))

    @patch("google.genai.Client")
    def test_ai_extract_failure_creates_failed_log(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_client.models.generate_content.side_effect = Exception("Simulated Gemini API Timeout")

        with self.assertRaises(AIExtractError):
            extract_quote(b"%PDF content", "quote.pdf", user=self.editor, quote=self.quote)

        log = AIRequestLog.objects.filter(quote=self.quote).latest("created_at")
        self.assertEqual(log.status, AIRequestLog.STATUS_FAILED)
        self.assertIn("Simulated Gemini API Timeout", log.error_message)
        self.assertEqual(log.input_tokens, 0)
        self.assertEqual(log.output_tokens, 0)
        self.assertEqual(log.estimated_cost_usd, Decimal("0"))

    @patch("google.genai.Client")
    def test_logging_error_does_not_break_extraction(self, mock_client_cls):
        mock_client = mock_client_cls.return_value
        mock_response = MagicMock()
        mock_response.parsed = None
        mock_response.text = json.dumps({
            "vendor_quote_no": "VQ-OK",
            "lines": [{"line_no": 1, "part_no": "P1", "description": "Item", "qty": 1, "unit_price": 10.0}],
        })
        mock_response.usage_metadata = MagicMock(prompt_token_count=100, candidates_token_count=50, total_token_count=150)
        mock_client.models.generate_content.return_value = mock_response

        with patch("vendor_quotes.services.ai_extract._record_request_log", side_effect=RuntimeError("Logging DB crashed")):
            res = extract_quote(b"%PDF content", "quote.pdf", user=self.editor, quote=self.quote)
            self.assertEqual(res["vendor_quote_no"], "VQ-OK")

    def test_ai_usage_page_permissions(self):
        # Approver and Admin can access
        self.client.force_login(self.gm)
        resp = self.client.get(reverse("vendor_quotes:ai_usage"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "AI Usage &amp; Cost Tracker")

        self.client.force_login(self.ibrahim)
        resp = self.client.get(reverse("vendor_quotes:ai_usage"))
        self.assertEqual(resp.status_code, 200)

        # Standard employee is forbidden (403)
        self.client.force_login(self.emp)
        resp = self.client.get(reverse("vendor_quotes:ai_usage"))
        self.assertEqual(resp.status_code, 403)

    def test_ai_usage_csv_export(self):
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            file_name="vendor_quote.pdf", file_type="pdf", status="SUCCESS",
            duration_ms=1500, input_tokens=1000, output_tokens=200, total_tokens=1200,
            estimated_cost_usd=Decimal("0.001500")
        )
        self.client.force_login(self.gm)
        resp = self.client.get(reverse("vendor_quotes:ai_usage_export"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("attachment; filename=", resp["Content-Disposition"])
        content = resp.content.decode("utf-8")
        self.assertIn("Timestamp (UTC)", content)
        self.assertIn("vendor_quote.pdf", content)
        self.assertIn("0.001500", content)

    @override_settings(AI_MONTHLY_BUDGET_USD=Decimal("10.00"))
    def test_budget_notifications_sent_once_per_threshold(self):
        # Initial: cost under 80% ($5.00)
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", estimated_cost_usd=Decimal("5.00")
        )
        workflow.check_ai_budget_alerts(quote=self.quote)
        self.assertFalse(AIBudgetNotification.objects.filter(threshold=80).exists())
        self.assertFalse(Notification.objects.filter(title__contains="80%").exists())

        # Now cross 80% ($8.50)
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", estimated_cost_usd=Decimal("3.50")
        )
        workflow.check_ai_budget_alerts(quote=self.quote)
        self.assertTrue(AIBudgetNotification.objects.filter(threshold=80).exists())
        self.assertTrue(Notification.objects.filter(user=self.gm, title__contains="80%").exists())
        self.assertEqual(Notification.objects.filter(user=self.gm, title__contains="80%").count(), 1)

        # Call again: notification for 80% must NOT be sent again
        workflow.check_ai_budget_alerts(quote=self.quote)
        self.assertEqual(Notification.objects.filter(user=self.gm, title__contains="80%").count(), 1)

        # Now cross 100% ($10.50)
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", estimated_cost_usd=Decimal("2.00")
        )
        workflow.check_ai_budget_alerts(quote=self.quote)
        self.assertTrue(AIBudgetNotification.objects.filter(threshold=100).exists())
        self.assertTrue(Notification.objects.filter(user=self.gm, title__contains="100%").exists())
        self.assertEqual(Notification.objects.filter(user=self.gm, title__contains="100%").count(), 1)

        # Re-check 100%: no duplicates
        workflow.check_ai_budget_alerts(quote=self.quote)
        self.assertEqual(Notification.objects.filter(user=self.gm, title__contains="100%").count(), 1)

    @override_settings(AI_MONTHLY_BUDGET_USD=Decimal("5.00"), AI_BLOCK_OVER_BUDGET=True)
    def test_block_over_budget_refuses(self):
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", estimated_cost_usd=Decimal("6.00")
        )
        self.assertTrue(workflow.is_ai_budget_blocked())

        self.client.force_login(self.editor)
        resp = self.client.post(reverse("vendor_quotes:quote_ai_read", args=[self.quote.id]))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["ok"], False)
        self.assertIn("Monthly AI budget reached", resp.json()["error"])

        # Check quote_detail page displays button message
        page = self.client.get(reverse("vendor_quotes:quote_detail", args=[self.quote.id]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Monthly AI budget reached")

    def test_quote_page_displays_ai_usage_summary(self):
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", total_tokens=500, estimated_cost_usd=Decimal("0.0050")
        )
        AIRequestLog.objects.create(
            user=self.editor, quote=self.quote, model="gemini-2.5-flash",
            status="SUCCESS", total_tokens=700, estimated_cost_usd=Decimal("0.0070")
        )
        self.client.force_login(self.editor)
        page = self.client.get(reverse("vendor_quotes:quote_detail", args=[self.quote.id]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "AI used 2 times on this quote")
        self.assertContains(page, "1200 tokens")
        self.assertContains(page, "0.0120")


@override_settings(ZOHO_CLIENT_ID="dummy_client_id", ZOHO_CLIENT_SECRET="dummy_client_secret")
class ZohoDraftQuotationFieldsTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="VQ Zoho Ops", slug="vq-zoho-ops")
        self.gm = EmployeeUser.objects.create_user(
            email="gm_zoho@example.com", password="x", role="SUPER_ADMIN",
            department=dept, full_name="GM Zoho", status="APPROVED"
        )
        self.editor = EmployeeUser.objects.create_user(
            email="editor_zoho@example.com", password="x", role="ADMIN",
            department=dept, full_name="Editor Zoho", status="APPROVED"
        )
        self.vendor = Vendor.objects.create(
            name="DMN Westinghouse", code="DMN", currency="EUR",
            default_exchange_rate=20000, default_margin_factor=0.8,
            default_duty_factor=0.9, default_freight_factor=1, default_discount=0.15
        )
        ZohoConnection.objects.get_or_create(pk=1, defaults={"refresh_token": "dummy_token"})
        self.quote, self.rev = workflow.create_quote(
            enquiry_number="ENQ/2026/09/2708",
            customer_name="PT. Indofood Sukses Makmur",
            vendor=self.vendor,
            vendor_quote_no="DMN-2026-09",
            quote_file=None,
            user=self.editor,
        )

    def test_build_line_description_matches_ffi_example(self):
        """Matches real example FFI_26000280 exactly."""
        desc = zoho.build_line_description(
            description="DMN Rotary Valve unit",
            part="RV",
            spec="AML 300 4TCO Eq : AML - Rotary valve",
            commodity_code="84818090",
        )
        expected = (
            "Supply of DMN Rotary Valve unit - RV\n"
            "AML 300 4TCO Eq : AML - Rotary valve\n"
            "Commodity Code: 84818090"
        )
        self.assertEqual(desc, expected)

    def test_build_line_description_does_not_double_supply_of(self):
        """Does not prepend 'Supply of' if description already starts with 'Supply of'."""
        desc = zoho.build_line_description(
            description="Supply of DMN Rotary Valve unit",
            part="RV",
            commodity_code="84818090",
        )
        expected = (
            "Supply of DMN Rotary Valve unit - RV\n"
            "Commodity Code: 84818090"
        )
        self.assertEqual(desc, expected)

    def test_build_line_description_custom_override(self):
        """Uses edited text directly when provided."""
        desc = zoho.build_line_description(
            description="Original description",
            part="RV",
            edited_description="Custom edited line description text",
        )
        self.assertEqual(desc, "Custom edited line description text")

    @patch("vendor_quotes.services.zoho.api")
    def test_update_existing_zoho_draft_from_sheet(self, mock_api):
        lines = [{"part": "H035608", "description": "PUMP VALVE", "qty": 3, "rate": 8777000.0, "unit": "pcs"}]
        stored = {}

        def router(method, path, params=None, payload=None):
            if method == "PUT":
                stored["items"] = payload["line_items"]
                stored["customer_id"] = payload["customer_id"]
                return {}
            return {"estimate": {"status": stored.get("status", "draft"), "customer_id": "c1",
                                 "estimate_number": "FFI_26000286",
                                 **({"line_items": stored["items"]} if "items" in stored else {})}}
        mock_api.side_effect = router
        stale = {"1": {"quote_description": "Supply of O-RING - Z000040"}}
        diffs = zoho.update_draft_estimate("est1", lines=lines, line_details=stale)
        self.assertEqual(diffs, [])
        self.assertEqual(stored["items"][0]["description"], "Supply of PUMP VALVE - H035608")
        self.assertEqual((stored["items"][0]["quantity"], stored["items"][0]["rate"]), (3, 8777000.0))
        self.assertEqual(stored["customer_id"], "c1")
        stored.clear(); stored["status"] = "sent"
        with self.assertRaises(zoho.ZohoError):
            zoho.update_draft_estimate("est1", lines=lines)

    def test_zoho_lines_come_from_price_sheet_not_stale_details(self):
        """A quote read again with AI: old descriptions saved for line 1..n must not reach Zoho."""
        lines = [{"part": "H035608", "description": "PUMP VALVE", "qty": 3, "rate": 8777000.0, "unit": "pcs"},
                 {"part": "507396", "description": "PLUNGER PACKING", "qty": 17, "rate": 884000.0, "unit": "pcs"}]
        stale = {"1": {"quote_description": "Supply of O-RING - Z000040"},
                 "2": {"quote_description": "Supply of O-RING - Z000029", "commodity_code": "4016"}}
        items = zoho.build_line_items(lines, stale)
        self.assertEqual([i["description"] for i in items],
                         ["Supply of PUMP VALVE - H035608", "Supply of PLUNGER PACKING - 507396"])
        self.assertEqual([(i["quantity"], i["rate"]) for i in items], [(3, 8777000.0), (17, 884000.0)])
        # a user edit stays with its line, even when rows move
        details = zoho.stamp_line_details({"2": {"quote_description": "Supply of Plunger packing set (custom)"}}, lines)
        moved = [lines[1], lines[0]]
        self.assertEqual(zoho.build_line_items(moved, details)[0]["description"], "Supply of Plunger packing set (custom)")
        self.assertEqual(zoho.build_line_items(moved, details)[1]["description"], "Supply of PUMP VALVE - H035608")
        # Zoho read-back comparison
        sent = zoho.build_line_items(lines, {})
        self.assertEqual(zoho.compare_line_items(sent, {"line_items": [dict(i) for i in sent]}), [])
        bad = [dict(i) for i in sent]
        bad[1]["rate"] = 1.0
        self.assertEqual(zoho.compare_line_items(sent, {"line_items": bad}), ["line 2 price"])

    @patch("vendor_quotes.services.zoho.api")
    def test_zoho_create_draft_estimate_payload_all_fields(self, mock_api):
        from datetime import date

        # Setup mock responses for api calls:
        # 1. contacts/{customer_id} (primary contact)
        # 2. estimates (POST)
        # 3. estimates/{id} (read back verify)
        def mock_api_router(method, path, params=None, payload=None):
            if method == "GET" and path.startswith("contacts/"):
                return {
                    "code": 0,
                    "contact": {
                        "contact_id": "cust_123",
                        "contact_persons": [
                            {"contact_person_id": "cp_101", "is_primary_contact": False},
                            {"contact_person_id": "cp_primary", "is_primary_contact": True},
                        ],
                    },
                }
            elif method == "POST" and path == "estimates":
                return {
                    "code": 0,
                    "estimate": {
                        "estimate_id": "est_999",
                        "estimate_number": "FFI_26000280",
                    },
                }
            elif method == "GET" and path.startswith("estimates/"):
                return {
                    "code": 0,
                    "estimate": {
                        "estimate_id": "est_999",
                        "subject_content": "Airlock DMN Westinghouse AML300 4TCO",
                        "salesperson_id": "sp_555",
                    },
                }
            return {"code": 0}

        mock_api.side_effect = mock_api_router

        lines = [
            {"part": "RV", "description": "DMN Rotary Valve unit", "qty": 1, "rate": 50000000.0, "unit": "unit"}
        ]
        line_details = {
            "1": {
                "commodity_code": "84818090",
                "notes": "AML 300 4TCO Eq : AML - Rotary valve",
            }
        }

        res = zoho.create_draft_estimate(
            customer_id="cust_123",
            reference="ENQ/2026/09/2708",
            lines=lines,
            estimate_number="FFI_26000280",
            quote_subject="Airlock DMN Westinghouse AML300 4TCO",
            validity_days=30,
            salesperson_name="Esthie Engela",
            salesperson_id="sp_555",
            delivery_time="10 to 12 weeks from PO",
            payment_terms="50% Down payment and Balance 50% Payment after delivery of goods",
            customer_notes="Looking forward for your business.",
            extra_terms="All Delivery time quoted are after receipt of Order and subject to availability",
            line_details=line_details,
            date=date(2026, 9, 1),
        )

        self.assertEqual(res[0], "est_999")
        self.assertEqual(res[1], "FFI_26000280")
        self.assertEqual(getattr(res, "stick_warnings", []), [])

        # Find the POST estimates call
        post_call = [call for call in mock_api.call_args_list if call[0][0] == "POST" and call[0][1] == "estimates"][0]
        params = post_call[0][2]
        payload = post_call[0][3]

        self.assertEqual(params["ignore_auto_number_generation"], "true")
        self.assertEqual(payload["customer_id"], "cust_123")
        self.assertEqual(payload["reference_number"], "ENQ/2026/09/2708")
        self.assertEqual(payload["estimate_number"], "FFI_26000280")
        self.assertEqual(payload["subject_content"], "Airlock DMN Westinghouse AML300 4TCO")
        self.assertEqual(payload["date"], "2026-09-01")
        self.assertEqual(payload["expiry_date"], "2026-10-01")
        self.assertEqual(payload["salesperson_id"], "sp_555")
        self.assertEqual(payload["notes"], "Looking forward for your business.")
        self.assertEqual(payload["contact_persons"], ["cp_primary"])

        expected_terms = (
            "Delivery Time : 10 to 12 weeks from PO\n"
            "Payment Terms : 50% Down payment and Balance 50% Payment after delivery of goods\n"
            "Validity : 30 days\n"
            "All Delivery time quoted are after receipt of Order and subject to availability"
        )
        self.assertEqual(payload["terms"], expected_terms)

        # Check line_items: NO "name", only "description", "quantity", "rate", "unit"
        self.assertEqual(len(payload["line_items"]), 1)
        item = payload["line_items"][0]
        self.assertNotIn("name", item)
        self.assertEqual(item["quantity"], 1)
        self.assertEqual(item["rate"], 50000000.0)
        self.assertEqual(item["unit"], "unit")
        expected_line_desc = (
            "Supply of DMN Rotary Valve unit - RV\n"
            "AML 300 4TCO Eq : AML - Rotary valve\n"
            "Commodity Code: 84818090"
        )
        self.assertEqual(item["description"], expected_line_desc)

    def test_revise_copies_all_quotation_fields_and_line_descriptions(self):
        """Revisions (R1, R2...) copy all quotation details + edited line descriptions."""
        workflow.save_snapshot(
            self.rev,
            priced_snapshot([{"part": "RV", "description": "Rotary Valve", "qty": 1, "unit_price": 100, "sell": 50000}]),
            self.editor
        )
        self.rev.refresh_from_db()
        self.rev.quote_subject = "Airlock DMN Westinghouse AML300 4TCO"
        self.rev.validity_days = 45
        self.rev.salesperson_name = "Esthie Engela"
        self.rev.salesperson_id = "sp_esthie"
        self.rev.delivery_time = "10 to 12 weeks from PO"
        self.rev.payment_terms = "30% Down payment and 70% upon delivery"
        self.rev.customer_notes = "Thank you for considering our quote."
        self.rev.extra_terms = "Warranty 12 months."
        self.rev.line_details = {
            "1": {
                "quote_description": "Customized line 1 description",
                "commodity_code": "84818090",
            }
        }
        self.rev.status = QuoteRevision.STATUS_IN_REVIEW
        self.rev.save()

        # Approve rev 0
        workflow.approve(self.rev, self.gm)
        self.rev.refresh_from_db()
        self.assertEqual(self.rev.status, QuoteRevision.STATUS_APPROVED)

        # Revise
        r1 = workflow.revise(self.quote, self.editor)
        self.assertEqual(r1.number, 1)
        self.assertEqual(r1.quote_subject, "Airlock DMN Westinghouse AML300 4TCO")
        self.assertEqual(r1.validity_days, 45)
        self.assertEqual(r1.salesperson_name, "Esthie Engela")
        self.assertEqual(r1.salesperson_id, "sp_esthie")
        self.assertEqual(r1.delivery_time, "10 to 12 weeks from PO")
        self.assertEqual(r1.payment_terms, "30% Down payment and 70% upon delivery")
        self.assertEqual(r1.customer_notes, "Thank you for considering our quote.")
        self.assertEqual(r1.extra_terms, "Warranty 12 months.")
        self.assertEqual(
            r1.line_details,
            {"1": {"quote_description": "Customized line 1 description", "commodity_code": "84818090"}}
        )

    def test_defaults_when_ai_fails_or_omitted(self):
        """When AI fails or is not run, subject falls back to the first line's description."""
        snap = priced_snapshot([
            {"part": "P-1", "description": "Centrifugal Slurry Pump", "qty": 2, "unit_price": 500, "sell": 25000000}
        ])
        workflow.save_snapshot(self.rev, snap, self.editor)
        self.rev.refresh_from_db()
        self.assertEqual(self.rev.quote_subject, "")

        # When quote_detail view loads or approval runs, subject falls back to first line
        self.client.force_login(self.editor)
        resp = self.client.get(reverse("vendor_quotes:quote_detail", args=[self.quote.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Centrifugal Slurry Pump")

        self.rev.refresh_from_db()
        # In run_zoho_output or approval:
        with patch("vendor_quotes.services.zoho.create_draft_estimate") as mock_create, \
             patch("vendor_quotes.services.zoho.resolve_customer", return_value="cust_1"):
            mock_create.return_value = ("est_1", "FFI_1")
            workflow.run_zoho_output(self.rev)
            self.rev.refresh_from_db()
            self.assertEqual(self.rev.quote_subject, "Centrifugal Slurry Pump")
            self.assertEqual(mock_create.call_args.kwargs["quote_subject"], "Centrifugal Slurry Pump")

    @patch("vendor_quotes.services.zoho.api")
    def test_zoho_read_back_warning_when_fields_do_not_stick(self, mock_api):
        """If Zoho read-back shows subject or salesperson did not stick, logs QuoteEvent warning."""
        def mock_api_router(method, path, params=None, payload=None):
            if method == "POST" and path == "estimates":
                return {"code": 0, "estimate": {"estimate_id": "est_nostick", "estimate_number": "FFI_NOSTICK"}}
            elif method == "GET" and path.startswith("estimates/"):
                # Missing subject_content and salesperson_id in Zoho response
                return {"code": 0, "estimate": {"estimate_id": "est_nostick"}}
            return {"code": 0}

        mock_api.side_effect = mock_api_router

        snap = priced_snapshot([{"part": "A", "description": "Test", "qty": 1, "unit_price": 10, "sell": 1000}])
        workflow.save_snapshot(self.rev, snap, self.editor)
        self.rev.refresh_from_db()
        self.rev.quote_subject = "Airlock DMN"
        self.rev.salesperson_id = "sp_1"
        self.rev.save()

        with patch("vendor_quotes.services.zoho.resolve_customer", return_value="cust_1"):
            workflow.run_zoho_output(self.rev)

        self.rev.refresh_from_db()
        self.assertEqual(self.rev.zoho_status, QuoteRevision.OUTPUT_DONE)
        self.assertEqual(self.rev.zoho_estimate_number, "FFI_NOSTICK")

        # Check that zoho_warning event was logged
        warning_event = self.quote.events.filter(action="zoho_warning").first()
        self.assertIsNotNone(warning_event)
        self.assertIn("Subject and Salesperson did not stick", warning_event.message)

    @override_settings(ZOHO_CLIENT_ID="id", ZOHO_CLIENT_SECRET="secret")
    @patch("vendor_quotes.services.zoho.api")
    def test_salespersons_caching(self, mock_api):
        from django.core.cache import cache
        cache.clear()
        conn = ZohoConnection.get()
        conn.refresh_token = "tok"
        conn.save()

        mock_api.return_value = {
            "code": 0,
            "estimates": [
                {"salesperson_id": "sp_1", "salesperson_name": "Esthie Engela"},
                {"salesperson_id": "sp_2", "salesperson_name": "Umapathi Umapathi"},
                {"salesperson_id": "sp_1", "salesperson_name": "Esthie Engela"},
            ],
        }

        salespersons = zoho.get_salespersons_list()
        self.assertEqual(len(salespersons), 2)
        self.assertEqual(salespersons[0]["name"], "Esthie Engela")
        self.assertEqual(salespersons[1]["name"], "Umapathi Umapathi")
        self.assertEqual(mock_api.call_count, 1)

        # Second call uses cache, no extra api call
        salespersons_cached = zoho.get_salespersons_list()
        self.assertEqual(len(salespersons_cached), 2)
        self.assertEqual(mock_api.call_count, 1)

    def test_revision_save_updates_quotation_details(self):
        """Saving via revision_save updates quotation details atomically with snapshot."""
        self.client.force_login(self.editor)
        snap = priced_snapshot([{"part": "A", "description": "Desc", "qty": 2, "unit_price": 10, "sell": 2000}])
        resp = self.client.post(
            reverse("vendor_quotes:revision_save", args=[self.rev.id]),
            data=json.dumps({
                "snapshot": snap,
                "quotation_details": {
                    "quote_subject": "Rotary Valve Set",
                    "validity_days": 45,
                    "salesperson_name": "Umapathi Umapathi",
                    "salesperson_id": "sp_uma",
                    "delivery_time": "6 to 8 weeks from PO",
                    "payment_terms": "100% after delivery",
                    "customer_notes": "Prompt delivery requested.",
                    "extra_terms": "Price includes packaging.",
                    "line_details": {
                        "1": {"quote_description": "Supply of Rotary Valve unit - A", "commodity_code": "84818090"}
                    },
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.rev.refresh_from_db()
        self.assertEqual(self.rev.quote_subject, "Rotary Valve Set")
        self.assertEqual(self.rev.validity_days, 45)
        self.assertEqual(self.rev.salesperson_name, "Umapathi Umapathi")
        self.assertEqual(self.rev.salesperson_id, "sp_uma")
        self.assertEqual(self.rev.delivery_time, "6 to 8 weeks from PO")
        self.assertEqual(self.rev.payment_terms, "100% after delivery")
        self.assertEqual(self.rev.customer_notes, "Prompt delivery requested.")
        self.assertEqual(self.rev.extra_terms, "Price includes packaging.")
        self.assertEqual(
            self.rev.line_details,
            {"1": {"quote_description": "Supply of Rotary Valve unit - A", "commodity_code": "84818090"}}
        )


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="", ZOHO_CLIENT_SECRET="")
class QuoteEditFromListTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="VQ Edit", slug="vq-edit")
        mk = lambda e, role, n: EmployeeUser.objects.create_user(email=e, password="x", role=role, department=dept,
                                                                 full_name=n, status="APPROVED")
        self.gm = mk("gm@example.com", "SUPER_ADMIN", "Umapathi")
        self.admin = mk("ib@example.com", "ADMIN", "Md Ibrahim")
        self.other_admin = mk("ad2@example.com", "ADMIN", "Other Admin")
        self.emp = mk("emp@example.com", "EMPLOYEE", "Emp")
        self.v1 = Vendor.objects.create(name="DMN Westinghouse", code="DMN", currency="EUR", default_exchange_rate=18000)
        self.v2 = Vendor.objects.create(name="Rotolok", code="ROT", currency="GBP", default_exchange_rate=21000)
        self.quote, self.rev = workflow.create_quote(
            enquiry_number="ENQ/2026/11/2811", customer_name="PT. Takasago", vendor=self.v1,
            vendor_quote_no="41260997", quote_file=SimpleUploadedFile("q.pdf", b"%PDF old"), user=self.admin)

    def post_edit(self, user, **extra):
        self.client.force_login(user)
        data = {"enquiry_number": "ENQ/2026/11/2811", "customer_name": "PT. Takasago", "vendor": self.v1.id,
                "vendor_quote_no": "41260997", "next": "list"}
        data.update(extra)
        return self.client.post(reverse("vendor_quotes:quote_edit", args=[self.quote.id]), data)

    def test_list_shows_edit_and_delete_buttons(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("vendor_quotes:quote_list"))
        self.assertContains(r, reverse("vendor_quotes:quote_edit", args=[self.quote.id]))
        self.assertContains(r, reverse("vendor_quotes:quote_delete", args=[self.quote.id]))
        # another admin who didn't upload it (not an approver) gets no buttons
        self.client.force_login(self.other_admin)
        r = self.client.get(reverse("vendor_quotes:quote_list"))
        self.assertNotContains(r, reverse("vendor_quotes:quote_edit", args=[self.quote.id]))

    def test_edit_corrects_details_and_sheet_header(self):
        r = self.post_edit(self.admin, enquiry_number="enq/2026/11/2899", customer_name="PT. Correct Customer",
                           vendor=self.v2.id, vendor_quote_no="RV-1",
                           quote_file=SimpleUploadedFile("new.pdf", b"%PDF new"))
        self.assertRedirects(r, reverse("vendor_quotes:quote_list"), fetch_redirect_response=False)
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.enquiry.number, "ENQ/2026/11/2899")
        self.assertEqual(self.quote.enquiry.customer_name, "PT. Correct Customer")
        self.assertEqual(self.quote.vendor, self.v2)
        self.assertEqual(self.quote.vendor_quote_no, "RV-1")
        with self.quote.quote_file.open("rb") as fh:
            self.assertEqual(fh.read(), b"%PDF new")
        self.assertEqual(self.quote.ai_status, VendorQuote.AI_NOT_STARTED)
        self.assertFalse(Enquiry.objects.filter(number="ENQ/2026/11/2811").exists())   # empty old enquiry removed
        self.rev.refresh_from_db()
        sh = sheet_svc.first_sheet(self.rev.snapshot)
        vals = {sheet_svc.cell_text(sheet_svc.get_cell(sh, r, 1)): sheet_svc.cell_text(sheet_svc.get_cell(sh, r, 2))
                for r in range(1, 6)}
        self.assertEqual(vals["Enquiry No."], "ENQ/2026/11/2899")
        self.assertEqual(vals["Customer"], "PT. Correct Customer")
        self.assertEqual(vals["Vendor"], "Rotolok")
        self.assertEqual(vals["Vendor Quote No."], "RV-1")
        self.assertTrue(self.quote.events.filter(action="details_edited").exists())

    def test_employee_and_other_admin_cannot_edit(self):
        r = self.post_edit(self.emp, vendor_quote_no="X")
        self.assertEqual(r.status_code, 403)
        self.post_edit(self.other_admin, vendor_quote_no="X")
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.vendor_quote_no, "41260997")

    def test_approved_quote_locked(self):
        QuoteRevision.objects.filter(pk=self.rev.pk).update(status=QuoteRevision.STATUS_APPROVED)
        self.post_edit(self.gm, vendor_quote_no="X")
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.vendor_quote_no, "41260997")
        self.client.force_login(self.gm)
        r = self.client.get(reverse("vendor_quotes:quote_list"))
        self.assertNotContains(r, reverse("vendor_quotes:quote_edit", args=[self.quote.id]))
        self.assertContains(r, "fa-lock")
        self.client.post(reverse("vendor_quotes:quote_delete", args=[self.quote.id]), {"next": "list"})
        self.assertTrue(VendorQuote.objects.filter(pk=self.quote.pk).exists())

    def test_delete_from_list_returns_to_list(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse("vendor_quotes:quote_delete", args=[self.quote.id]), {"next": "list"})
        self.assertRedirects(r, reverse("vendor_quotes:quote_list"), fetch_redirect_response=False)
        self.assertFalse(VendorQuote.objects.filter(pk=self.quote.pk).exists())

    def test_edit_page_and_detail_render(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("vendor_quotes:quote_edit", args=[self.quote.id])), "Edit upload details")
        self.assertContains(self.client.get(reverse("vendor_quotes:quote_detail", args=[self.quote.id])), "Edit details")


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   ZOHO_CLIENT_ID="cid", ZOHO_CLIENT_SECRET="sec")
class FFECompanyTests(TestCase):
    def setUp(self):
        from unittest import mock
        dept = Department.objects.create(name="FFE", slug="ffe-t")
        self.gm = EmployeeUser.objects.create_user(email="gm@example.com", password="x", role="SUPER_ADMIN",
                                                   department=dept, full_name="GM", status="APPROVED")
        self.vendor = Vendor.objects.create(name="BOS", code="BOS", currency="EUR", default_exchange_rate=22000)

    def _approved(self, company, enq="ENQ/2026/10/487"):
        q, rev = workflow.create_quote(enquiry_number=enq, customer_name="PT. X", vendor=self.vendor, vendor_quote_no="",
                                       quote_file=None, user=self.gm, company=company)
        workflow.save_snapshot(rev, priced_snapshot([{"part": "S1", "description": "Powder Spatula", "qty": 1,
                                                      "unit_price": 10, "sell": 6446920}]), self.gm)
        rev.refresh_from_db()
        return q, rev

    def test_same_enquiry_number_in_both_companies_is_separate(self):
        q1, _ = self._approved("FFI")
        q2, _ = self._approved("FFE")
        self.assertNotEqual(q1.enquiry_id, q2.enquiry_id)
        self.assertEqual((q1.enquiry.company, q2.enquiry.company), ("FFI", "FFE"))

    def test_create_page_and_post_with_company(self):
        self.client.force_login(self.gm)
        self.assertContains(self.client.get(reverse("vendor_quotes:quote_create")), "PT. Flow Force Engineering")
        self.client.post(reverse("vendor_quotes:quote_create"), {
            "company": "FFE", "enquiry_number": "enq/2026/10/487", "customer_name": "PT. A", "vendor": self.vendor.id,
            "vendor_quote_no": "1", "start": "standard"})
        q = self.vendor.quotes.get()
        self.assertEqual(q.enquiry.company, "FFE")
        r = self.client.get(reverse("vendor_quotes:quote_list") + "?company=FFE")
        self.assertContains(r, "ENQ/2026/10/487")
        self.assertNotContains(self.client.get(reverse("vendor_quotes:quote_list") + "?company=FFI"), "ENQ/2026/10/487")

    def test_org_ids_and_connections_are_per_company(self):
        from vendor_quotes.company import using
        self.assertEqual(zoho.org_id("FFI"), "741367552")
        self.assertEqual(zoho.org_id("FFE"), "887677172")
        with using("FFE"):
            self.assertEqual(zoho.org_id(), "887677172")
            self.assertEqual(ZohoConnection.get().company, "FFE")
        self.assertEqual(ZohoConnection.get().company, "FFI")
        self.assertNotEqual(ZohoConnection.get("FFI").pk, ZohoConnection.get("FFE").pk)

    def test_next_ffe_number(self):
        from unittest import mock
        from vendor_quotes.company import using
        calls = []

        def fake_api(method, path, params=None, payload=None):
            calls.append((path, dict(params or {}), zoho.org_id()))
            return {"estimates": [{"estimate_number": "FFE_26000081"}, {"estimate_number": "FFE_26000081R1"},
                                  {"estimate_number": "FFE_26000079"}, {"estimate_number": "FFE_2600099X"}],
                    "page_context": {"has_more_page": False}}
        with using("FFE"), mock.patch.object(zoho, "api", side_effect=fake_api):
            self.assertEqual(zoho.next_manual_number(year=2026), "FFE_26000082")
        self.assertEqual(calls[0][1]["estimate_number_startswith"], "FFE_26")
        self.assertEqual(calls[0][2], "887677172")
        with using("FFE"), mock.patch.object(zoho, "api", return_value={"estimates": []}):
            self.assertEqual(zoho.next_manual_number(year=2027), "FFE_27000001")
        with using("FFI"):
            self.assertIsNone(zoho.next_manual_number())

    def _run(self, rev):
        from unittest import mock
        from vendor_quotes.company import current
        seen = {}

        def fake_create(**kw):
            seen.update(kw, company=current(), org=zoho.org_id())
            return ("est1", kw.get("estimate_number") or "FFI_26000300")
        with mock.patch.object(zoho, "resolve_customer", return_value="c1"), \
                mock.patch.object(zoho, "create_draft_estimate", side_effect=fake_create), \
                mock.patch.object(zoho, "next_manual_number", return_value="FFE_26000082"):
            workflow.run_zoho_output(rev)
        rev.refresh_from_db()
        return seen

    def test_ffe_draft_goes_to_ffe_with_its_number(self):
        _, rev = self._approved("FFE")
        seen = self._run(rev)
        self.assertEqual((seen["company"], seen["org"], seen["estimate_number"]), ("FFE", "887677172", "FFE_26000082"))
        self.assertEqual(rev.zoho_estimate_number, "FFE_26000082")

    def test_ffi_draft_unchanged(self):
        _, rev = self._approved("FFI")
        seen = self._run(rev)
        self.assertEqual((seen["company"], seen["org"], seen["estimate_number"]), ("FFI", "741367552", None))
        self.assertEqual(rev.zoho_estimate_number, "FFI_26000300")

    def test_ffi_auto_number_clash_takes_next_free_number(self):
        """Zoho auto numbering is behind (FFI_26000296 already used) -> retry with the next free number."""
        from unittest import mock
        _, rev = self._approved("FFI")
        sent = []

        def fake_create(**kw):
            sent.append(kw.get("estimate_number"))
            if kw.get("estimate_number") is None:
                raise zoho.ZohoError("Quote FFI_26000296 already exists")
            return ("est1", kw["estimate_number"])

        def fake_api(method, path, params=None, payload=None):
            if "date_start" in params:          # number check before creating
                return {"estimates": [], "page_context": {}}
            self.assertEqual(params["estimate_number_startswith"], "FFI_26")
            return {"estimates": [{"estimate_number": "FFI_26000296"}, {"estimate_number": "FFI_26000297"},
                                  {"estimate_number": "FFI_26000290R2"}], "page_context": {"has_more_page": False}}
        with mock.patch.object(zoho, "resolve_customer", return_value="c1"), \
                mock.patch.object(zoho, "create_draft_estimate", side_effect=fake_create), \
                mock.patch.object(zoho, "api", side_effect=fake_api):
            workflow.run_zoho_output(rev)
        rev.refresh_from_db()
        self.assertEqual(sent, [None, "FFI_26000298"])
        self.assertEqual(rev.zoho_estimate_number, "FFI_26000298")
        self.assertEqual(rev.zoho_status, QuoteRevision.OUTPUT_DONE)

    def test_number_after_clash_never_goes_below_clash(self):
        from unittest import mock
        with mock.patch.object(zoho, "api", return_value={"estimates": [], "page_context": {}}):
            self.assertEqual(zoho.number_after_clash("Quote FFI_26000296 already exists", year=2026), "FFI_26000297")
        self.assertIsNone(zoho.number_after_clash("Something else went wrong"))

    def test_sync_takes_zoho_renumbering_and_deletion(self):
        """Milko FFE_26000083 deleted in Zoho; Nestle R1 FFE_26000084R1 renumbered to FFE_26000083 in Zoho.
        Checked with one list call when the next quote is created - no hourly job."""
        from unittest import mock
        from django.utils import timezone
        from vendor_quotes.company import using
        now = timezone.now()
        q1, r1 = self._approved("FFE")
        QuoteRevision.objects.filter(pk=r1.pk).update(zoho_estimate_id="e83", zoho_estimate_number="FFE_26000083",
                                                       decided_at=now)
        q2, r2 = self._approved("FFE")
        QuoteRevision.objects.filter(pk=r2.pk).update(zoho_estimate_id="e84", zoho_estimate_number="FFE_26000084",
                                                       decided_at=now)
        r21 = QuoteRevision.objects.create(quote=q2, number=1, snapshot=r2.snapshot, created_by=self.gm,
                                           status=QuoteRevision.STATUS_APPROVED, zoho_estimate_id="e84r1",
                                           zoho_estimate_number="FFE_26000084R1", decided_at=now)
        calls = []

        def fake_api(method, path, params=None, payload=None):
            calls.append(path)
            return {"estimates": [{"estimate_id": "e84r1", "estimate_number": "FFE_26000083"},
                                  {"estimate_id": "x1", "estimate_number": "FFE_26000084"}],
                    "page_context": {"has_more_page": False}}
        with using("FFE"), mock.patch.object(zoho, "api", side_effect=fake_api):
            changes = workflow.sync_zoho_numbers()
        self.assertEqual(calls, ["estimates"])          # one API call
        self.assertEqual(len(changes), 3)
        r1.refresh_from_db(); r2.refresh_from_db(); r21.refresh_from_db()
        self.assertTrue(r1.zoho_deleted and r2.zoho_deleted)
        self.assertEqual(r21.zoho_estimate_number, "FFE_26000083")
        self.assertTrue(q2.events.filter(message__contains="FFE_26000084R1 -> FFE_26000083").exists())
        with using("FFI"), mock.patch.object(zoho, "api", side_effect=fake_api):
            self.assertEqual(workflow.sync_zoho_numbers(), [])   # other company untouched
        # creating the next revision runs the check first and builds on the live number
        r22 = QuoteRevision.objects.create(quote=q2, number=2, snapshot=r2.snapshot, created_by=self.gm)
        seen = self._run(r22)
        self.assertEqual(seen["estimate_number"], "FFE_26000083R2")

    def test_ffe_revision_uses_original_number(self):
        q, rev = self._approved("FFE")
        QuoteRevision.objects.filter(pk=rev.pk).update(zoho_estimate_number="FFE_26000081", zoho_estimate_id="e0")
        r1 = QuoteRevision.objects.create(quote=q, number=1, snapshot=rev.snapshot, created_by=self.gm)
        seen = self._run(r1)
        self.assertEqual(seen["estimate_number"], "FFE_26000081R1")

    def test_connect_checks_the_organisation(self):
        from unittest import mock
        from vendor_quotes.company import using

        def fake_http(method, url, data=None, headers=None, timeout=30):
            if "oauth" in url:
                return {"refresh_token": "r", "access_token": "a", "expires_in": 3600, "api_domain": "https://www.zohoapis.com"}
            raise zoho.ZohoError("You are not authorized to perform this operation")
        with using("FFE"), mock.patch.object(zoho, "_http", side_effect=fake_http):
            with self.assertRaises(zoho.ZohoError) as e:
                zoho.exchange_code("code", self.gm)
        self.assertIn("Sign in with the FFE Zoho account", str(e.exception))
        self.assertFalse(ZohoConnection.get("FFE").is_connected)

        def fake_http_ok(method, url, data=None, headers=None, timeout=30):
            if "oauth" in url:
                return {"refresh_token": "r", "access_token": "a", "expires_in": 3600, "api_domain": "https://www.zohoapis.com"}
            assert "organization_id=887677172" in url and "/contacts" in url
            return {"code": 0, "contacts": []}
        with using("FFE"), mock.patch.object(zoho, "_http", side_effect=fake_http_ok):
            zoho.exchange_code("code", self.gm)
        self.assertTrue(ZohoConnection.get("FFE").is_connected)
        self.assertEqual(ZohoConnection.get("FFE").organization_name, "PT. Flow Force Engineering")
        self.assertFalse(ZohoConnection.get("FFI").is_connected)

    def test_settings_page_and_connect_remembers_company(self):
        self.client.force_login(self.gm)
        r = self.client.get(reverse("vendor_quotes:zoho_settings"))
        self.assertContains(r, "Connect Zoho (FFE)")
        self.assertContains(r, "Connect Zoho (FFI)")
        self.client.get(reverse("vendor_quotes:zoho_connect") + "?company=FFE")
        self.assertEqual(self.client.session["zoho_oauth_company"], "FFE")


class ZohoSafeTextTests(TestCase):
    def test_angle_brackets_replaced_for_zoho(self):
        from vendor_quotes.services.zoho import build_line_items, zoho_safe
        self.assertEqual(zoho_safe("MIE: >= 1 mJ, MIT: >=200 °C"), "MIE: ≥ 1 mJ, MIT: ≥200 °C")
        self.assertEqual(zoho_safe("dP <0.5 bar"), "dP less than 0.5 bar")
        self.assertEqual(zoho_safe("no brackets"), "no brackets")
        items = build_line_items([{"description": "GatEx PRO DN 100", "part": "", "qty": 1, "rate": 10}],
                                 {"1": {"spec": "Max. pressure: <= 0.5 bar"}})
        self.assertNotIn("<", items[0]["description"])
        self.assertNotIn(">", items[0]["description"])
