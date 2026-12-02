from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _


class ConsentEvent(models.Model):
    """
    An append-only audit ledger recording every opt-in and opt-out event.
    Rows must never be edited or deleted through the application.
    """
    class EventType(models.TextChoices):
        OPT_IN = "opt_in", _("Opt In")
        OPT_OUT = "opt_out", _("Opt Out")

    class Source(models.TextChoices):
        KEYWORD = "keyword", _("Keyword")
        WEB_FORM = "web_form", _("Web Form")
        CSV_ATTESTATION = "csv_attestation", _("CSV Attestation")
        MANUAL = "manual", _("Manual")
        API = "api", _("API")
        PROVIDER = "provider", _("Provider")

    # Deleting a lead keeps its consent history: the link is cleared and the phone below still says whose it was
    contact = models.ForeignKey(
        "contacts.Contact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="consent_events",
    )
    organization = models.ForeignKey(
        "core.Organization",
        on_delete=models.CASCADE,
        related_name="consent_events",
    )
    phone = models.CharField(max_length=20, blank=True, db_default="", db_index=True,
                             help_text=_("The lead's number when this happened (kept after the lead is deleted)"))
    event_type = models.CharField(
        max_length=20,
        choices=EventType.choices,
    )
    source = models.CharField(
        max_length=30,
        choices=Source.choices,
    )
    proof_text = models.TextField(
        help_text=_("The exact message, timestamp, IP, or attestation evidence"),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("Consent Event")
        verbose_name_plural = _("Consent Events")

    def save(self, *args, **kwargs):
        # Enforce append-only ledger constraint at the model layer
        if self.pk:
            raise ValidationError(_("ConsentEvent entries are immutable and cannot be updated."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("ConsentEvent entries are immutable and cannot be deleted."))

    def __str__(self):
        return f"{self.event_type.upper()} ({self.source}) - {self.phone or (self.contact and self.contact.phone)} [{self.created_at}]"


class OptOut(models.Model):
    """
    The workspace's opt-out list: every number that texted STOP (or was opted out another way). It is not tied to a
    lead, so it outlives deleting leads: a number on it is never texted, and a lead created again with it starts opted
    out. Only that person texting START (or UNSTOP) from the number takes it off.
    """
    organization = models.ForeignKey("core.Organization", on_delete=models.CASCADE, related_name="opt_outs")
    phone = models.CharField(max_length=20, help_text=_("E.164, e.g. +15306841631"))
    source = models.CharField(max_length=30, choices=ConsentEvent.Source.choices)
    proof_text = models.TextField(blank=True, default="")
    opted_out_at = models.DateTimeField()
    added_by = models.ForeignKey("core.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                 help_text=_("Who added it by hand (empty when it came from a STOP, a carrier, a file or the API)"))

    class Meta:
        ordering = ["-opted_out_at"]
        verbose_name = _("Opted-out number")
        verbose_name_plural = _("Opt-out list")
        constraints = [models.UniqueConstraint(fields=["organization", "phone"], name="unique_opt_out_per_org")]

    def __str__(self):
        return f"{self.phone} ({self.get_source_display()})"
