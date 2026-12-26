"""How a campaign runs: its dates, who gets which email, and pausing.

An email in a campaign is an ordinary `Broadcast` with a `campaign` and a `position`.
Two kinds of people receive it:

* **The main audience** follows `Broadcast.scheduled_at`: everyone on the same day.
* **Late joiners on their own pace** follow the gaps instead, counted from the day each
  of their emails actually went out. Counting from the real day, not a planned one, is
  what stops anyone receiving a pile of overdue emails at once after an outage.

A campaign can only run when every email is ready, and has to be paused to change
anything. So nothing here has to cope with an unfinished email coming due.

All dates are in the site's time zone (`TIME_ZONE`), not the viewing admin's.
"""
import datetime
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import alerts, audience, sending
from .models import Broadcast, Campaign, CampaignMember, Delivery, SentVersion

logger = logging.getLogger(__name__)

# How late an email may still go out by itself. Beyond this a person decides.
GRACE = datetime.timedelta(hours=24)

NEEDS_TIME_ZONES = "Sending at a set time needs USE_TZ = True in the site's Django settings."

RESUME_SHIFT, RESUME_NOW, RESUME_SKIP = "shift", "now", "skip"


class CampaignError(Exception):
    """The campaign can't do that; `problems` is a list of plain-English reasons."""

    def __init__(self, *problems):
        self.problems = list(problems)
        super().__init__(" ".join(self.problems))


# ------------------------------------------------------------------ dates

def site_tz():
    return timezone.get_default_timezone()


def local_date(moment):
    return timezone.localtime(moment, site_tz()).date()


def at(campaign, email, date):
    """`date` at this email's time of day, in the site's time zone."""
    return timezone.make_aware(
        datetime.datetime.combine(date, email.send_time or campaign.send_time), site_tz())


def live_emails(campaign):
    """The campaign's emails in sending order, without the skipped ones."""
    emails = list(campaign.emails.exclude(status=Broadcast.STATUS_SKIPPED))
    if campaign.kind == Campaign.KIND_DATES:
        # Undated ones last; position settles ties so the order is stable.
        emails.sort(key=lambda e: (e.send_date is None, e.send_date or datetime.date.max, e.position))
    else:
        emails.sort(key=lambda e: e.position)
    for email in emails:
        email.campaign = campaign       # saves a query each time one asks for it
    return emails


def plan(campaign, emails=None):
    """Set `planned` (a datetime or None) on each email, from the settings as they are.

    Emails the main audience has had keep their dates; the rest follow from them.
    """
    emails = live_emails(campaign) if emails is None else emails
    previous = None
    if campaign.kind == Campaign.KIND_REPEAT:
        # A skipped email still holds its place in the calendar.
        skipped = {e.position: e.send_date for e in campaign.emails.filter(
            status=Broadcast.STATUS_SKIPPED, send_date__isnull=False)}
    for email in emails:
        if campaign.kind == Campaign.KIND_REPEAT and email.main_sent_at is None:
            passed = [d for position, d in skipped.items() if position < email.position]
            base = max([d for d in [previous, *passed] if d], default=None)
            if base:
                email.send_date = base + datetime.timedelta(
                    days=campaign.interval_days + email.shift_days)
            elif campaign.start_date:
                email.send_date = campaign.start_date + datetime.timedelta(days=email.shift_days)
            else:
                email.send_date = None
        email.planned = at(campaign, email, email.send_date) if email.send_date else None
        previous = email.send_date or previous
    return emails


def gap_days(campaign, email, previous):
    """Days a person on their own pace waits between `previous` and `email`."""
    if campaign.kind == Campaign.KIND_REPEAT or not (previous and previous.send_date and email.send_date):
        return campaign.interval_days
    return max((email.send_date - previous.send_date).days, 1)


# ------------------------------------------------------- start, pause, resume

def problems(campaign, emails=None):
    """Everything that stops this campaign from running, in plain English."""
    if not settings.USE_TZ:
        return [NEEDS_TIME_ZONES]
    emails = plan(campaign) if emails is None else emails
    found = []
    if campaign.audience_lost:
        found.append("The group it was for has been deleted. Choose who gets it in Settings.")
    if not emails:
        found.append("Add at least one email.")
    for number, email in enumerate(emails, 1):
        if not email.subject.strip() or not len(email.body):
            found.append(f"Email {number} has no content yet.")
        elif not email.ready:
            found.append(f"Email {number} (“{email.subject}”) isn't marked as ready.")
        if email.planned is None:
            found.append(f"Email {number} has no date.")
    dates = [e.send_date for e in emails if e.send_date]
    if len(dates) != len(set(dates)):
        found.append("Two emails have the same date. Give each its own day.")
    if campaign.kind == Campaign.KIND_DATES:
        sent = [e.send_date for e in emails if e.main_sent_at and e.send_date]
        unsent = [e.send_date for e in emails if not e.main_sent_at and e.send_date]
        if sent and unsent and min(unsent) < max(sent):
            found.append("A new email can't be dated before one that has already been sent.")
    return found


def _lock(campaign, *statuses):
    """The campaign's row, locked, provided it is still in one of `statuses`."""
    fresh = Campaign.objects.select_for_update().get(pk=campaign.pk)
    if fresh.status not in statuses:
        raise CampaignError(f"This campaign is {fresh.get_status_display().lower()}.")
    return fresh


def _store(emails):
    """Fix the running order and dates of what hasn't gone out yet."""
    for position, email in enumerate(emails, 1):
        if email.main_sent_at is None:
            # Positions only ever grow past what's been sent or skipped, so nobody's
            # progress (done_position) points at a different email afterwards.
            email.scheduled_at = email.planned
            email.save(update_fields=["scheduled_at", "send_date", "shift_days", "position", "updated_at"])


def _number(campaign, emails):
    """Give unsent emails consecutive positions after everything already used."""
    used = [e.position for e in emails if e.main_sent_at]
    used += campaign.emails.filter(
        status=Broadcast.STATUS_SKIPPED).values_list("position", flat=True)
    following = max(used, default=0) + 1
    for email in emails:
        if email.main_sent_at is None:
            email.position = following
            following += 1


@transaction.atomic
def start(campaign, now=None):
    now = now or timezone.now()
    campaign = _lock(campaign, Campaign.STATUS_DRAFT)
    emails = plan(campaign)
    found = problems(campaign, emails)
    if not found and emails[0].planned <= now:
        found.append("The first email's date and time have already passed. Pick a later one.")
    if found:
        raise CampaignError(*found)
    _number(campaign, emails)
    _store(emails)
    campaign.status = Campaign.STATUS_RUNNING
    campaign.save(update_fields=["status", "updated_at"])
    enrol(campaign, emails, now)
    _settle_alerts(campaign, now)
    return campaign


@transaction.atomic
def pause(campaign):
    campaign = _lock(campaign, Campaign.STATUS_RUNNING)
    campaign.status = Campaign.STATUS_PAUSED
    campaign.save(update_fields=["status", "updated_at"])
    return campaign


@transaction.atomic
def finish(campaign):
    campaign = _lock(campaign, Campaign.STATUS_RUNNING, Campaign.STATUS_PAUSED)
    campaign.status = Campaign.STATUS_FINISHED
    campaign.save(update_fields=["status", "updated_at"])
    _settle_alerts(campaign, timezone.now())
    return campaign


def _settle_alerts(campaign, now):
    """Starting, resuming or finishing answers whatever the open alerts were asking for."""
    campaign.alerts.filter(dismissed_at__isnull=True).exclude(
        key__startswith=f"{alerts.FINISHED}:").update(dismissed_at=now)


def missed(emails, now):
    """Main-audience emails whose planned moment has passed without them going out."""
    return [e for e in emails if e.main_sent_at is None and e.planned and e.planned <= now]


def _shift(campaign, emails, now):
    """Move every unsent email back by whole days until the first one is in the future."""
    late = missed(emails, now)
    if not late:
        return emails
    first, days = late[0], 0
    while at(campaign, first, first.send_date + datetime.timedelta(days=days)) <= now:
        days += 1
    if campaign.kind == Campaign.KIND_REPEAT:
        first.shift_days += days        # the later ones follow from it
    else:
        for email in emails:
            if email.main_sent_at is None:
                email.send_date += datetime.timedelta(days=days)
    return plan(campaign, emails)


def resume_options(campaign, now=None):
    """What the resume page shows: the missed emails, and the dates each choice gives."""
    now = now or timezone.now()
    emails = plan(campaign)
    late = missed(emails, now) if settings.USE_TZ else []
    shifted = _shift(campaign, plan(campaign), now) if late else []
    return {
        "missed": late,
        "shifted": [e for e in shifted if e.main_sent_at is None],
        "problems": problems(campaign, emails),
    }


@transaction.atomic
def resume(campaign, choice="", now=None):
    now = now or timezone.now()
    campaign = _lock(campaign, Campaign.STATUS_PAUSED)
    if not settings.USE_TZ:
        raise CampaignError(NEEDS_TIME_ZONES)
    emails = plan(campaign)
    late = missed(emails, now)
    if late and choice not in (RESUME_SHIFT, RESUME_NOW, RESUME_SKIP):
        raise CampaignError("Choose what to do with the emails that were missed.")

    if late and choice == RESUME_SKIP:
        _number(campaign, emails)
        _store(emails)
        for email in late:
            if email.deliveries.exists():
                # Some people already have it, so it did happen; it just stops here.
                email.main_sent_at = now
            else:
                email.status = Broadcast.STATUS_SKIPPED
            email.save(update_fields=["status", "main_sent_at", "updated_at"])
        emails = plan(campaign)
    elif late and choice == RESUME_SHIFT:
        emails = _shift(campaign, emails, now)

    found = problems(campaign, emails) if emails else []
    if found:
        raise CampaignError(*found)
    _number(campaign, emails)
    _store(emails)
    if late and choice == RESUME_NOW:
        # Only the moment changes, not the planned day, so later emails stay put.
        for email in late:
            email.scheduled_at = now
            email.save(update_fields=["scheduled_at", "updated_at"])

    # People on their own pace were paused as well: whatever came due meanwhile goes at
    # the next send time, and their following gaps count from there.
    for member in campaign.members.filter(active=True).exclude(mode=CampaignMember.MODE_MAIN):
        email, previous = next_email(member, emails)
        if email and not follows_main(member, email) and due_at(campaign, member, email, previous) <= now:
            member.pace_from = now
            member.save(update_fields=["pace_from"])

    campaign.status = Campaign.STATUS_RUNNING
    campaign.save(update_fields=["status", "updated_at"])
    _settle_alerts(campaign, now)
    return campaign


# ----------------------------------------------------------------- people

def next_email(member, emails):
    """(the member's next email, the one before it), or (None, last)."""
    previous = None
    for email in emails:
        if email.position > member.done_position:
            return email, previous
        previous = email
    return None, previous


def follows_main(member, email):
    """Whether this member gets `email` together with the main audience."""
    if member.mode == CampaignMember.MODE_MAIN:
        return True
    return member.mode == Campaign.LATE_CATCH_UP and email.main_sent_at is None


def _next_slot(campaign, email, after):
    date = local_date(after)
    slot = at(campaign, email, date)
    return slot if slot > after else at(campaign, email, date + datetime.timedelta(days=1))


def due_at(campaign, member, email, previous):
    """When `member` should get `email`, their next one."""
    if follows_main(member, email):
        if member.mode == Campaign.LATE_CATCH_UP and member.last_on and email.scheduled_at:
            # Their last catch-up email may have gone out today; don't send two at once.
            return max(email.scheduled_at,
                       at(campaign, email, member.last_on + datetime.timedelta(days=1)))
        return email.scheduled_at
    if member.pace_from or member.last_on is None:
        due = _next_slot(campaign, email, member.pace_from or member.joined_at)
    else:
        days = (campaign.catch_up_days if member.mode == Campaign.LATE_CATCH_UP
                else gap_days(campaign, email, previous))
        due = at(campaign, email, member.last_on + datetime.timedelta(days=days))
    if email.main_sent_at is None and email.scheduled_at:
        due = max(due, email.scheduled_at)      # never ahead of the main audience
    return due


def enrol(campaign, emails, now):
    """Bring the member list in line with the audience as it is right now."""
    in_audience = set(audience.resolve(campaign).values_list("pk", flat=True))
    members = {m.subscription_id: m for m in campaign.members.all()}

    sent = [e for e in emails if e.main_sent_at]
    main_done = bool(emails) and len(sent) == len(emails)
    if not main_done or campaign.keep_open:
        fresh = []
        for pk in sorted(in_audience - members.keys()):
            member = CampaignMember(campaign=campaign, subscription_id=pk, joined_at=now)
            if sent:
                if campaign.late_joiners == Campaign.LATE_REMAINING:
                    member.done_position = max(e.position for e in sent)
                else:
                    member.mode = campaign.late_joiners
                    member.pace_from = now
            fresh.append(member)
        # ignore_conflicts: an admin starting the campaign can overlap a cron run.
        CampaignMember.objects.bulk_create(fresh, batch_size=500, ignore_conflicts=True)

    gone = [m.pk for pk, m in members.items() if m.active and pk not in in_audience]
    for i in range(0, len(gone), 500):
        CampaignMember.objects.filter(pk__in=gone[i : i + 500]).update(active=False)

    for pk, member in members.items():
        if member.active or pk not in in_audience:
            continue
        # Back again: they carry on from where they stopped. If the main audience has
        # moved on without them, they follow at their own pace instead.
        member.active = True
        email, _ = next_email(member, emails)
        if email and email.main_sent_at and member.mode == CampaignMember.MODE_MAIN:
            member.mode = Campaign.LATE_RESTART
        if member.mode != CampaignMember.MODE_MAIN:
            member.pace_from = now
        member.save(update_fields=["active", "mode", "pace_from"])


# ---------------------------------------------------------------- running

def stop_with_alert(campaign, email, reason, now):
    """Pause a running campaign that can't go on by itself, and say why."""
    Campaign.objects.filter(pk=campaign.pk, status=Campaign.STATUS_RUNNING).update(
        status=Campaign.STATUS_PAUSED, updated_at=now)
    alerts.raise_alert(
        alerts.FAILED, f"campaign:{campaign.pk}:{email.pk}:{now.isoformat()}",
        f"The campaign “{campaign.name}” was paused at “{email.subject}”. {reason}",
        campaign=campaign)


def _send(email, members, now):
    """Send one campaign email to `members`, then move them on."""
    people = [m.subscription for m in members]
    html = sending.render_email_html(email)
    try:
        sending.deliver(email, html, people)
    finally:
        # Also after a failure: earlier batches may well have gone out.
        sent, failed = sending.delivery_counts(email)
        if sent or failed:
            email.emails_sent, email.emails_failed = sent, failed
            email.status = Broadcast.STATUS_SENT
            email.sent_at = email.sent_at or now
            email.sent_html = html
            email.sent_audience = email.sent_audience or audience.describe(email.campaign)[:500]
            email.save(update_fields=[
                "emails_sent", "emails_failed", "status", "sent_at", "sent_html",
                "sent_audience", "updated_at"])
            if not email.versions.filter(html=html, subject=email.subject).exists():
                SentVersion.objects.create(
                    broadcast=email, html=html, subject=email.subject, first_sent_at=now)

    for member in members:
        member.done_position, member.last_on, member.pace_from = email.position, local_date(now), None
    CampaignMember.objects.bulk_update(
        members, ["done_position", "last_on", "pace_from"], batch_size=200)


def run(campaign, now=None):
    """Send whatever this running campaign owes right now. Called by the scheduler."""
    now = now or timezone.now()
    # The scheduler's copy may predate a long send: its group could be gone by now.
    campaign.refresh_from_db()
    if campaign.status != Campaign.STATUS_RUNNING:
        return
    emails = live_emails(campaign)
    emails.sort(key=lambda e: e.position)       # fixed at start/resume

    overdue = next((e for e in emails if e.main_sent_at is None
                    and e.scheduled_at and e.scheduled_at < now - GRACE), None)
    if overdue:
        stop_with_alert(
            campaign, overdue,
            "It is more than 24 hours late, so it was held instead of sent. Resume the "
            "campaign to choose what happens to it.", now)
        return

    enrol(campaign, emails, now)
    members = list(campaign.members.filter(active=True).select_related("subscription__newsletter"))

    due_now = next((e for e in emails if e.main_sent_at is None
                    and e.scheduled_at and e.scheduled_at <= now), None)
    if due_now and not members:
        stop_with_alert(
            campaign, due_now,
            "Nobody in its groups is a confirmed subscriber, so there was no one to send it to.", now)
        return

    for email in emails:
        # An admin may have pressed Pause while the previous email was going out.
        if not Campaign.objects.filter(pk=campaign.pk, status=Campaign.STATUS_RUNNING).exists():
            return
        due = []
        for member in members:
            mine, previous = next_email(member, emails)
            if mine is not email:
                continue
            when = due_at(campaign, member, email, previous)
            if when is None or when > now:
                continue
            if when < now - GRACE and not follows_main(member, email):
                member.pace_from = now      # next send time, not the middle of the night
                member.save(update_fields=["pace_from"])
                continue
            due.append(member)
        if due:
            try:
                _send(email, due, now)
            except Exception as exc:  # noqa: BLE001 — stop, tell someone, never retry blindly
                logger.exception("Campaign %s failed at email %s", campaign.pk, email.pk)
                stop_with_alert(campaign, email, f"Sending failed: {exc}", now)
                return
        if email.main_sent_at is None and email.scheduled_at and email.scheduled_at <= now:
            email.main_sent_at = now
            email.save(update_fields=["main_sent_at", "updated_at"])

    _wrap_up(campaign, emails, members, now)


def _wrap_up(campaign, emails, members, now):
    if not emails:
        # Its only email was skipped: nothing is left to send, to anyone.
        Campaign.objects.filter(pk=campaign.pk, status=Campaign.STATUS_RUNNING).update(
            status=Campaign.STATUS_FINISHED, updated_at=now)
        return
    if any(e.main_sent_at is None for e in emails):
        return
    key = f"{campaign.pk}:{emails[-1].pk}"
    # Checked first: a campaign kept open gets here on every run, and counting is work.
    if not campaign.alerts.filter(key=f"{alerts.FINISHED}:{key}").exists():
        alerts.raise_alert(alerts.FINISHED, key, _summary(campaign, emails), campaign=campaign)
    behind = any(next_email(m, emails)[0] for m in members)
    if not campaign.keep_open and not behind:
        Campaign.objects.filter(pk=campaign.pk, status=Campaign.STATUS_RUNNING).update(
            status=Campaign.STATUS_FINISHED, updated_at=now)


def _summary(campaign, emails):
    lines = [f"The last email of “{campaign.name}” has gone out. So far:"]
    for number, email in enumerate(emails, 1):
        stats = email.engagement_stats()
        lines.append(f"{number}. {email.subject}: {email.emails_sent} sent, "
                     f"{stats['opens_unique']} opened, {stats['clicks_unique']} clicked")
    return "\n".join(lines)


def remind(campaign, now=None):
    """The "coming up, but nothing will happen" alerts."""
    if not settings.USE_TZ:
        return
    now = now or timezone.now()
    upcoming = next((e for e in plan(campaign) if e.main_sent_at is None and e.planned), None)
    if upcoming is None or upcoming.planned > now + datetime.timedelta(days=campaign.remind_days):
        return
    day = f"{upcoming.send_date.day} {upcoming.send_date:%B %Y}"
    if campaign.status == Campaign.STATUS_DRAFT:
        found = problems(campaign)
        alerts.raise_alert(
            alerts.NOT_READY, f"{campaign.pk}:{upcoming.send_date}",
            f"The campaign “{campaign.name}” is due to start on {day}, but it hasn't been "
            f"started. " + (" ".join(found) if found else "Everything is ready: press Start."),
            campaign=campaign)
    elif campaign.status == Campaign.STATUS_PAUSED:
        alerts.raise_alert(
            alerts.PAUSED, f"{campaign.pk}:{upcoming.pk}:{upcoming.send_date}",
            f"The campaign “{campaign.name}” is paused, and “{upcoming.subject}” is due on "
            f"{day}. Nothing goes out until you resume it.", campaign=campaign)


# ----------------------------------------------------------------- editing

def editable(campaign):
    return campaign.status in (Campaign.STATUS_DRAFT, Campaign.STATUS_PAUSED)


@transaction.atomic
def add_emails(campaign, count=1, template=None):
    """Append `count` draft emails, each starting as a copy of `template`."""
    campaign = _lock(campaign, Campaign.STATUS_DRAFT, Campaign.STATUS_PAUSED)
    last = max(campaign.emails.values_list("position", flat=True), default=0)
    return [
        Broadcast.objects.create(
            campaign=campaign, position=last + n,
            subject=f"{campaign.name}: email {last + n}"[:255],
            body=template.body if template else [],
        )
        for n in range(1, count + 1)
    ]


@transaction.atomic
def move(campaign, email, up):
    """Swap an unsent email with its unsent neighbour (repeating campaigns)."""
    _lock(campaign, Campaign.STATUS_DRAFT, Campaign.STATUS_PAUSED)
    emails = [e for e in live_emails(campaign) if not untouchable(e)]
    index = next((i for i, e in enumerate(emails) if e.pk == email.pk), None)
    other = None if index is None else index + (-1 if up else 1)
    if other is None or not 0 <= other < len(emails):
        return
    a, b = emails[index], emails[other]
    a.position, b.position = b.position, a.position
    # A delay belongs to its place in the calendar, not to the email that sat there.
    a.shift_days, b.shift_days = b.shift_days, a.shift_days
    for item in (a, b):
        item.save(update_fields=["position", "shift_days", "updated_at"])


def untouchable(email):
    """Sent (or perhaps sent) to somebody, or skipped: its place in the series is fixed.

    The deliveries matter after a crash, which can leave people who may have the email
    before its status could be saved.
    """
    return (bool(email.main_sent_at)
            or email.status in (Broadcast.STATUS_SENT, Broadcast.STATUS_SKIPPED)
            or email.deliveries.exists())


def unknown_count(email):
    return email.deliveries.filter(status=Delivery.STATUS_UNKNOWN).count()
