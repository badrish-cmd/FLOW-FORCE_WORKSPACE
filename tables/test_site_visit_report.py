import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from employee_management.models import Department

from . import site_visit
from .models import CellFile, CellValue, Table, TableAccess
from .services.cell_service import CellMutationService, CellValidationError
from .services.row_service import RowCreationValidationError, RowService

User = get_user_model()


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class SiteVisitReportTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="Engineering SV", slug="engineering-sv")
        self.admin = User.objects.create_user(email="svadmin@flow-force.com", password="x", full_name="Admin",
                                              role="ADMIN", department=dept, status="APPROVED")
        self.eng = User.objects.create_user(email="sveng@flow-force.com", password="x", full_name="Rendi",
                                            role="EMPLOYEE", department=dept, status="APPROVED")
        self.t = Table.objects.create(name="CUSTOMER SITE VISIT", job_type="SITE_VISIT", created_by=self.admin)
        TableAccess.objects.create(table=self.t, user=self.admin, access_level="ADMIN")
        TableAccess.objects.create(table=self.t, user=self.eng, access_level="EDIT")

    def row(self, **extra):
        data = {"ENQUIRY_NO": "ENQ/2026/12/2850", "CUSTOMER_NAME": "PT Firmenich", "SITE_LOCATION": "Jl. Raya Cikarang",
                "VISIT_START_DATE": "2026-12-20"}
        data.update(extra)
        return RowService.create_row(self.t, self.admin, data, assigned_to_ids=[self.eng.id])

    def val(self, row, role):
        c = site_visit.col(self.t, role)
        cell = CellValue.objects.filter(row=row, column=c).first()
        return cell.value if cell else None

    def test_compulsory_only_customer_site_and_start(self):
        with self.assertRaises(RowCreationValidationError) as e:
            RowService.create_row(self.t, self.admin, {"CUSTOMER_NAME": "X", "VISIT_START_DATE": "2026-12-20"})
        self.assertIn("SITE_LOCATION", str(e.exception))
        self.assertIn("ENQUIRY_NO", str(e.exception))
        r = self.row()                          # no end date, times, report: fine
        self.assertEqual(self.val(r, "s_no"), 1)
        self.assertTrue(self.val(r, "entry_date"))

    def test_report_due_is_day_after_end_and_can_be_changed(self):
        r = self.row(VISIT_END_DATE="2026-12-22", VISIT_START_TIME="9:30", VISIT_END_TIME="16:00")
        self.assertEqual(self.val(r, "report_due"), "2026-12-23")
        self.assertEqual(self.val(r, "visit_start_time"), "09:30")
        self.assertEqual(r.task.due_date, datetime.date(2026, 12, 23))
        CellMutationService.update_cell(r, site_visit.col(self.t, "report_due"), "2026-12-26", self.admin)
        r.task.refresh_from_db()
        self.assertEqual(r.task.due_date, datetime.date(2026, 12, 26))
        with self.assertRaises(CellValidationError):
            CellMutationService.update_cell(r, site_visit.col(self.t, "visit_end_time"), "late", self.admin)

    def test_columns_can_be_renamed_and_still_work(self):
        self.client.force_login(self.admin)
        end = site_visit.col(self.t, "visit_end")
        res = self.client.patch(f"/tables/api/columns/{end.id}/", {"name": "SELESAI"}, content_type="application/json")
        self.assertEqual(res.status_code, 200, res.content)
        cust = site_visit.col(self.t, "customer")
        self.client.patch(f"/tables/api/columns/{cust.id}/", {"name": "CLIENT"}, content_type="application/json")
        r = RowService.create_row(self.t, self.admin, {"CLIENT": "PT Kalbe", "SITE_LOCATION": "Bekasi", "ENQUIRY_NO": "ENQ/2026/12/1",
                                                       "VISIT_START_DATE": "2026-12-20", "SELESAI": "2026-12-21"})
        self.assertEqual(self.val(r, "report_due"), "2026-12-22")
        self.assertEqual(r.task.task_name, "PT Kalbe")

    def test_upload_reports_and_mails(self):
        r = self.row(VISIT_END_DATE="2026-12-21")
        rc = site_visit.col(self.t, "report")
        self.assertEqual(site_visit.alert_reasons(r.task, datetime.date(2026, 12, 20)), ["Site visit starts today"])
        self.assertEqual(site_visit.alert_reasons(r.task, datetime.date(2026, 12, 21)), [])
        self.assertEqual(site_visit.alert_reasons(r.task, datetime.date(2026, 12, 22)), ["Visit report due today"])
        self.assertIn("overdue", site_visit.alert_reasons(r.task, datetime.date(2026, 12, 24))[0])
        self.client.force_login(self.eng)
        res = self.client.post(f"/tables/api/rows/{r.id}/files/", {
            "column": rc.id, "files": [SimpleUploadedFile("report.pdf", b"%PDF-1.4 x"),
                                       SimpleUploadedFile("photo.jpg", b"jpg")]})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual([f["name"] for f in res.json()["value"]], ["report.pdf", "photo.jpg"])
        self.assertEqual(site_visit.alert_reasons(r.task, datetime.date(2026, 12, 24)), [])   # report in: mails stop
        f = CellFile.objects.filter(row=r).first()
        self.assertEqual(self.client.get(reverse("tables:cell_file", args=[f.id])).status_code, 200)
        rar = self.client.post(f"/tables/api/rows/{r.id}/files/", {"column": rc.id,
                               "files": [SimpleUploadedFile("PID 1846 - 14.12.2026 - PT. MANE.rar", b"Rar!")]})
        self.assertEqual(rar.status_code, 200, rar.content)
        CellFile.objects.filter(row=r, name__endswith=".rar").delete()
        bad = self.client.post(f"/tables/api/rows/{r.id}/files/", {"column": rc.id,
                                                                   "files": [SimpleUploadedFile("x.exe", b"MZ")]})
        self.assertEqual(bad.status_code, 400)
        res = self.client.post(f"/tables/api/rows/{r.id}/files/{f.id}/delete/")
        self.assertEqual(len(res.json()["value"]), 1)
        with self.assertRaises(CellValidationError):
            CellMutationService.update_cell(r, rc, "fake", self.admin)
        # daily alert picks the site-visit reason
        from tasks.tasks import send_daily_alert_mails
        CellFile.objects.filter(row=r).delete()
        with mock.patch("django.utils.timezone.localdate", return_value=datetime.date(2026, 12, 24)):
            send_daily_alert_mails()
        from tasks.models import EmailLog
        self.assertTrue(EmailLog.objects.filter(task=r.task, email_type="ALERT_MAIL",
                                                recipient_email=self.eng.email).exists())

    def test_old_table_is_reshaped_by_migration_logic(self):
        import importlib
        mig = importlib.import_module("tables.migrations.0021_site_visit_columns")
        from django.apps import apps
        old = Table.objects.create(name="OLD SV", job_type="GENERAL", created_by=self.admin)
        old.columns.all().delete()
        for i, n in enumerate(["S_NO", "DATE", "CUSTOMER_NAME", "VISIT_DATE", "VISIT_TIME", "INITIAL_MAIL", "ALERT_MAIL"]):
            old.columns.create(name=n, data_type="DATE" if "DATE" in n else "TEXT", position=i, is_system_column=True)
        Table.objects.filter(pk=old.pk).update(job_type="SITE_VISIT")
        mig.forward(apps, None)
        names = list(old.columns.order_by("position").values_list("name", flat=True))
        self.assertEqual(names[:8], ["S_NO", "ENTRY_DATE", "PID", "CUSTOMER_NAME", "SITE_LOCATION", "SALES_PIC",
                                     "VISIT_TEAM", "VISIT_START_DATE"])
        self.assertNotIn("INITIAL_MAIL", names)
        importlib.import_module("tables.migrations.0024_site_visit_enquiry_no").forward(apps, None)
        names = list(old.columns.order_by("position").values_list("name", flat=True))
        self.assertEqual(names[:4], ["S_NO", "ENTRY_DATE", "ENQUIRY_NO", "PID"])
        self.assertFalse(old.columns.filter(is_system_column=True).exists())


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, SYNOLOGY_URL="https://nas.local", SYNOLOGY_USER="u",
                   SYNOLOGY_PASSWORD="p", SYNOLOGY_ROOT="/FF-Jobs")
class SiteVisitNasTests(SiteVisitReportTests):
    def test_report_goes_to_synology_and_server_copy_is_removed(self):
        from . import nas
        r = self.row(PID="1937", VISIT_END_DATE="2026-12-21")
        self.assertEqual(nas.visit_folder(r), "/FF-Jobs/PT Firmenich/2026-12-20 ENQ-2026-12-2850 PID 1937")
        r2 = self.row(VISIT_START_DATE="2026-12-22")                       # no PID: no problem
        self.assertEqual(nas.visit_folder(r2), "/FF-Jobs/PT Firmenich/2026-12-22 ENQ-2026-12-2850")
        r3 = self.row(PID="PID 1846")                                       # typed with the word PID
        self.assertEqual(nas.visit_folder(r3), "/FF-Jobs/PT Firmenich/2026-12-20 ENQ-2026-12-2850 PID 1846")
        client = mock.Mock()
        client.upload_file.side_effect = lambda local, folder, name: f"{folder}/{name}"
        client.download_file_stream.return_value = mock.Mock(iter_content=lambda chunk_size: iter([b"PDF"]))
        self.client.force_login(self.eng)
        with mock.patch("tickets.services.synology.get_synology_client", return_value=client), \
             self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(f"/tables/api/rows/{r.id}/files/", {
                "column": site_visit.col(self.t, "report").id, "files": [SimpleUploadedFile("Visit report.pdf", b"PDF")]})
        self.assertEqual(res.status_code, 200)
        cf = CellFile.objects.get(row=r)
        self.assertEqual(cf.sync_status, "SYNCED")
        self.assertTrue(cf.nas_path.startswith("/FF-Jobs/PT Firmenich/2026-12-20 ENQ-2026-12-2850 PID 1937/Visit report_"))
        self.assertFalse(cf.file)                                    # no copy left on our server
        self.assertTrue(self.val(r, "report")[0]["nas"])
        with mock.patch("tickets.services.synology.get_synology_client", return_value=client):
            got = self.client.get(reverse("tables:cell_file", args=[cf.id]))
        self.assertEqual(b"".join(got.streaming_content), b"PDF")

    def test_nas_offline_keeps_server_copy_and_retries(self):
        from .tasks import retry_pending_cell_files
        r = self.row()
        client = mock.Mock()
        client.upload_file.side_effect = Exception("NAS offline")
        self.client.force_login(self.eng)
        with mock.patch("tickets.services.synology.get_synology_client", return_value=client), \
             self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/tables/api/rows/{r.id}/files/", {
                "column": site_visit.col(self.t, "report").id, "files": [SimpleUploadedFile("r.pdf", b"PDF")]})
        cf = CellFile.objects.get(row=r)
        self.assertEqual(cf.sync_status, "PENDING")
        self.assertTrue(cf.file)
        client.upload_file.side_effect = lambda local, folder, name: f"{folder}/{name}"
        with mock.patch("tickets.services.synology.get_synology_client", return_value=client):
            retry_pending_cell_files()
        cf.refresh_from_db()
        self.assertEqual(cf.sync_status, "SYNCED")
        self.assertFalse(cf.file)
