"""Single (landscape) work order: one work order per PID for all departments.

Draft: the creator adds / removes stages, departments, tasks, checklist points and the specification.
Issued: each employee ticks his items in the workspace (checklist points need a document number, certificates
also the file); the team marks its stage done; when everything is ticked the work order is "Completed -
waiting for GM" and the GM closes it.
"""
import logging
import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from . import project_defaults as D
from . import services as base
from .models import (Attachment, RefDoc, SpecRow, Team, WODepartment, WOItem, WOPerson, WorkOrder, WorkOrderLine,
                     WOStage)

logger = logging.getLogger(__name__)
User = get_user_model()
WorkOrderError = base.WorkOrderError

DEPT_LABELS = {"ENG": "Engineering", "PRC": "Procurement", "WS": "Workshop / Production", "WH": "Warehouse / Logistics",
               "SITE": "Site", "ADM": "Admin"}
LIVE = WorkOrder.ACTIVE  # issued / in progress


def dept_label(team):
    return DEPT_LABELS.get(team.code, team.name)


def person(u):
    """Name - designation (as printed on the work order)."""
    if not u:
        return ""
    name = u.full_name or u.email
    return f"{name} - {u.designation}" if getattr(u, "designation", "") else name


def _user(uid):
    if not str(uid or "").isdigit():
        return None
    return User.objects.filter(pk=int(uid), is_active=True).first()


def _txt(v, n=255):
    return (v or "").strip()[:n]


# ================================================================== create

@transaction.atomic
def create(user, *, wo_type, pid, is_internal, reference, data, lines, pid_head=None, copy_from=None, company="FFI"):
    if not base.can_create(user):
        raise WorkOrderError("You don't have permission to create work orders.")
    if wo_type not in D.TYPE_NAMES:
        raise WorkOrderError("Pick Project, Supply or Service.")
    wo = WorkOrder(layout=WorkOrder.LAYOUT_PROJECT, wo_type=wo_type, created_by=user, is_internal=is_internal,
                   pid="INT" if is_internal else _txt(pid, 40), reference=_txt(reference),
                   company=company if company in ("FFI", "FFE") else "FFI")
    if is_internal and not wo.reference:
        raise WorkOrderError("Type the internal reference (what / where the work order is for).")
    if not is_internal and not wo.pid:
        raise WorkOrderError("Pick the PID.")
    if pid_head:
        wo.pid_table_id = pid_head.get("table_id")
        wo.pid_row_ids = pid_head.get("row_ids") or []
    _apply_header(wo, data)
    wo.save()
    _set_lines(wo, lines)
    if copy_from:
        _copy_structure(copy_from, wo)
        base.event(wo, "created", f"Draft created ({D.TYPE_NAMES[wo_type]}) - stages, people, tasks and checklist "
                                  f"copied from {copy_from.display_number}", user)
        sync_assignees(wo)
        return wo
    for i, (num, name, desc, teams, _types) in enumerate(D.stages_for(wo_type)):
        WOStage.objects.create(work_order=wo, position=i, number=num, name=name, description=desc, teams=teams)
    teams = {t.code: t for t in Team.objects.filter(is_active=True)}
    for pos, code in enumerate(D.DEPTS_FOR_TYPE[wo_type]):
        if code in teams:
            _new_department(wo, teams[code], pos, wo_type)
    default_spec_rows(wo)
    base.event(wo, "created", f"Draft created ({D.TYPE_NAMES[wo_type]})", user)
    return wo


def copy_sources():
    """Single work orders that can be copied from (newest first)."""
    return (WorkOrder.objects.filter(layout=WorkOrder.LAYOUT_PROJECT).exclude(status=WorkOrder.STATUS_CANCELLED)
            .order_by("-created_at"))


def _copy_structure(src, wo):
    """Stages (with people), departments (PIC, members), tasks and checklist, spec parameters - all open, no dates."""
    for st in src.wo_stages.all():
        n = WOStage.objects.create(work_order=wo, position=st.position, number=st.number, name=st.name,
                                   description=st.description, teams=list(st.teams or []))
        n.people.set(st.people.all())
        n.other_people.set(st.other_people.all())
    for d in src.departments.prefetch_related("members", "items"):
        nd = WODepartment.objects.create(work_order=wo, team=d.team, position=d.position, pic=d.pic,
                                         pic_person=d.pic_person)
        nd.members.set(d.members.all())
        nd.other_members.set(d.other_members.all())
        for it in d.items.all():
            WOItem.objects.create(department=nd, kind=it.kind, position=it.position, text=it.text,
                                  assigned_to=it.assigned_to, file_required=it.file_required)
    default_spec_rows(wo)       # items differ from job to job - each item starts with the standard parameters


def default_spec_rows(wo):
    """Each scope item gets its own specification block; General holds what applies to all items."""
    pos = 0
    for line in wo.lines.all():
        for p in D.SPEC_ITEM_PARAMETERS:
            SpecRow.objects.create(work_order=wo, line=line, position=pos, parameter=p)
            pos += 1
    for p in D.SPEC_GENERAL_PARAMETERS:
        SpecRow.objects.create(work_order=wo, line=None, position=pos, parameter=p)
        pos += 1


def _new_department(wo, team, pos, wo_type=None):
    d = WODepartment.objects.create(work_order=wo, team=team, position=pos)
    for i, text in enumerate(D.tasks_for(team.code, wo_type or wo.wo_type)):
        WOItem.objects.create(department=d, kind=WOItem.KIND_TASK, position=i, text=text)
    for i, (text, file_req) in enumerate(D.checks_for(team.code, wo_type or wo.wo_type)):
        WOItem.objects.create(department=d, kind=WOItem.KIND_CHECK, position=i, text=text, file_required=file_req)
    return d


HEADER_TEXT = ("customer_name", "customer_contact", "enquiry_no", "invoice_address", "delivery_address", "customer_po", "quotation_no",
               "sales_order_no", "delivery_method", "title", "instructions", "notes")


def _apply_header(wo, data):
    for f in HEADER_TEXT:
        if f in data:
            setattr(wo, f, (data.get(f) or "").strip())
    for f in ("order_date", "required_by"):
        if f in data:
            setattr(wo, f, data.get(f) or None)
    if "project_manager" in data:
        wo.project_manager = _user(data.get("project_manager"))
    if data.get("wo_type") in D.TYPE_NAMES:
        wo.wo_type = data["wo_type"]


def _set_lines(wo, lines):
    """Update the scope lines in place (ids kept, so each item's specification stays with it)."""
    existing = {l.id: l for l in wo.lines.all()}
    keep = set()
    for i, ln in enumerate(lines or []):
        desc = (ln.get("description") or "").strip()
        if not desc:
            continue
        lid = ln.get("line_id")
        obj = existing.get(int(lid)) if str(lid or "").isdigit() and int(lid) in existing else WorkOrderLine(work_order=wo)
        obj.position, obj.description, obj.qty = i, desc, ln.get("qty")
        obj.unit = (ln.get("unit") or "").strip()[:30]
        obj.source_row_id = ln.get("row_id") if ln.get("row_id") is not None else obj.source_row_id
        obj.rate = obj.discount = None
        obj.line_type = WorkOrderLine.TYPE_WORK if ln.get("line_type") == WorkOrderLine.TYPE_WORK else WorkOrderLine.TYPE_MATERIAL
        obj.save()
        keep.add(obj.id)
    for lid, obj in existing.items():
        if lid not in keep:
            obj.spec_rows.all().update(line=None)      # its specification moves to General, nothing is lost
            obj.delete()


# ================================================================== draft editing

def can_edit(user, wo):
    """Draft / sent back, and also while waiting for GM approval (creator, admins and the GM)."""
    if not wo.is_project:
        return False
    if wo.status == WorkOrder.STATUS_IN_REVIEW:
        return base.is_admin(user) or base.can_approve(user) or (base.can_create(user) and wo.created_by_id == user.id)
    return base.can_edit(user, wo)


def _need_edit(user, wo):
    if not can_edit(user, wo):
        raise WorkOrderError("This can be changed only before approval (draft or waiting for approval). "
                             "After approval, use Revise (it goes to the GM again).")


def sync_assignees(wo):
    """Everyone named on the work order (PICs, members, item assignees) sees it and gets the issue mail."""
    ids = set()
    for d in wo.departments.prefetch_related("members", "items"):
        if d.pic_id:
            ids.add(d.pic_id)
        ids.update(m.id for m in d.members.all())
        ids.update(i.assigned_to_id for i in d.items.all() if i.assigned_to_id)
    for st in wo.wo_stages.prefetch_related("people"):
        ids.update(u.id for u in st.people.all())
    wo.assignees.set(User.objects.filter(pk__in=ids))


@transaction.atomic
def update_header(wo, user, data, lines):
    wo.refresh_from_db()
    _need_edit(user, wo)
    if wo.is_internal:
        wo.reference = _txt(data.get("reference")) or wo.reference
    _apply_header(wo, data)
    wo.save()
    _set_lines(wo, lines)
    base.event(wo, "edited", "Work order details edited", user)


def _stage_data(st, data):
    st.name = _txt(data.get("name")) or st.name
    st.description = _txt(data.get("description"))
    if "teams" in data:
        st.teams = [c for c in (data.get("teams") or []) if c]
    st.target_date = data.get("target_date") or None
    if "start_date" in data:
        prev = (WOStage.objects.filter(work_order_id=st.work_order_id, position__lt=st.position)
                .exclude(pk=st.pk).order_by("-position", "-id").first()) if st.work_order_id else None
        start = data.get("start_date") or None
        # same as the previous stage's end -> keep it linked (follows when that end date moves)
        st.start_date = None if (prev and start == prev.target_date) else start
    s_eff = st.start_date
    if s_eff and st.target_date and s_eff > st.target_date:
        raise WorkOrderError("The start date is after the end date.")


def stage_dates(stages):
    """Effective start of each stage: its own start date, or else the previous stage's end date."""
    prev_end = None
    for st in stages:
        st.eff_start = st.start_date or prev_end
        st.start_linked = not st.start_date and bool(prev_end)
        prev_end = st.target_date or prev_end
    return stages


def _stage_people(st, data):
    """people: workspace user ids; other_people: WOPerson ids (no login)."""
    if "people" in data:
        st.people.set(User.objects.filter(pk__in=[int(i) for i in data.get("people") or [] if str(i).isdigit()],
                                          is_active=True))
    if "other_people" in data:
        st.other_people.set(WOPerson.objects.filter(pk__in=[int(i) for i in data.get("other_people") or []
                                                            if str(i).isdigit()]))


def _renumber(wo):
    for i, st in enumerate(wo.wo_stages.order_by("position", "number", "id")):
        if st.position != i or st.number != i + 1:
            WOStage.objects.filter(pk=st.pk).update(position=i, number=i + 1)


@transaction.atomic
def reorder_stages(wo, user, ids):
    """Drag & drop: ids in the new order."""
    wo.refresh_from_db()
    _need_edit(user, wo)
    pos = {int(i): n for n, i in enumerate(ids) if str(i).isdigit()}
    for st in wo.wo_stages.all():
        if st.id in pos:
            WOStage.objects.filter(pk=st.pk).update(position=pos[st.id])
    _renumber(wo)


@transaction.atomic
def reorder_items(wo, user, dept_id, ids):
    """Drag & drop of tasks or checklist points inside one department."""
    wo.refresh_from_db()
    _need_edit(user, wo)
    d = wo.departments.get(pk=dept_id)
    pos = {int(i): n for n, i in enumerate(ids) if str(i).isdigit()}
    for it in d.items.all():
        if it.id in pos:
            WOItem.objects.filter(pk=it.pk).update(position=pos[it.id])


@transaction.atomic
def add_stage(wo, user, data):
    wo.refresh_from_db()
    _need_edit(user, wo)
    if not _txt(data.get("name")):
        raise WorkOrderError("Type the stage name.")
    last = wo.wo_stages.order_by("-position").first()
    st = WOStage(work_order=wo, position=(last.position + 1) if last else 0,
                 number=(max([s.number for s in wo.wo_stages.all()] or [0]) + 1))
    _stage_data(st, data)
    st.save()
    _stage_people(st, data)
    _renumber(wo)
    sync_assignees(wo)
    base.event(wo, "stage", f"Stage added: {st.name}", user)
    return st


@transaction.atomic
def update_stage(wo, user, stage_id, data):
    wo.refresh_from_db()
    _need_edit(user, wo)
    st = wo.wo_stages.get(pk=stage_id)
    _stage_data(st, data)
    st.save()
    _stage_people(st, data)
    sync_assignees(wo)
    return st


@transaction.atomic
def delete_stage(wo, user, stage_id):
    wo.refresh_from_db()
    _need_edit(user, wo)
    st = wo.wo_stages.get(pk=stage_id)
    base.event(wo, "stage", f"Stage removed: {st.name}", user)
    st.delete()
    _renumber(wo)
    sync_assignees(wo)


@transaction.atomic
def add_department(wo, user, team_id):
    wo.refresh_from_db()
    _need_edit(user, wo)
    team = Team.objects.filter(pk=team_id, is_active=True).first() if str(team_id or "").isdigit() else None
    if not team:
        raise WorkOrderError("Pick the department.")
    if wo.departments.filter(team=team).exists():
        raise WorkOrderError(f"{dept_label(team)} is already on this work order.")
    last = wo.departments.order_by("-position").first()
    d = _new_department(wo, team, (last.position + 1) if last else 0)
    base.event(wo, "department", f"Department added: {dept_label(team)}", user)
    return d


@transaction.atomic
def update_department(wo, user, dept_id, *, pic_id, member_ids, target_date, other_member_ids=(), start_date=None):
    """Team = workspace users (member_ids) + extra names (other_member_ids). The PIC is picked from that team:
    pic_id is 'u<user id>', 'p<person id>' (or a plain user id)."""
    wo.refresh_from_db()
    _need_edit(user, wo)
    d = wo.departments.get(pk=dept_id)
    users = list(User.objects.filter(pk__in=[int(i) for i in member_ids if str(i).isdigit()], is_active=True))
    others = list(WOPerson.objects.filter(pk__in=[int(i) for i in other_member_ids if str(i).isdigit()]))
    key = str(pic_id or "")
    d.pic, d.pic_person = None, None
    if key.startswith("p") and key[1:].isdigit():
        d.pic_person = WOPerson.objects.filter(pk=int(key[1:])).first()
        if d.pic_person and d.pic_person not in others:
            others.append(d.pic_person)
    elif key.lstrip("u").isdigit():
        d.pic = _user(key.lstrip("u"))
        if d.pic and d.pic not in users:
            users.append(d.pic)
    if start_date and target_date and start_date > target_date:
        raise WorkOrderError("The start date is after the end date.")
    d.start_date, d.target_date = start_date or None, target_date or None
    d.save()
    d.members.set(users)
    d.other_members.set(others)
    sync_assignees(wo)
    return d


@transaction.atomic
def delete_department(wo, user, dept_id):
    wo.refresh_from_db()
    _need_edit(user, wo)
    d = wo.departments.get(pk=dept_id)
    base.event(wo, "department", f"Department removed: {dept_label(d.team)}", user)
    d.delete()
    sync_assignees(wo)


# ---------------------------------------------------------------- items (tasks + checklist points)

def can_add_item(user, wo, dept):
    """Draft: the creator. After issue: the department PIC, coordinators and admins (more work came up)."""
    if can_edit(user, wo):
        return True
    return wo.status in LIVE and (base.is_coordinator(user) or dept.pic_id == user.id)


@transaction.atomic
def add_item(wo, user, dept_id, *, kind, text, assigned_to_id=None, file_required=False, target_date=None,
             start_date=None):
    wo.refresh_from_db()
    d = wo.departments.get(pk=dept_id)
    if not can_add_item(user, wo, d):
        raise WorkOrderError("You can't add items to this department.")
    text = _txt(text)
    if not text:
        raise WorkOrderError("Type the task / checklist point.")
    kind = WOItem.KIND_CHECK if kind == WOItem.KIND_CHECK else WOItem.KIND_TASK
    last = d.items.filter(kind=kind).order_by("-position").first()
    it = WOItem.objects.create(department=d, kind=kind, text=text, position=(last.position + 1) if last else 0,
                               assigned_to=_user(assigned_to_id), file_required=bool(file_required) and kind == WOItem.KIND_CHECK,
                               target_date=target_date or None, start_date=start_date or None,
                               added_after_issue=wo.status in LIVE)
    sync_assignees(wo)
    base.event(wo, "item", f"Added to {dept_label(d.team)}: {it.text}", user)
    if wo.status in LIVE and it.assigned_to and it.assigned_to != user:
        base.notify([it.assigned_to], f"New task on {wo.number}", f"{user.full_name or user.email} added: {it.text}", wo)
    return it


@transaction.atomic
def update_item(wo, user, item_id, *, text, assigned_to_id=None, file_required=False, target_date=None,
                start_date=None):
    wo.refresh_from_db()
    it = WOItem.objects.select_related("department").get(pk=item_id, department__work_order=wo)
    if not (can_edit(user, wo) or (wo.status in LIVE and base.is_admin(user))):
        raise WorkOrderError("Only drafts can be changed (admins can still fix an issued work order).")
    it.text = _txt(text) or it.text
    it.assigned_to = _user(assigned_to_id)
    it.file_required = bool(file_required) and it.is_check
    it.target_date = target_date or None
    it.start_date = start_date or None
    it.save()
    sync_assignees(wo)
    return it


@transaction.atomic
def delete_item(wo, user, item_id):
    wo.refresh_from_db()
    it = WOItem.objects.select_related("department").get(pk=item_id, department__work_order=wo)
    if not (can_edit(user, wo) or (wo.status in LIVE and base.is_admin(user))):
        raise WorkOrderError("Only drafts can be changed (admins can still fix an issued work order).")
    base.event(wo, "item", f"Removed from {dept_label(it.department.team)}: {it.text}", user)
    it.delete()
    sync_assignees(wo)
    if wo.status in LIVE:
        check_complete(wo, user)


# ================================================================== page 2: specification

def can_edit_spec(user, wo):
    if not wo.is_project or wo.spec_status == WorkOrder.SPEC_CONFIRMED:
        return False
    if can_edit(user, wo):
        return True
    return base.is_spec_editor(user) and wo.status in WorkOrder.EDITABLE + LIVE + (WorkOrder.STATUS_IN_REVIEW,)


def can_confirm_spec(user, wo):
    return (wo.is_project and wo.spec_status == WorkOrder.SPEC_PENDING and base.is_spec_editor(user)
            and wo.status not in (WorkOrder.STATUS_CLOSED, WorkOrder.STATUS_CANCELLED, WorkOrder.STATUS_REVISED))


@transaction.atomic
def save_spec(wo, user, rows, docs):
    wo.refresh_from_db()
    if not can_edit_spec(user, wo):
        raise WorkOrderError("The specification is confirmed or you can't edit it. A change after confirmation "
                             "is made as a revision.")
    wo.spec_rows.all().delete()
    for i, r in enumerate(rows):
        if not any((r.get(k) or "").strip() for k in ("parameter", "requirement", "final")):
            continue
        req, fin = (r.get("requirement") or "").strip(), (r.get("final") or "").strip()
        line_id = r.get("line")
        line = wo.lines.filter(pk=int(line_id)).first() if str(line_id or "").isdigit() else None
        SpecRow.objects.create(work_order=wo, position=i, line=line, parameter=_txt(r.get("parameter"), 120) or "-",
                               requirement=req, final=fin, reason=_txt(r.get("reason")),
                               changed=bool(r.get("changed")) or bool(req and fin and req != fin))
    if docs is not None:        # documents are added / removed one by one (add_ref_doc) - kept for old callers
        wo.ref_docs.all().delete()
        for i, r in enumerate(docs):
            if not _txt(r.get("document")):
                continue
            RefDoc.objects.create(work_order=wo, position=i, document=_txt(r.get("document")),
                                  reference=_txt(r.get("reference")), revision=_txt(r.get("revision"), 40),
                                  doc_date=r.get("doc_date") or None, source=_txt(r.get("source"), 120))
    base.event(wo, "spec", "Specification (page 2) saved", user)


def can_manage_docs(user, wo):
    """Customer confirmation & documents: added any time until the work order is closed (spec editors / creator)."""
    if not wo.is_project or wo.status in (WorkOrder.STATUS_CLOSED, WorkOrder.STATUS_CANCELLED, WorkOrder.STATUS_REVISED):
        return False
    return can_edit(user, wo) or base.is_spec_editor(user)


@transaction.atomic
def add_ref_doc(wo, user, *, document, reference="", revision="", doc_date=None, source="", file=None):
    wo.refresh_from_db()
    if not can_manage_docs(user, wo):
        raise WorkOrderError("You can't add documents to this work order.")
    if not _txt(document) and not file:
        raise WorkOrderError("Type what the document is (e.g. Customer PO, Approved drawing) or attach the file.")
    att = None
    if file:
        base.validate_file(file)
        att = Attachment(work_order=wo, uploaded_by=user, by_assignee=False, include_in_pdf=False,
                         original_name=os.path.basename(file.name)[:255],
                         caption=(_txt(document) or "Customer document")[:255])
        att.file.save(os.path.basename(file.name), file, save=True)
    last = wo.ref_docs.order_by("-position").first()
    doc = RefDoc.objects.create(work_order=wo, position=(last.position + 1) if last else 0,
                                document=_txt(document) or os.path.basename(file.name)[:255],
                                reference=_txt(reference), revision=_txt(revision, 40), doc_date=doc_date or None,
                                source=_txt(source, 120), attachment=att, uploaded_by=user)
    base.event(wo, "spec", f"Document added: {doc.document}" + (f" ({doc.reference})" if doc.reference else ""), user)
    return doc


@transaction.atomic
def delete_ref_doc(wo, user, doc_id):
    wo.refresh_from_db()
    doc = wo.ref_docs.get(pk=doc_id)
    if not (can_manage_docs(user, wo) and (wo.spec_status == WorkOrder.SPEC_PENDING or base.is_admin(user)
                                           or doc.uploaded_by_id == user.id)):
        raise WorkOrderError("This document can't be removed any more.")
    base.event(wo, "spec", f"Document removed: {doc.document}", user)
    att = doc.attachment
    doc.delete()
    if att:
        att.file.delete(save=False)
        att.delete()


def spec_filled(wo):
    return wo.spec_rows.exclude(requirement="", final="").exists()


def can_undo_spec(user, wo):
    """Undo a confirmation made by mistake (e.g. confirmed before the specification was saved)."""
    return (wo.is_project and wo.spec_status == WorkOrder.SPEC_CONFIRMED
            and wo.status not in (WorkOrder.STATUS_CLOSED, WorkOrder.STATUS_CANCELLED, WorkOrder.STATUS_REVISED)
            and (can_edit(user, wo) or base.is_admin(user) or base.is_spec_editor(user)))


@transaction.atomic
def undo_spec_confirmation(wo, user):
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    if not can_undo_spec(user, wo):
        raise WorkOrderError("You can't undo the specification confirmation on this work order.")
    wo.spec_status = WorkOrder.SPEC_PENDING
    wo.spec_customer_by, wo.spec_customer_date, wo.spec_customer_method = "", None, ""
    wo.spec_confirmed_by, wo.spec_confirmed_at = None, None
    wo.save()
    base.event(wo, "spec", "Specification confirmation undone - the specification can be edited again", user)
    return wo


@transaction.atomic
def confirm_spec(wo, user, *, customer_by, customer_date, method):
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    if not can_confirm_spec(user, wo):
        raise WorkOrderError("Only a Spec editor can confirm the specification.")
    if not spec_filled(wo):
        raise WorkOrderError("The specification (page 2) is empty. Fill in the customer requirement / final "
                             "specification and save it before marking it as confirmed.")
    customer_date = customer_date or timezone.localdate()       # simple: name and file are optional
    wo.spec_customer_by, wo.spec_customer_date, wo.spec_customer_method = _txt(customer_by), customer_date, _txt(method, 120)
    wo.spec_confirmed_by, wo.spec_confirmed_at = user, timezone.now()
    wo.spec_status = WorkOrder.SPEC_CONFIRMED
    wo.save()
    base.event(wo, "spec", f"Specification confirmed (customer: {wo.spec_customer_by})", user)
    if wo.status in LIVE:
        base.notify(list(wo.assignees.all()) + base.approvers(), f"Specification confirmed: {wo.display_number}",
                    "The final specification is confirmed - work to page 2.", wo)
    return wo


# ================================================================== working: ticks

def _in_dept(user, d):
    return d.pic_id == user.id or d.members.filter(pk=user.pk).exists()


def can_tick(user, item):
    wo = item.department.work_order
    if wo.status not in LIVE or item.state != WOItem.STATE_OPEN:
        return False
    if base.is_coordinator(user):
        return True
    d = item.department
    if d.pic_id == user.id or item.assigned_to_id == user.id:
        return True
    return item.assigned_to_id is None and d.members.filter(pk=user.pk).exists()


def can_mark_stage(user, stage):
    """People on the stage (or, if nobody is on it, the stage's departments), coordinators and admins."""
    wo = stage.work_order
    if wo.status not in LIVE or stage.status == WOStage.STATUS_DONE:
        return False
    if base.is_coordinator(user):
        return True
    if stage.people.filter(pk=user.pk).exists():
        return True
    if stage.people.exists() or stage.other_people.exists():
        return False
    return any(_in_dept(user, d) for d in wo.departments.filter(team__code__in=stage.teams or []))


def _item(wo, item_id):
    return WOItem.objects.select_related("department__team", "department__work_order").get(pk=item_id, department__work_order=wo)


def _started(wo):
    if WorkOrder.objects.filter(pk=wo.pk, status=WorkOrder.STATUS_ISSUED).update(status=WorkOrder.STATUS_IN_PROGRESS):
        wo.status = WorkOrder.STATUS_IN_PROGRESS


@transaction.atomic
def tick_item(wo, user, item_id, *, doc_ref="", file=None):
    wo.refresh_from_db()
    it = _item(wo, item_id)
    if not can_tick(user, it):
        raise WorkOrderError("You can't tick this item.")
    doc_ref = _txt(doc_ref)
    if it.is_check and not doc_ref:
        raise WorkOrderError("Type the document number for this checklist point.")
    if it.file_required and not file and not it.attachment_id:
        raise WorkOrderError("Attach the certificate / document file for this point.")
    if file:
        base.validate_file(file)
        a = Attachment(work_order=wo, uploaded_by=user, by_assignee=True, include_in_pdf=False,
                       original_name=os.path.basename(file.name)[:255], caption=f"{it.text} - {doc_ref}"[:255])
        a.file.save(os.path.basename(file.name), file, save=True)
        it.attachment = a
    it.state, it.doc_ref, it.done_by, it.done_at, it.na_reason = WOItem.STATE_DONE, doc_ref, user, timezone.now(), ""
    it.save()
    _started(wo)
    msg = f"Ticked: {it.text}" + (f" [{doc_ref}]" if doc_ref else "")
    base.event(wo, "tick", f"{dept_label(it.department.team)} - {msg}", user)
    _tick_mail(wo, it.department, user, f"{dept_label(it.department.team)}: {msg}")
    check_complete(wo, user)
    return it


@transaction.atomic
def na_item(wo, user, item_id, reason):
    wo.refresh_from_db()
    it = _item(wo, item_id)
    if not can_tick(user, it):
        raise WorkOrderError("You can't change this item.")
    reason = _txt(reason)
    if not reason:
        raise WorkOrderError("Write why this point is not applicable.")
    it.state, it.na_reason, it.done_by, it.done_at = WOItem.STATE_NA, reason, user, timezone.now()
    it.save()
    _started(wo)
    base.event(wo, "tick", f"{dept_label(it.department.team)} - N/A: {it.text} ({reason})", user)
    _tick_mail(wo, it.department, user, f"{dept_label(it.department.team)}: marked N/A - {it.text} (reason: {reason})")
    check_complete(wo, user)
    return it


def _reopen_check(user, wo):
    if not base.is_admin(user):
        raise WorkOrderError("Only an admin can untick.")
    if wo.status not in LIVE + (WorkOrder.STATUS_DONE,):
        raise WorkOrderError("This work order is not open.")


@transaction.atomic
def reopen_item(wo, user, item_id):
    wo.refresh_from_db()
    _reopen_check(user, wo)
    it = _item(wo, item_id)
    it.state, it.done_by, it.done_at, it.na_reason = WOItem.STATE_OPEN, None, None, ""
    it.save()
    _back_in_progress(wo)
    base.event(wo, "tick", f"Unticked: {dept_label(it.department.team)} - {it.text}", user)
    return it


@transaction.atomic
def start_stage(wo, user, stage_id):
    wo.refresh_from_db()
    st = wo.wo_stages.get(pk=stage_id)
    if not can_mark_stage(user, st):
        raise WorkOrderError("Only the people on this stage (or a coordinator) can update it.")
    if st.status != WOStage.STATUS_NOT_STARTED:
        return st
    st.status, st.started_by, st.started_at = WOStage.STATUS_IN_PROGRESS, user, timezone.now()
    st.save()
    _started(wo)
    base.event(wo, "stage", f"Stage {st.number} started: {st.name}", user)
    return st


@transaction.atomic
def mark_stage(wo, user, stage_id):
    wo.refresh_from_db()
    st = wo.wo_stages.get(pk=stage_id)
    if not can_mark_stage(user, st):
        raise WorkOrderError("Only the people on this stage (or a coordinator) can mark it done.")
    st.done, st.done_by, st.done_at = True, user, timezone.now()
    st.status = WOStage.STATUS_DONE
    if not st.started_at:
        st.started_by, st.started_at = user, st.done_at
    st.save()
    _started(wo)
    base.event(wo, "stage", f"Stage {st.number} completed: {st.name}", user)
    _stage_mail(wo, st, user)
    check_complete(wo, user)
    return st


@transaction.atomic
def reopen_stage(wo, user, stage_id):
    wo.refresh_from_db()
    _reopen_check(user, wo)
    st = wo.wo_stages.get(pk=stage_id)
    st.done, st.done_by, st.done_at = False, None, None
    st.status = WOStage.STATUS_IN_PROGRESS if st.started_at else WOStage.STATUS_NOT_STARTED
    st.save()
    _back_in_progress(wo)
    base.event(wo, "stage", f"Stage {st.number} reopened: {st.name}", user)
    return st


def _back_in_progress(wo):
    if wo.status == WorkOrder.STATUS_DONE:
        WorkOrder.objects.filter(pk=wo.pk).update(status=WorkOrder.STATUS_IN_PROGRESS, done_at=None)
        wo.status = WorkOrder.STATUS_IN_PROGRESS


def progress(wo):
    items = list(WOItem.objects.filter(department__work_order=wo).values_list("state", flat=True))
    stages = list(wo.wo_stages.values_list("done", flat=True))
    total = len(items) + len(stages)
    closed = sum(1 for s in items if s != WOItem.STATE_OPEN) + sum(1 for d in stages if d)
    return {"total": total, "closed": closed, "pct": int(round(100 * closed / total)) if total else 0,
            "items_open": sum(1 for s in items if s == WOItem.STATE_OPEN), "stages_open": sum(1 for d in stages if not d)}


def check_complete(wo, user):
    wo.refresh_from_db(fields=["status"])
    if wo.status not in LIVE:
        return False
    p = progress(wo)
    if p["total"] == 0 or p["items_open"] or p["stages_open"]:
        return False
    WorkOrder.objects.filter(pk=wo.pk).update(status=WorkOrder.STATUS_DONE, done_at=timezone.now(), updated_at=timezone.now())
    wo.status = WorkOrder.STATUS_DONE
    base.event(wo, "done", "All stages and items ticked - completed, waiting for GM to close", user)
    people = base.approvers() + ([wo.created_by] if wo.created_by else [])
    msg = f"Every stage and checklist item of {wo.display_number} ({wo.pid_label}) is ticked. Please review and close it."
    base.notify(people, f"Work order completed: {wo.display_number}", msg, wo)
    _mail(_emails(people), f"Completed - please close: {wo.display_number}", "Work order completed", msg, wo)
    return True


# ================================================================== emails

def _emails(users, extra=()):
    out = []
    for e in [u.email for u in users if u and u.is_active and u.email] + list(extra):
        e = (e or "").strip().lower()
        if e and e not in out:
            out.append(e)
    return out


def _mail(addresses, subject, title, message, wo, lines=None):
    from django.template.loader import render_to_string
    from django.urls import reverse
    from tasks.models import EmailLog
    from tasks.tasks import send_email_log_task
    url = base._site() + reverse("work_orders:detail", args=[wo.id])
    for email in addresses:
        html = render_to_string("work_orders/email.html", {"name": "", "title": title, "message": message, "wo": wo,
                                                           "url": url, "files": [], "lines": lines or [],
                                                           "short": True})
        log = EmailLog.objects.create(recipient_email=email, subject=f"[Flow-Force] {subject}"[:255], body=html,
                                      email_type="WORK_ORDER_MAIL", status="PENDING", max_retries=3)
        transaction.on_commit(lambda i=log.id: send_email_log_task.delay(i))


def _tick_mail(wo, dept, user, what):
    """Every tick: GM, the department PIC, automation@ and operations@ (WORK_ORDER_TICK_EMAILS)."""
    people = base.approvers() + ([dept.pic] if dept.pic else [])
    msg = f"{user.full_name or user.email} - {what}"
    _mail(_emails(people, settings.WORK_ORDER_TICK_EMAILS), f"{wo.display_number} - {what}"[:200], "Work order update",
          msg, wo)


def _stage_mail(wo, st, user):
    """Stage completed: creator + GM, plus the tick list (PICs of the stage's teams, automation@, operations@)."""
    pics = [d.pic for d in wo.departments.filter(team__code__in=st.teams or []).select_related("pic") if d.pic]
    pics += list(st.people.all())
    people = base.approvers() + ([wo.created_by] if wo.created_by else []) + pics
    msg = f"{user.full_name or user.email} marked stage {st.number} - {st.name} as completed."
    _mail(_emails(people, settings.WORK_ORDER_TICK_EMAILS), f"{wo.display_number} - Stage {st.number} completed: {st.name}",
          "Stage completed", msg, wo)


def overdue_alerts(today=None):
    """Daily: one mail per person listing his overdue items / stages (assignee, department PIC, creator)."""
    today = today or timezone.localdate()
    sent = 0
    qs = (WorkOrder.objects.filter(layout=WorkOrder.LAYOUT_PROJECT, status__in=LIVE)
          .exclude(overdue_alerted_on=today).select_related("created_by"))
    for wo in qs:
        per = {}

        def add(users, line):
            for u in users:
                if u and u.is_active and u.email:
                    per.setdefault(u.email.lower(), []).append(line)
        for it in WOItem.objects.filter(department__work_order=wo, state=WOItem.STATE_OPEN).select_related(
                "department__team", "department__pic", "assigned_to"):
            due = it.due_date
            if not due or due >= today:
                continue
            line = f"{dept_label(it.department.team)}: {it.text} (target {due:%d/%m/%Y})"
            who = [it.assigned_to] if it.assigned_to else list(it.department.members.all())
            add(who + [it.department.pic, wo.created_by], line)
        for st in wo.wo_stages.filter(done=False, target_date__lt=today):
            line = f"Stage {st.number} - {st.name} (target {st.target_date:%d/%m/%Y})"
            pics = [d.pic for d in wo.departments.filter(team__code__in=st.teams or []).select_related("pic")]
            add(pics + list(st.people.all()) + [wo.created_by], line)
        for email, lines in per.items():
            _mail([email], f"Overdue on {wo.display_number} - {wo.pid_label}", "Overdue items",
                  f"These items on {wo.display_number} are past their target date:", wo, lines=lines)
            sent += 1
        WorkOrder.objects.filter(pk=wo.pk).update(overdue_alerted_on=today)
    return sent


# ================================================================== ready check, revisions

def check_ready(wo):
    problems = []
    if not wo.wo_stages.exists():
        problems.append("Add at least one stage.")
    depts = list(wo.departments.select_related("team"))
    if not depts:
        problems.append("Add at least one department.")
    no_pic = [dept_label(d.team) for d in depts if not d.has_pic]
    if no_pic:
        problems.append("Pick the person in charge (PIC) for: " + ", ".join(no_pic) + ".")
    if not wo.lines.exists():
        problems.append("Add the scope of work / items.")
    return problems


def revise_project(wo, user):
    """Copy everything (ticks kept) into a new draft R(n+1); it goes to the GM again."""
    from django.core.files.base import ContentFile
    new = WorkOrder.objects.get(pk=wo.pk)
    new.pk = None
    new.number = None
    new.parent = wo
    new.revision = wo.revision + 1
    new.status = WorkOrder.STATUS_DRAFT
    new.created_by = user
    new.submitted_at = new.approved_at = new.done_at = new.closed_at = None
    new.approved_by = None
    new.gm_comment = ""
    new.pdf = ""
    new.spec_status = WorkOrder.SPEC_PENDING     # the revision is usually for a spec change
    new.spec_confirmed_by, new.spec_confirmed_at = None, None
    new.overdue_alerted_on = None
    new.save()
    line_map = {}
    for ln in wo.lines.all():
        old_id = ln.id
        ln.pk, ln.work_order = None, new
        ln.save()
        line_map[old_id] = ln
    att_map = {}
    for a in wo.attachments.all():
        b = Attachment(work_order=new, caption=a.caption, include_in_pdf=a.include_in_pdf, uploaded_by=a.uploaded_by,
                       original_name=a.original_name, by_assignee=a.by_assignee)
        try:
            with a.file.open("rb") as fh:
                b.file.save(a.filename, ContentFile(fh.read()), save=True)
            att_map[a.id] = b
        except Exception as e:
            logger.warning("copy attachment %s: %s", a.file.name, e)
    for st in wo.wo_stages.prefetch_related("people", "other_people"):
        people, others = list(st.people.all()), list(st.other_people.all())
        st.pk, st.work_order = None, new
        st.save()
        st.people.set(people)
        st.other_people.set(others)
    for d in wo.departments.prefetch_related("members", "items"):
        members, others = list(d.members.all()), list(d.other_members.all())
        items = list(d.items.all())
        nd = WODepartment.objects.create(work_order=new, team=d.team, position=d.position, pic=d.pic,
                                         pic_person=d.pic_person, start_date=d.start_date, target_date=d.target_date)
        nd.members.set(members)
        nd.other_members.set(others)
        for it in items:
            att = att_map.get(it.attachment_id)
            it.pk, it.department, it.attachment = None, nd, att
            it.save()
    for r in wo.spec_rows.all():
        r.pk, r.work_order, r.line = None, new, line_map.get(r.line_id)
        r.save()
    for r in wo.ref_docs.all():
        r.pk, r.work_order, r.attachment = None, new, att_map.get(r.attachment_id)
        r.save()
    sync_assignees(new)
    base.event(new, "created", f"Revision {new.revision} of {wo.number} started (ticks kept)", user)
    base.event(wo, "revision", f"Revision {new.revision} started", user)
    return new


def carry_over_ticks(old, new):
    """On approval of a revision: anything ticked on the old one while the revision was waiting is kept."""
    old_items = {(i.department.team_id, i.kind, i.text): i for i in
                 WOItem.objects.filter(department__work_order=old).select_related("department")}
    for it in WOItem.objects.filter(department__work_order=new, state=WOItem.STATE_OPEN).select_related("department"):
        o = old_items.get((it.department.team_id, it.kind, it.text))
        if o and o.state != WOItem.STATE_OPEN:
            it.state, it.doc_ref, it.na_reason, it.done_by, it.done_at = o.state, o.doc_ref, o.na_reason, o.done_by, o.done_at
            it.save()
    old_stages = {s.name: s for s in old.wo_stages.all()}
    for st in new.wo_stages.filter(done=False):
        o = old_stages.get(st.name)
        if o and o.done:
            st.done, st.done_by, st.done_at, st.status = True, o.done_by, o.done_at, WOStage.STATUS_DONE
            st.save()


# ================================================================== my tasks

def my_open_items(user):
    """Open items the user can tick (assigned to him, or his department's unassigned items, or as PIC)."""
    from django.db.models import Q
    return (WOItem.objects.filter(state=WOItem.STATE_OPEN, department__work_order__status__in=LIVE,
                                  department__work_order__layout=WorkOrder.LAYOUT_PROJECT)
            .filter(Q(assigned_to=user) | Q(department__pic=user) | Q(assigned_to__isnull=True, department__members=user))
            .select_related("department__team", "department__work_order", "assigned_to").distinct()
            .order_by("department__work_order__id", "department__position", "kind", "position"))


def my_open_stages(user):
    from django.db.models import Q
    out = []
    depts = WODepartment.objects.filter(work_order__status__in=LIVE, work_order__layout=WorkOrder.LAYOUT_PROJECT).filter(
        Q(pic=user) | Q(members=user)).select_related("team", "work_order").distinct()
    seen = set()
    for d in depts:
        for st in d.work_order.wo_stages.filter(done=False):
            if d.team.code in (st.teams or []) and st.id not in seen and not st.people.exists():
                seen.add(st.id)
                out.append(st)
    for st in (WOStage.objects.filter(people=user, done=False, work_order__status__in=LIVE,
                                      work_order__layout=WorkOrder.LAYOUT_PROJECT).select_related("work_order")):
        if st.id not in seen:
            seen.add(st.id)
            out.append(st)
    return out


# ================================================================== people without login

def save_person(user, *, person_id=None, name, designation="", email="", delete=False, responsible_id=None):
    if not base.is_admin(user) and not base.can_create(user):
        raise WorkOrderError("Only admins and work order creators can edit this list.")
    p = WOPerson.objects.filter(pk=person_id).first() if person_id else None
    if delete and p:
        p.is_active = False
        p.save(update_fields=["is_active"])
        return p
    name = _txt(name, 120)
    if not name:
        raise WorkOrderError("Type the name.")
    p = p or WOPerson()
    p.name, p.designation, p.email, p.is_active = name, _txt(designation, 120), _txt(email, 254), True
    if responsible_id is not None:
        p.responsible = _user(responsible_id)
    p.save()
    return p


def _stage_line(st):
    dates = ""
    if getattr(st, "eff_start", None) or st.target_date:
        dates = f" ({st.eff_start:%d/%m/%Y} - " if getattr(st, "eff_start", None) else " (until "
        dates += f"{st.target_date:%d/%m/%Y})" if st.target_date else "open)"
    return f"Stage {st.number} - {st.name}{dates}"


def issue_recipients_extra(wo):
    """For the issue mail of a single work order:
      relay[user_id] - names of the people without email that this employee must inform (e.g. AWAN)
      emails         - extra names with their own email (e.g. Lia) - they get the same work order mail"""
    relay, emails = {}, {}
    people = set()
    for st in wo.wo_stages.prefetch_related("other_people__responsible"):
        people.update(st.other_people.all())
    for d in wo.departments.prefetch_related("other_members__responsible").select_related("pic_person__responsible"):
        people.update(d.other_members.all())
        if d.pic_person:
            people.add(d.pic_person)
    for p in sorted(people, key=lambda x: x.name.upper()):
        if p.email:
            emails[p.email.lower()] = p.name
        elif p.responsible_id:
            relay.setdefault(p.responsible_id, []).append(p.name)
    return relay, emails


# ================================================================== standard stages

STAGE_KEYS = {1: ("sales order", "customer po"), 2: ("design",), 3: ("procure",), 4: ("manufactur", "fabricat"),
              5: ("finish", "paint"), 6: ("assembl",), 7: ("testing",), 8: ("pack",), 9: ("deliver",),
              10: ("install",), 11: ("commission",), 12: ("as-built", "as built"), 13: ("closure", "warranty"),
              14: ("maintenance", "service"), 15: ("testing work",)}


def _std_index(name):
    n = (name or "").lower()
    for k in (15, 12, 11, 14, 13, 1, 2, 3, 4, 5, 6, 8, 9, 10, 7):     # most specific first
        if any(w in n for w in STAGE_KEYS[k]):
            return k
    return None


@transaction.atomic
def add_standard_stages(wo, user):
    """Draft: add every standard stage that isn't on the work order yet (same name), each at its usual place.
    Existing stages stay - delete the ones you don't need."""
    wo.refresh_from_db()
    _need_edit(user, wo)
    existing = list(wo.wo_stages.order_by("position", "id"))
    names = {st.name.strip().lower() for st in existing}
    added = []
    for num, name, desc, teams, _types in D.STAGES:
        if name.strip().lower() not in names:
            added.append(WOStage.objects.create(work_order=wo, position=999, number=num, name=name, description=desc,
                                                teams=teams))
    if not added:
        return []
    keyed, last = [], 0.0
    for st in existing:            # existing keep their order; a recognised one sits at its standard place
        k = _std_index(st.name)
        last = float(k) - 0.1 if k else last + 0.01
        keyed.append((last, st))
    for st in added:
        keyed.append((float(st.number), st))
    for i, (_k, st) in enumerate(sorted(keyed, key=lambda x: x[0])):
        WOStage.objects.filter(pk=st.pk).update(position=i)
    _renumber(wo)
    base.event(wo, "stage", f"{len(added)} standard stage(s) added", user)
    return added


def pick_people():
    """One list for stage pickers: every active workspace employee (always up to date with Employees) plus the
    extra names from Team Access, sorted by name."""
    out = [{"key": f"u{u.id}", "field": "people", "id": u.id, "name": (u.full_name or u.email).strip(),
            "designation": getattr(u, "designation", "")} for u in base.employees()]
    out += [{"key": f"p{p.id}", "field": "other_people", "id": p.id, "name": p.name.strip(), "designation": p.designation}
            for p in WOPerson.objects.filter(is_active=True)]
    return sorted(out, key=lambda x: x["name"].upper())


def spec_groups(wo):
    """Page 2 specification grouped by scope item, then General."""
    rows = list(wo.spec_rows.select_related("line"))
    groups = [{"line": l, "key": str(l.id), "title": f"Item {n}: {l.description.splitlines()[0][:90]}",
               "rows": [r for r in rows if r.line_id == l.id]} for n, l in enumerate(wo.lines.all(), 1)]
    groups.append({"line": None, "key": "", "title": "General (applies to all items)",
                   "rows": [r for r in rows if not r.line_id]})
    return groups
