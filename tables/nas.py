"""Push site visit report files to the Synology NAS (same connection as Tickets).

Folder: <SYNOLOGY_ROOT>/<Customer>/<visit start date> ENQ-<enquiry no.> PID <pid>   (PID left out when empty)
The copy on our server is deleted once the file is on the NAS; files on the NAS are never deleted from here.
"""
import logging
import re
import os
import posixpath

from django.utils import timezone

logger = logging.getLogger(__name__)


def uses_nas(row):
    return getattr(row.table, "job_type", "") == "SITE_VISIT"


def visit_folder(row):
    from tickets.services.synology import _root_path, sanitize_path_segment
    from . import site_visit
    vals = {}
    for cell in row.cells.select_related("column").all():
        if cell.column.role:
            vals[cell.column.role] = cell.value
    customer = sanitize_path_segment(str(vals.get("customer") or "General").strip(), keep_spaces=True)
    day = site_visit.parse_date(vals.get("visit_start")) or timezone.localdate()
    pid = re.sub(r"^\s*PID[\s.:#-]*", "", str(vals.get("pid") or ""), flags=re.I).strip()   # "PID 1846" -> "1846"
    enq = str(vals.get("enquiry") or "").strip().replace("/", "-").replace("\\", "-")
    if enq and not enq.upper().startswith("ENQ"):
        enq = "ENQ-" + enq
    name = f"{day:%Y-%m-%d}" + (f" {enq}" if enq else "") + (f" PID {pid}" if pid else "")
    name = sanitize_path_segment(name, max_length=120, keep_spaces=True)
    root = _root_path()
    folder = posixpath.normpath(posixpath.join(root, customer, name))
    if not folder.startswith(root + "/"):
        raise ValueError("NAS folder escapes SYNOLOGY_ROOT")
    return folder


def push(cell_file_id):
    """Upload one file to the NAS; returns True when it is there."""
    from tickets.services import synology
    from .models import CellFile
    from . import site_visit
    cf = CellFile.objects.select_related("row__table", "column").filter(pk=cell_file_id).first()
    if not cf or cf.sync_status == CellFile.SYNC_SYNCED:
        return bool(cf)
    if not synology.is_configured():
        cf.sync_status, cf.sync_error = CellFile.SYNC_PENDING, "Synology is not configured"
        cf.save(update_fields=["sync_status", "sync_error"])
        return False
    try:
        local = cf.file.path
    except Exception:
        local = ""
    if not local or not os.path.exists(local):
        cf.sync_status, cf.sync_error = CellFile.SYNC_FAILED, "Server copy not found"
        cf.save(update_fields=["sync_status", "sync_error"])
        return False
    try:
        folder = visit_folder(cf.row)
        stem, ext = os.path.splitext(cf.name)
        filename = f"{stem}_{cf.id}{ext}"            # never clashes with a file already on the NAS
        remote = synology.get_synology_client().upload_file(local, folder, filename)
    except Exception as e:                          # NAS offline / login problem: retried every 10 minutes
        logger.warning("Site visit file %s not pushed to Synology: %s", cf.id, e)
        cf.sync_status, cf.sync_error = CellFile.SYNC_PENDING, str(e)[:1000]
        cf.save(update_fields=["sync_status", "sync_error"])
        return False
    cf.nas_path, cf.sync_status, cf.sync_error = remote, CellFile.SYNC_SYNCED, ""
    cf.save(update_fields=["nas_path", "sync_status", "sync_error"])
    try:
        cf.file.delete(save=True)                   # remove the copy on our server
    except Exception as e:
        logger.warning("Could not remove server copy of %s: %s", cf.id, e)
    site_visit.refresh_file_cell(cf.row, cf.column)
    return True


def open_stream(cf):
    """(iterator, None) for a file on the NAS."""
    from tickets.services import synology
    resp = synology.get_synology_client().download_file_stream(cf.nas_path)
    return resp.iter_content(chunk_size=65536)
