"""Who handles which CRM deal owner's enquiries (agreed Dec 2026)."""
from django.db import migrations

MAP = [
    ("FFI", "Eva Krisda", "sales@flow-force.com"),
    ("FFI", "Esthie Engela", "esthie.engela@flow-force.com"),
    ("FFI", "Marketing", "info@flow-force.com"),
    ("FFI", "Badrish K", "umapathi@flow-force.com"),
    ("FFI", "Umapathi Umapathi", "umapathi@flow-force.com"),
    ("FFI", "Chaithra C", "umapathi@flow-force.com"),
    ("FFE", "Esthie Engela", "esthie.engela@flow-force.com"),
    ("FFE", "Lia Afrianti", "sales@flowforceengineering.com"),
    ("FFE", "Reyza Susanto", "sales@flowforceengineering.com"),
    ("FFE", "Tim Marketing", "info@flow-force.com"),
    ("FFE", "Badrish krishnakumar", "umapathi@flow-force.com"),
]


def forward(apps, schema_editor):
    from django.conf import settings
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    SalesOwner = apps.get_model("sales_followup", "SalesOwner")
    for company, owner, email in MAP:
        u = User.objects.filter(email__iexact=email).first()
        if u:
            SalesOwner.objects.get_or_create(company=company, crm_owner=owner, defaults={"user": u})


class Migration(migrations.Migration):
    dependencies = [("sales_followup", "0007_sales_owner_entries")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
