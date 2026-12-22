from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _


class Campaign(models.Model):
    """
    A bulk or targeted SMS broadcast campaign sent to contacts.
    Supports targeting multiple contact lists, filtering by custom fields/stage,
    and immediate or future scheduled delivery.
    """
    class Status(models.TextChoices):
        DRAFT = "draft", _("Draft")
        SCHEDULED = "scheduled", _("Scheduled")
        SENDING = "sending", _("Sending")
        PAUSED = "paused", _("Paused")
        COMPLETED = "completed", _("Completed")
        CANCELLED = "cancelled", _("Cancelled")

    class Kind(models.TextChoices):
        STANDARD = "standard", _("Normal")
        # Keeps texting every new lead of one category that arrives in a connected CRM, until paused / deleted
        CONTINUOUS = "continuous", _("Continuous")

    class AIMode(models.TextChoices):
        DEFAULT = "default", _("Default AI Assistant")
        CUSTOM = "custom", _("Custom Campaign Playbook")
        OFF = "off", _("Turn AI Off (Human Only)")

    organization = models.ForeignKey(
        "core.Organization",
        on_delete=models.CASCADE,
        related_name="campaigns",
    )
    name = models.CharField(
        max_length=200,
        help_text=_("Campaign name or objective (e.g. 'Fall Insurance Review')"),
    )
    phone_number = models.ForeignKey(
        "messaging.PhoneNumber",
        on_delete=models.PROTECT,
        related_name="campaigns",
        help_text=_("The business phone number sending this campaign"),
    )
    message_template = models.TextField(
        help_text=_("Message text with optional merge tags like {{ first_name }}, {{ last_name }}"),
    )
    lists = models.ManyToManyField(
        "contacts.ContactList",
        blank=True,
        related_name="campaigns",
        help_text=_("Target contact lists"),
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.STANDARD, db_index=True)
    # Continuous campaigns: where the leads come from and which category of leads this campaign texts
    lead_source = models.ForeignKey(
        "campaigns.LeadSource", on_delete=models.PROTECT, null=True, blank=True, related_name="campaigns",
    )
    lead_category = models.CharField(max_length=80, blank=True, default="")
    # 0 = new leads as they arrive (in a "new" status). N = every lead (any status) on the day it turns exactly
    # N days old, counted from the day it entered the CRM
    lead_age_days = models.PositiveSmallIntegerField(default=0)
    # Continuous campaigns on a schedule: texts only go out on these weekdays (0 = Monday ... 6 = Sunday), in the
    # hour starting at send_time in send_zone. Empty = send as soon as a lead is queued (within texting hours)
    send_weekdays = models.JSONField(default=list, blank=True)
    send_time = models.TimeField(null=True, blank=True)
    send_zone = models.CharField(max_length=40, blank=True, default="")
    # The composer's "Text leads who were already contacted?" answer. False: a lead who already got a text from us
    # (another campaign, one-on-one from the inbox, AI, automation) is skipped here. None (old / auto-made
    # campaigns, follow-up days): everyone is texted, as before
    recontact_leads = models.BooleanField(
        null=True, blank=True,
        help_text=_("Text leads who were already contacted before? No: they're skipped in this campaign"))
    filter_criteria = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Optional custom field filters (e.g. {'stage': 'Intake'})"),
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    scheduled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Scheduled date & time to start sending (empty = immediate)"),
    )
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_campaigns",
    )

    # Campaign-Specific AI Assistant Playbook & Goal
    ai_mode = models.CharField(
        max_length=20,
        choices=AIMode.choices,
        default=AIMode.DEFAULT,
        help_text=_("How the AI Assistant should handle customer replies to this campaign"),
    )
    ai_campaign_goal = models.TextField(
        blank=True,
        default="",
        help_text=_("Specific objective for replies to this campaign (e.g. 'Qualify homeowners for switching insurance')"),
    )
    ai_qualification_questions = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Custom qualification questions list for this campaign"),
    )
    ai_special_instructions = models.TextField(
        blank=True,
        default="",
        help_text=_("Specific offer details or guardrails (e.g. 'Mention the $450 bundling discount')"),
    )

    # Denormalized counter metrics
    total_recipients = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    delivered_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    opt_out_count = models.PositiveIntegerField(default=0)

    # Follow-ups (Relaunch): the first campaign keeps the plan (CampaignFollowUp rows) and the send hour; each
    # follow-up day that goes out is its own campaign with parent = the first one and followup_day = its day
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, blank=True, related_name="followup_runs")
    followup_day = models.PositiveSmallIntegerField(null=True, blank=True)
    followup_hour = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text=_("Follow-ups go out in this hour (8 = 8-9 AM ... 17 = 5-6 PM)"))
    followup_zone = models.CharField(
        max_length=40, blank=True, default="", help_text=_("Blank: each lead's own time zone"))
    followups_launched_at = models.DateTimeField(null=True, blank=True)
    followups_stopped_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "status"], name="idx_camp_org_status"),
            models.Index(fields=["status", "scheduled_at"], name="idx_camp_status_sched"),
        ]

    def clean(self):
        super().clean()
        if self.phone_number_id and self.organization_id:
            if self.phone_number.organization_id != self.organization_id:
                raise ValidationError({"phone_number": _("Sender phone number must belong to your business.")})

    @property
    def is_continuous(self) -> bool:
        return self.kind == self.Kind.CONTINUOUS

    @property
    def progress_percent(self) -> int:
        if not self.total_recipients:
            return 0
        # sent_count already includes the failed ones (dispatched = sent, delivered or failed)
        processed = self.sent_count + self.skipped_count
        return min(100, int((processed / self.total_recipients) * 100))

    def recipient_status_counts(self) -> dict[str, int]:
        """How many recipients are in each status (every status listed, 0 if none), plus "all": the
        recipients list's tabs."""
        from django.db.models import Count
        by_status = dict(self.recipients.order_by().values("status").annotate(n=Count("id")).values_list("status", "n"))
        counts = {value: by_status.get(value, 0) for value in CampaignRecipient.Status.values}
        counts["all"] = sum(by_status.values())
        return counts

    @property
    def no_receipt_count(self) -> int:
        """Sent, but the carrier never confirmed delivered or failed (some carriers don't send receipts)."""
        return max(0, self.sent_count - self.delivered_count - self.failed_count)

    @property
    def delivery_rate(self) -> int:
        if not self.sent_count:
            return 0
        return min(100, int((self.delivered_count / self.sent_count) * 100))

    def __str__(self):
        return f"{self.name} ({self.get_status_display()}) - {self.organization.name}"


class CampaignRecipient(models.Model):
    """
    A single target recipient within a campaign.
    Tracks personalized message text, compliance checks, and delivery outcomes.
    """
    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        QUEUED = "queued", _("Queued")
        SENT = "sent", _("Sent")
        DELIVERED = "delivered", _("Delivered")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    campaign = models.ForeignKey(
        Campaign,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    contact = models.ForeignKey(
        "contacts.Contact",
        on_delete=models.CASCADE,
        related_name="campaign_receipts",
    )
    message = models.ForeignKey(
        "messaging.Message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="campaign_recipient",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    skip_reason = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=_("Reason if skipped (e.g. 'Not opted in', 'Opted out')"),
    )
    personalized_body = models.TextField(blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    # When a batch claimed it for sending: a claim that never sent (crashed run) is released after a while
    queued_at = models.DateTimeField(null=True, blank=True)
    # Follow-ups: not before this moment (the lead's send hour, spread over its first 10 minutes); a text still
    # waiting after send_before moves to the same hour the next day
    send_after = models.DateTimeField(null=True, blank=True)
    send_before = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "contact"],
                name="unique_campaign_recipient",
            )
        ]
        indexes = [
            models.Index(fields=["campaign", "status"], name="idx_recip_camp_status"),
        ]

    @property
    def failure_reason(self) -> tuple[str, str]:
        """Why it failed, in plain words: (short reason, detail). From the carrier's error code when there is one."""
        from messaging.sms_errors import explain_failure
        code = getattr(self.message, "error_code", "") if self.message_id else ""
        return explain_failure(code, self.error_message)

    def __str__(self):
        return f"Recipient {self.contact.phone} for Campaign #{self.campaign_id} ({self.status})"


class CampaignFollowUp(models.Model):
    """One follow-up day of a campaign's Relaunch plan: on `day` days after the first text, leads that are still
    silent (no reply, no opt-out, no stage that means a person took over) get `message_template`."""
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="followups")
    position = models.PositiveSmallIntegerField()
    day = models.PositiveSmallIntegerField()
    enabled = models.BooleanField(default=True)
    message_template = models.TextField(blank=True, default="")
    run = models.OneToOneField(Campaign, on_delete=models.SET_NULL, null=True, blank=True, related_name="followup_of")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "position"], name="unique_followup_position"),
        ]

    def __str__(self):
        return f"Day {self.day} follow-up of campaign #{self.campaign_id}"


class TemplateCategory(models.Model):
    """
    Organization-scoped categories for organizing SMS Templates.
    Allows creating, renaming, and deleting any category freely (including defaults).
    """
    organization = models.ForeignKey(
        "core.Organization",
        on_delete=models.CASCADE,
        related_name="template_categories",
    )
    slug = models.CharField(max_length=50)
    name = models.CharField(max_length=80)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug"],
                name="unique_template_category_per_org",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.slug})"


class CampaignTemplate(models.Model):
    """
    Reusable message templates for broadcast campaigns, follow-ups, and quick replies.
    Supports merge tags like {{ first_name }}, {{ last_name }}, {{ business_name }}, {{ phone }}.
    """
    class Category(models.TextChoices):
        MARKETING = "marketing", _("Marketing & Broadcasts")
        QUICK_REPLY = "quick_reply", _("Quick Replies")
        FOLLOW_UP = "follow_up", _("Lead Follow-up")
        TRANSACTIONAL = "transactional", _("Transactional & Reminders")
        BIRTHDAY = "birthday", _("Birthday")
        RENEWALS = "renewals", _("Renewals")

    organization = models.ForeignKey(
        "core.Organization",
        on_delete=models.CASCADE,
        related_name="campaign_templates",
    )
    name = models.CharField(max_length=150)
    category = models.CharField(
        max_length=50,
        default=Category.MARKETING,
    )
    body = models.TextField(
        help_text=_("Message copy supporting merge tags like {{ first_name }}, {{ last_name }}, {{ business_name }}"),
    )
    is_default = models.BooleanField(
        default=False,
        help_text=_("Whether this is a system default starter template"),
    )
    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_campaign_templates",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "name"]
        indexes = [
            models.Index(fields=["organization", "category"]),
        ]

    @property
    def category_display(self) -> str:
        cat = TemplateCategory.objects.filter(
            organization_id=self.organization_id,
            slug=self.category,
        ).first()
        if cat:
            return cat.name
        for code, label in self.Category.choices:
            if code == self.category:
                return str(label)
        return self.category.replace("_", " ").title()

    def __str__(self):
        return f"{self.name} ({self.category_display})"

    @property
    def character_count(self) -> int:
        return len(self.body)

    @property
    def segment_count(self) -> int:
        length = len(self.body)
        if length <= 160:
            return 1 if length > 0 else 0
        return (length + 152) // 153

    @property
    def merge_tags(self) -> list:
        import re
        matches = re.findall(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", self.body)
        return sorted(list(set(matches)))


MessageTemplate = CampaignTemplate


class Automation(models.Model):
    """
    Texts that go out by themselves every year on a date in each contact's record: the column you pick (a birthday,
    a policy expiration, any date column, or a date on their quote request). It can send several texts for the same
    date (its steps: e.g. 30 days before, 7 days before, on the day). Same rules as campaigns: opted-in contacts only,
    quiet hours / state rules, a STOP line. Each text goes to a contact once per occasion (so once a year).
    """

    organization = models.ForeignKey("core.Organization", on_delete=models.CASCADE, related_name="automations")
    name = models.CharField(max_length=150)
    date_field = models.CharField(
        max_length=100, help_text=_("The contact column with the date: a field key (e.g. birthdate), or "
                                    "quote:<name> for a date on the lead's quote request"))
    send_time = models.TimeField(help_text=_("When on the sending day, in the contact's own time"))
    phone_number = models.ForeignKey(
        "messaging.PhoneNumber", on_delete=models.SET_NULL, null=True, blank=True, related_name="automations",
        help_text=_("Empty: the workspace's default number"))
    lists = models.ManyToManyField(
        "contacts.ContactList", blank=True, related_name="automations",
        help_text=_("Only contacts in these lists (none: every opted-in contact)"))
    stop_on_reply = models.BooleanField(
        default=True, help_text=_("A contact who replies to one of its texts doesn't get the later ones (that year)"))
    reply_instructions = models.TextField(
        blank=True, default="",
        help_text=_("How Gemma should handle a reply to these texts (e.g. after a birthday wish: thank them, don't "
                    "pitch unless they ask)"))
    is_active = models.BooleanField(default=False, help_text=_("Off: saved, but nothing is sent"))
    last_scan_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        "core.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="automations_created")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name} ({self.date_field})"


class AutomationStep(models.Model):
    """One of an automation's texts: how many days before the date it goes out, and what it says."""

    automation = models.ForeignKey(Automation, on_delete=models.CASCADE, related_name="steps")
    days_before = models.PositiveSmallIntegerField(default=0, help_text=_("0 = on the date"))
    message_template = models.TextField()

    class Meta:
        ordering = ["-days_before", "id"]                    # in the order they go out: 30, 7, then on the day
        constraints = [
            models.UniqueConstraint(fields=["automation", "days_before"], name="one_automation_step_per_day"),
        ]

    def __str__(self):
        return f"{self.automation_id}: {self.label}"

    @property
    def label(self) -> str:
        if not self.days_before:
            return "On the date"
        return f"{self.days_before} day{'s' if self.days_before != 1 else ''} before"


class RealAutomationSends(models.Manager):
    """Leaves out 🧪 test sends: they never count as sent, show in Activity or stop the real yearly text."""

    def get_queryset(self):
        return super().get_queryset().filter(is_test=False)


class AutomationSend(models.Model):
    """One automation text for one contact and one occasion (this year's birthday / renewal): never twice.
    A 🧪 test from the automation form is kept too (is_test), only so Gemma knows what the test text was."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Waiting for its time")
        SENT = "sent", _("Sent")
        SKIPPED = "skipped", _("Skipped")
        FAILED = "failed", _("Failed")

    automation = models.ForeignKey(Automation, on_delete=models.CASCADE, related_name="sends")
    step = models.ForeignKey(AutomationStep, on_delete=models.CASCADE, related_name="sends")
    contact = models.ForeignKey("contacts.Contact", on_delete=models.CASCADE, related_name="automation_sends")
    occasion = models.DateField(help_text=_("This year's date (birthday, renewal...) this text is for"))
    send_on = models.DateField(help_text=_("The day it goes out, in the contact's own time"))
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    skip_reason = models.CharField(max_length=255, blank=True, default="")
    body = models.TextField(blank=True, default="")
    message = models.ForeignKey("messaging.Message", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    sent_at = models.DateTimeField(null=True, blank=True)
    is_test = models.BooleanField(default=False, help_text=_("A 🧪 test from the automation form, not a real send"))
    created_at = models.DateTimeField(auto_now_add=True)

    objects = RealAutomationSends()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        base_manager_name = "all_objects"
        constraints = [
            models.UniqueConstraint(fields=["step", "contact", "occasion"], condition=models.Q(is_test=False),
                                    name="one_automation_text_per_occasion"),
        ]
        indexes = [models.Index(fields=["status", "send_on"])]

    def __str__(self):
        return f"{self.step_id} -> {self.contact_id} for {self.occasion} ({self.status})"


class LeadSource(models.Model):
    """A CRM a workspace buys / keeps its leads in (e.g. Ricochet360), connected with an API key.

    The key is stored encrypted (core.secrets) and never shown again in full. The campaign worker polls the CRM for
    new leads (campaigns/lead_sources/sync.py); every lead it sees is recorded once as a RemoteLead.
    """
    class Provider(models.TextChoices):
        RICOCHET = "ricochet", "Ricochet360"

    organization = models.ForeignKey("core.Organization", on_delete=models.CASCADE, related_name="lead_sources")
    provider = models.CharField(max_length=30, choices=Provider.choices)
    base_url = models.URLField(max_length=255, help_text=_("The CRM's API address, e.g. https://acme.ricochet.me"))
    api_key_encrypted = models.TextField()
    api_key_hint = models.CharField(max_length=12, blank=True, default="", help_text=_("Last 4 characters"))
    # CRM statuses that count as "new lead" (Ricochet: "0.0 NEW" = id 8)
    new_status_ids = models.JSONField(default=list, blank=True)
    # Leads created before this are never picked up (the CRM holds years of "new" leads)
    collect_since = models.DateTimeField()
    high_water_id = models.BigIntegerField(default=0, help_text=_("Highest CRM lead id already seen"))
    is_active = models.BooleanField(default=True)
    # A lead whose category has no continuous campaign yet gets one, created PAUSED (nothing is sent until an
    # owner/admin presses Start)
    auto_create_campaigns = models.BooleanField(default=True)

    # Health
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    last_discovered_at = models.DateTimeField(null=True, blank=True)   # last time the CRM's lead list was read
    next_sync_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField(default=0)
    auth_failed = models.BooleanField(default=False, help_text=_("The CRM rejected the key: syncing is stopped"))
    # Only one process syncs a source at a time (the worker and a wizard page may both try)
    sync_lock_until = models.DateTimeField(null=True, blank=True)
    # Lead-age campaigns: the dates whose leads were already looked up in the CRM ({"2026-11-08": "2026-12-08"}:
    # date -> the day it was looked up), so each date's pages are found once
    listed_days = models.JSONField(default=dict, blank=True)
    # The date lookup running now ({"day", "stage", "reads", "expected", "total_pages"}), for the progress bar
    lookup_progress = models.JSONField(default=dict, blank=True)

    created_by = models.ForeignKey("core.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization", "provider", "base_url"], name="unique_lead_source"),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} ({self.base_url}) - {self.organization_id}"

    def set_api_key(self, key: str) -> None:
        from core.secrets import encrypt_secret
        key = (key or "").strip()
        self.api_key_encrypted = encrypt_secret(key)
        self.api_key_hint = key[-4:]

    def get_api_key(self) -> str:
        from core.secrets import decrypt_secret
        return decrypt_secret(self.api_key_encrypted)


class RemoteLead(models.Model):
    """One lead seen in a connected CRM. Recorded once, so a lead is never texted twice by the same campaign."""

    class State(models.TextChoices):
        PENDING = "pending", "Waiting for details"
        READY = "ready", "Ready"
        IGNORED = "ignored", "Ignored"
        FAILED = "failed", "Failed"
        # Not in a "new" status when found: only lead-age campaigns use it (on the day it turns N days old)
        SEEN = "seen", "Kept for lead-age campaigns"

    source = models.ForeignKey(LeadSource, on_delete=models.CASCADE, related_name="leads")
    remote_id = models.BigIntegerField()
    remote_created_at = models.DateTimeField(null=True, blank=True)
    remote_status_id = models.IntegerField(null=True, blank=True)
    vendor = models.CharField(max_length=120, blank=True, default="")
    category = models.CharField(max_length=80, blank=True, default="", db_index=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    note = models.CharField(max_length=255, blank=True, default="", help_text=_("Why it was ignored / failed"))
    attempts = models.PositiveSmallIntegerField(default=0)
    contact = models.ForeignKey("contacts.Contact", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    # Lead-age campaigns: the day its details were last read again, and whether it could be texted then
    # (not do-not-text / do-not-call / DNC, has a valid phone)
    checked_on = models.DateField(null=True, blank=True)
    textable = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["remote_id"]
        constraints = [
            models.UniqueConstraint(fields=["source", "remote_id"], name="unique_remote_lead"),
        ]
        indexes = [
            models.Index(fields=["source", "state"], name="idx_remote_lead_state"),
            models.Index(fields=["source", "category", "state"], name="idx_remote_lead_cat"),
            models.Index(fields=["source", "remote_created_at"], name="idx_remote_lead_created"),
        ]

    def __str__(self):
        return f"{self.source.provider} lead {self.remote_id} ({self.category or '?'}, {self.state})"


class CampaignNameCounter(models.Model):
    """The highest number a workspace has ever used for a campaign name ("auto campaign" -> 15), so a deleted
    "Auto Campaign 15" doesn't hand out 15 again: the next one is 16. A name without a number counts as 1."""
    organization = models.ForeignKey("core.Organization", on_delete=models.CASCADE, related_name="+")
    base = models.CharField(max_length=200)                 # lowercased name without its number
    highest = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization", "base"], name="unique_campaign_name_counter")]

    def __str__(self):
        return f"{self.base} (up to {self.highest})"

    @staticmethod
    def split(name: str) -> tuple[str, int]:
        """"Auto Campaign 15" -> ("auto campaign", 15); "Auto Campaign" -> ("auto campaign", 1)."""
        import re
        text = " ".join(str(name or "").split()).lower()
        m = re.match(r"^(.*\S)\s+(\d{1,6})$", text)
        return (m.group(1), int(m.group(2))) if m else (text, 1)

    @classmethod
    def note(cls, organization_id, name: str) -> None:
        base, number = cls.split(name)
        if not base or not organization_id:
            return
        counter, created = cls.objects.get_or_create(organization_id=organization_id, base=base[:200],
                                                     defaults={"highest": number})
        if not created and number > counter.highest:
            cls.objects.filter(pk=counter.pk, highest__lt=number).update(highest=number)

    @classmethod
    def highest_for(cls, organization, base: str) -> int:
        return (cls.objects.filter(organization=organization, base=" ".join(base.split()).lower()[:200])
                .values_list("highest", flat=True).first() or 0)


def _note_campaign_name(sender, instance, **kwargs):
    try:
        CampaignNameCounter.note(instance.organization_id, instance.name)
    except Exception:
        pass


models.signals.post_save.connect(_note_campaign_name, sender=Campaign, dispatch_uid="campaign_name_counter")
