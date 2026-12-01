"""Single work order PDF (A4 landscape), corporate layout.

Every page: company header with a document-control block (form no., revision, effective date, WO no., page x of y)
and a footer. Body: job information, scope, workflow, departments, instructions; then specification per item,
customer confirmation & documents, quality checklist and the approval block.

Names only (with designation) - no signature lines and no blank spaces that could be filled in later.
"""
import io
import os
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (CondPageBreak, Flowable, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

from . import project_defaults as D
from .models import WOItem, WorkOrder
from .project_services import dept_label, person, spec_groups, stage_dates

LOGO = os.path.join(os.path.dirname(__file__), "assets", "flowforce_logo.png")
COMPANY = "PT. Flow Force Indonesia"
ADDRESS = "Kawasan Industri Delta Silicon 5, Jl. Kenari 1 Blok G1 No.23D, Cikarang 17550, Indonesia"

INK = colors.HexColor("#111827")       # text
NAVY = colors.HexColor("#1f2a44")      # headings / rules
MUTED = colors.HexColor("#6b7280")     # labels
RULE = colors.HexColor("#9ca3af")      # table borders
GRID = colors.HexColor("#d1d5db")      # inner lines
HEADBG = colors.HexColor("#e8ebf0")    # table header background
LABELBG = colors.HexColor("#f5f6f8")   # label cells

PAGE_W, PAGE_H = landscape(A4)
LM = RM = 12 * mm
W = PAGE_W - LM - RM
HEADER_H = 24 * mm


def _st(name, **kw):
    base = dict(fontName="Helvetica", fontSize=8, leading=10, textColor=INK)
    base.update(kw)
    return ParagraphStyle(name, **base)


S = {
    "n": _st("n"), "b": _st("b", fontName="Helvetica-Bold"),
    "s": _st("s", fontSize=7, leading=8.6, textColor=MUTED),
    "lbl": _st("lbl", fontSize=7, leading=8.6, textColor=MUTED),
    "th": _st("th", fontName="Helvetica-Bold", fontSize=7.2, leading=8.8, textColor=NAVY),
    "thc": _st("thc", fontName="Helvetica-Bold", fontSize=7.2, leading=8.8, textColor=NAVY, alignment=TA_CENTER),
    "c": _st("c", alignment=TA_CENTER),
    "h": _st("h", fontName="Helvetica-Bold", fontSize=9.5, leading=12, textColor=NAVY),
    "grp": _st("grp", fontName="Helvetica-Bold", fontSize=7.8, leading=9.6, textColor=NAVY),
    "dl": _st("dl", fontName="Helvetica-Bold", fontSize=9, leading=11.5),
    "tag": _st("tag", fontName="Helvetica-Bold", fontSize=6.3, leading=8, alignment=TA_CENTER),
    "right": _st("right", alignment=TA_RIGHT, fontSize=7.5),
}


def P(text, style="n"):
    return Paragraph(text, S[style])


def e(v):
    return escape(str(v or "")).replace("\n", "<br/>")


def d(v):
    return v.strftime("%d/%m/%Y") if v else "-"


class Box(Flowable):
    """Tick box: done = tick, na = dash."""
    def __init__(self, done=False, na=False, size=2.9 * mm):
        super().__init__()
        self.done, self.na, self.size = done, na, size
        self.width = self.height = size

    def draw(self):
        c, s = self.canv, self.size
        c.setStrokeColor(MUTED if self.na else INK)
        c.setLineWidth(0.6)
        c.rect(0, 0, s, s)
        if self.done:
            c.setLineWidth(1)
            c.line(s * .2, s * .5, s * .42, s * .22)
            c.line(s * .42, s * .22, s * .82, s * .82)
        elif self.na:
            c.line(s * .22, s * .5, s * .78, s * .5)


class SpecBreak(CondPageBreak):
    """The specification part starts on a new page unless page 1 already ran over and there is room."""
    def __init__(self):
        super().__init__(110 * mm)

    def wrap(self, aw, ah):
        if self.canv.getPageNumber() == 1:
            self.height = ah + 1
        return super().wrap(aw, ah)


def _tight(t, extra=()):
    t.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
                           ("TOPPADDING", (0, 0), (-1, -1), 0.6), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.6),
                           ("VALIGN", (0, 0), (-1, -1), "MIDDLE")] + list(extra)))
    return t


def tick(text, done=False, w=40 * mm, na=False, style="n"):
    return _tight(Table([[Box(done, na), P(text, style)]], colWidths=[4.4 * mm, w - 4.4 * mm]))


def section(no, title, note=""):
    """Numbered heading with a navy rule under it."""
    txt = f"{no}.&nbsp;&nbsp;{title.upper()}" + (f'&nbsp;&nbsp;<font size="7" color="#6b7280">{note}</font>' if note else "")
    t = Table([[P(txt, "h")]], colWidths=[W])
    t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 1.1, NAVY), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                           ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]))
    return [t, Spacer(1, 1.6 * mm)]


def grid(data, widths, extra=(), header=True):
    t = Table(data, colWidths=widths, repeatRows=1 if header else 0)
    style = [("BOX", (0, 0), (-1, -1), 0.6, RULE), ("INNERGRID", (0, 0), (-1, -1), 0.3, GRID),
             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 2),
             ("BOTTOMPADDING", (0, 0), (-1, -1), 2), ("LEFTPADDING", (0, 0), (-1, -1), 3),
             ("RIGHTPADDING", (0, 0), (-1, -1), 3)]
    if header:
        style += [("BACKGROUND", (0, 0), (-1, 0), HEADBG), ("LINEBELOW", (0, 0), (-1, 0), 0.8, RULE)]
    t.setStyle(TableStyle(style + list(extra)))
    return t


def _number(wo):
    if wo.number:
        return wo.number
    return "DRAFT" + (f" (revision {wo.revision} of {wo.parent.number})" if wo.revision and wo.parent_id else "")


STATUS_TEXT = {WorkOrder.STATUS_DRAFT: "Draft", WorkOrder.STATUS_SENT_BACK: "Draft (sent back)",
               WorkOrder.STATUS_IN_REVIEW: "Waiting for GM approval"}


# ------------------------------------------------------------------ page header / footer on every page

def _canvas_maker(wo):
    wo_no, rev = _number(wo), wo.revision
    printed = timezone.localtime().strftime("%d/%m/%Y %H:%M")

    class C(rl_canvas.Canvas):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self._decorate(total)
                super().showPage()
            super().save()

        def _decorate(self, total):
            w, h = PAGE_W, PAGE_H
            top = h - 7 * mm
            self.saveState()
            if not wo.number:
                self.setFont("Helvetica-Bold", 80)
                self.setFillColor(colors.Color(0.85, 0.1, 0.1, alpha=0.06))
                self.translate(w / 2, h / 2 - 10 * mm)
                self.rotate(22)
                self.drawCentredString(0, 0, "DRAFT")
                self.rotate(-22)
                self.translate(-w / 2, -(h / 2 - 10 * mm))
            # logo + company
            if os.path.exists(LOGO):
                self.drawImage(LOGO, LM, top - 11 * mm, width=46 * mm, height=46 * mm * 258 / 1200, mask="auto")
            self.setFillColor(MUTED)
            self.setFont("Helvetica-Bold", 7)
            self.drawString(LM, top - 15 * mm, COMPANY)
            self.setFont("Helvetica", 6.5)
            self.drawString(LM, top - 18.2 * mm, ADDRESS)
            # title
            self.setFillColor(NAVY)
            self.setFont("Helvetica-Bold", 17)
            self.drawCentredString(w / 2 + 8 * mm, top - 8 * mm, "WORK ORDER")
            self.setFont("Helvetica", 7.5)
            self.setFillColor(MUTED)
            self.drawCentredString(w / 2 + 8 * mm, top - 12.5 * mm, "Single work order for all departments")
            # document control block
            bw, bh, rows = 84 * mm, 18 * mm, 3
            bx, by = w - RM - bw, top - bh
            cells = [("Document No.", D.FORM_NO, "Revision", D.FORM_REV),
                     ("Effective date", D.FORM_EFFECTIVE, "Page", f"{self._pageNumber} of {total}"),
                     ("WO No.", wo_no, "WO Rev.", str(rev))]
            col = [0, 20 * mm, 52 * mm, 66 * mm, bw]
            rh = bh / rows
            for r, (l1, v1, l2, v2) in enumerate(cells):
                y0 = by + bh - (r + 1) * rh
                self.setFillColor(LABELBG)
                self.rect(bx + col[0], y0, col[1] - col[0], rh, stroke=0, fill=1)
                self.rect(bx + col[2], y0, col[3] - col[2], rh, stroke=0, fill=1)
                yy = y0 + rh / 2 - 1 * mm
                self.setFillColor(MUTED)
                self.setFont("Helvetica", 6.3)
                self.drawString(bx + col[0] + 1.5 * mm, yy, l1)
                self.drawString(bx + col[2] + 1.5 * mm, yy, l2)
                self.setFillColor(INK)
                self.setFont("Helvetica-Bold", 7)
                self.drawString(bx + col[1] + 1.5 * mm, yy, str(v1)[:30])
                self.drawString(bx + col[3] + 1.5 * mm, yy, str(v2)[:14])
            self.setStrokeColor(RULE)
            self.setLineWidth(0.6)
            self.rect(bx, by, bw, bh)
            self.setLineWidth(0.3)
            for i in range(1, rows):
                self.line(bx, by + rh * i, bx + bw, by + rh * i)
            for x in col[1:-1]:
                self.line(bx + x, by, bx + x, by + bh)
            self.setStrokeColor(NAVY)
            self.setLineWidth(1.4)
            self.line(LM, h - HEADER_H - 2 * mm, w - RM, h - HEADER_H - 2 * mm)
            # footer
            self.setStrokeColor(GRID)
            self.setLineWidth(0.5)
            self.line(LM, 8 * mm, w - RM, 8 * mm)
            self.setFont("Helvetica", 6.3)
            self.setFillColor(MUTED)
            self.drawString(LM, 5 * mm, f"{COMPANY}  ·  Internal document  ·  Computer-generated - names only, no signatures"
                                        f"  ·  Printed copies are uncontrolled")
            self.drawRightString(w - RM, 5 * mm, f"{wo_no}  ·  {wo.pid_label}  ·  Printed {printed}")
            self.restoreState()
    return C


# ------------------------------------------------------------------ page 1

def _job_info(wo):
    issue = d(timezone.localtime(wo.approved_at).date()) if wo.approved_at else STATUS_TEXT.get(wo.status, "-")
    first = ("Internal reference", wo.reference) if wo.is_internal else ("PID / Job No.", wo.pid)
    types = Table([[tick(label, wo.wo_type == code, w, style="b") for (code, label), w in
                    zip(D.TYPES, (22 * mm, 20 * mm, 20 * mm))]], colWidths=[22 * mm, 20 * mm, 20 * mm])
    types.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    pairs = [
        (first[0], first[1], "Customer", wo.customer_name, "Work order type", types),
        ("Customer PO No.", wo.customer_po, "PO date", d(wo.order_date), "Issue date", issue),
        ("Enquiry No.", wo.enquiry_no, "Quotation No.", wo.quotation_no, "Required by", d(wo.required_by)),
        ("Sales Order No.", wo.sales_order_no, "Project manager", person(wo.project_manager), "Title", wo.title),
    ]
    val = lambda v: v if isinstance(v, Flowable) else P(e(v) or "-", "b")
    rows = [[P(a, "lbl"), val(b), P(c, "lbl"), val(dd), P(f, "lbl"), val(g)] for a, b, c, dd, f, g in pairs]
    delivery = [P("DELIVERY TO", "th"), Spacer(1, 1.2 * mm), P(e(wo.delivery_address) or "-", "dl"), Spacer(1, 1.5 * mm),
                P(f'<font color="#6b7280">Delivery method:</font>&nbsp; <b>{e(wo.delivery_method) or "-"}</b>')]
    rows.append([P("Invoice address", "lbl"), P(e(wo.invoice_address) or "-"), "", delivery, "", ""])
    lw, rest = 26 * mm, W - 3 * 26 * mm
    return grid(rows, [lw, rest * .34, lw, rest * .33, lw, rest * .33], header=False, extra=[
        ("BACKGROUND", (0, 0), (0, -1), LABELBG), ("BACKGROUND", (2, 0), (2, -2), LABELBG),
        ("BACKGROUND", (4, 0), (4, -2), LABELBG), ("SPAN", (1, 4), (2, 4)), ("SPAN", (3, 4), (5, 4)),
        ("BOX", (3, 4), (5, 4), 1.2, NAVY), ("TOPPADDING", (3, 4), (5, 4), 5), ("BOTTOMPADDING", (3, 4), (5, 4), 5),
        ("LEFTPADDING", (3, 4), (5, 4), 6), ("VALIGN", (0, 4), (2, 4), "TOP")])


def _page1(wo, depts, stages):
    story = [Spacer(1, 1 * mm), _job_info(wo), Spacer(1, 3 * mm)]

    # 1. scope
    story += section(1, "Scope of work / items")
    data = [[P("#", "thc"), P("Type", "thc"), P("Item & description", "th"), P("Qty", "thc"), P("Unit", "thc")]]
    for n, ln in enumerate(wo.lines.all(), 1):
        qty = "" if ln.qty is None else f"{ln.qty:,.3f}".rstrip("0").rstrip(".")
        data.append([P(str(n), "c"), P("WORK" if ln.line_type == "WORK" else "MATERIAL", "tag"), P(e(ln.description)),
                     P(qty or "-", "c"), P(e(ln.unit) or "-", "c")])
    if len(data) == 1:
        data.append([P("-", "c"), P("-", "c"), P("-"), P("-", "c"), P("-", "c")])
    story += [grid(data, [9 * mm, 20 * mm, W - 69 * mm, 20 * mm, 20 * mm]), Spacer(1, 3 * mm)]

    # 2. workflow - one stage per row
    story += section(2, "Project workflow", "people on each stage update it in the workspace")
    data = [[P("#", "thc"), P("Stage", "th"), P("Description", "th"), P("Responsible", "th"), P("Start", "thc"),
             P("End", "thc"), P("Status", "thc")]]
    for st in stages:
        status = {"DONE": "Done", "IN_PROGRESS": "In progress"}.get(st.status, "Not started")
        names = st.people_names
        data.append([P(str(st.number), "c"), P(f"<b>{e(st.name)}</b>"), P(e(st.description), "s"),
                     P(e(", ".join(names)) if names else "-"),
                     P(d(getattr(st, "eff_start", st.start_date)), "c"), P(d(st.target_date), "c"),
                     tick(status, st.status == "DONE", 24 * mm)])
    if len(data) == 1:
        data.append([P("-", "c"), P("-"), P("-"), P("-"), P("-", "c"), P("-", "c"), P("-", "c")])
    story += [grid(data, [9 * mm, 56 * mm, W - 9 * mm - 56 * mm - 62 * mm - 40 * mm - 26 * mm, 62 * mm, 20 * mm, 20 * mm,
                          26 * mm]), Spacer(1, 3 * mm)]

    # 3. departments
    story += section(3, "Department responsibilities", "each department ticks its own tasks in the workspace")
    TW = W - 32 * mm - 44 * mm - 36 * mm - 40 * mm - 18 * mm
    data = [[P("Department", "th"), P("PIC", "th"), P("Team", "th"), P("Tasks", "th"), P("Start", "thc"), P("End", "thc"),
             P("Status", "thc")]]
    for dp in depts:
        tasks = dp.tasks()
        cells = [tick(e(x.text), x.state == WOItem.STATE_DONE, TW / 2 - 4 * mm, x.state == WOItem.STATE_NA) for x in tasks]
        g = Table([cells[i:i + 2] + [""] * (2 - len(cells[i:i + 2])) for i in range(0, len(cells), 2)] or [[P("-"), ""]],
                  colWidths=[TW / 2 - 3 * mm] * 2)
        _tight(g)
        done = bool(dp.items.all()) and dp.is_complete
        data.append([P(f"<b>{e(dept_label(dp.team))}</b>"), P(e(dp.pic_label) or "-"),
                     P(e(", ".join(dp.team_names())) or "-", "s"), g, P(d(dp.start_date), "c"),
                     P(d(dp.target_date), "c"), tick("Done", done, 16 * mm)])
    if len(data) == 1:
        data.append([P("-")] * 7)
    story += [grid(data, [32 * mm, 44 * mm, 36 * mm, TW, 20 * mm, 20 * mm, 18 * mm]), Spacer(1, 3 * mm)]

    # 4. instructions & notes
    if wo.instructions or wo.notes:
        nt = grid([[P("Scope & instructions", "th"), P("Notes", "th")],
                   [P(e(wo.instructions) or "-"), P(e(wo.notes) or "-")]], [W / 2, W / 2],
                  extra=[("VALIGN", (0, 1), (-1, -1), "TOP")])
        story.append(KeepTogether(section(4, "Instructions & notes") + [nt]))
    return story


# ------------------------------------------------------------------ page 2

def _page2(wo, depts):
    story = [SpecBreak()]
    n = 5 if (wo.instructions or wo.notes) else 4

    # specification per item
    pending = wo.spec_status != WorkOrder.SPEC_CONFIRMED
    story += section(n, "Specification per item",
                     "customer requirement vs final confirmed" + (" - not confirmed by customer yet" if pending else ""))
    data = [[P("Parameter", "th"), P("Customer requirement (enquiry / PO)", "th"), P("Final specification", "th"),
             P("Changed", "thc"), P("Reason / remarks", "th")]]
    extra = []
    for g in spec_groups(wo):
        if not g["rows"]:
            continue
        extra += [("SPAN", (0, len(data)), (-1, len(data))), ("BACKGROUND", (0, len(data)), (-1, len(data)), LABELBG)]
        data.append([P(e(g["title"]), "grp"), "", "", "", ""])
        for r in g["rows"]:
            data.append([P(f"<b>{e(r.parameter)}</b>"), P(e(r.requirement) or "-"),
                         P(f"<b>{e(r.final)}</b>" if r.final else "-"), Box(r.changed), P(e(r.reason) or "-", "s")])
    if len(data) == 1:
        data.append([P("-"), P("-"), P("-"), P("-", "c"), P("-")])
    half = (W - 48 * mm - 16 * mm - 60 * mm) / 2
    story += [grid(data, [48 * mm, half, half, 16 * mm, 60 * mm], extra=extra + [("ALIGN", (3, 1), (3, -1), "CENTER")]),
              Spacer(1, 3 * mm)]
    n += 1

    # customer confirmation & documents
    docs = list(wo.ref_docs.select_related("attachment"))
    if not pending:
        who = " · ".join(x for x in [e(wo.spec_customer_by), d(wo.spec_customer_date), e(wo.spec_customer_method)]
                         if x and x != "-")
        status_line = (f'Confirmed by customer: <b>{who or "-"}</b> &nbsp;&nbsp;|&nbsp;&nbsp; Recorded by: '
                       f'<b>{e(person(wo.spec_confirmed_by))}</b>')
    else:
        status_line = "Customer confirmation: <b>not received yet</b> (work can go ahead; a later change is made as a revision)"
    block = section(n, "Customer confirmation & documents") + [P(status_line), Spacer(1, 1.5 * mm)]
    if docs:
        dd = [[P("#", "thc"), P("Document", "th"), P("Number / reference", "th"), P("Rev.", "thc"), P("Date", "thc"),
               P("From", "th"), P("File", "th")]]
        dd += [[P(str(i), "c"), P(e(r.document)), P(e(r.reference) or "-", "b"), P(e(r.revision) or "-", "c"),
                P(d(r.doc_date), "c"), P(e(r.source) or "-"),
                P(e(r.attachment.filename) if r.attachment_id and r.attachment else "-", "s")]
               for i, r in enumerate(docs, 1)]
        block.append(grid(dd, [9 * mm, 66 * mm, 62 * mm, 16 * mm, 22 * mm, 42 * mm, W - 217 * mm]))
    story += [KeepTogether(block), Spacer(1, 3 * mm)]
    n += 1

    # quality & documents checklist
    story += section(n, "Quality & documents checklist", "document number in brackets · ticked in the workspace")
    IW = W - 34 * mm - 50 * mm
    cw = IW / 3

    def item(x):
        if x.state == WOItem.STATE_DONE:
            ref = f'<font color="#166534">[{e(x.doc_ref or "done")}]</font>'
        elif x.state == WOItem.STATE_NA:
            ref = '<font color="#6b7280">[N/A]</font>'
        else:
            ref = '<font color="#6b7280">[pending]</font>'
        return _tight(Table([[Box(x.state == WOItem.STATE_DONE, x.state == WOItem.STATE_NA),
                              P(f'{e(x.text)} <font size="6.3">{ref}</font>')]], colWidths=[4.6 * mm, cw - 6 * mm]))
    data = [[P("Department", "th"), P("PIC", "th"), P("Checklist", "th")]]
    for dp in depts:
        checks = dp.checks()
        if not checks:
            continue
        cells = [item(x) for x in checks]
        g = Table([cells[i:i + 3] + [""] * (3 - len(cells[i:i + 3])) for i in range(0, len(cells), 3)],
                  colWidths=[cw - 2 * mm] * 3)
        _tight(g, [("VALIGN", (0, 0), (-1, -1), "TOP")])
        data.append([P(f"<b>{e(dept_label(dp.team))}</b>"), P(e(dp.pic_label) or "-"), g])
    if len(data) == 1:
        data.append([P("-"), P("-"), P("-")])
    story += [grid(data, [34 * mm, 50 * mm, IW]), Spacer(1, 3 * mm)]
    n += 1

    # approval block - names only
    created = d(timezone.localtime(wo.created_at).date() if wo.created_at else None)
    if wo.approved_by and wo.approved_at:
        approved = [P(f"<b>{e(person(wo.approved_by))}</b>"), P(d(timezone.localtime(wo.approved_at).date()), "s")]
    else:
        approved = [P(f"<b>{STATUS_TEXT.get(wo.status, 'Pending')}</b>"), P("Not approved yet", "s")]
    appr = grid([[P("Prepared by", "th"), P("Approved by (GM)", "th"), P("Issued to", "th")],
                 [[P(f"<b>{e(person(wo.created_by))}</b>"), P(created, "s")], approved,
                  [P("<b>All departments in section 3</b>"), P("and the people on each stage (section 2)", "s")]]],
                [W / 3] * 3, extra=[("VALIGN", (0, 1), (-1, -1), "TOP"), ("TOPPADDING", (0, 1), (-1, -1), 4),
                                    ("BOTTOMPADDING", (0, 1), (-1, -1), 4)])
    story.append(KeepTogether(section(n, "Approval") + [appr]))
    return story


def render_project_pdf(wo):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=LM, rightMargin=RM, topMargin=HEADER_H + 4 * mm,
                            bottomMargin=11 * mm, title=f"Work Order {wo.number or 'DRAFT'}", author=COMPANY)
    depts = list(wo.departments.select_related("team", "pic", "pic_person").prefetch_related(
        "members", "other_members", "items"))
    stages = stage_dates(list(wo.wo_stages.prefetch_related("people", "other_people")))
    story = _page1(wo, depts, stages) + _page2(wo, depts)
    doc.build(story, canvasmaker=_canvas_maker(wo))
    return buf.getvalue()
