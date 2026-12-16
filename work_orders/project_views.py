"""Views for the single (landscape) work order."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import pid as pid_svc
from . import project_defaults as D
from . import project_services as ps
from . import services
import json

from django.http import JsonResponse

from .models import Team, WOItem, WOPerson, WorkOrder
from .views import _ctx, _get


def _dec(s):
    s = (s or "").strip().replace(",", "")
    try:
        return Decimal(s) if s else None
    except InvalidOperation:
        return None


def _date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date() if s else None
    except ValueError:
        return None


def _header_post(P):
    data = {k: P.get(k, "") for k in ps.HEADER_TEXT}
    data["order_date"] = _date(P.get("order_date"))
    data["required_by"] = _date(P.get("required_by"))
    data["project_manager"] = P.get("project_manager", "")
    data["wo_type"] = P.get("wo_type", "")
    data["reference"] = P.get("reference", "")
    types, line_ids = P.getlist("line_type"), P.getlist("line_id")
    lines = [{"description": desc, "qty": _dec(qty), "unit": unit, "row_id": int(row) if row.isdigit() else None,
              "line_type": types[i] if i < len(types) else "MATERIAL",
              "line_id": line_ids[i] if i < len(line_ids) else ""}
             for i, (desc, qty, unit, row) in enumerate(zip(P.getlist("line_desc"), P.getlist("line_qty"),
                                                            P.getlist("line_unit"), P.getlist("line_row")))]
    return data, lines


def _form(request, wo, p):
    company = pid_svc.clean_company(wo.company if wo else p.get("company"))
    p.setdefault("company", company)
    return render(request, "work_orders/project_form.html", _ctx(
        request, wo=wo, p=p, types=D.TYPES, employees=services.employees(), recent_pids=pid_svc.recent_pids(company=company),
        pid_tables=pid_svc.TABLE_LABEL, company_names=dict(WorkOrder.COMPANY_CHOICES),
        copy_sources=ps.copy_sources()[:200]))


def _copy_src(v):
    v = str(v or "").strip()
    return ps.copy_sources().filter(pk=int(v)).first() if v.isdigit() else None


@login_required
def create(request):
    if not services.can_create(request.user):
        return HttpResponseForbidden("You don't have permission to create work orders.")
    if request.method == "POST":
        data, lines = _header_post(request.POST)
        internal = request.POST.get("internal") == "1"
        pid = request.POST.get("pid", "").strip()
        company = pid_svc.clean_company(request.POST.get("company"))
        head = None if internal else pid_svc.load_pid(pid, company)
        try:
            for f in request.FILES.getlist("files"):
                services.validate_file(f)
            wo = ps.create(request.user, wo_type=data["wo_type"], pid=pid, is_internal=internal,
                           reference=data["reference"], data=data, lines=lines, pid_head=head,
                           copy_from=_copy_src(request.POST.get("copy_from")), company=company)
            services._add_files(wo, request.FILES.getlist("files"), request.user)
        except services.WorkOrderError as e:
            messages.error(request, str(e))
            p = dict(data, pid=pid, internal=internal, lines=lines, step=2, copy_from=request.POST.get("copy_from", ""),
                     company=company)
            return _form(request, None, p)
        if request.POST.get("copy_from"):
            messages.success(request, "Draft created - stages, people, tasks and checklist copied. Check them, then "
                                      "send it to the GM.")
        else:
            messages.success(request, "Draft created with all stages and the default departments and checklist for "
                                      f"{wo.type_label}. Delete what this job doesn't need, then send it to the GM.")
        return redirect("work_orders:detail", wo.pk)
    pid = request.GET.get("pid", "").strip()
    wo_type = request.GET.get("type", D.TYPE_PROJECT)
    copy_from = request.GET.get("copy_from", "")
    company = pid_svc.clean_company(request.GET.get("company"))
    if request.GET.get("internal") == "1":
        p = {"step": 2, "internal": True, "reference": request.GET.get("ref", "").strip(), "pid": "INT",
             "customer_name": dict(WorkOrder.COMPANY_CHOICES)[company], "wo_type": wo_type,
             "lines": [{"description": ""}], "copy_from": copy_from, "company": company}
        return _form(request, None, p)
    if pid:
        head = pid_svc.load_pid(pid, company)
        if head:
            head.update({"step": 2, "wo_type": wo_type, "project_manager": str(request.user.id), "copy_from": copy_from})
            if (head.get("kind") or "").upper().startswith("SUPPL") and "type" not in request.GET:
                head["wo_type"] = D.TYPE_SUPPLY
            return _form(request, None, head)
        t = pid_svc.pid_table(company)
        messages.error(request, f"PID {pid} not found in {t.name if t else pid_svc.TABLE_LABEL[company]}.")
    return _form(request, None, {"step": 1, "wo_type": wo_type, "company": company})


@login_required
def edit(request, pk):
    wo = _get(request, pk)
    if not ps.can_edit(request.user, wo):
        messages.error(request, "This can be changed only before approval. After approval use Revise.")
        return redirect("work_orders:detail", wo.pk)
    if request.method == "POST":
        data, lines = _header_post(request.POST)
        try:
            for f in request.FILES.getlist("files"):
                services.validate_file(f)
            ps.update_header(wo, request.user, data, lines)
            services._add_files(wo, request.FILES.getlist("files"), request.user)
            messages.success(request, "Saved.")
        except services.WorkOrderError as e:
            messages.error(request, str(e))
        return redirect("work_orders:detail", wo.pk)
    p = {f: getattr(wo, f) for f in ps.HEADER_TEXT}
    p.update({"step": 2, "pid": wo.pid, "internal": wo.is_internal, "reference": wo.reference, "wo_type": wo.wo_type,
              "order_date": wo.order_date, "required_by": wo.required_by,
              "project_manager": str(wo.project_manager_id or ""),
              "lines": [{"description": l.description, "qty": l.qty, "unit": l.unit, "row_id": l.source_row_id,
                         "line_type": l.line_type, "line_id": l.id} for l in wo.lines.all()]})
    return _form(request, wo, p)


def detail(request, wo):
    u = request.user
    depts = list(wo.departments.select_related("team", "pic", "pic_person").prefetch_related(
        "members", "other_members", "items__assigned_to",
                                                                                 "items__done_by", "items__attachment"))
    for dp in depts:
        dp.label = ps.dept_label(dp.team)
        dp.sel = ({f"u{x.id}" for x in dp.members.all()} | {f"p{x.id}" for x in dp.other_members.all()}
                  | ({f"u{dp.pic_id}"} if dp.pic_id else set()) | ({f"p{dp.pic_person_id}"} if dp.pic_person_id else set()))
        dp.pic_key = f"u{dp.pic_id}" if dp.pic_id else (f"p{dp.pic_person_id}" if dp.pic_person_id else "")
        dp.can_add = ps.can_add_item(u, wo, dp)
        dp.all_items = list(dp.items.all())
        for it in dp.all_items:
            it.department = dp  # avoid queries
            it.can_tick = ps.can_tick(u, it)
    stages = ps.stage_dates(list(wo.wo_stages.select_related("done_by", "started_by")
                                 .prefetch_related("people", "other_people")))
    for st in stages:
        st.work_order = wo
        st.can_mark = ps.can_mark_stage(u, st)
        st.sel = {f"u{x.id}" for x in st.people.all()} | {f"p{x.id}" for x in st.other_people.all()}
    used = {d.team_id for d in depts}
    editing = ps.can_edit(u, wo)
    return render(request, "work_orders/project_detail.html", _ctx(
        request, wo=wo, depts=depts, stages=stages, lines=wo.lines.all(), prog=ps.progress(wo),
        spec_rows=wo.spec_rows.all(), ref_docs=wo.ref_docs.all(), editing=editing, spec_groups=ps.spec_groups(wo),
        free_teams=Team.objects.filter(is_active=True).exclude(pk__in=used), all_teams=Team.objects.filter(is_active=True),
        employees=services.employees(), dept_labels=ps.DEPT_LABELS,
        other_people=WOPerson.objects.filter(is_active=True), pick_people=ps.pick_people(),
        attachments=wo.attachments.select_related("uploaded_by"), notes_list=wo.progress_notes.select_related("author"),
        events=wo.events.select_related("user")[:80], revisions=wo.revisions.all(),
        can_submit=editing and wo.is_editable, can_delete=services.can_delete(u, wo),
        can_decide=wo.status == WorkOrder.STATUS_IN_REVIEW and services.can_approve(u),
        can_work=services.can_work(u, wo), can_close=services.can_close(u, wo), is_admin=services.is_admin(u),
        can_spec=ps.can_edit_spec(u, wo), can_confirm=ps.can_confirm_spec(u, wo), can_undo_spec=ps.can_undo_spec(u, wo), can_docs=ps.can_manage_docs(u, wo),
        ref_docs_full=wo.ref_docs.select_related("attachment", "uploaded_by"),
        can_cancel=wo.status in WorkOrder.ACTIVE + (WorkOrder.STATUS_DONE,) and (services.can_approve(u) or services.is_admin(u)),
        can_revise=wo.status in WorkOrder.ACTIVE + (WorkOrder.STATUS_DONE,) and (services.can_approve(u) or services.can_create(u)),
        is_project=True))


def _go(request, wo, fn, ok=None, anchor=""):
    try:
        fn()
        if ok:
            messages.success(request, ok)
    except services.WorkOrderError as e:
        messages.error(request, str(e))
    except (WOItem.DoesNotExist, ValueError):
        messages.error(request, "That item no longer exists.")
    except Exception as e:  # DoesNotExist of stage / department
        if e.__class__.__name__ != "DoesNotExist":
            raise
        messages.error(request, "That item no longer exists.")
    return redirect(reverse("work_orders:detail", args=[wo.pk]) + (f"#{anchor}" if anchor else ""))


# ---------------------------------------------------------------- stages

@login_required
@require_POST
def stage_add(request, pk):
    wo = _get(request, pk)
    P = request.POST
    return _go(request, wo, lambda: ps.add_stage(wo, request.user, {
        "name": P.get("name"), "description": P.get("description"), "teams": P.getlist("teams"),
        "target_date": _date(P.get("target_date")), "start_date": _date(P.get("start_date")),
        "people": P.getlist("people"),
        "other_people": P.getlist("other_people")}), anchor="workflow")


@login_required
@require_POST
def stage_update(request, pk, stage_id):
    wo = _get(request, pk)
    P = request.POST
    if P.get("delete") == "1":
        return _go(request, wo, lambda: ps.delete_stage(wo, request.user, stage_id), anchor="workflow")
    return _go(request, wo, lambda: ps.update_stage(wo, request.user, stage_id, {
        "name": P.get("name"), "description": P.get("description"), "teams": P.getlist("teams"),
        "target_date": _date(P.get("target_date")), "start_date": _date(P.get("start_date")),
        "people": P.getlist("people"),
        "other_people": P.getlist("other_people")}), anchor=f"stage-{stage_id}")


@login_required
@require_POST
def stage_done(request, pk, stage_id):
    wo = _get(request, pk)
    nxt = request.POST.get("next")
    if request.POST.get("reopen") == "1":
        resp = _go(request, wo, lambda: ps.reopen_stage(wo, request.user, stage_id), anchor="workflow")
    elif request.POST.get("action") == "start":
        resp = _go(request, wo, lambda: ps.start_stage(wo, request.user, stage_id), anchor="workflow")
    else:
        resp = _go(request, wo, lambda: ps.mark_stage(wo, request.user, stage_id), anchor="workflow")
    return redirect("work_orders:my_tasks") if nxt == "my" else resp


def _ids(request):
    try:
        return [int(i) for i in json.loads(request.body or b"{}").get("ids", [])]
    except (ValueError, TypeError, AttributeError):
        return []


@login_required
@require_POST
def stage_reorder(request, pk):
    wo = _get(request, pk)
    try:
        ps.reorder_stages(wo, request.user, _ids(request))
    except services.WorkOrderError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)
    return JsonResponse({"ok": True, "numbers": {s.id: s.number for s in wo.wo_stages.all()}})


@login_required
@require_POST
def item_reorder(request, pk, dept_id):
    wo = _get(request, pk)
    try:
        ps.reorder_items(wo, request.user, dept_id, _ids(request))
    except (services.WorkOrderError, Exception) as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------- departments

@login_required
@require_POST
def dept_add(request, pk):
    wo = _get(request, pk)
    return _go(request, wo, lambda: ps.add_department(wo, request.user, request.POST.get("team_id")), anchor="departments")


@login_required
@require_POST
def dept_update(request, pk, dept_id):
    wo = _get(request, pk)
    P = request.POST
    if P.get("delete") == "1":
        return _go(request, wo, lambda: ps.delete_department(wo, request.user, dept_id), anchor="departments")
    return _go(request, wo, lambda: ps.update_department(wo, request.user, dept_id, pic_id=P.get("pic"),
                                                         member_ids=P.getlist("people"),
                                                         other_member_ids=P.getlist("other_people"),
                                                         start_date=_date(P.get("start_date")),
                                                         target_date=_date(P.get("target_date"))),
               anchor=f"dept-{dept_id}")


# ---------------------------------------------------------------- items

@login_required
@require_POST
def item_add(request, pk, dept_id):
    wo = _get(request, pk)
    P = request.POST
    return _go(request, wo, lambda: ps.add_item(wo, request.user, dept_id, kind=P.get("kind"), text=P.get("text"),
                                                assigned_to_id=P.get("assigned_to"), file_required=P.get("file_required") == "1",
                                                target_date=_date(P.get("target_date")),
                                                start_date=_date(P.get("start_date"))), anchor=f"dept-{dept_id}")


@login_required
@require_POST
def item_update(request, pk, item_id):
    wo = _get(request, pk)
    P = request.POST
    anchor = f"dept-{P.get('dept', '')}"
    if P.get("delete") == "1":
        return _go(request, wo, lambda: ps.delete_item(wo, request.user, item_id), anchor=anchor)
    return _go(request, wo, lambda: ps.update_item(wo, request.user, item_id, text=P.get("text"),
                                                   assigned_to_id=P.get("assigned_to"),
                                                   file_required=P.get("file_required") == "1",
                                                   target_date=_date(P.get("target_date")),
                                                   start_date=_date(P.get("start_date"))), anchor=anchor)


@login_required
@require_POST
def item_tick(request, pk, item_id):
    wo = _get(request, pk)
    P = request.POST
    anchor = f"dept-{P.get('dept', '')}"
    nxt = P.get("next")
    action = P.get("action", "done")
    if action == "na":
        fn = lambda: ps.na_item(wo, request.user, item_id, P.get("reason"))
    elif action == "reopen":
        fn = lambda: ps.reopen_item(wo, request.user, item_id)
    else:
        fn = lambda: ps.tick_item(wo, request.user, item_id, doc_ref=P.get("doc_ref", ""), file=request.FILES.get("file"))
    resp = _go(request, wo, fn, anchor=anchor)
    if nxt == "my":
        return redirect("work_orders:my_tasks")
    return resp


# ---------------------------------------------------------------- page 2

def _spec_rows(P):
    changed = set(P.getlist("spec_changed"))
    lines = P.getlist("spec_line")
    return [{"parameter": a, "requirement": b, "final": c, "reason": r, "changed": str(i) in changed,
             "line": lines[i] if i < len(lines) else ""}
            for i, (a, b, c, r) in enumerate(zip(P.getlist("spec_parameter"), P.getlist("spec_requirement"),
                                                 P.getlist("spec_final"), P.getlist("spec_reason")))]


@login_required
@require_POST
def spec_save(request, pk):
    wo = _get(request, pk)
    rows = _spec_rows(request.POST)
    return _go(request, wo, lambda: ps.save_spec(wo, request.user, rows, None), "Specification saved.", anchor="spec")


@login_required
@require_POST
def spec_undo(request, pk):
    wo = _get(request, pk)
    return _go(request, wo, lambda: ps.undo_spec_confirmation(wo, request.user),
               "Confirmation undone - you can edit and save the specification again.", anchor="spec")


@login_required
@require_POST
def doc_add(request, pk):
    wo = _get(request, pk)
    P = request.POST
    return _go(request, wo, lambda: ps.add_ref_doc(wo, request.user, document=P.get("document", ""),
                                                   reference=P.get("reference", ""), revision=P.get("revision", ""),
                                                   doc_date=_date(P.get("doc_date")), source=P.get("source", ""),
                                                   file=request.FILES.get("file")),
               "Document added.", anchor="docs")


@login_required
@require_POST
def doc_delete(request, pk, doc_id):
    wo = _get(request, pk)
    return _go(request, wo, lambda: ps.delete_ref_doc(wo, request.user, doc_id), "Document removed.", anchor="docs")


@login_required
@require_POST
def stages_standard(request, pk):
    wo = _get(request, pk)
    out = {}

    def run():
        out["n"] = len(ps.add_standard_stages(wo, request.user))
    resp = _go(request, wo, run, anchor="workflow")
    if "n" in out:
        messages.success(request, f"{out['n']} standard stage(s) added - drag or delete as needed." if out["n"]
                         else "All standard stages are already on this work order.")
    return resp


@login_required
@require_POST
def spec_confirm(request, pk):
    wo = _get(request, pk)
    P = request.POST
    def run():
        # the page sends the specification as typed on screen: save it first, so nothing unsaved is lost
        if P.getlist("spec_parameter") and ps.can_edit_spec(request.user, wo):
            ps.save_spec(wo, request.user, _spec_rows(P), None)
        ps.confirm_spec(wo, request.user, customer_by=P.get("customer_by"), customer_date=_date(P.get("customer_date")),
                        method=P.get("method"))
        if request.FILES.get("file"):
            ps.add_ref_doc(wo, request.user, document="Customer confirmation", reference=P.get("method", ""),
                           doc_date=_date(P.get("customer_date")), source=P.get("customer_by", ""),
                           file=request.FILES["file"])
    return _go(request, wo, run, "Specification confirmed.", anchor="docs")


# ---------------------------------------------------------------- my tasks

@login_required
def my_tasks(request):
    items = list(ps.my_open_items(request.user))
    for it in items:
        it.can_tick = ps.can_tick(request.user, it)
        it.dept_label = ps.dept_label(it.department.team)
    stages = ps.my_open_stages(request.user)
    for st in stages:
        st.can_mark = ps.can_mark_stage(request.user, st)
    groups = {}
    for it in items:
        groups.setdefault(it.department.work_order_id, {"wo": it.department.work_order, "items": [], "stages": []})["items"].append(it)
    for st in stages:
        groups.setdefault(st.work_order_id, {"wo": st.work_order, "items": [], "stages": []})["stages"].append(st)
    return render(request, "work_orders/my_tasks.html", _ctx(request, groups=list(groups.values()), nav="tasks",
                                                             total=len(items) + len(stages)))
