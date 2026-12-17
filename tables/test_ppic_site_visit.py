import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from employee_management.models import Department
from tasks.models import EmailLog, Task

from .models import Column, Table, TableAccess
from .permissions import get_accessible_tables, has_table_access
from .services.cell_service import CellMutationService, CellPermissionDeniedError
from .services.row_service import RowCreationValidationError, RowService
from .services.table_status import set_table_active

User = get_user_model()

PPIC = ["S_NO", "DATE", "PID", "TASK_NAME", "FOLLOW_UP_DATE", "STATUS", "REMARKS", "INITIAL_MAIL", "ALERT_MAIL"]
SITE = ["S_NO", "ENTRY_DATE", "ENQUIRY_NO", "PID", "CUSTOMER_NAME", "SITE_LOCATION", "SALES_PIC", "VISIT_TEAM",
        "VISIT_START_DATE", "VISIT_START_TIME", "VISIT_END_DATE", "VISIT_END_TIME", "VISIT_PURPOSE", "WORK_DONE",
        "PENDING_ACTION", "REPORT_DUE_DATE", "REPORT_NO", "REPORT", "NEXT_VISIT_DATE", "STATUS", "REMARKS"]


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class Base(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name="Projects PPIC", slug="projects-ppic")
        mk = lambda e, role, n: User.objects.create_user(email=e, password="x", full_name=n, role=role,
                                                         department=self.dept, status="APPROVED")
        self.admin = mk("ppicadmin@flow-force.com", "ADMIN", "Admin")
        self.emp = mk("ppicemp@flow-force.com", "EMPLOYEE", "Rendi")

    def make(self, job_type, name="T"):
        t = Table.objects.create(name=name, job_type=job_type, created_by=self.admin, department=self.dept)
        TableAccess.objects.create(table=t, user=self.admin, access_level="ADMIN")
        return t


class NewTypeColumnsTests(Base):
    def cols(self, table):
        return list(table.columns.order_by("position"))

    def test_ppic_columns(self):
        cols = self.cols(self.make("PPIC"))
        self.assertEqual([c.name for c in cols], PPIC)
        self.assertEqual([c.position for c in cols], list(range(1, 10)))
        by = {c.name: c for c in cols}
        self.assertEqual(by["FOLLOW_UP_DATE"].data_type, "DATE")
        self.assertEqual(by["STATUS"].options, "Planning,In progress,On hold,Completed")
        self.assertEqual(sum(1 for c in cols if c.name == "STATUS"), 1)
        self.assertTrue(all(c.is_system_column for c in cols))
        self.assertEqual({c.name for c in cols if c.is_mandatory},
                         {"S_NO", "DATE", "TASK_NAME", "FOLLOW_UP_DATE", "INITIAL_MAIL", "ALERT_MAIL"})

    def test_site_visit_columns(self):
        cols = self.cols(self.make("SITE_VISIT"))
        self.assertEqual([c.name for c in cols], SITE)
        by = {c.name: c for c in cols}
        self.assertEqual(by["SALES_PIC"].data_type, "USER")
        self.assertEqual(by["VISIT_TEAM"].data_type, "TEXT")
        self.assertEqual(by["VISIT_PURPOSE"].options, "Survey,Installation,SAT,Commissioning,Service,Warranty,Meeting")
        self.assertEqual(by["STATUS"].options, "Planned,Visited,Report pending,Closed")
        self.assertEqual({c.name for c in cols if c.is_mandatory}, {"ENQUIRY_NO", "CUSTOMER_NAME", "SITE_LOCATION", "VISIT_START_DATE"})
        self.assertFalse(any(c.is_system_column for c in cols))       # every name can be changed
        self.assertEqual(by["VISIT_START_TIME"].data_type, "TIME")
        self.assertEqual(by["REPORT"].data_type, "FILE")

    def test_extra_columns_can_be_added(self):
        t = self.make("PPIC")
        Column.objects.create(table=t, name="BUDGET", data_type="NUMBER", position=10)
        self.assertEqual(t.columns.count(), 10)

    def test_reminder_date_drives_task(self):
        ppic = self.make("PPIC")
        row = RowService.create_row(ppic, self.admin, {"TASK_NAME": "Fabrication drawings", "FOLLOW_UP_DATE": "2026-12-20",
                                                       "PID": "1937", "STATUS": "Planning"})
        self.assertEqual(row.task.due_date, datetime.date(2026, 12, 20))
        self.assertEqual(row.task.task_name, "Fabrication drawings")
        with self.assertRaises(RowCreationValidationError):
            RowService.create_row(ppic, self.admin, {"TASK_NAME": "No date"})

        site = self.make("SITE_VISIT")
        row = RowService.create_row(site, self.admin, {"CUSTOMER_NAME": "PT Firmenich", "VISIT_START_DATE": "2026-12-15",
                                                       "SITE_LOCATION": "Cikarang", "ENQUIRY_NO": "ENQ/2026/12/9", "VISIT_TEAM": "Heri, Dikka, Lia"})
        self.assertEqual(row.task.due_date, datetime.date(2026, 12, 15))
        CellMutationService.update_cell(row, site.columns.get(name="VISIT_END_DATE"), "2026-12-17", self.admin)
        row.task.refresh_from_db()
        self.assertEqual(row.task.due_date, datetime.date(2026, 12, 18))     # report due = end + 1
        CellMutationService.update_cell(row, site.columns.get(name="STATUS"), "Closed", self.admin)
        row.task.refresh_from_db()
        self.assertEqual(row.task.status, "COMPLETED")

    def test_new_types_in_create_form(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("tables:table_list"))
        self.assertContains(r, 'value="PPIC"')
        self.assertContains(r, 'value="SITE_VISIT"')


class InactiveTableTests(Base):
    def setUp(self):
        super().setUp()
        self.table = self.make("PPIC", "PPIC Projects")
        self.row = RowService.create_row(self.table, self.admin, {"TASK_NAME": "Task A",
                                                                  "FOLLOW_UP_DATE": timezone.localdate().isoformat()})
        self.row.task.assigned_to.set([self.emp])
        Task.objects.filter(pk=self.row.task.pk).update(alert_mail_sent=False)

    def alerts(self):
        from tasks.tasks import send_daily_alert_mails
        send_daily_alert_mails()
        return EmailLog.objects.filter(recipient_email=self.emp.email, email_type="ALERT_MAIL").count()

    def test_inactive_is_listed_marked_read_only_and_silent(self):
        other = self.make("SALES", "Active sales")
        self.client.force_login(self.admin)
        r = self.client.post(reverse("tables:table_list"), {"action": "inactivate", "table_id": self.table.id})
        self.table.refresh_from_db()
        self.assertFalse(self.table.is_active)
        self.assertEqual(self.table.status_changed_by, self.admin)
        self.assertIsNotNone(self.table.status_changed_at)

        # still listed, marked, and at the bottom
        r = self.client.get(reverse("tables:table_list"))
        self.assertContains(r, "Inactive")
        names = [t.name for t in r.context["tables"]]
        self.assertLess(names.index(other.name), names.index(self.table.name))
        self.assertIn(self.table, get_accessible_tables(self.emp))

        # read-only for the employee, still viewable; admin can still edit
        self.assertTrue(has_table_access(self.emp, self.table, "VIEW"))
        self.assertFalse(has_table_access(self.emp, self.table, "EDIT"))
        col = self.table.columns.get(name="REMARKS")
        with self.assertRaises(CellPermissionDeniedError):
            CellMutationService.update_cell(self.row, col, "x", self.emp)     # assigned, but table inactive
        CellMutationService.update_cell(self.row, col, "admin note", self.admin)
        self.client.force_login(self.emp)
        r = self.client.get(reverse("tables:table_spreadsheet", args=[self.table.id]))
        self.assertContains(r, "This table is inactive")

        # no reminder mails
        self.assertEqual(self.alerts(), 0)

    def test_activate_brings_it_back(self):
        set_table_active(self.table, False, self.admin)
        self.assertEqual(self.alerts(), 0)
        self.client.force_login(self.admin)
        self.client.post(reverse("tables:table_list"), {"action": "activate", "table_id": self.table.id})
        self.table.refresh_from_db()
        self.assertTrue(self.table.is_active)
        self.assertTrue(has_table_access(self.emp, self.table, "EDIT"))
        CellMutationService.update_cell(self.row, self.table.columns.get(name="REMARKS"), "ok", self.emp)
        self.assertEqual(self.alerts(), 1)
        self.assertEqual(self.table.rows.count(), 1)                         # data kept

    def test_only_admins_can_inactivate(self):
        self.client.force_login(self.emp)
        self.client.post(reverse("tables:table_list"), {"action": "inactivate", "table_id": self.table.id})
        self.table.refresh_from_db()
        self.assertTrue(self.table.is_active)


class SimplifyPpicMigrationTests(Base):
    def test_old_15_column_table_is_reshaped(self):
        import importlib
        from django.apps import apps
        t = self.make("PPIC")
        t.columns.all().delete()
        old = ["S_NO", "DATE", "PID", "CUSTOMER_NAME", "PROJECT_DESCRIPTION", "PLAN_START_DATE", "PLAN_END_DATE",
               "FOLLOW_UP_DATE", "PIC", "SITE_VISIT", "DOCUMENTATION", "STATUS", "REMARKS", "INITIAL_MAIL", "ALERT_MAIL"]
        for i, n in enumerate(old, 1):
            Column.objects.create(table=t, name=n, data_type="TEXT", position=i, is_system_column=True)
        Column.objects.create(table=t, name="MY_EXTRA", data_type="TEXT", position=16)
        importlib.import_module("tables.migrations.0018_simplify_ppic_columns").simplify(apps, None)
        self.assertEqual([c.name for c in t.columns.order_by("position")], PPIC + ["MY_EXTRA"])
