"""Everything that happens without anyone pressing a button.

`manage.py send_scheduled` calls `run()` every few minutes from cron. One run at a time:
a second one that starts while the first is busy simply leaves.
"""
import datetime
import logging

from django.conf import settings
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from . import alerts, audience, campaigns, sending
from .conf import get_setting
from .models import Broadcast, Campaign, Delivery, SchedulerState

logger = logging.getLogger(__name__)

# After this long without a sign of life, a run or a send counts as crashed.
STUCK_AFTER = datetime.timedelta(minutes=30)
# Cron is expected every few minutes; past this the admin says it has stopped.
STALLED_AFTER = datetime.timedelta(minutes=20)


def _touch_lock():
    SchedulerState.objects.filter(pk=1).update(locked_at=timezone.now())


def run():
    """One pass. Returns False when another run is already busy."""
    now = timezone.now()
    SchedulerState.objects.get_or_create(pk=1)
    if not SchedulerState.objects.filter(pk=1).filter(
        Q(locked_at__isnull=True) | Q(locked_at__lt=now - STUCK_AFTER)
    ).update(locked_at=now, last_run_at=now):
        return False

    try:
        # Separate steps, each guarded: one broken campaign must not hold up the rest.
        _guard(_recover, now)
        for broadcast in Broadcast.objects.filter(
            campaign__isnull=True, status=Broadcast.STATUS_SCHEDULED, scheduled_at__lte=now,
        ).order_by("scheduled_at"):
            _touch_lock()
            _guard(_send_single, broadcast, now)
        for campaign in Campaign.objects.filter(status=Campaign.STATUS_RUNNING).order_by("pk"):
            _touch_lock()
            _guard(campaigns.run, campaign, now)
        for campaign in Campaign.objects.filter(
            status__in=[Campaign.STATUS_DRAFT, Campaign.STATUS_PAUSED]
        ):
            _guard(campaigns.remind, campaign, now)
    finally:
        SchedulerState.objects.filter(pk=1).update(locked_at=None)
    return True


def _guard(step, *args):
    try:
        step(*args)
    except Exception:  # noqa: BLE001
        logger.exception("Scheduled step %s failed", step.__name__)


def _send_single(broadcast, now):
    def hold(reason):
        # Conditional: someone may have cancelled the schedule a moment ago.
        if Broadcast.objects.filter(
            pk=broadcast.pk, status=Broadcast.STATUS_SCHEDULED
        ).update(status=Broadcast.STATUS_HELD, error=reason, updated_at=now):
            alerts.raise_alert(
                alerts.FAILED, f"held:{broadcast.pk}:{broadcast.scheduled_at.isoformat()}",
                f"“{broadcast.subject}” was not sent. {reason}", broadcast=broadcast)

    if broadcast.scheduled_at < now - campaigns.GRACE:
        return hold("It is more than 24 hours late, so it was held. Send it now or pick a new time.")
    if not audience.resolve(broadcast).exists():
        return hold("Nobody in the chosen groups is a confirmed subscriber.")
    try:
        sending.send_broadcast(broadcast.pk, from_statuses=(Broadcast.STATUS_SCHEDULED,))
    except Exception as exc:  # noqa: BLE001 — send_broadcast has already logged and stored it
        alerts.raise_alert(
            alerts.FAILED, f"single:{broadcast.pk}:{now.isoformat()}",
            f"“{broadcast.subject}” failed to send: {exc}", broadcast=broadcast)


def _recover(now):
    """Settle sends whose process died half-way. They are never retried by themselves."""
    reason = ("The server stopped while it was being sent, so some people may have it and "
              "some may not.")
    stale = Delivery.objects.filter(
        status=Delivery.STATUS_SENDING, at__lt=now - STUCK_AFTER)
    affected = set(stale.values_list("broadcast_id", flat=True))
    stale.update(status=Delivery.STATUS_UNKNOWN)

    stuck = Broadcast.objects.filter(
        campaign__isnull=True, status=Broadcast.STATUS_SENDING, updated_at__lt=now - STUCK_AFTER)
    for broadcast in stuck:
        Broadcast.objects.filter(pk=broadcast.pk).update(
            status=Broadcast.STATUS_FAILED, error=reason, updated_at=now)
        alerts.raise_alert(
            alerts.FAILED, f"stuck:{broadcast.pk}:{now.isoformat()}",
            f"“{broadcast.subject}” didn't finish sending. {reason}", broadcast=broadcast)

    for email in Broadcast.objects.filter(
        pk__in=affected, campaign__status=Campaign.STATUS_RUNNING
    ).select_related("campaign"):
        campaigns.stop_with_alert(email.campaign, email, reason, now)


def environment():
    """What a run would work with, so `setup_cron` can tell whether cron sees the same site.
    It ends up on screen, so it says whether mail credentials exist, never what they are."""
    database = connection.settings_dict
    return {
        "database": str(database["NAME"]),
        "database_host": str(database.get("HOST") or ""),
        "delivery": str(get_setting("DELIVERY")),
        "mail_credentials": any((getattr(settings, "ANYMAIL", None) or {}).values()),
    }


def waiting():
    """Whether anything is relying on cron."""
    return (Broadcast.objects.filter(status=Broadcast.STATUS_SCHEDULED).exists()
            or Campaign.objects.filter(status=Campaign.STATUS_RUNNING).exists())


def stalled():
    """True when something is waiting to be sent but `send_scheduled` isn't running."""
    if not waiting():
        return False
    state = SchedulerState.objects.filter(pk=1).first()
    return (state is None or state.last_run_at is None
            or state.last_run_at < timezone.now() - STALLED_AFTER)
