from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from employee_management.models import Department

from .models import CellValue, Row, Table, TableAccess
from .pid_layout import create_pid_with_items, renumber_s_no, update_pid_cell
from .services.row_service import RowService

User = get_user_model()


def val(row, name):
    c = row.cells.filter(column__name=name).first()
    return c.value if c else None


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PidLayoutTests(TestCase):
    def setUp(self):
        dept = Department.objects.create(name="PID Dept", slug="pid-dept")
        mk = lambda e, role: User.objects.create_user(email=e, password="x", full_name=e, role=role,
                                                      department=dept, status="APPROVED")
        self.admin = mk("pidadmin@flow-force.com", "ADMIN")
        self.viewer = mk("pidviewer@flow-force.com", "EMPLOYEE")
        self.table = Table.objects.create(name="LIST PID - TEST", job_type="LIST_PID", created_by=self.admin)
        TableAccess.objects.create(table=self.table, user=self.viewer, access_level="VIEW")

    def pid_cells(self, pid, po="PO-1"):
        return {"PID": pid, "ENQUIRY_NO": "ENQ/2026/10/2726", "QUOTATION_NO": "26000177R6", "SALES_ORDER": "SO-1",
                "PO": po, "COMPANY_NAME": "PT Test", "DATE": "2026-12-01"}

    def test_new_pid_with_items_shares_details_and_s_no(self):
        first = create_pid_with_items(self.table, self.admin, self.pid_cells("1939"), [{"DESCRIPTION": "Valve"}])
        rows = create_pid_with_items(self.table, self.admin, self.pid_cells("1940"),
                                     [{"DESCRIPTION": "Rotary valve", "QTY": 2}, {"DESCRIPTION": "Spare kit", "QTY": 1},
                                      {"DESCRIPTION": ""}])                    # empty line ignored
        self.assertEqual(len(rows), 2)
        self.assertEqual([val(r, "DESCRIPTION") for r in rows], ["Rotary valve", "Spare kit"])
        self.assertEqual({val(r, "PO") for r in rows}, {"PO-1"})
        self.assertEqual({val(r, "S_NO") for r in rows}, {val(first[0], "S_NO") + 1})

        # a later item of an existing PID reuses its S_NO; a new PID gets the next number
        extra = RowService.create_row(self.table, self.admin, {**self.pid_cells("1940"), "DESCRIPTION": "Gasket"})
        self.assertEqual(val(extra, "S_NO"), val(rows[0], "S_NO"))
        new = RowService.create_row(self.table, self.admin, {**self.pid_cells("1941"), "DESCRIPTION": "Fan"})
        self.assertEqual(val(new, "S_NO"), val(rows[0], "S_NO") + 1)

    def test_editing_merged_cell_updates_matching_items_only(self):
        rows = create_pid_with_items(self.table, self.admin, self.pid_cells("1940"),
                                     [{"DESCRIPTION": "A"}, {"DESCRIPTION": "B"}, {"DESCRIPTION": "C"}])
        other = create_pid_with_items(self.table, self.admin, self.pid_cells("1950"), [{"DESCRIPTION": "X"}])[0]
        inv = self.table.columns.get(name="PO")
        # item C has a different PO: it is shown on its own and not changed
        CellValue.objects.filter(row=rows[2], column=inv).update(value="PO-OTHER")
        changed = update_pid_cell(rows[0], inv, "PO-NEW", self.admin)
        self.assertEqual(len(changed), 2)
        self.assertEqual([val(r, "PO") for r in rows], ["PO-NEW", "PO-NEW", "PO-OTHER"])
        self.assertEqual(val(other, "PO"), "PO-1")

    def test_item_column_is_never_group_edited(self):
        rows = create_pid_with_items(self.table, self.admin, self.pid_cells("1940"),
                                     [{"DESCRIPTION": "Same"}, {"DESCRIPTION": "Same"}])
        desc = self.table.columns.get(name="DESCRIPTION")
        update_pid_cell(rows[0], desc, "Changed", self.admin)
        self.assertEqual([val(r, "DESCRIPTION") for r in rows], ["Changed", "Same"])

    def test_renumber_counts_pids_in_current_order(self):
        def row(s_no, pid):
            r = Row.objects.create(table=self.table, created_by=self.admin)
            CellValue.objects.create(row=r, column=self.table.columns.get(name="S_NO"), value=s_no)
            CellValue.objects.create(row=r, column=self.table.columns.get(name="PID"), value=pid)
            return r
        a1, a2, b, blank, a3 = row(10, "100"), row(11, "100"), row(12, 200), row(13, ""), row(14, "100")
        self.assertEqual(renumber_s_no(self.table), 3)
        self.assertEqual([val(r, "S_NO") for r in (a1, a2, b, blank, a3)], [1, 1, 2, 3, 1])

    def test_endpoint_and_permissions(self):
        url = f"/tables/api/tables/{self.table.id}/pid-items/"
        body = {"pid_cells": self.pid_cells("1960"), "items": [{"DESCRIPTION": "A"}, {"DESCRIPTION": "B"}]}
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 403)
        self.client.force_login(self.admin)
        r = self.client.post(url, body, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["created"], 2)
        page = self.client.get(f"/tables/{self.table.id}/")
        self.assertContains(page, "openPidModal()")
        self.assertContains(page, '"INVOICE_NO"')

    def test_edit_cell_apply_to_pid(self):
        rows = create_pid_with_items(self.table, self.admin, self.pid_cells("1970"),
                                     [{"DESCRIPTION": "A"}, {"DESCRIPTION": "B"}])
        so = self.table.columns.get(name="SALES_ORDER")
        self.client.force_login(self.admin)
        r = self.client.post(f"/tables/api/rows/{rows[1].id}/edit-cell/",
                             {"column": so.id, "value": "SO-9", "apply_to_pid": True}, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([val(x, "SALES_ORDER") for x in rows], ["SO-9", "SO-9"])
