import secrets
import uuid
from datetime import time, timedelta

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils import timezone


def generate_api_key():
    return f"spk_live_{secrets.token_hex(16)}"


def generate_invite_token():
    return secrets.token_urlsafe(32)


def default_call_days():
    return [0, 1, 2, 3, 4]          # Monday-Friday (Python weekday numbers)


def default_slack_events():
    # What goes to the agency's Slack channel by default (core/slack.py has the full list)
    return ["hot_lead", "hot_lead_waiting", "call_missed", "call_unmarked", "team_call", "needs_human", "reply_waiting",
            "reply_unanswered", "quote_followup", "renewal_soon", "lead_will_call",
            "call_ask_unbooked"]


def default_closed_holidays():
    # Federal holidays the office is closed by default (scheduling/holidays.py has the full list); the owner can
    # change these, and reopen any single date on the calendar
    return ["new_year", "memorial", "independence", "labor", "thanksgiving", "christmas"]


class Organization(models.Model):
    """One customer company. Everything else (contacts, messages...) points to this."""

    class RegistrationStatus(models.TextChoices):
        UNREGISTERED = "unregistered", "Unregistered"
        IN_REVIEW = "in_review", "In Review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    class LeadRoutingStrategy(models.TextChoices):
        SMART = "smart", "Smart Routing (Language Match, Then Most Idle)"
        DISABLED = "disabled", "Manual Team Queue (Off)"
        ROUND_ROBIN = "round_robin", "Round-Robin Rotation"
        WORKLOAD_BALANCED = "workload_balanced", "Workload-Balanced (Least Busy Rep)"

    name = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    timezone = models.CharField(max_length=64, default="America/Los_Angeles")
    # Days the team takes calls (0 = Monday ... 6 = Sunday). Gemma only books calls on these days.
    call_days = models.JSONField(default=default_call_days, blank=True)
    # Hours the team calls leads, in the LEAD's local time (kept inside the legal 8 AM-9 PM window)
    call_start = models.TimeField(default=time(8, 0))
    call_end = models.TimeField(default=time(21, 0))
    # Team call calendar: a lead's first call goes to the team to claim; unclaimed calls are assigned this many
    # minutes before they start. Calls at the same time: empty = the number of agents available for leads.
    call_pool_enabled = models.BooleanField(default=True)
    call_claim_minutes = models.PositiveSmallIntegerField(default=30)
    max_calls_per_slot = models.PositiveSmallIntegerField(null=True, blank=True)
    # Federal holidays the office is closed (keys from scheduling/holidays.py)
    closed_holidays = models.JSONField(default=default_closed_holidays, blank=True)
    # Slack: an incoming-webhook URL (a secret: never shown in full) and which alerts go to that channel
    slack_webhook_url = models.CharField(max_length=500, blank=True, default="")
    slack_events = models.JSONField(default=default_slack_events, blank=True)
    slack_last_ok_at = models.DateTimeField(null=True, blank=True)
    slack_last_error = models.CharField(max_length=300, blank=True, default="")
    ein =models.CharField(max_length=30, blank=True, default="")
    registration_status = models.CharField(
        max_length=20,
        choices=RegistrationStatus.choices,
        default=RegistrationStatus.UNREGISTERED,
    )
    brand_sid = models.CharField(max_length=64, blank=True, default="")
    campaign_sid = models.CharField(max_length=64, blank=True, default="")
    verification_notes = models.TextField(blank=True, default="")
    api_key = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="API key for ingesting leads via webhook or REST API",
    )
    # Profile & Address Details
    address_street = models.CharField(max_length=255, blank=True, default="")
    address_city = models.CharField(max_length=100, blank=True, default="")
    address_state = models.CharField(max_length=50, blank=True, default="")
    address_postal_code = models.CharField(max_length=20, blank=True, default="")
    address_country = models.CharField(max_length=50, blank=True, default="USA")
    website = models.URLField(max_length=255, blank=True, default="")
    notification_email = models.EmailField(blank=True, default="")
    support_phone = models.CharField(max_length=30, blank=True, default="")
    # Lead Distribution & Routing Configuration
    lead_routing_strategy = models.CharField(
        max_length=30,
        choices=LeadRoutingStrategy.choices,
        default=LeadRoutingStrategy.SMART,
    )
    max_leads_per_agent = models.PositiveIntegerField(
        default=5,
        help_text="Maximum simultaneous active conversations per agent before they are bypassed (0 = unlimited)",
    )
    route_only_available = models.BooleanField(
        default=True,
        help_text="Only route to team members currently marked Available for leads",
    )
    last_assigned_user = models.ForeignKey(
        "User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Last user assigned a lead, used for round-robin rotation",
    )
    templates_seeded = models.BooleanField(
        default=False,
        help_text="Whether default starter SMS templates and categories have been initialized for this workspace",
    )
    # Notification Chime & Sound Preferences
    class NotificationSound(models.TextChoices):
        SALES_FLOURISH = "sales_flourish", "Sales Flourish (Ascending Major Chime)"
        CASH_REGISTER = "cash_register", "Cash Register (Cha-Ching)"
        CRYSTAL_BELL = "crystal_bell", "Crystal Bell Ding"
        BRIGHT_POP = "bright_pop", "Crisp Pop & Marimba"
        CHIME_TRIO = "chime_trio", "Elevate (Harmonic Trio)"
        CLASSIC_RING = "classic_ring", "Classic Digital Ring"
        CUSTOM = "custom", "Custom Audio File"

    notification_sound = models.CharField(
        max_length=50,
        choices=NotificationSound.choices,
        default=NotificationSound.SALES_FLOURISH,
        help_text="Notification chime played when a lead needs human attention or is assigned",
    )
    custom_notification_sound = models.FileField(
        upload_to="notification_sounds/",
        blank=True,
        null=True,
        help_text="Custom audio file (MP3, WAV, OGG, M4A) for notification chime",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.api_key:
            self.api_key = generate_api_key()
        super().save(*args, **kwargs)

    def regenerate_api_key(self):
        self.api_key = generate_api_key()
        self.save(update_fields=["api_key"])
        return self.api_key

    def __str__(self):
        return f"{self.name} ({self.slug})"


class UserManager(BaseUserManager):
    """Creates accounts that log in with an email instead of a username."""
    use_in_migrations = True

    def create_user(self, email, password=None, **extra):
        if not email:
            raise ValueError("Email is required")
        email = self.normalize_email(email.strip().lower())
        user = self.model(email=email, **extra)
        user.set_password(password)  # hashes the password, once
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault("role", "owner")
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        return self.create_user(email, password, **extra)


class User(AbstractUser):
    """A login account. Belongs to one Organization."""

    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        AGENT = "agent", "Agent"

    username = None
    email = models.EmailField(unique=True)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE,
        null=True, blank=True, related_name="users",
    )
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.AGENT)
    phone = models.CharField(max_length=20, blank=True)
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    is_available_for_leads = models.BooleanField(
        default=True,
        help_text="Rep is on-duty and accepting lead assignments",
    )
    last_lead_assigned_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of when the user was last assigned a lead, used for fair tiebreaking",
    )
    available_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the rep last switched to Available (smart routing: time on a break isn't idle time)",
    )

    # --- Auth enhancement fields (migration 0006) ---
    public_id = models.UUIDField(
        default=uuid.uuid4, unique=True, editable=False, db_index=True,
        help_text="Public-facing opaque identifier for URLs",
    )
    status = models.CharField(
        max_length=20,
        choices=[('active', 'Active'), ('suspended', 'Suspended'), ('deleted', 'Deleted')],
        default='active',
        db_index=True,
    )
    signup_method = models.CharField(
        max_length=10,
        choices=[('email', 'Email'), ('google', 'Google')],
        default='email',
    )
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    password_set_at = models.DateTimeField(null=True, blank=True)
    welcome_email_sent_at = models.DateTimeField(null=True, blank=True)
    last_login_ip = models.GenericIPAddressField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Consent
    terms_version = models.CharField(max_length=20, blank=True, default='1.0')
    marketing_opt_in = models.BooleanField(default=False)
    # Languages this team member speaks (codes from core.languages), asked when the account is created
    languages = models.JSONField(default=list, blank=True)
    # Optional: their Slack member ID (e.g. U024BE7LH), so Slack alerts @mention them instead of writing their name
    slack_member_id = models.CharField(max_length=24, blank=True, default="")
    # Email me when a lead is waiting for my reply (the first reminder, the owner/admin alert, the morning list)
    email_waiting_leads = models.BooleanField(default=True, db_default=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []
    objects = UserManager()

    def __str__(self):
        return self.email

    @property
    def is_admin_or_owner(self) -> bool:
        return self.role in [self.Role.OWNER, self.Role.ADMIN]

    @property
    def is_owner(self) -> bool:
        return self.role == self.Role.OWNER

    @property
    def language_labels(self) -> list[str]:
        from core.languages import language_labels
        return language_labels(self.languages)


class OrganizationInvite(models.Model):
    """
    Pending invitation to join an Organization.
    """
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        REVOKED = "revoked", "Revoked"
        EXPIRED = "expired", "Expired"

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="invites",
    )
    email = models.EmailField()
    role = models.CharField(
        max_length=10,
        choices=User.Role.choices,
        default=User.Role.AGENT,
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_invite_token,
        db_index=True,
    )
    invited_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_invites",
    )
    # Languages the invited person speaks (codes from core.languages); copied to the user on accept
    languages = models.JSONField(default=list, blank=True)
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "status"]),
        ]

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(days=7)
        super().save(*args, **kwargs)

    @property
    def is_valid(self) -> bool:
        return self.status == self.Status.PENDING and self.expires_at > timezone.now()

    @property
    def language_labels(self) -> list[str]:
        from core.languages import language_labels
        return language_labels(self.languages)

    def __str__(self):
        return f"Invite for {self.email} to {self.organization.name} ({self.role})"



class UserProfile(models.Model):
    """Extended profile information for a User. Created automatically on user creation."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    full_name = models.CharField(max_length=200, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    company = models.CharField(max_length=200, blank=True)
    avatar_url = models.URLField(blank=True)
    # Personal time zone for the calendar; blank = follow the workspace time zone (Organization.timezone)
    timezone = models.CharField(max_length=64, blank=True, default='')
    language = models.CharField(max_length=10, default='en')
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Profile({self.user.email})"


class AccountEvent(models.Model):
    """Immutable audit log for all significant account lifecycle events."""

    class EventType(models.TextChoices):
        ACCOUNT_CREATED = 'account_created', 'Account Created'
        EMAIL_VERIFICATION_SENT = 'email_verification_sent', 'Email Verification Sent'
        EMAIL_VERIFIED = 'email_verified', 'Email Verified'
        PASSWORD_SET = 'password_set', 'Password Set'
        PASSWORD_CHANGED = 'password_changed', 'Password Changed'
        PASSWORD_RESET_REQUESTED = 'password_reset_requested', 'Password Reset Requested'
        PASSWORD_RESET = 'password_reset', 'Password Reset'
        LOGIN = 'login', 'Login'
        LOGIN_FAILED = 'login_failed', 'Login Failed'
        LOGOUT = 'logout', 'Logout'
        SOCIAL_LINKED = 'social_linked', 'Social Account Linked'
        WELCOME_EMAIL_SENT = 'welcome_email_sent', 'Welcome Email Sent'
        PROFILE_UPDATED = 'profile_updated', 'Profile Updated'
        ONBOARDING_COMPLETED = 'onboarding_completed', 'Onboarding Completed'
        ACCOUNT_SUSPENDED = 'account_suspended', 'Account Suspended'
        ACCOUNT_DELETED = 'account_deleted', 'Account Deleted'
        ACCOUNT_RECOVERED = 'account_recovered', 'Account Recovered'
        # Team management (metadata always says who did it: by_id / by_email, and the workspace: org_id)
        TEAM_INVITE_SENT = 'team_invite_sent', 'Team Invite Sent'
        TEAM_INVITE_REVOKED = 'team_invite_revoked', 'Team Invite Revoked'
        TEAM_INVITE_ACCEPTED = 'team_invite_accepted', 'Team Invite Accepted'
        TEAM_ROLE_CHANGED = 'team_role_changed', 'Team Role Changed'
        TEAM_LANGUAGES_CHANGED = 'team_languages_changed', 'Team Languages Changed'
        TEAM_MEMBER_REMOVED = 'team_member_removed', 'Team Member Removed'
        TEAM_AVAILABILITY_CHANGED = 'team_availability_changed', 'Availability Changed'
        TEAM_ROUTING_CHANGED = 'team_routing_changed', 'Lead Routing Settings Changed'
        TEAM_ACCESS_DENIED = 'team_access_denied', 'Access Denied'
        # Continuous campaigns & connected CRMs
        LEAD_SOURCE_CONNECTED = 'lead_source_connected', 'CRM Connected'
        LEAD_SOURCE_DISCONNECTED = 'lead_source_disconnected', 'CRM Disconnected'
        CAMPAIGN_CREATED = 'campaign_created', 'Campaign Created'
        CAMPAIGN_AUTO_CREATED = 'campaign_auto_created', 'Campaign Auto-Created'
        CAMPAIGN_STARTED = 'campaign_started', 'Campaign Started'
        CAMPAIGN_PAUSED = 'campaign_paused', 'Campaign Paused'
        CAMPAIGN_DELETED = 'campaign_deleted', 'Campaign Deleted'

    user = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='events',
    )
    # Store public_id separately so we can query events even after user deletion
    user_public_id = models.UUIDField(null=True, blank=True, db_index=True)
    event_type = models.CharField(max_length=50, choices=EventType.choices, db_index=True)
    metadata = models.JSONField(default=dict)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f"{self.event_type} @ {self.created_at}"


class EmailLog(models.Model):
    """Tracks every transactional email sent through the system."""

    class State(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'
        DELIVERED = 'delivered', 'Delivered'
        BOUNCED = 'bounced', 'Bounced'

    user = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='email_logs',
    )
    email_type = models.CharField(max_length=50, db_index=True)
    to_address = models.EmailField()
    state = models.CharField(max_length=15, choices=State.choices, default=State.QUEUED)
    provider_message_id = models.CharField(max_length=200, blank=True)
    error = models.TextField(blank=True)
    queued_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-queued_at']

    def __str__(self) -> str:
        return f"{self.email_type} → {self.to_address} [{self.state}]"
