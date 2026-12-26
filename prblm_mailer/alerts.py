"""Telling an admin that something needs them.

An alert is always stored, so it shows in the admin whatever else happens. It is emailed
too when there is someone to email: the campaign's own addresses, else the site's
ALERT_EMAIL. A campaign can switch each kind of email off.
"""
import logging

from django.utils import timezone

from .conf import get_setting
from .models import Alert, split_addresses

logger = logging.getLogger(__name__)

NOT_READY, PAUSED, FAILED, FINISHED = "not_ready", "paused", "failed", "finished"


def recipients(campaign=None):
    if campaign is not None:
        own = split_addresses(campaign.alert_emails)
        if own:
            return own
    fallback = get_setting("ALERT_EMAIL")
    return split_addresses(fallback) if isinstance(fallback, str) else list(fallback or [])


def raise_alert(kind, key, message, *, campaign=None, broadcast=None):
    """Record an alert once per `key`, and email it if anyone is listening."""
    from .sending import absolute_url, send_alert_email

    alert, created = Alert.objects.get_or_create(
        key=f"{kind}:{key}"[:255],
        defaults={"message": message, "campaign": campaign, "broadcast": broadcast},
    )
    if not created:
        return None

    wanted = campaign is None or getattr(campaign, f"alert_{kind}")
    to = recipients(campaign) if wanted else []
    if to:
        about = campaign.name if campaign else (broadcast.subject if broadcast else "Newsletter")
        try:
            send_alert_email(
                to, f"[Newsletter] {' '.join(about.split())}",
                f"{message}\n\n{absolute_url(admin_url(alert))}\n")
        except Exception:  # noqa: BLE001 — often the very mail problem being reported
            logger.exception("Could not email alert %s; it still shows in the admin", alert.key)
    return alert


def settle(broadcast):
    """Sending or rescheduling a newsletter answers whatever its open alerts asked for."""
    broadcast.alerts.filter(dismissed_at__isnull=True).update(dismissed_at=timezone.now())


def admin_url(alert):
    from django.urls import reverse

    if alert.campaign_id:
        return reverse("prblm_mailer_campaign", args=[alert.campaign_id])
    if alert.broadcast_id:
        return reverse("prblm_mailer_send", args=[alert.broadcast_id])
    return reverse("prblm_mailer_alerts")


def open_alerts():
    return Alert.objects.filter(dismissed_at__isnull=True)
