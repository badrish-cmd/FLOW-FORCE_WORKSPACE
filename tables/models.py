from django.db import models
from django.conf import settings
from employee_management.models import Department

class Table(models.Model):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_new_tables"
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="new_tables"
    )
    is_active = models.BooleanField(default=True)
    job_type = models.CharField(
        max_length=50,
        choices=[("SALES", "Sales"), ("GENERAL", "General"), ("ENGINEER", "Engineer"), ("LIST_PID", "List PID"), ("PERSONAL", "Personal"), ("LOGS", "Logs"), ("PPIC", "PPIC"), ("SITE_VISIT", "Engineer Site Visit")],
        default="GENERAL"
    )
    status_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="Who last inactivated or activated the table")
    status_changed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new:
            if self.job_type == "PERSONAL":
                return
            from .job_types import SYSTEM_COLUMNS
            if self.job_type in SYSTEM_COLUMNS:
                for pos, spec in enumerate(SYSTEM_COLUMNS[self.job_type], 1):
                    name, dtype, mandatory, opts = spec[:4]
                    role = spec[4] if len(spec) > 4 else ""
                    # role columns (Engineer Site Visit) are ordinary columns: renamable, found by their role
                    Column.objects.create(table=self, name=name, data_type=dtype, is_mandatory=mandatory,
                                          is_system_column=not role, position=pos, options=opts, role=role)
                return
            # Create system columns dynamically based on job_type
            if self.job_type == "SALES":
                system_cols = [
                    ("S_NO", "NUMBER", 1),
                    ("DATE", "DATE", 2),
                    ("FOLLOW_UP_DATE", "DATE", 3),
                    ("CUSTOMER_NAME", "TEXT", 4),
                    ("INITIAL_MAIL", "TEXT", 5),
                    ("ALERT_MAIL", "TEXT", 6),
                ]
            elif self.job_type == "LIST_PID":
                system_cols = [
                    ("S_NO", "NUMBER", 1),
                    ("ENQUIRY_NO", "TEXT", 2),
                    ("QUOTATION_NO", "TEXT", 3),
                    ("PID", "TEXT", 4),
                    ("NEW_PID_NO", "TEXT", 5),
                    ("SALES_ORDER", "TEXT", 6),
                    ("PO", "TEXT", 7),
                    ("DATE", "DATE", 8),
                    ("FFE_SINGAPORE", "TEXT", 9),
                    ("COMPANY_NAME", "TEXT", 10),
                    ("DESCRIPTION", "TEXT", 11),
                    ("QTY", "NUMBER", 12),
                    ("DUE_DATE_CUSTOMER", "DATE", 13),
                    ("DUE_DATE_FLOW_FORCE", "DATE", 14),
                    ("PROJECT", "TEXT", 15),
                    ("STATUS", "TEXT", 16),
                    ("INITIAL_MAIL", "TEXT", 17),
                    ("ALERT_MAIL", "TEXT", 18),
                ]
            elif self.job_type == "LOGS":
                system_cols = [
                    ("S_NO", "NUMBER", 1),
                    ("ISSUE_DATE", "DATE", 2),
                    ("RETURN_DATE", "DATE", 3),
                    ("DAYS_OVERDUE", "NUMBER", 4),
                    ("TOOL_NAME", "TEXT", 5),
                    ("STATUS", "DROPDOWN", 6),
                    ("ISSUED_TO", "TEXT", 7),
                    ("RECEIVED_BY", "TEXT", 8),
                    ("INITIAL_MAIL", "TEXT", 9),
                    ("ALERT_MAIL", "TEXT", 10),
                ]
            else:
                system_cols = [
                    ("S_NO", "NUMBER", 1),
                    ("DATE", "DATE", 2),
                    ("DUE_DATE", "DATE", 3),
                    ("TASK_NAME", "TEXT", 4),
                    ("INITIAL_MAIL", "TEXT", 5),
                    ("ALERT_MAIL", "TEXT", 6),
                ]
            is_sys = (self.job_type not in ["LIST_PID", "GENERAL"])
            is_mand = (self.job_type not in ["LIST_PID", "GENERAL"])
            for name, dtype, pos in system_cols:
                opts = "Returned,Not Returned" if (name == "STATUS" and self.job_type == "LOGS") else None
                Column.objects.create(
                    table=self,
                    name=name,
                    data_type=dtype,
                    is_mandatory=is_mand,
                    is_system_column=is_sys,
                    position=pos,
                    options=opts
                )
            if self.job_type == "ENGINEER":
                Column.objects.create(
                    table=self,
                    name="PID",
                    data_type="TEXT",
                    is_mandatory=False,
                    is_system_column=True,
                    position=7
                )

class Column(models.Model):
    DATA_TYPE_CHOICES = [
        ("TEXT", "Text"),
        ("NUMBER", "Number"),
        ("DATE", "Date"),
        ("DATETIME", "Datetime"),
        ("CHECKBOX", "Checkbox"),
        ("DROPDOWN", "Dropdown"),
        ("USER", "Employee/User"),
        ("TIME", "Time"),
        ("FILE", "File upload"),
    ]

    table = models.ForeignKey(
        Table,
        on_delete=models.CASCADE,
        related_name="columns",
        db_column="table_fk"
    )
    name = models.CharField(max_length=255)
    data_type = models.CharField(
        max_length=50,
        choices=DATA_TYPE_CHOICES,
        default="TEXT"
    )
    is_mandatory = models.BooleanField(default=False)
    is_system_column = models.BooleanField(default=False)
    position = models.PositiveIntegerField(default=0)
    options = models.TextField(blank=True, null=True, help_text="Comma-separated options for dropdown")
    is_filterable = models.BooleanField(default=False)
    # what the column is used for, kept when the column is renamed (e.g. "visit_end" -> report due date)
    role = models.CharField(max_length=40, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.table.name} - {self.name}"

class Row(models.Model):
    table = models.ForeignKey(
        Table,
        on_delete=models.CASCADE,
        related_name="rows",
        db_column="table_fk"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_new_rows"
    )
    is_archived = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"Row {self.id} in {self.table.name}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from django.core.cache import cache
        from django.utils import timezone
        today_str = timezone.localdate().isoformat()
        cache.delete(f"table_stats_{self.table_id}_{today_str}")

    def delete(self, *args, **kwargs):
        table_id = self.table_id
        super().delete(*args, **kwargs)
        from django.core.cache import cache
        from django.utils import timezone
        today_str = timezone.localdate().isoformat()
        cache.delete(f"table_stats_{table_id}_{today_str}")

class CellValue(models.Model):
    row = models.ForeignKey(
        Row,
        on_delete=models.CASCADE,
        related_name="cells",
        db_column="row_fk"
    )
    column = models.ForeignKey(
        Column,
        on_delete=models.CASCADE,
        related_name="cells",
        db_column="column_fk",
        db_index=True
    )
    value = models.JSONField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="updated_cells"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("row", "column")]
        indexes = [
            models.Index(fields=["column", "row"]),
        ]

    def __str__(self):
        return f"Cell {self.row_id}:{self.column_id} = {self.value}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from django.core.cache import cache
        from django.utils import timezone
        today_str = timezone.localdate().isoformat()
        if self.row_id:
            try:
                table_id = self.row.table_id
                cache.delete(f"table_stats_{table_id}_{today_str}")
            except Exception:
                pass

    def delete(self, *args, **kwargs):
        try:
            table_id = self.row.table_id
        except Exception:
            table_id = None
        super().delete(*args, **kwargs)
        if table_id:
            from django.core.cache import cache
            from django.utils import timezone
            today_str = timezone.localdate().isoformat()
            cache.delete(f"table_stats_{table_id}_{today_str}")

class TableAccess(models.Model):
    ACCESS_LEVEL_CHOICES = [
        ("VIEW", "View Only"),
        ("EDIT", "Edit cells"),
        ("ADMIN", "Full Admin"),
    ]

    table = models.ForeignKey(
        Table,
        on_delete=models.CASCADE,
        related_name="access_rules",
        db_column="table_fk"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="table_accesses"
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="table_accesses"
    )
    access_level = models.CharField(
        max_length=50,
        choices=ACCESS_LEVEL_CHOICES,
        default="VIEW"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("table", "user"), ("table", "department")]

    def __str__(self):
        target = f"User {self.user.email}" if self.user else f"Dept {self.department.name}"
        return f"{self.table.name} access for {target} -> {self.access_level}"

class ColumnAccess(models.Model):
    ACCESS_LEVEL_CHOICES = [
        ("HIDDEN", "Hidden"),
        ("READ_ONLY", "Read Only"),
        ("EDITABLE", "Editable"),
    ]

    column = models.ForeignKey(
        Column,
        on_delete=models.CASCADE,
        related_name="access_rules",
        db_column="column_fk"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="column_accesses"
    )
    access_level = models.CharField(
        max_length=50,
        choices=ACCESS_LEVEL_CHOICES,
        default="EDITABLE"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("column", "user")]

    def __str__(self):
        return f"{self.column.name} access for {self.user.email} -> {self.access_level}"


def _cell_file_path(instance, filename):
    return f"table_files/{instance.row.table_id}/{instance.row_id}/{filename}"


class CellFile(models.Model):
    """A file uploaded into a FILE column cell (several per cell)."""
    row = models.ForeignKey(Row, on_delete=models.CASCADE, related_name="files")
    column = models.ForeignKey(Column, on_delete=models.CASCADE, related_name="files")
    file = models.FileField(upload_to=_cell_file_path, max_length=500)
    name = models.CharField(max_length=255)
    size = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    # Site visit reports live on the Synology NAS: the server copy is kept only until the upload succeeds
    SYNC_LOCAL, SYNC_PENDING, SYNC_SYNCED, SYNC_FAILED = "LOCAL", "PENDING", "SYNCED", "FAILED"
    sync_status = models.CharField(max_length=10, default=SYNC_LOCAL, db_index=True)
    nas_path = models.CharField(max_length=1000, blank=True, default="")
    sync_error = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["uploaded_at", "id"]
