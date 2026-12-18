"""Single (landscape) work order: one per PID for all departments, ticked in the workspace."""
import shutil
import tempfile
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from auth_app.models import EmployeeUser
from employee_management.models import Department
from tasks.models import EmailLog

from . import project_services as ps
from . import services
from .models import Team, WODepartment, WOItem, WorkOrder, WorkOrderAccess

MEDIA = tempfile.mkdtemp(prefix="wo-proj-test-")
TICK = ["automation@flow-force.com", "operations@flow-force.com"]


@override_settings(WORK_ORDER_COPY_EMAILS=[], CELERY_TASK_ALWAYS_EAGER=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   MEDIA_ROOT=MEDIA, WORK_ORDER_TICK_EMAILS=TICK)
class WOBase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        dept = Department.objects.create(name="WO", slug="wo")

        def mk(e, role, n, des=""):
            return EmployeeUser.objects.create_user(email=e, password="x", role=role, department=dept, full_name=n,
                                                    status="APPROVED", designation=des)
        self.gm = mk("umapathi@flow-force.com", "SUPER_ADMIN", "Umapathi", "General Manager")
        self.admin = mk("badrish@example.com", "ADMIN", "Badrish", "Admin Executive")
        self.creator = mk("creator@example.com", "EMPLOYEE", "Creator")
        self.spec = mk("spec@example.com", "EMPLOYEE", "Spec Editor")
        self.coord = mk("coord@example.com", "EMPLOYEE", "Coordinator")
        self.viewer = mk("viewer@example.com", "EMPLOYEE", "Viewer")
        self.andi = mk("andi@example.com", "EMPLOYEE", "Andi", "Engineering Manager")
        self.rudi = mk("rudi@example.com", "EMPLOYEE", "Rudi")
        self.sari = mk("sari@example.com", "EMPLOYEE", "Sari", "Procurement Officer")
        self.other = mk("other@example.com", "EMPLOYEE", "Other")
        services.set_access(self.creator, "CREATOR", self.admin)
        services.set_access(self.spec, "SPEC_EDITOR", self.admin)
        services.set_access(self.coord, "WORKER", self.admin)
        services.set_access(self.viewer, "VIEWER", self.admin)
        from .tests import WorkOrderTests
        WorkOrderTests._make_pid_table(self)

    def login(self, u):
        self.client.force_login(u)

    def create(self, wo_type="PROJECT"):
        self.login(self.creator)
        r = self.client.post(reverse("work_orders:create"), {
            "pid": "1932", "wo_type": wo_type, "customer_name": "PT. CHEIL JEDANG INDONESIA",
            "customer_contact": "Pak Bambang - Engineering Manager", "customer_po": "5500625363",
            "required_by": "2026-12-20", "line_desc": ["Support frame", "Installation"], "line_qty": ["1", "1"],
            "line_unit": ["lot", "lot"], "line_row": ["", ""], "instructions": "Weld by certified welders"})
        wo = WorkOrder.objects.latest("id")
        self.assertRedirects(r, reverse("work_orders:detail", args=[wo.id]))
        return wo

    def dept(self, wo, code):
        return wo.departments.get(team__code=code)

    def ready(self, wo):
        """Give every department a PIC; ENG gets Andi (PIC) + Rudi, PRC gets Sari."""
        for d in wo.departments.all():
            pic = {"ENG": self.andi, "PRC": self.sari}.get(d.team.code, self.admin)
            members = [self.rudi.id] if d.team.code == "ENG" else []
            ps.update_department(wo, self.creator, d.id, pic_id=pic.id, member_ids=members, target_date=None)

    def issue(self, wo):
        self.ready(wo)
        services.submit(wo, self.creator)
        with self.captureOnCommitCallbacks(execute=True):
            out = services.approve(wo, self.gm)
        wo.refresh_from_db()
        return out



class SingleWorkOrderTests(WOBase):
    # ---------------------------------------------------------------- create / defaults
    def test_create_project_fills_defaults(self):
        wo = self.create()
        self.assertTrue(wo.is_project)
        self.assertEqual(wo.layout, WorkOrder.LAYOUT_PROJECT)
        self.assertEqual(wo.wo_stages.count(), 15)
        self.assertEqual([s.number for s in wo.wo_stages.all()], list(range(1, 16)))
        self.assertEqual(wo.wo_stages.first().name, "Sales Order / Customer PO")
        self.assertEqual(wo.wo_stages.last().name, "Testing Work")
        self.assertEqual([d.team.code for d in wo.departments.all()], ["ENG", "PRC", "WS", "WH", "SITE", "ADM"])
        eng = self.dept(wo, "ENG")
        self.assertIn("Drawings approved by customer", [i.text for i in eng.checks()])
        self.assertTrue(eng.items.get(text="Drawings approved by customer").file_required)
        self.assertEqual(wo.spec_rows.count(), 2 * 4 + 2)          # 4 per item + 2 general
        self.assertEqual(wo.spec_rows.filter(line__isnull=True).count(), 2)
        self.assertEqual(wo.lines.count(), 2)
        self.assertEqual(wo.customer_contact, "Pak Bambang - Engineering Manager")
        self.assertEqual(wo.pid_table_id, self.table.id)

    def test_supply_has_fewer_stages_and_departments(self):
        wo = self.create("SUPPLY")
        self.assertEqual(wo.wo_stages.count(), 15)                 # all stages on every type
        self.assertEqual([d.team.code for d in wo.departments.all()], ["PRC", "WH", "ADM"])

    def test_create_form_pages(self):
        self.login(self.creator)
        self.assertContains(self.client.get(reverse("work_orders:create")), "Pick the PID and the type")
        r = self.client.get(reverse("work_orders:create") + "?pid=1932")
        self.assertContains(r, "2224585 - O-RING 60,5X2,4")
        self.assertEqual(r.context["p"]["wo_type"], "SUPPLY")          # LIST PID says SUPPLY
        self.assertContains(self.client.get(reverse("work_orders:create") + "?internal=1&ref=Workshop"), "INTERNAL")
        self.login(self.other)
        self.assertEqual(self.client.get(reverse("work_orders:create")).status_code, 403)

    # ---------------------------------------------------------------- draft editing
    def test_draft_add_remove_stages_departments_items(self):
        wo = self.create()
        self.login(self.creator)
        st = wo.wo_stages.get(name="Manufacturing")
        self.client.post(reverse("work_orders:stage_update", args=[wo.id, st.id]), {"delete": "1"})
        self.assertFalse(wo.wo_stages.filter(name="Manufacturing").exists())
        self.assertEqual([s.number for s in wo.wo_stages.all()], list(range(1, 15)))     # renumbered
        self.client.post(reverse("work_orders:stage_add", args=[wo.id]), {"name": "Painting inspection", "teams": ["WS"],
                                                                          "target_date": "2026-12-10"})
        new = wo.wo_stages.get(name="Painting inspection")
        self.assertEqual(new.teams, ["WS"])
        site = self.dept(wo, "SITE")
        self.client.post(reverse("work_orders:dept_update", args=[wo.id, site.id]), {"delete": "1"})
        self.assertFalse(wo.departments.filter(team__code="SITE").exists())
        self.client.post(reverse("work_orders:dept_add", args=[wo.id]), {"team_id": Team.objects.get(code="SITE").id})
        self.assertTrue(wo.departments.filter(team__code="SITE").exists())
        eng = self.dept(wo, "ENG")
        self.client.post(reverse("work_orders:item_add", args=[wo.id, eng.id]),
                         {"kind": "CHECK", "text": "Hydro test report", "assigned_to": self.rudi.id, "file_required": "1"})
        it = eng.items.get(text="Hydro test report")
        self.assertTrue(it.is_check and it.file_required and it.assigned_to == self.rudi)
        self.client.post(reverse("work_orders:item_update", args=[wo.id, it.id]), {"delete": "1"})
        self.assertFalse(eng.items.filter(text="Hydro test report").exists())
        # PIC + members become assignees
        self.client.post(reverse("work_orders:dept_update", args=[wo.id, eng.id]),
                         {"pic": f"u{self.andi.id}", "people": [self.andi.id, self.rudi.id], "target_date": "2026-12-01"})
        self.assertEqual(set(wo.assignees.all()), {self.andi, self.rudi})

    def test_submit_needs_pic_for_every_department(self):
        wo = self.create()
        with self.assertRaisesMessage(services.WorkOrderError, "Pick the person in charge"):
            services.submit(wo, self.creator)
        self.ready(wo)
        services.submit(wo, self.creator)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_REVIEW)
        # assignees can't see it until approved
        self.login(self.andi)
        self.assertEqual(self.client.get(reverse("work_orders:detail", args=[wo.id])).status_code, 404)

    def test_approve_numbers_pdf_and_issue_mail(self):
        wo = self.create()
        self.issue(wo)
        wo.refresh_from_db()
        yy = timezone.localdate().year % 100
        self.assertEqual(wo.number, f"WO-{yy:02d}-1932")
        self.assertEqual(wo.status, WorkOrder.STATUS_ISSUED)
        self.assertTrue(wo.pdf)
        sent = set(EmailLog.objects.filter(subject__contains=wo.number).values_list("recipient_email", flat=True))
        self.assertTrue({"andi@example.com", "rudi@example.com", "sari@example.com"} <= sent)
        # a second single WO for the same PID gets -2
        wo2 = self.create()
        self.issue(wo2)
        wo2.refresh_from_db()
        self.assertEqual(wo2.number, f"WO-{yy:02d}-1932-2")

    def test_pdf_renders_landscape_with_names_and_designations(self):
        wo = self.create()
        self.login(self.creator)
        r = self.client.get(reverse("work_orders:pdf", args=[wo.id]))
        self.assertEqual(r["Content-Type"], "application/pdf")
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(r.content))
        page = reader.pages[0]
        self.assertGreater(float(page.mediabox.width), float(page.mediabox.height))
        text = "".join(p.extract_text() for p in reader.pages)
        self.assertNotIn("SPECIFICATION PER ITEM", text)             # nothing filled in yet -> not printed
        self.assertNotIn("Single work order for all departments", text)
        self.assertNotIn("CUSTOMER CONFIRMATION", text)
        self.assertNotIn("ticked in the workspace", text)
        self.assertIn("Documents & checks", text)                    # checklist sits in the department table
        self.assertIn("FF-QF-WO-01", text)
        self.assertIn("of " + str(len(reader.pages)), text)
        self.assertIn("Not approved yet", text)                      # draft: no approver name shown
        self.assertNotIn("Umapathi", text)
        self.issue(wo)
        r = self.client.get(reverse("work_orders:pdf", args=[wo.id]))
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(r.content)).pages)
        self.assertIn("Umapathi - General Manager", text)
        self.assertIn("Andi - Engineering Manager", text)

    # ---------------------------------------------------------------- ticking
    def test_tick_rules(self):
        wo = self.create()
        eng = self.dept(wo, "ENG")
        mine = ps.add_item(wo, self.creator, eng.id, kind="TASK", text="Rudi's own task", assigned_to_id=self.andi.id)
        self.issue(wo)
        task = eng.items.get(text="FAT & commissioning")
        drawing = eng.items.get(text="Drawings approved by customer")       # needs doc no. + file
        bom = eng.items.get(text="BOM frozen / approved")                  # needs doc no.
        # outsiders and viewers can't tick
        for u in (self.other, self.viewer, self.sari):
            with self.assertRaises(services.WorkOrderError):
                ps.tick_item(wo, u, task.id)
        # Rudi (member) can tick unassigned items, not items assigned to Andi
        with self.assertRaises(services.WorkOrderError):
            ps.tick_item(wo, self.rudi, mine.id)
        EmailLog.objects.all().delete()
        ps.tick_item(wo, self.rudi, task.id)
        task.refresh_from_db()
        self.assertEqual(task.state, WOItem.STATE_DONE)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_PROGRESS)
        to = set(EmailLog.objects.values_list("recipient_email", flat=True))
        self.assertEqual(to, {"umapathi@flow-force.com", "andi@example.com"} | set(TICK))
        # PIC ticks the item assigned to him; checklist needs doc number; certificate needs the file
        ps.tick_item(wo, self.andi, mine.id)
        with self.assertRaisesMessage(services.WorkOrderError, "document number"):
            ps.tick_item(wo, self.andi, bom.id)
        ps.tick_item(wo, self.andi, bom.id, doc_ref="BOM-1932 R0")
        with self.assertRaisesMessage(services.WorkOrderError, "Attach"):
            ps.tick_item(wo, self.andi, drawing.id, doc_ref="FF-DWG-1932-01")
        ps.tick_item(wo, self.andi, drawing.id, doc_ref="FF-DWG-1932-01",
                     file=SimpleUploadedFile("approval.pdf", b"%PDF-1.4 test", content_type="application/pdf"))
        drawing.refresh_from_db()
        self.assertEqual(drawing.doc_ref, "FF-DWG-1932-01")
        self.assertTrue(drawing.attachment and drawing.attachment.by_assignee)
        # N/A needs a reason
        calc = eng.items.get(text="Design calculation")
        with self.assertRaisesMessage(services.WorkOrderError, "not applicable"):
            ps.na_item(wo, self.andi, calc.id, "")
        ps.na_item(wo, self.andi, calc.id, "Standard frame, no calculation")
        # untick: admin only
        with self.assertRaisesMessage(services.WorkOrderError, "Only an admin"):
            ps.reopen_item(wo, self.andi, calc.id)
        ps.reopen_item(wo, self.admin, calc.id)
        calc.refresh_from_db()
        self.assertEqual(calc.state, WOItem.STATE_OPEN)
        # coordinator (Worker level) can tick any department
        ps.tick_item(wo, self.coord, self.dept(wo, "PRC").items.get(text="Vendor POs issued").id)

    def test_tick_through_views_and_my_tasks(self):
        wo = self.create()
        self.issue(wo)
        eng = self.dept(wo, "ENG")
        bom = eng.items.get(text="BOM frozen / approved")
        self.login(self.rudi)
        r = self.client.get(reverse("work_orders:my_tasks"))
        self.assertContains(r, "BOM frozen / approved")
        self.assertNotContains(r, "Vendor POs issued")                   # other department
        r = self.client.post(reverse("work_orders:item_tick", args=[wo.id, bom.id]), {"doc_ref": "", "next": "my"})
        bom.refresh_from_db()
        self.assertEqual(bom.state, WOItem.STATE_OPEN)
        self.client.post(reverse("work_orders:item_tick", args=[wo.id, bom.id]), {"doc_ref": "BOM-R0", "next": "my"})
        bom.refresh_from_db()
        self.assertEqual(bom.state, WOItem.STATE_DONE)
        self.assertEqual(bom.done_by, self.rudi)
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "BOM-R0")
        self.assertContains(r, "Progress")

    def test_pic_adds_task_after_issue(self):
        wo = self.create()
        self.issue(wo)
        eng = self.dept(wo, "ENG")
        it = ps.add_item(wo, self.andi, eng.id, kind="TASK", text="Extra bracket", assigned_to_id=self.rudi.id)
        self.assertTrue(it.added_after_issue)
        with self.assertRaises(services.WorkOrderError):
            ps.add_item(wo, self.rudi, eng.id, kind="TASK", text="Not allowed")
        with self.assertRaises(services.WorkOrderError):   # structure changes after approval = revision
            ps.add_stage(wo, self.creator, {"name": "New stage"})

    def test_stage_marked_by_team_and_completion_then_gm_closes(self):
        wo = self.create("SERVICE")
        self.issue(wo)
        stage2 = wo.wo_stages.get(number=2)                 # ENG
        with self.assertRaises(services.WorkOrderError):
            ps.mark_stage(wo, self.sari, stage2.id)          # not in a department of that stage
        EmailLog.objects.all().delete()
        ps.mark_stage(wo, self.rudi, stage2.id)
        to = set(EmailLog.objects.filter(subject__contains="Stage 2 completed").values_list("recipient_email", flat=True))
        self.assertEqual(to, {"umapathi@flow-force.com", "creator@example.com", "andi@example.com"} | set(TICK))
        for st in wo.wo_stages.filter(done=False):
            ps.mark_stage(wo, self.admin, st.id)
        for it in WOItem.objects.filter(department__work_order=wo):
            if it.is_check:
                ps.tick_item(wo, self.admin, it.id, doc_ref="DOC-1",
                             file=SimpleUploadedFile("c.pdf", b"%PDF-1.4", content_type="application/pdf"))
            else:
                ps.tick_item(wo, self.admin, it.id)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_DONE)
        self.assertTrue(EmailLog.objects.filter(subject__contains="Completed - please close",
                                                recipient_email="umapathi@flow-force.com").exists())
        with self.assertRaises(services.WorkOrderError):
            services.set_status(wo, self.admin, WorkOrder.STATUS_CLOSED)   # only the GM closes
        # admin unticks -> back in progress, tick again -> completed
        any_item = WOItem.objects.filter(department__work_order=wo).first()
        ps.reopen_item(wo, self.admin, any_item.id)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_PROGRESS)
        ps.na_item(wo, self.admin, any_item.id, "not needed")
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_DONE)
        services.set_status(wo, self.gm, WorkOrder.STATUS_CLOSED)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_CLOSED)

    # ---------------------------------------------------------------- page 2
    def test_spec_edit_confirm_and_lock(self):
        wo = self.create()
        self.login(self.creator)
        self.client.post(reverse("work_orders:spec_save", args=[wo.id]), {
            "spec_parameter": ["Material", "Finish"], "spec_requirement": ["Mild steel", "Painted"],
            "spec_final": ["SS400", "Painted"], "spec_reason": ["Customer asked", ""], "spec_changed": []})
        self.client.post(reverse("work_orders:doc_add", args=[wo.id]), {
            "document": "Customer spec", "reference": "SPEC-1", "revision": "0", "doc_date": "2026-11-02", "source": "Customer",
            "file": SimpleUploadedFile("spec.pdf", b"%PDF-1.4", content_type="application/pdf")})
        rows = list(wo.spec_rows.all())
        self.assertEqual([r.parameter for r in rows], ["Material", "Finish"])
        self.assertTrue(rows[0].changed)            # requirement != final
        self.assertFalse(rows[1].changed)
        doc = wo.ref_docs.get()
        self.assertEqual(doc.reference, "SPEC-1")
        self.assertTrue(doc.attachment and doc.attachment.filename.endswith(".pdf"))
        self.issue(wo)
        wo.refresh_from_db()
        self.assertFalse(ps.can_edit_spec(self.andi, wo))             # no Spec editor level
        self.assertTrue(ps.can_edit_spec(self.spec, wo))
        with self.assertRaises(services.WorkOrderError):
            ps.confirm_spec(wo, self.andi, customer_by="Pak Bambang", customer_date=timezone.localdate(), method="email")
        ps.confirm_spec(wo, self.spec, customer_by="Pak Bambang - Engineering Manager",
                        customer_date=timezone.localdate(), method="by email")
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_CONFIRMED)
        self.assertEqual(wo.spec_confirmed_by, self.spec)
        with self.assertRaises(services.WorkOrderError):
            ps.save_spec(wo, self.spec, [], [])
        from pypdf import PdfReader
        import io
        from .pdf_project import render_project_pdf
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(render_project_pdf(wo))).pages)
        self.assertIn("SPECIFICATION PER ITEM", text)
        self.assertIn("SS400", text)

    # ---------------------------------------------------------------- revision, delete, cancel
    def test_revision_keeps_ticks_and_goes_to_gm(self):
        wo = self.create()
        self.issue(wo)
        eng = self.dept(wo, "ENG")
        task = eng.items.get(text="FAT & commissioning")
        ps.tick_item(wo, self.andi, task.id)
        ps.mark_stage(wo, self.admin, wo.wo_stages.get(number=1).id)
        new = services.revise(wo, self.creator)
        self.assertEqual(new.revision, 1)
        self.assertEqual(new.status, WorkOrder.STATUS_DRAFT)
        self.assertEqual(new.spec_status, WorkOrder.SPEC_PENDING)
        self.assertEqual(new.departments.get(team__code="ENG").items.get(text="FAT & commissioning").state, WOItem.STATE_DONE)
        self.assertTrue(new.wo_stages.get(number=1).done)
        # ticked on the old one while the revision waits -> carried over at approval
        ps.tick_item(wo, self.andi, eng.items.get(text="As-built drawing & manual").id)
        ps.add_stage(new, self.creator, {"name": "Extra stage"})
        services.submit(new, self.creator)
        services.approve(new, self.gm)
        new.refresh_from_db()
        wo.refresh_from_db()
        self.assertEqual(new.number, f"{wo.number}R1")
        self.assertEqual(wo.status, WorkOrder.STATUS_REVISED)
        self.assertEqual(new.departments.get(team__code="ENG").items.get(text="As-built drawing & manual").state,
                         WOItem.STATE_DONE)

    def test_delete_draft_and_cancel_issued(self):
        wo = self.create()
        self.login(self.creator)
        self.client.post(reverse("work_orders:delete", args=[wo.id]))
        self.assertFalse(WorkOrder.objects.filter(pk=wo.pk).exists())
        wo = self.create()
        self.issue(wo)
        with self.assertRaises(services.WorkOrderError):
            services.delete_draft(wo, self.admin)
        services.set_status(wo, self.gm, WorkOrder.STATUS_CANCELLED)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_CANCELLED)

    # ---------------------------------------------------------------- overdue, pages, access page
    def test_overdue_alerts_once_a_day(self):
        wo = self.create()
        eng = self.dept(wo, "ENG")
        ps.add_item(wo, self.creator, eng.id, kind="TASK", text="Late task", assigned_to_id=self.rudi.id,
                    target_date=timezone.localdate() - timedelta(days=2))
        self.issue(wo)
        EmailLog.objects.all().delete()
        self.assertEqual(ps.overdue_alerts(), 3)          # Rudi, Andi (PIC), creator
        self.assertEqual(set(EmailLog.objects.values_list("recipient_email", flat=True)),
                         {"rudi@example.com", "andi@example.com", "creator@example.com"})
        self.assertEqual(ps.overdue_alerts(), 0)          # not again the same day

    def test_pages_render(self):
        wo = self.create()
        for u in (self.creator, self.admin):
            self.login(u)
            r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
            self.assertContains(r, "Project workflow")
            self.assertContains(r, "Quality & documents checklist")
            self.assertEqual(self.client.get(reverse("work_orders:edit", args=[wo.id])).status_code, 200)
        self.issue(wo)
        for u in (self.andi, self.gm, self.viewer, self.coord):
            self.login(u)
            self.assertEqual(self.client.get(reverse("work_orders:detail", args=[wo.id])).status_code, 200)
            self.assertEqual(self.client.get(reverse("work_orders:list")).status_code, 200)
            self.assertEqual(self.client.get(reverse("work_orders:my_tasks")).status_code, 200)
        self.login(self.other)
        self.assertEqual(self.client.get(reverse("work_orders:detail", args=[wo.id])).status_code, 404)

    def test_access_levels_and_designation(self):
        self.login(self.admin)
        self.client.post(reverse("work_orders:access"), {"user_id": self.other.id, "level": "SPEC_EDITOR"})
        self.assertEqual(WorkOrderAccess.objects.get(user=self.other).level, "SPEC_EDITOR")
        self.client.post(reverse("work_orders:access"), {"user_id": self.other.id, "set_designation": "1",
                                                         "designation": "Site Supervisor"})
        self.other.refresh_from_db()
        self.assertEqual(self.other.designation, "Site Supervisor")
        self.assertContains(self.client.get(reverse("work_orders:access")), "Spec editor")


class StagePeopleAndDragTests(WOBase):
    """Round 2: people on stages, Not started / In progress / Done, drag & drop, Work/Material, enquiry no, copy."""

    def test_people_on_stage_move_it_and_others_cannot(self):
        from .models import WOPerson
        wo = self.create()
        design = wo.wo_stages.get(name="Design & Detailed Drawings")
        heri = WOPerson.objects.get(name="Heri Setiwan")
        self.login(self.creator)
        self.client.post(reverse("work_orders:stage_update", args=[wo.id, design.id]), {
            "name": design.name, "description": design.description, "target_date": "2026-12-10",
            "people": [self.rudi.id], "other_people": [heri.id]})
        self.assertEqual(list(design.people.all()), [self.rudi])
        self.assertIn("Heri Setiwan", design.people_names)
        self.assertIn(self.rudi, wo.assignees.all())             # stage people see the work order
        with self.captureOnCommitCallbacks(execute=True):
            self.issue(wo)
        body = EmailLog.objects.filter(recipient_email="rudi@example.com", subject__contains=wo.number).first().body
        self.assertIn("was approved and issued", body)
        self.assertNotIn("Your stages", body)
        design.refresh_from_db()
        # Andi is ENG PIC but not on this stage -> can't move it; Rudi can
        with self.assertRaises(services.WorkOrderError):
            ps.start_stage(wo, self.andi, design.id)
        ps.start_stage(wo, self.rudi, design.id)
        design.refresh_from_db()
        self.assertEqual(design.status, "IN_PROGRESS")
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_PROGRESS)
        ps.mark_stage(wo, self.rudi, design.id)
        design.refresh_from_db()
        self.assertEqual((design.status, design.done), ("DONE", True))
        ps.reopen_stage(wo, self.admin, design.id)
        design.refresh_from_db()
        self.assertEqual(design.status, "IN_PROGRESS")          # was started before
        # stage without people: falls back to the stage's departments
        proc = wo.wo_stages.get(name="Material Procurement")
        ps.start_stage(wo, self.sari, proc.id)
        self.login(self.rudi)
        self.assertContains(self.client.get(reverse("work_orders:my_tasks")), "Design &amp; Detailed Drawings")

    def test_drag_reorder_stages_and_items_draft_only(self):
        import json
        wo = self.create()
        ids = list(wo.wo_stages.values_list("id", flat=True))
        new_order = [ids[-1]] + ids[:-1]                        # last stage to the top
        self.login(self.creator)
        r = self.client.post(reverse("work_orders:stage_reorder", args=[wo.id]), json.dumps({"ids": new_order}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(wo.wo_stages.first().name, "Testing Work")
        self.assertEqual(wo.wo_stages.first().number, 1)
        eng = self.dept(wo, "ENG")
        checks = [i.id for i in eng.checks()]
        r = self.client.post(reverse("work_orders:item_reorder", args=[wo.id, eng.id]),
                             json.dumps({"ids": checks[::-1]}), content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual([i.id for i in self.dept(wo, "ENG").checks()], checks[::-1])
        self.issue(wo)
        r = self.client.post(reverse("work_orders:stage_reorder", args=[wo.id]), json.dumps({"ids": ids}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)                    # after approval = revision

    def test_work_material_enquiry_and_pdf(self):
        self.login(self.creator)
        self.client.post(reverse("work_orders:create"), {
            "pid": "1932", "wo_type": "PROJECT", "customer_name": "PT. CHEIL JEDANG INDONESIA",
            "enquiry_no": "ENQ/2026/11/2700", "quotation_no": "FFI_26000280",
            "delivery_address": "Jombang plant, gate 2", "delivery_method": "by Truck",
            "line_type": ["MATERIAL", "WORK"], "line_desc": ["Support frame", "Installation at site"],
            "line_qty": ["1", "1"], "line_unit": ["lot", "lot"], "line_row": ["", ""]})
        wo = WorkOrder.objects.latest("id")
        self.assertEqual(wo.enquiry_no, "ENQ/2026/11/2700")
        self.assertEqual([l.line_type for l in wo.lines.all()], ["MATERIAL", "WORK"])
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "Delivery to")
        self.assertContains(r, "WORK</span>")
        import io
        from pypdf import PdfReader
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(
            self.client.get(reverse("work_orders:pdf", args=[wo.id])).content)).pages)
        for t in ("ENQ/2026/11/2700", "FFI_26000280", "DELIVERY TO", "Jombang plant, gate 2", "WORK", "MATERIAL"):
            self.assertIn(t, text)
        # create page pre-fills enquiry / quotation from LIST PID
        r = self.client.get(reverse("work_orders:create") + "?pid=1932")
        self.assertEqual(r.context["p"]["enquiry_no"], "ENQ/2026/11/2700")
        self.assertEqual(r.context["p"]["quotation_no"], "FFI_26000280")

    def test_copy_from_previous_work_order(self):
        src = self.create()
        st = src.wo_stages.get(name="Packing")
        st.people.set([self.sari])
        ps.delete_stage(src, self.creator, src.wo_stages.get(name="Testing Work").id)
        ps.add_item(src, self.creator, self.dept(src, "ENG").id, kind="CHECK", text="Hydro test")
        self.ready(src)
        self.login(self.creator)
        self.client.post(reverse("work_orders:create"), {
            "pid": "1932", "wo_type": "PROJECT", "copy_from": src.id, "customer_name": "X",
            "line_desc": ["A"], "line_qty": ["1"], "line_unit": ["lot"], "line_row": [""], "line_type": ["MATERIAL"]})
        new = WorkOrder.objects.latest("id")
        self.assertNotEqual(new.id, src.id)
        self.assertEqual(new.wo_stages.count(), 14)
        self.assertEqual(list(new.wo_stages.get(name="Packing").people.all()), [self.sari])
        self.assertTrue(self.dept(new, "ENG").items.filter(text="Hydro test").exists())
        self.assertEqual(self.dept(new, "ENG").pic, self.andi)
        self.assertTrue(new.events.filter(message__contains="copied from").exists())

    def test_people_without_login_list(self):
        from .models import WOPerson
        self.assertEqual(set(WOPerson.objects.values_list("name", flat=True)),
                         {"Lia Afrianti", "Heri Setiwan", "Asep Sugianto", "Dikka Agustian", "David"})
        self.assertEqual(WOPerson.objects.get(name="Lia Afrianti").email, "sales@flowforceengineering.com")
        self.login(self.admin)
        self.client.post(reverse("work_orders:access"), {"person_action": "save", "name": "Budi", "designation": "Welder"})
        self.assertTrue(WOPerson.objects.filter(name="Budi", designation="Welder").exists())
        p = WOPerson.objects.get(name="Asep Sugianto")
        self.client.post(reverse("work_orders:access"), {"person_action": "delete", "person_id": p.id, "name": p.name})
        p.refresh_from_db()
        self.assertFalse(p.is_active)
        r = self.client.get(reverse("work_orders:access"))
        self.assertContains(r, "More names for work order stages")
        self.assertNotContains(r, "login")
        # Lia gets her stage list by mail when the work order is issued
        wo = self.create()
        wo.wo_stages.get(name="Sales Order / Customer PO").other_people.set([WOPerson.objects.get(name="Lia Afrianti")])
        with self.captureOnCommitCallbacks(execute=True):
            self.issue(wo)
        self.assertTrue(EmailLog.objects.filter(recipient_email="sales@flowforceengineering.com",
                                                subject__contains=wo.number).exists())   # same mail + PDF


class DocumentsAndStandardStagesTests(WOBase):
    def test_add_many_documents_and_confirmation_file(self):
        wo = self.create()
        self.login(self.creator)
        for n in range(3):
            self.client.post(reverse("work_orders:doc_add", args=[wo.id]), {"document": f"Doc {n}", "reference": f"R{n}"})
        self.assertEqual(wo.ref_docs.count(), 3)
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "Customer confirmation &amp; documents")
        self.assertNotContains(r, "Reference documents")
        self.issue(wo)
        ps.save_spec(wo, self.spec, [{"parameter": "Material", "requirement": "MS", "final": "SS400"}], None)
        self.assertEqual(wo.ref_docs.count(), 3)                 # saving the spec keeps the documents
        self.login(self.spec)
        self.client.post(reverse("work_orders:spec_confirm", args=[wo.id]), {
            "customer_by": "Pak Bambang - Engineering Manager", "customer_date": "2026-12-01", "method": "by email",
            "file": SimpleUploadedFile("confirm.pdf", b"%PDF-1.4", content_type="application/pdf")})
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_CONFIRMED)
        conf = wo.ref_docs.get(document="Customer confirmation")
        self.assertTrue(conf.attachment)
        # documents can still be added after confirmation; removing needs admin / the uploader
        ps.add_ref_doc(wo, self.spec, document="Signed drawing")
        with self.assertRaises(services.WorkOrderError):
            ps.delete_ref_doc(wo, self.andi, conf.id)
        ps.delete_ref_doc(wo, self.admin, conf.id)
        self.assertFalse(wo.ref_docs.filter(document="Customer confirmation").exists())
        import io
        from pypdf import PdfReader
        from .pdf_project import render_project_pdf
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(render_project_pdf(wo))).pages)
        self.assertNotIn("CUSTOMER CONFIRMATION", text)              # not printed any more (kept in the workspace)

    def test_add_missing_standard_stages_keeps_existing(self):
        wo = self.create()
        for st in wo.wo_stages.exclude(name__in=["Sales Order / Customer PO", "Packing", "Project Closure & Warranty"]):
            ps.delete_stage(wo, self.creator, st.id)
        ps.update_stage(wo, self.creator, wo.wo_stages.get(name="Packing").id,
                        {"name": "Packing and Delivery", "people": [self.sari.id]})
        self.assertEqual(wo.wo_stages.count(), 3)
        self.login(self.creator)
        self.client.post(reverse("work_orders:stages_standard", args=[wo.id]))
        names = list(wo.wo_stages.values_list("name", flat=True))
        self.assertEqual(len(names), 3 + 13)                       # 15 standard, "Packing" renamed -> it comes back
        self.assertEqual(names[0], "Sales Order / Customer PO")
        self.assertLess(names.index("Packing and Delivery"), names.index("Delivery to Customer"))
        self.assertEqual(list(wo.wo_stages.get(name="Packing and Delivery").people.all()), [self.sari])
        self.assertEqual([s.number for s in wo.wo_stages.all()], list(range(1, 17)))
        self.client.post(reverse("work_orders:stages_standard", args=[wo.id]))
        self.assertEqual(wo.wo_stages.count(), 16)                 # nothing new the second time

    def test_one_sorted_people_list_with_david(self):
        names = [p["name"] for p in ps.pick_people()]
        self.assertIn("David", names)
        self.assertIn("Lia Afrianti", names)
        self.assertIn("Andi", names)
        self.assertEqual(names, sorted(names, key=str.upper))
        wo = self.create()
        self.login(self.creator)
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertNotContains(r, "no login")


class Round3Tests(WOBase):
    """PIC from the team, start/end dates, spec per item, simple confirmation, Workshop / Production."""

    def test_pic_from_team_including_extra_names(self):
        from .models import WOPerson
        wo = self.create()
        ws = self.dept(wo, "WS")
        self.assertEqual(ps.dept_label(ws.team), "Workshop / Production")
        heri = WOPerson.objects.get(name="Heri Setiwan")
        self.login(self.creator)
        self.client.post(reverse("work_orders:dept_update", args=[wo.id, ws.id]), {
            "people": [self.rudi.id], "other_people": [heri.id], "pic": f"p{heri.id}",
            "start_date": "2026-12-02", "target_date": "2026-12-20"})
        ws.refresh_from_db()
        self.assertEqual(ws.pic_person, heri)
        self.assertIsNone(ws.pic)
        self.assertTrue(ws.has_pic)
        self.assertEqual(ws.team_names(), ["Rudi"])
        self.assertEqual((str(ws.start_date), str(ws.target_date)), ("2026-12-02", "2026-12-20"))
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "PIC (from the team)")
        with self.assertRaisesMessage(services.WorkOrderError, "start date is after"):
            ps.update_department(wo, self.creator, ws.id, pic_id="", member_ids=[], target_date=ws.start_date,
                                 start_date=ws.target_date)

    def test_stage_start_defaults_to_previous_end(self):
        from datetime import date
        wo = self.create()
        s1, s2, s3 = list(wo.wo_stages.all()[:3])
        ps.update_stage(wo, self.creator, s1.id, {"name": s1.name, "target_date": date(2026, 12, 5)})
        ps.update_stage(wo, self.creator, s2.id, {"name": s2.name, "start_date": date(2026, 12, 5),
                                                  "target_date": date(2026, 12, 10)})
        s2.refresh_from_db()
        self.assertIsNone(s2.start_date)                        # same as previous end -> stays linked
        ps.update_stage(wo, self.creator, s3.id, {"name": s3.name, "start_date": date(2026, 12, 12),
                                                  "target_date": date(2026, 12, 20)})
        st = ps.stage_dates(list(wo.wo_stages.all()))
        self.assertEqual(st[1].eff_start, date(2026, 12, 5))
        self.assertTrue(st[1].start_linked)
        self.assertEqual(st[2].eff_start, date(2026, 12, 12))   # changed by hand
        ps.update_stage(wo, self.creator, s1.id, {"name": s1.name, "target_date": date(2026, 12, 7)})
        self.assertEqual(ps.stage_dates(list(wo.wo_stages.all()))[1].eff_start, date(2026, 12, 7))   # follows

    def test_spec_per_item_moves_between_items_and_survives_scope_edit(self):
        wo = self.create()
        l1, l2 = list(wo.lines.all())
        self.login(self.creator)
        self.client.post(reverse("work_orders:spec_save", args=[wo.id]), {
            "spec_parameter": ["Material", "Size", "Standards"], "spec_requirement": ["MS", "6 m", "JIS"],
            "spec_final": ["SS400", "2 x 3 m", "JIS"], "spec_reason": ["", "transport", ""],
            "spec_line": [str(l2.id), str(l1.id), ""]})
        groups = {g["key"]: [r.parameter for r in g["rows"]] for g in ps.spec_groups(wo)}
        self.assertEqual(groups, {str(l1.id): ["Size"], str(l2.id): ["Material"], "": ["Standards"]})
        # editing the scope keeps the line ids, so the spec stays with its item
        self.client.post(reverse("work_orders:edit", args=[wo.id]), {
            "wo_type": "PROJECT", "customer_name": "X", "line_id": [str(l1.id), str(l2.id), ""],
            "line_desc": ["Support frame (changed)", "Installation", "Painting"], "line_qty": ["1", "1", "1"],
            "line_unit": ["lot", "lot", "lot"], "line_row": ["", "", ""], "line_type": ["MATERIAL", "WORK", "WORK"]})
        self.assertEqual(set(wo.lines.values_list("id", flat=True)) >= {l1.id, l2.id}, True)
        self.assertEqual(wo.spec_rows.get(parameter="Size").line_id, l1.id)
        # removing an item moves its spec to General
        self.client.post(reverse("work_orders:edit", args=[wo.id]), {
            "wo_type": "PROJECT", "customer_name": "X", "line_id": [str(l2.id)], "line_desc": ["Installation"],
            "line_qty": ["1"], "line_unit": ["lot"], "line_row": [""], "line_type": ["WORK"]})
        self.assertIsNone(wo.spec_rows.get(parameter="Size").line_id)
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "Item 1: Installation")
        self.assertNotContains(r, "Customer contact")

    def test_simple_confirmation_optional_fields(self):
        wo = self.create()
        self.issue(wo)
        self.login(self.spec)
        # the page sends the specification as typed (unsaved) together with the confirmation
        self.client.post(reverse("work_orders:spec_confirm", args=[wo.id]), {
            "spec_line": [""], "spec_parameter": ["Material"], "spec_requirement": ["MS"], "spec_final": ["SS400"],
            "spec_reason": [""]})
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_CONFIRMED)
        self.assertEqual(wo.spec_customer_date, timezone.localdate())
        self.assertEqual(wo.spec_rows.get(parameter="Material").final, "SS400")   # saved, not lost

    def test_empty_specification_cannot_be_confirmed(self):
        wo = self.create()
        self.issue(wo)
        self.login(self.spec)
        r = self.client.post(reverse("work_orders:spec_confirm", args=[wo.id]), {}, follow=True)
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_PENDING)
        self.assertContains(r, "The specification (page 2) is empty")

    def test_undo_confirmation_makes_spec_editable_again(self):
        wo = self.create()
        self.issue(wo)
        ps.save_spec(wo, self.spec, [{"parameter": "Material", "requirement": "MS", "final": ""}], None)
        ps.confirm_spec(wo, self.spec, customer_by="", customer_date=None, method="")
        wo.refresh_from_db()
        self.assertFalse(ps.can_edit_spec(self.spec, wo))
        self.assertFalse(ps.can_undo_spec(self.andi, wo))                  # a Worker can't undo
        self.login(self.andi)
        self.client.post(reverse("work_orders:spec_undo", args=[wo.id]))
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_CONFIRMED)
        self.login(self.spec)
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "Undo confirmation")
        self.client.post(reverse("work_orders:spec_undo", args=[wo.id]))
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_PENDING)
        self.assertIsNone(wo.spec_confirmed_by)
        self.assertTrue(ps.can_edit_spec(self.spec, wo))
        ps.save_spec(wo, self.spec, [{"parameter": "Material", "requirement": "MS", "final": "SS400"}], None)
        ps.confirm_spec(wo, self.spec, customer_by="Pak Bambang", customer_date=None, method="")
        wo.refresh_from_db()
        self.assertEqual(wo.spec_status, WorkOrder.SPEC_CONFIRMED)
        self.assertTrue(wo.events.filter(message__contains="confirmation undone").exists())


class EditWhileWaitingTests(WOBase):
    def test_creator_admin_and_gm_can_edit_while_waiting_for_approval(self):
        wo = self.create()
        self.ready(wo)
        services.submit(wo, self.creator)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_REVIEW)
        for u in (self.creator, self.admin, self.gm):
            self.assertTrue(ps.can_edit(u, wo))
        self.assertFalse(ps.can_edit(self.andi, wo))
        ps.add_stage(wo, self.creator, {"name": "Extra check"})
        self.login(self.gm)
        self.client.post(reverse("work_orders:stage_update", args=[wo.id, wo.wo_stages.get(name="Extra check").id]),
                         {"delete": "1"})
        self.assertFalse(wo.wo_stages.filter(name="Extra check").exists())
        r = self.client.get(reverse("work_orders:detail", args=[wo.id]))
        self.assertContains(r, "Waiting for approval - you can still correct anything")
        self.assertNotContains(r, "Send to GM")
        self.assertEqual(self.client.get(reverse("work_orders:edit", args=[wo.id])).status_code, 200)
        wo.refresh_from_db()
        self.assertEqual(wo.status, WorkOrder.STATUS_IN_REVIEW)        # still waiting
        services.approve(wo, self.gm)
        wo.refresh_from_db()
        self.assertFalse(ps.can_edit(self.creator, wo))                 # after approval: revision only


class IssueMailRecipientsTests(WOBase):
    @override_settings(WORK_ORDER_COPY_EMAILS=["esthie.engela@flow-force.com"])
    def test_awan_informs_people_without_email_and_esthie_gets_a_copy(self):
        from django.core import mail
        from .models import WOPerson
        awan = EmployeeUser.objects.create_user(email="warehouse@flow-force.com", password="x", role="EMPLOYEE",
                                                full_name="AWAN", status="APPROVED")
        heri, david = WOPerson.objects.get(name="Heri Setiwan"), WOPerson.objects.get(name="David")
        heri.responsible = awan; heri.save()
        self.login(self.admin)
        self.client.post(reverse("work_orders:access"), {"person_action": "save", "person_id": david.id, "name": "David",
                                                         "responsible": awan.id})
        david.refresh_from_db()
        self.assertEqual(david.responsible, awan)
        wo = self.create()
        wo.wo_stages.get(name="Manufacturing").other_people.set([heri])
        wo.wo_stages.get(name="Packing").other_people.set([david])
        self.ready(wo)
        services.submit(wo, self.creator)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            services.approve(wo, self.gm)
        to = {m.to[0]: m for m in mail.outbox}
        self.assertIn("warehouse@flow-force.com", to)            # not on the WO himself, still gets it
        body = to["warehouse@flow-force.com"].alternatives[0][0]
        self.assertIn("Please inform <b>David, Heri Setiwan</b> about this work order", body)
        self.assertNotIn("Stage", body)                          # no stage lists in the mail
        self.assertTrue(any(a[0].endswith(".pdf") for a in to["warehouse@flow-force.com"].attachments))
        self.assertIn("esthie.engela@flow-force.com", to)
        self.assertIn("was approved and issued", to["esthie.engela@flow-force.com"].alternatives[0][0])
        self.assertTrue(any(a[0].endswith(".pdf") for a in to["esthie.engela@flow-force.com"].attachments))


class FfeWorkOrderTests(WOBase):
    def _ffe_pid(self):
        from tables.models import CellValue, Column, Row, Table
        t = Table.objects.get(name="LIST PID - PT FLOW FORCE ENGINEERING INDONESIA")
        have = {c.name for c in t.columns.all()}
        for i, n in enumerate(["PO", "DESCRIPTION", "PROJECT/SUPPLY", "DELIVERY_ADDRESS", "COMPANY_NAME", "QTY",
                               "UNIT_MEASUREMENT", "PID", "S_NO"]):
            if n not in have:
                Column.objects.create(table=t, name=n, data_type="TEXT", position=60 + i)
        cols = {c.name: c for c in t.columns.all()}
        r = Row.objects.create(table=t, created_by=self.admin)
        for k, v in {"S_NO": 76, "PID": "076", "PO": "PO-FFE-9", "COMPANY_NAME": "PT. Etika Dairies Indonesia",
                     "DESCRIPTION": "SS304 plunger coupling", "QTY": "2", "UNIT_MEASUREMENT": "pcs",
                     "PROJECT/SUPPLY": "SUPPLY", "DELIVERY_ADDRESS": "Etika plant"}.items():
            CellValue.objects.create(row=r, column=cols[k], value=v, updated_by=self.admin)

    def test_ffe_pid_loads_and_gets_ffe_number_and_header(self):
        self._ffe_pid()
        self.login(self.creator)
        r = self.client.get(reverse("work_orders:create") + "?company=FFE")
        self.assertContains(r, "PT Flow Force Engineering Indonesia")
        self.assertContains(r, 'value="076"')
        r = self.client.get(reverse("work_orders:create") + "?company=FFE&pid=076")
        self.assertContains(r, "PT. Etika Dairies Indonesia")
        self.assertContains(r, "SS304 plunger coupling")
        r = self.client.post(reverse("work_orders:create"), {
            "company": "FFE", "pid": "076", "wo_type": "SUPPLY", "customer_name": "PT. Etika Dairies Indonesia",
            "line_desc": ["SS304 plunger coupling"], "line_qty": ["2"], "line_unit": ["pcs"], "line_row": [""]})
        wo = WorkOrder.objects.latest("id")
        self.assertEqual(wo.company, "FFE")
        self.assertEqual(wo.pid_label, "FFE PID 076")
        self.assertTrue(wo.pid_table.name.endswith("ENGINEERING INDONESIA"))
        self.issue(wo)
        self.assertEqual(wo.number, "WO-FFE-26-076")
        from pypdf import PdfReader
        import io
        from .pdf_project import render_project_pdf
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(render_project_pdf(wo))).pages)
        self.assertIn("PT. Flow Force Engineering", text)
        # FFI stays as before
        self.assertEqual(self.create().company, "FFI")

    def test_ffe_table_found_after_rename(self):
        from tables.models import Table
        from . import pid as pid_svc
        self._ffe_pid()
        Table.objects.filter(name="LIST PID - PT FLOW FORCE ENGINEERING INDONESIA").update(name="LIST PID - PT FLOW FORCE ENGINEERING")
        Table.objects.create(name="LIST PID - FLOW FORCE ENGINEERING PTE LTD SINGAPORE", job_type="LIST_PID", created_by=self.admin)
        self.assertEqual(pid_svc.pid_table("FFE").name, "LIST PID - PT FLOW FORCE ENGINEERING")
        self.assertEqual(pid_svc.pid_table("FFI").name, "LIST PID - PT FLOW FORCE INDONESIA")
        self.assertIsNotNone(pid_svc.load_pid("076", "FFE"))


class DraftVisibilityAndWatermarkTests(WOBase):
    def test_draft_and_pending_only_for_admin_gm_creator_with_watermark(self):
        from .services import can_see, visible_qs
        wo = self.create()
        self.assertEqual(wo.watermark, "DRAFT")
        for u in (self.spec, self.viewer):                     # Spec editor / viewer: not while draft
            self.assertFalse(can_see(u, wo))
            self.assertNotIn(wo, visible_qs(u))
        self.assertTrue(can_see(self.creator, wo))
        self.login(self.creator)
        self.assertContains(self.client.get(reverse("work_orders:detail", args=[wo.id])), "wo-watermark")
        r = self.client.get(reverse("work_orders:pdf", args=[wo.id]))
        from pypdf import PdfReader
        import io
        self.assertIn("DRAFT", "".join(p.extract_text() for p in PdfReader(io.BytesIO(r.content)).pages))
        self.login(self.spec)
        self.assertNotEqual(self.client.get(reverse("work_orders:detail", args=[wo.id])).status_code, 200)
        self.issue(wo)
        wo.refresh_from_db()
        self.assertEqual(wo.watermark, "")
        self.assertTrue(can_see(self.spec, wo))
