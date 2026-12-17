from celery import shared_task


@shared_task
def push_cell_file_to_nas(cell_file_id):
    from .nas import push
    push(cell_file_id)


@shared_task
def retry_pending_cell_files():
    """Every 10 minutes: push site visit files that are still waiting for the NAS."""
    from .models import CellFile
    from .nas import push
    for cid in CellFile.objects.filter(sync_status=CellFile.SYNC_PENDING).values_list("id", flat=True)[:50]:
        push(cid)
