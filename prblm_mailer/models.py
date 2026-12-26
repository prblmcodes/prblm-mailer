"""Newsletter models — snippet-based.

A newsletter is a **Broadcast**: a subject + a body of email-safe MJML blocks,
written and sent from the Wagtail admin (Snippets → Newsletters). It is not a page.

Recipients are chosen on the send page: every confirmed subscriber by default, or a
narrower set of groups. Subscribers, double opt-in and unsubscribe are
django-newsletter's job; delivery and bounce handling are Mailgun's (via anymail).

Click and open tracking come from Mailgun's own tracking, delivered to the Anymail
webhook and stored as `EngagementEvent` rows — we run no redirect/pixel endpoint of
our own.
"""
import datetime

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, validate_email
from django.db import models
from django.utils import timezone

from wagtail.admin.panels import (
    FieldPanel, FieldRowPanel, HelpPanel, MultiFieldPanel, ObjectList, TabbedInterface,
)
from wagtail.fields import StreamField
from wagtail.models import PreviewableMixin

from . import blocks as email_blocks
from .campaign_form import CampaignForm

# Substrings that mark an unsubscribe link (django-newsletter's confirm URL and our
# one-click route both contain "/unsubscribe/"). Clicks on these are list churn, not
# engagement, so engagement_stats excludes them.
UNSUBSCRIBE_URL_MARKERS = ("/unsubscribe/",)


def _preview_response(broadcast):
    from django.http import HttpResponse
    from django.utils.html import escape

    from .sending import render_email_html

    try:
        return HttpResponse(render_email_html(broadcast))
    except Exception as exc:  # noqa: BLE001 — a half-written block must not 500 the preview
        return HttpResponse(
            f"<p style='font-family:sans-serif;padding:2rem;color:#b00'>"
            f"Preview unavailable: {escape(exc)}</p>"
        )


class Broadcast(PreviewableMixin, models.Model):
    """One newsletter email. Draft it, then send it to all confirmed subscribers."""

    STATUS_DRAFT = "draft"
    STATUS_SCHEDULED = "scheduled"
    STATUS_HELD = "held"
    STATUS_SENDING = "sending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_SCHEDULED, "Scheduled"),
        (STATUS_HELD, "Held"),
        (STATUS_SENDING, "Sending"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]
    # The states a send (now or later) may start from.
    SENDABLE = (STATUS_DRAFT, STATUS_HELD, STATUS_FAILED)

    subject = models.CharField(max_length=255, help_text="The email subject line.")
    # Required: an empty newsletter is never something anyone meant to send.
    body = StreamField(
        email_blocks.email_body_blocks(),
        help_text="Build the newsletter from email blocks. Use the + button to add one.",
    )

    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    # When it is due: set by "Send later", or by its campaign's schedule.
    scheduled_at = models.DateTimeField(null=True, blank=True)

    # --- Only for an email inside a campaign (see campaigns.py) ---
    # SET_NULL: deleting a campaign must not delete the record of what was sent.
    campaign = models.ForeignKey(
        "prblm_mailer.Campaign", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="emails",
    )
    position = models.PositiveIntegerField(default=0)
    ready = models.BooleanField(default=False)
    # The planned day. Chosen by hand in a custom-date campaign, worked out in a
    # repeating one; kept apart from scheduled_at so "send the missed one now" doesn't
    # drag every later date along with it.
    send_date = models.DateField(null=True, blank=True)
    send_time = models.TimeField(null=True, blank=True)  # None = the campaign's time
    # Days added before this email when a repeating campaign was resumed late.
    shift_days = models.PositiveIntegerField(default=0)
    # Set once the main audience has had it. Late joiners may still be receiving it.
    main_sent_at = models.DateTimeField(null=True, blank=True)

    # Filled in when sent — a record of what actually went out.
    sent_html = models.TextField(blank=True)
    emails_sent = models.PositiveIntegerField(default=0)
    emails_failed = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    # Who it went to, frozen at send time (the live M2M can be edited later).
    sent_audience = models.CharField(max_length=500, blank=True)

    # Who it goes to — set from the send page. Nothing selected = everyone confirmed.
    send_to_tags = models.ManyToManyField(
        "prblm_mailer.SubscriberTag", blank=True, related_name="broadcasts",
        verbose_name="Groups to send to",
    )
    include_ungrouped = models.BooleanField(
        default=False, verbose_name="Subscribers with no group",
    )
    # Its only group was deleted. An empty choice means "everyone", so without this the
    # email would go to the whole list; with it, `audience.resolve` finds nobody.
    audience_lost = models.BooleanField(default=False, editable=False)

    panels = [
        FieldPanel("subject"),
        FieldPanel("body"),
        HelpPanel(
            "<strong>Save</strong> keeps a draft. <strong>Save &amp; send</strong> saves and "
            "opens the send page, where you choose which groups it goes to, preview it, "
            "send a test to yourself, and see the exact recipient count before sending."
        ),
    ]

    class Meta:
        verbose_name = "newsletter"
        verbose_name_plural = "newsletters"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.subject} ({self.get_status_display()})"

    @property
    def is_sent(self):
        return self.status == self.STATUS_SENT

    @property
    def edit_block(self):
        """Why this can't be edited right now, or "" when it can."""
        if self.campaign_id:
            if self.campaign.status == Campaign.STATUS_RUNNING:
                return "This email's campaign is running. Pause the campaign to edit it."
            if self.campaign.status == Campaign.STATUS_FINISHED:
                return "This email's campaign has finished, so it's read-only."
            if self.status == self.STATUS_SKIPPED:
                return "This email was skipped, so it's read-only."
            return ""
        if self.is_sent:
            return ("This newsletter has already been sent, so it's read-only. "
                    "Use Duplicate to make an editable copy.")
        if self.status == self.STATUS_SCHEDULED:
            return "This newsletter is scheduled. Cancel the schedule to edit it."
        if self.status == self.STATUS_SENDING:
            return "This newsletter is being sent right now."
        return ""

    @property
    def delete_block(self):
        """Why this can't be deleted right now, or "" when it can."""
        if self.campaign_id:
            if self.campaign.status == Campaign.STATUS_RUNNING:
                return f"“{self.subject}” is part of a running campaign. Pause the campaign first."
            if self.main_sent_at or self.deliveries.exists():
                return (f"Some people already have “{self.subject}”, so it stays for as long "
                        "as its campaign does.")
            if self.status == self.STATUS_SKIPPED:
                return f"“{self.subject}” was skipped; it keeps its place in the campaign."
        elif self.status == self.STATUS_SCHEDULED:
            return f"“{self.subject}” is scheduled. Cancel the schedule first."
        elif self.status == self.STATUS_SENDING:
            return f"“{self.subject}” is being sent right now."
        return ""

    def serve_preview(self, request, mode_name):
        """Live preview: the real compiled email (MJML → HTML) in the editor panel."""
        return _preview_response(self)

    def duplicate(self):
        """A fresh draft copy — same subject/body, none of the sent state."""
        copy = Broadcast.objects.create(
            subject=f"{self.subject} (copy)",
            body=self.body,
            include_ungrouped=self.include_ungrouped,
            audience_lost=self.audience_lost,
        )
        copy.send_to_tags.set(self.send_to_tags.all())  # M2M needs a pk first
        return copy

    def sent_audience_rows(self):
        """The frozen audience as (group, answer) rows, for a table.

        Splits the `sent_audience` snapshot on ", " — safe because a dropdown answer
        can't contain a comma (Wagtail splits choices on commas). Returns [] for an
        "everyone" or unrecorded send.
        """
        label = (self.sent_audience or "").strip()
        if not label or label == "everyone":
            return []
        rows = []
        for part in label.split(", "):
            if part == "no group":
                rows.append(("(no group)", "Signed up without answering a grouping question"))
            elif ": " in part:
                group, answer = part.split(": ", 1)
                rows.append((group, answer))
            else:
                rows.append((part, ""))
        return rows

    def mark_sent(self, *, html, sent, failed):
        from . import audience

        self.status = self.STATUS_SENT
        self.sent_html = html
        self.emails_sent = sent
        self.emails_failed = failed
        # Freeze the audience description now, before any group can be edited.
        self.sent_audience = audience.describe(self)[:500]
        self.sent_at = timezone.now()
        self.error = ""
        self.save(update_fields=[
            "status", "error", "sent_html", "emails_sent", "emails_failed",
            "sent_audience", "sent_at", "updated_at",
        ])

    # --- Engagement (clicks + opens) -----------------------------------------
    def engagement_stats(self, top=10):
        """Click/open totals for the send page. Never counts the unsubscribe link.

        `unique` counts distinct *subscribers*, so one person clicking a link five
        times is one person — that's what a rate should mean. Events we couldn't
        attribute to anyone (an email sent before tracking went live) still count
        toward the total but not toward unique, and are reported separately rather
        than quietly inflating either number.

        Unsubscribe-link clicks are excluded from every figure: Mailgun rewrites
        that link despite `clicktracking="off"`, and counting somebody leaving as
        engagement would make the numbers say the opposite of what happened.
        """
        from django.db.models import Count, Q

        unsub = Q()
        for marker in UNSUBSCRIBE_URL_MARKERS:
            unsub |= Q(url__contains=marker)

        events = self.engagement.all()
        clicks = events.filter(kind=EngagementEvent.KIND_CLICK).exclude(unsub)
        opens = events.filter(kind=EngagementEvent.KIND_OPEN)

        def unique(queryset):
            return (queryset.filter(subscription__isnull=False)
                    .values("subscription").distinct().count())

        def rate(unique_count):
            return round(unique_count / self.emails_sent * 100, 1) if self.emails_sent else None

        clicks_unique, opens_unique = unique(clicks), unique(opens)
        return {
            "clicks_total": clicks.count(),
            "clicks_unique": clicks_unique,
            "clicks_unattributed": clicks.filter(subscription__isnull=True).count(),
            "click_rate": rate(clicks_unique),
            "opens_total": opens.count(),
            "opens_unique": opens_unique,
            "open_rate": rate(opens_unique),
            "top_urls": list(
                clicks.values("url")
                .annotate(total=Count("id"), people=Count("subscription", distinct=True))
                .order_by("-total", "url")[:top]
            ),
        }

    def scheduled_column(self):
        from .templatetags.prblm_mailer_tags import site_time
        return site_time(self.scheduled_at) or "—"
    scheduled_column.short_description = "Scheduled for"
    scheduled_column.admin_order_field = "scheduled_at"

    def _engagement_count(self, kind, annotation):
        """A click/open count for the listing — using the viewset's annotation if present."""
        count = getattr(self, annotation, None)
        if count is None:
            count = self.engagement.filter(kind=kind).count()
        return count if self.is_sent else "—"

    def clicks_column(self):
        return self._engagement_count(EngagementEvent.KIND_CLICK, "click_total")
    clicks_column.short_description = "Clicks"

    def opens_column(self):
        return self._engagement_count(EngagementEvent.KIND_OPEN, "open_total")
    opens_column.short_description = "Opens"


from newsletter.models import Subscription


class SubscriberTag(models.Model):
    """One *(group, value)* pair a subscriber can hold — e.g. Interest → peer-review.

    Groups come from the signup form (a field ticked "use for grouping"). Storing the
    answer here — not reading the form at send time — is what makes editing that form
    field later safe. Grouping is an optional feature: sites without such a form
    simply never create tags.

    A separate model because `Subscription` belongs to django-newsletter; an M2M from
    our table adds groups without touching its schema.
    """

    group_name = models.CharField(
        max_length=80, help_text="The group this answer belongs to, e.g. 'Interest'.",
    )
    # The match key: "I'd like to subscribe" and "I'd Like To Subscribe" are one tag.
    value_slug = models.SlugField(max_length=80)
    # The wording as first seen, for display.
    value_label = models.CharField(max_length=160)

    subscriptions = models.ManyToManyField(
        Subscription, related_name="tags", blank=True,
    )

    class Meta:
        unique_together = [("group_name", "value_slug")]
        ordering = ["group_name", "value_label"]
        verbose_name = "subscriber group"
        verbose_name_plural = "subscriber groups"

    def __str__(self):
        return f"{self.group_name}: {self.value_label}"


class Subscriber(Subscription):
    """A read-only Wagtail-admin view over django-newsletter's Subscription.

    A proxy model (same rows as Subscription) that adds a plain-English status. The
    subscribe/confirm/unsubscribe logic stays entirely django-newsletter's.
    """

    class Meta:
        proxy = True
        verbose_name = "subscriber"
        verbose_name_plural = "subscribers"

    @property
    def status(self):
        if self.unsubscribed:
            return "Unsubscribed"
        if self.subscribed:
            return "Confirmed"
        return "Pending confirmation"

    def status_label(self):
        colours = {
            "Confirmed": "#1a9f5a",
            "Pending confirmation": "#b7791f",
            "Unsubscribed": "#9aa0a6",
        }
        from django.utils.html import format_html
        return format_html(
            '<span style="display:inline-block;padding:2px 10px;border-radius:10px;'
            'font-size:12px;font-weight:600;color:#fff;background:{}">{}</span>',
            colours.get(self.status, "#6a6a6a"), self.status,
        )
    status_label.short_description = "Status"

    def groups_label(self):
        """The subscriber's groups as pills — read-only."""
        from django.utils.html import format_html_join
        from django.utils.safestring import mark_safe

        tags = self.tags.all()
        if not tags:
            # Not format_html: Django 6 raises on a call with nothing to format.
            return mark_safe('<span style="color:#9aa0a6">—</span>')
        return format_html_join(
            " ", '<span style="display:inline-block;padding:2px 9px;border-radius:10px;'
                 'font-size:12px;background:#eceef1;color:#3a3a3a;white-space:nowrap">'
                 '{}: <strong>{}</strong></span>',
            ((t.group_name, t.value_label) for t in tags),
        )
    groups_label.short_description = "Groups"


class EmailEvent(models.Model):
    """Bounces/complaints from Mailgun webhooks — why someone was auto-dropped."""

    email = models.EmailField()
    event = models.CharField(max_length=32)  # bounced / complained / unsubscribed
    reason = models.TextField(blank=True)
    broadcast = models.ForeignKey(
        Broadcast, on_delete=models.SET_NULL, null=True, blank=True, related_name="events",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["email", "event"])]
        ordering = ["-created_at"]


class EngagementEvent(models.Model):
    """One row per Mailgun click or open on a sent newsletter.

    A row per event (not a counter or a boolean) so both "total" and "unique people"
    are answerable, plus a timeline — and so the data can later feed segmentation.
    Clicks and opens share this table, told apart by `kind`; a click also stores the
    URL, an open leaves it blank.
    """

    KIND_CLICK = "clicked"
    KIND_OPEN = "opened"
    KIND_CHOICES = [(KIND_CLICK, "Click"), (KIND_OPEN, "Open")]

    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    broadcast = models.ForeignKey(
        Broadcast, on_delete=models.CASCADE, related_name="engagement",
    )
    # SET_NULL, not CASCADE: deleting a subscriber must not silently rewrite the
    # totals of newsletters already sent.
    subscription = models.ForeignKey(
        "newsletter.Subscription", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="engagement",
    )
    url = models.URLField(max_length=2000, blank=True)   # clicks only
    at = models.DateTimeField()
    # Mailgun retries webhook delivery until it gets a 200, so the same event can
    # arrive several times. Unique on Mailgun's own event id stops a double count.
    mailgun_event_id = models.CharField(max_length=255, unique=True)
    # Personal data: blanked when a subscriber is deleted (SET_NULL alone would leave
    # an identifying IP behind) — see scrub_engagement_ips_on_delete.
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["broadcast", "kind", "at"]),
            models.Index(fields=["broadcast", "kind", "subscription"]),
        ]
        ordering = ["-at"]
        verbose_name = "engagement event"

    def __str__(self):
        who = self.subscription.email if self.subscription else "unknown"
        return f"{who} {self.kind} {self.url}".strip()


class EmailTemplate(PreviewableMixin, models.Model):
    """A saved design. A new email starts as a *copy* of one, so editing a template
    never changes an email that already exists."""

    name = models.CharField(max_length=255)
    body = StreamField(
        email_blocks.email_body_blocks(),
        help_text="The blocks a new email starts with.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    panels = [FieldPanel("name"), FieldPanel("body")]

    class Meta:
        verbose_name = "email template"
        verbose_name_plural = "email templates"
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def subject(self):
        return self.name        # what the email shell shows as its title

    def serve_preview(self, request, mode_name):
        return _preview_response(self)


def split_addresses(value):
    """Email addresses from a comma/semicolon/newline separated string."""
    for separator in (";", "\n"):
        value = (value or "").replace(separator, ",")
    return [part.strip() for part in value.split(",") if part.strip()]


class Campaign(models.Model):
    """A series of emails to one audience. The rules live in `campaigns.py`."""

    KIND_REPEAT = "repeat"
    KIND_DATES = "dates"
    KIND_CHOICES = [
        (KIND_REPEAT, "Repeating: the same number of days between emails"),
        (KIND_DATES, "Custom dates: pick a date for each email"),
    ]

    LATE_REMAINING = "remaining"
    LATE_RESTART = "restart"
    LATE_CATCH_UP = "catch_up"
    LATE_CHOICES = [
        (LATE_REMAINING, "Only the remaining emails, with everyone else"),
        (LATE_RESTART, "Start from email 1, with the same gaps"),
        (LATE_CATCH_UP, "Catch up: send the missed emails a few days apart, then join everyone else"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_RUNNING = "running"
    STATUS_PAUSED = "paused"
    STATUS_FINISHED = "finished"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_RUNNING, "Running"),
        (STATUS_PAUSED, "Paused"),
        (STATUS_FINISHED, "Finished"),
    ]

    name = models.CharField(max_length=255, help_text="Only shown here, never to subscribers.")
    kind = models.CharField("Timing", max_length=8, choices=KIND_CHOICES, default=KIND_REPEAT)
    start_date = models.DateField(
        null=True, blank=True,
        help_text="The day the first email goes out.",
    )
    interval_days = models.PositiveIntegerField(
        "Days between emails", default=7, validators=[MinValueValidator(1)],
        help_text="7 = every week.",
    )
    send_time = models.TimeField(
        "Time of day", default=datetime.time(9, 0),
        help_text="In the site's time zone. A single email can have its own time.",
    )

    send_to_tags = models.ManyToManyField(
        SubscriberTag, blank=True, related_name="campaigns", verbose_name="Groups",
        help_text="Tick none to send to everyone.",
    )
    include_ungrouped = models.BooleanField(
        default=False, verbose_name="Also subscribers with no group",
    )
    # Its only group was deleted. An empty choice means "everyone", so without this the
    # email would go to the whole list; with it, `audience.resolve` finds nobody.
    audience_lost = models.BooleanField(default=False, editable=False)

    late_joiners = models.CharField(
        "Someone who joins after it has started gets", max_length=10,
        choices=LATE_CHOICES, default=LATE_REMAINING,
    )
    catch_up_days = models.PositiveIntegerField(
        "Days between catch-up emails", default=2, validators=[MinValueValidator(1)],
    )
    keep_open = models.BooleanField(
        "Keep open for new people", default=False,
        help_text="People who join after the last email still get the whole series. The "
                  "campaign then runs until you finish it yourself.",
    )

    alert_emails = models.TextField(
        "Send alerts to", blank=True,
        help_text="One or more email addresses, separated by commas. Blank uses the site's "
                  "ALERT_EMAIL setting. Alerts always show in this admin too.",
    )
    remind_days = models.PositiveIntegerField(
        "Remind me this many days ahead", default=2,
    )
    alert_not_ready = models.BooleanField("Email me when the start is near and it isn't started", default=True)
    alert_paused = models.BooleanField("Email me when it's paused and an email is due soon", default=True)
    alert_failed = models.BooleanField("Email me when a send fails or is held", default=True)
    alert_finished = models.BooleanField("Email me when the last email has gone out", default=True)

    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Short fields sit two to a row; one left alone, or whose partner is hidden, fills it.
    edit_handler = TabbedInterface([
        ObjectList([
            FieldPanel("name"),
            MultiFieldPanel([
                FieldPanel("kind", widget=forms.RadioSelect,
                           help_text="Custom dates are set on the campaign's page, next to each email."),
                FieldRowPanel([FieldPanel("start_date"), FieldPanel("interval_days")]),
                FieldPanel("send_time"),
            ], heading="Timing"),
            MultiFieldPanel([
                FieldPanel("send_to_tags", widget=forms.CheckboxSelectMultiple),
                FieldPanel("include_ungrouped"),
            ], heading="Who gets it"),
        ], heading="Essentials"),
        ObjectList([
            MultiFieldPanel([
                FieldPanel("late_joiners", widget=forms.RadioSelect),
                FieldRowPanel([FieldPanel("catch_up_days"), FieldPanel("keep_open")]),
            ], heading="People who join late"),
        ], heading="Late joiners"),
        ObjectList([
            MultiFieldPanel([
                FieldRowPanel([FieldPanel("alert_not_ready"), FieldPanel("alert_paused")]),
                FieldRowPanel([FieldPanel("alert_failed"), FieldPanel("alert_finished")]),
                FieldRowPanel([
                    FieldPanel("alert_emails", widget=forms.TextInput), FieldPanel("remind_days"),
                ]),
            ], heading="Alerts"),
        ], heading="Alerts"),
    ], base_form_class=CampaignForm)

    class Meta:
        verbose_name = "campaign"
        verbose_name_plural = "campaigns"
        ordering = ["-created_at"]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}
        repeating = self.kind == self.KIND_REPEAT
        if repeating and not self.start_date:
            errors["start_date"] = "A repeating campaign needs a start date."
        if self.pk and self.emails.filter(main_sent_at__isnull=False).exists():
            if Campaign.objects.get(pk=self.pk).kind != self.kind:
                errors["kind"] = "The timing type can't change once emails have been sent."
        if self.keep_open and self.late_joiners == self.LATE_REMAINING:
            errors["keep_open"] = (
                "There would be nothing left to send new people. Choose “Start from email 1” "
                "or “Catch up” to keep the campaign open."
            )
        if (repeating and self.late_joiners == self.LATE_CATCH_UP
                and self.catch_up_days and self.interval_days
                and self.interval_days > 1 and self.catch_up_days >= self.interval_days):
            errors["catch_up_days"] = (
                "This must be shorter than the days between emails, or nobody ever catches up."
            )
        for address in split_addresses(self.alert_emails):
            try:
                validate_email(address)
            except ValidationError:
                errors["alert_emails"] = f"“{address}” isn't an email address."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        # A newly chosen start date is meant literally, so drop delays from old pauses.
        if self.pk:
            before = Campaign.objects.filter(pk=self.pk).values_list("start_date", flat=True).first()
            if before != self.start_date:
                self.emails.filter(main_sent_at__isnull=True).update(shift_days=0)
        super().save(*args, **kwargs)

    @property
    def delete_block(self):
        """Why this can't be deleted right now, or "" when it can."""
        if self.status in (self.STATUS_RUNNING, self.STATUS_PAUSED):
            return (f"The campaign “{self.name}” is {self.get_status_display().lower()}. "
                    "Press “Finish for good” on its page first.")
        return ""

    def email_count(self):
        return self.emails.exclude(status=Broadcast.STATUS_SKIPPED).count()
    email_count.short_description = "Emails"

    def sent_count(self):
        return self.emails.filter(main_sent_at__isnull=False).exclude(
            status=Broadcast.STATUS_SKIPPED).count()
    sent_count.short_description = "Sent"


class CampaignMember(models.Model):
    """One person's progress through one campaign."""

    MODE_MAIN = "main"               # on the campaign's own dates
    # The other two are Campaign.LATE_RESTART and LATE_CATCH_UP, copied at joining so a
    # later change of the setting doesn't move people who are already on their way.

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="members")
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="campaign_memberships",
    )
    joined_at = models.DateTimeField()
    mode = models.CharField(max_length=10, default=MODE_MAIN)
    # False once they leave the audience (group removed, unsubscribed).
    active = models.BooleanField(default=True)
    done_position = models.PositiveIntegerField(default=0)
    # The day their last email went out; the next gap counts from it.
    last_on = models.DateField(null=True, blank=True)
    # When set, their next email goes at the first send time after this moment.
    pace_from = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [("campaign", "subscription")]
        ordering = ["pk"]


class Delivery(models.Model):
    """One person, one email. Written *before* the mail call, so whatever happens
    next, nobody can be sent the same email twice."""

    STATUS_SENDING = "sending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"         # refused for this address
    STATUS_UNKNOWN = "unknown"       # we never heard back: it may or may not have gone
    STATUS_CHOICES = [
        (STATUS_SENDING, "Sending"), (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"), (STATUS_UNKNOWN, "Unknown"),
    ]

    broadcast = models.ForeignKey(Broadcast, on_delete=models.CASCADE, related_name="deliveries")
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, related_name="deliveries",
    )
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default=STATUS_SENDING)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = [("broadcast", "subscription")]
        indexes = [models.Index(fields=["status", "at"])]


class SentVersion(models.Model):
    """What a campaign email looked like when it went out. An email can be edited
    between the main send and a late joiner's copy, so there can be several."""

    broadcast = models.ForeignKey(Broadcast, on_delete=models.CASCADE, related_name="versions")
    subject = models.CharField(max_length=255)
    html = models.TextField()
    first_sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["first_sent_at"]


class Alert(models.Model):
    """Something an admin should know. Always shown in the admin; emailed as well when
    there is an address for it and that kind isn't switched off."""

    key = models.CharField(max_length=255, unique=True)    # stops the same alert repeating
    message = models.TextField()
    campaign = models.ForeignKey(
        Campaign, on_delete=models.CASCADE, null=True, blank=True, related_name="alerts",
    )
    broadcast = models.ForeignKey(
        Broadcast, on_delete=models.CASCADE, null=True, blank=True, related_name="alerts",
    )
    created_at = models.DateTimeField(default=timezone.now)
    dismissed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class SchedulerState(models.Model):
    """One row: when `send_scheduled` last ran, and whether a run is in progress."""

    last_run_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True)
