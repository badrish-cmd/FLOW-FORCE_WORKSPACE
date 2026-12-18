"""Sales Follow-up: one row per enquiry (Zoho CRM deal), with its quote status and the daily follow-up log.
No prices, no mails sent."""
from django.conf import settings
from django.db import models


class FollowupAccess(models.Model):
    """Admins and Super Admins always have full access and need no row here."""
    LEVEL_USER = "USER"
    LEVEL_MANAGER = "MANAGER"
    LEVEL_CHOICES = [
        (LEVEL_USER, "User - records follow-ups"),
        (LEVEL_MANAGER, "Manager - monitoring, can correct any entry"),
    ]
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sales_followup_access")
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES)
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)


class FollowupAccessChange(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    old_level = models.CharField(max_length=20, blank=True)
    new_level = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class CrmConnection(models.Model):
    """Read-only Zoho CRM connection of one company (set up with 'Connect Zoho CRM' on Team Access)."""
    company = models.CharField(max_length=5, default="FFI", unique=True)
    refresh_token = models.TextField(blank=True)
    access_token = models.TextField(blank=True)
    access_token_expires_at = models.DateTimeField(null=True, blank=True)
    api_domain = models.CharField(max_length=200, blank=True)
    connected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    connected_at = models.DateTimeField(null=True, blank=True)
    last_pull_at = models.DateTimeField(null=True, blank=True)
    last_pull_ok = models.BooleanField(default=False)
    last_pull_message = models.TextField(blank=True)

    @classmethod
    def get(cls, company="FFI"):
        obj, _ = cls.objects.get_or_create(company=company)
        return obj

    @property
    def is_connected(self):
        return bool(self.refresh_token)


class SalesFollowup(models.Model):
    """One row per enquiry: the Zoho CRM deal (pulled daily) plus the workspace / Zoho Books quotes made for it."""
    STATUS_WAITING = "WAITING"
    STATUS_FOLLOWED_UP = "FOLLOWED_UP"
    STATUS_REVIEWING = "REVIEWING"
    STATUS_NEGOTIATION = "NEGOTIATION"
    STATUS_PO_EXPECTED = "PO_EXPECTED"
    STATUS_WON = "WON"
    STATUS_LOST = "LOST"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_ACTIVITY = "ACTIVITY"
    STATUS_CHOICES = [
        (STATUS_WAITING, "Waiting for update"),
        (STATUS_FOLLOWED_UP, "Followed up"),
        (STATUS_REVIEWING, "Customer reviewing / no reply yet"),
        (STATUS_NEGOTIATION, "Negotiation / revised quote asked"),
        (STATUS_PO_EXPECTED, "PO expected"),
        (STATUS_WON, "PO received (Won)"),
        (STATUS_LOST, "Lost / not interested"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_ACTIVITY, "Activity (from sales table)"),
    ]
    # what a follow-up can be marked as (one per follow-up)
    ENTRY_STATUSES = [(STATUS_REVIEWING, "Customer reviewing / no reply yet"),
                      (STATUS_NEGOTIATION, "Negotiation / revised quote asked"),
                      (STATUS_PO_EXPECTED, "PO expected"),
                      (STATUS_WON, "PO received (Won)"),
                      (STATUS_LOST, "Lost / not interested")]
    CLOSED = (STATUS_WON, STATUS_LOST, STATUS_CANCELLED)

    company = models.CharField(max_length=5, default="FFI", db_index=True)
    enquiry_no = models.CharField(max_length=100, db_index=True)
    customer_name = models.CharField(max_length=255, blank=True)

    # Zoho CRM deal (filled by the daily pull)
    crm_id = models.CharField(max_length=30, blank=True, db_index=True)
    deal_name = models.CharField(max_length=255, blank=True)
    owner_name = models.CharField(max_length=120, blank=True, db_index=True)
    owner_email = models.CharField(max_length=254, blank=True)
    crm_stage = models.CharField(max_length=60, blank=True, db_index=True)
    product_group = models.CharField(max_length=100, blank=True)
    sales_referral = models.CharField(max_length=60, blank=True)
    closing_date = models.DateField(null=True, blank=True)
    crm_created = models.DateField(null=True, blank=True, db_index=True)
    crm_removed = models.BooleanField(default=False, help_text="No longer found in Zoho CRM")
    pulled_at = models.DateTimeField(null=True, blank=True)

    # Quotes
    quote_made = models.BooleanField(default=False, db_index=True)
    quote_numbers = models.CharField(max_length=255, blank=True, help_text="Workspace and Zoho Books quotation numbers")
    books_numbers = models.CharField(max_length=255, blank=True, help_text="Zoho Books estimates found by the daily pull")
    quote = models.ForeignKey("vendor_quotes.VendorQuote", null=True, blank=True, on_delete=models.SET_NULL, related_name="sales_followups")
    revision = models.ForeignKey("vendor_quotes.QuoteRevision", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    vendor_name = models.CharField(max_length=200, blank=True)
    revision_label = models.CharField(max_length=20, blank=True)
    zoho_number = models.CharField(max_length=60, blank=True)
    zoho_deleted = models.BooleanField(default=False, help_text="The quotation was deleted in Zoho Books")
    approved_at = models.DateTimeField(null=True, blank=True)

    # added by hand on My Enquiries (missing in the CRM); merged when the deal shows up in Zoho CRM
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_WAITING, db_index=True)
    next_followup_date = models.DateField(null=True, blank=True, db_index=True)
    last_followup_date = models.DateField(null=True, blank=True)
    followup_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-crm_created", "-approved_at"]
        constraints = [models.UniqueConstraint(fields=["company", "enquiry_no"], name="sf_one_row_per_enquiry")]

    def __str__(self):
        return self.enquiry_no

    @property
    def is_open(self):
        return self.status not in self.CLOSED

    @property
    def is_marketing(self):
        return self.owner_email.lower() == "mktg@flow-force.com" or self.owner_name.lower().startswith("marketing")

    @property
    def follow_up_with(self):
        """Who she chases for this enquiry."""
        from django.conf import settings as s
        if self.is_marketing:
            return list(getattr(s, "SALES_FOLLOWUP_MARKETING_CONTACTS", ["Adhika", "Linda", "Uma sir"]))
        if not self.quote_made:
            return list(getattr(s, "SALES_FOLLOWUP_NO_QUOTE_CONTACTS", ["Uma sir", "Priyanka"]))
        return [self.owner_name or "Sales team"]


class SalesOwner(models.Model):
    """Which Workspace user handles the CRM deals of a deal owner (e.g. Reyza Susanto -> Lia, Marketing -> Adhika)."""
    company = models.CharField(max_length=5, default="FFI")
    crm_owner = models.CharField(max_length=120, help_text="Deal owner name as in Zoho CRM")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sales_owner_links")

    class Meta:
        ordering = ["company", "crm_owner"]
        constraints = [models.UniqueConstraint(fields=["company", "crm_owner"], name="sf_one_user_per_crm_owner")]

    def __str__(self):
        return f"{self.company} {self.crm_owner} -> {self.user}"


class FollowupEntry(models.Model):
    SOURCE_FORM, SOURCE_TABLE = "FORM", "TABLE"
    CHANNEL_CHOICES = [("EMAIL", "Email"), ("WHATSAPP", "WhatsApp"), ("CALL", "Call"), ("MEETING", "Meeting"), ("OTHER", "Other")]

    followup = models.ForeignKey(SalesFollowup, on_delete=models.CASCADE, related_name="entries")
    date = models.DateField()
    contacted = models.CharField(max_length=255, help_text="Who she followed up with")
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="EMAIL")
    update_text = models.TextField("Update received", blank=True)
    status = models.CharField(max_length=20, choices=SalesFollowup.STATUS_CHOICES)
    next_date = models.DateField(null=True, blank=True)
    # FORM = logged in Sales Follow-up; TABLE = copied from a sales person's activity table (row with an enquiry no.)
    source = models.CharField(max_length=10, default="FORM", db_index=True)
    source_row_id = models.IntegerField(null=True, blank=True, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date", "-created_at"]


class FollowupLog(models.Model):
    followup = models.ForeignKey(SalesFollowup, null=True, blank=True, on_delete=models.SET_NULL, related_name="logs")
    label = models.CharField(max_length=200, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
