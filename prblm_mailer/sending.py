"""Render a broadcast to email HTML and send it via Mailgun (anymail).

The body (MJML blocks) compiles to email-safe HTML with `mrml`. Sending goes through
Anymail's Mailgun backend using the batch API: one call per 1000 recipients, with
per-recipient merge variables, so nobody sees another address and each person gets
their own unsubscribe link.

`DRY_RUN` (a package setting, defaults to DEBUG) logs the message instead of posting
it — the one safety valve dev and staging need.
"""
import logging
import pathlib
import socket

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.console import EmailBackend as ConsoleBackend
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from anymail.message import AnymailMessage

from . import alerts, audience
from .conf import DELIVERY_MODES, get_setting
from .models import Broadcast, Delivery, SchedulerState
from .tokens import oneclick_token

logger = logging.getLogger(__name__)

try:  # Django 6.1+: named mailers replace EMAIL_BACKEND and get_connection().
    from django.core.mail import mailers
except ImportError:
    mailers = None

# Handed to the backends we build ourselves. Django 6.1 treats a backend built without
# an alias as a deprecated direct construction; older versions ignore the argument.
LOCAL_MAILER_ALIAS = "prblm_mailer_local"

BATCH_SIZE = 1000  # Mailgun's per-batch recipient limit

# The merge variables that appear in the HTML/headers as %recipient.KEY%. Mailgun
# substitutes these per recipient at send time; the local modes do it in Python
# (see _personalize) since only Mailgun understands the placeholder syntax.
PLACEHOLDER_KEYS = ("name", "email", "unsubscribe_url", "oneclick_url")


def _base_url():
    """The site's absolute base URL for email links.

    Prefers WAGTAILADMIN_BASE_URL; falls back to the current Wagtail Site's root URL
    so links still resolve when it isn't set (a startup check warns about this).
    """
    base = getattr(settings, "WAGTAILADMIN_BASE_URL", "") or ""
    if base:
        return base.rstrip("/")
    try:
        from wagtail.models import Site

        site = Site.objects.filter(is_default_site=True).first() or Site.objects.first()
        if site is not None:
            return site.root_url.rstrip("/")
    except Exception:  # noqa: BLE001 — never let URL-building crash a send
        pass
    return ""


def absolute_url(path):
    return f"{_base_url()}{path}"


def _from_email():
    """"Name <addr>" if a from-name is configured, else the bare address."""
    addr = get_setting("FROM_EMAIL")
    name = get_setting("FROM_NAME")
    return f'"{name}" <{addr}>' if name else addr


def render_email_html(broadcast):
    """The broadcast's body, as email-ready HTML (MJML compiled by mrml)."""
    import mrml

    # The footer (company name, postal address, contact) is authored per-newsletter
    # in the Footer block — there is no fixed template footer to fill from settings.
    mjml = render_to_string("prblm_mailer/email.html", {"broadcast": broadcast})
    return mrml.to_html(mjml).content


def subscription_context(subscription):
    """Per-recipient merge variables, substituted by Mailgun at send time."""
    return {
        "name": subscription.name or "",
        "email": subscription.email,
        # Visible link in the body — django-newsletter's confirm-flow URL.
        "unsubscribe_url": absolute_url(subscription.unsubscribe_activate_url()),
        # One-click target for the List-Unsubscribe header (RFC 8058).
        "oneclick_url": absolute_url(
            reverse("prblm_mailer:oneclick_unsubscribe", args=[oneclick_token(subscription)])
        ),
    }


def _delivery():
    """The active delivery mode, validated."""
    mode = get_setting("DELIVERY")
    if mode not in DELIVERY_MODES:
        raise ImproperlyConfigured(
            f"PRBLM_MAILER['DELIVERY'] must be one of {DELIVERY_MODES}, got {mode!r}."
        )
    return mode


def delivery_mode():
    """The active, validated delivery mode — public helper for the admin UI."""
    return _delivery()


def _personalize(html, context):
    """Substitute the %recipient.KEY% placeholders ourselves (what Mailgun would do).

    Used by the console/local modes and by test sends, where there is no Mailgun to
    expand the placeholders — otherwise the email shows raw %recipient.…% text.
    """
    for key in PLACEHOLDER_KEYS:
        html = html.replace(f"%recipient.{key}%", str(context.get(key, "")))
    return html


def _check_smtp_reachable(host, port):
    """Fail with a helpful hint if no local inbox is listening (DELIVERY='local')."""
    try:
        with socket.create_connection((host, port), timeout=2):
            return
    except OSError as exc:
        raise RuntimeError(
            f"DELIVERY='local' but nothing is listening on {host}:{port}. Start a local "
            f"inbox first — e.g. mailcrab:\n"
            f"    docker run -d -p 1080:1080 -p 1025:1025 marlonb/mailcrab\n"
            f"then read the mail at http://localhost:1080  ({exc})"
        ) from exc


def _local_connection(mode):
    """A mail connection for a local mode: the console, or SMTP to a local inbox.

    Built from the backend classes, not get_connection(path): Django 6.1 refuses a
    backend path once a site defines MAILERS. The credentials and TLS are spelled out
    so a local inbox never inherits the host's real SMTP login from EMAIL_* settings.
    """
    if mode == "console":
        return ConsoleBackend(alias=LOCAL_MAILER_ALIAS)
    host = get_setting("LOCAL_SMTP_HOST")
    port = int(get_setting("LOCAL_SMTP_PORT"))
    _check_smtp_reachable(host, port)
    return SMTPBackend(
        host=host, port=port, username="", password="", use_tls=False, use_ssl=False,
        alias=LOCAL_MAILER_ALIAS,
    )


def _default_connection():
    """The site's own mailer: MAILERS["default"] on Django 6.1+, else EMAIL_BACKEND."""
    return mailers.default if mailers is not None else get_connection()


def _deliver(message, connection=None):
    """Send one message through `connection`, or the site's default mailer.

    Passing the connection here rather than as `connection=` on the message keeps
    clear of Django 6.1's deprecation of that argument, on every version.
    """
    if connection is None:
        connection = _default_connection()
    connection.send_messages([message])


def _send_local(broadcast, html, subscriptions, connection):
    """Send one personalized copy per recipient through `connection` (console/SMTP).

    No Mailgun batch/merge — each recipient gets their own message with the merge
    placeholders already filled in, so a local inbox shows a real, finished email.
    Returns the addresses that failed; a bad recipient is logged and skipped, not fatal.
    """
    reply_to = get_setting("REPLY_TO")
    failed = set()
    for subscription in subscriptions:
        context = subscription_context(subscription)
        personal_html = _personalize(html, context)
        message = EmailMultiAlternatives(
            subject=broadcast.subject,
            body=strip_tags(personal_html),
            from_email=_from_email(),
            to=[subscription.email],
        )
        message.attach_alternative(personal_html, "text/html")
        message.extra_headers = {
            "List-Unsubscribe": f"<{context['oneclick_url']}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
        if reply_to:
            message.reply_to = [reply_to]
        try:
            _deliver(message, connection)
        except Exception:  # noqa: BLE001 — one bad address must not stop the run
            failed.add(subscription.email)
            logger.exception("Local delivery to %s failed", subscription.email)
    return failed


def _send_mailgun(broadcast, html, subscriptions, connection):
    """Send one batch through Anymail's Mailgun API. Returns the refused addresses."""
    message = _build_message(
        subject=broadcast.subject, html=html, subscriptions=subscriptions, broadcast=broadcast,
    )
    _deliver(message, connection)
    recipients = message.anymail_status.recipients
    return {email for email, r in recipients.items() if r.status in ("failed", "rejected")}


def _surely_not_sent(exc):
    """True only when this error proves the batch never left.

    Anything else — a timeout, a dropped connection, a 5xx — may have been accepted
    before it went wrong, and guessing "not sent" would mail people twice.
    """
    from anymail.exceptions import (
        AnymailConfigurationError, AnymailInvalidAddress, AnymailRecipientsRefused,
        AnymailSerializationError, AnymailUnsupportedFeature,
    )
    from requests.exceptions import ConnectTimeout

    if isinstance(exc, (ImproperlyConfigured, AnymailConfigurationError,
                        AnymailInvalidAddress, AnymailRecipientsRefused,
                        AnymailSerializationError, AnymailUnsupportedFeature)):
        return True
    if isinstance(exc.__cause__, ConnectTimeout):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status != 408


def deliver(broadcast, html, subscriptions):
    """Send `broadcast` to those of `subscriptions` who haven't had it yet.

    Each batch is claimed as `Delivery` rows before the mail call and settled after it.
    The unique (broadcast, subscription) pair is what makes a retry, a crash or two
    overlapping runs safe. Raises on failure, leaving the claims marked `unknown`
    unless the error proves nothing was sent.
    """
    mode = _delivery()
    if mode == "dry_run":
        connection = None
    else:       # opened first: an unreachable inbox must fail before anyone is claimed
        connection = _local_connection(mode) if mode != "mailgun" else _default_connection()

    had = set(broadcast.deliveries.values_list("subscription_id", flat=True))
    todo = [s for s in subscriptions if s.pk not in had]

    for i in range(0, len(todo), BATCH_SIZE):
        batch = todo[i : i + BATCH_SIZE]
        with transaction.atomic():
            Delivery.objects.bulk_create(
                [Delivery(broadcast=broadcast, subscription=s) for s in batch])
            # Shows the send is alive, so nothing mistakes it for a crashed one.
            Broadcast.objects.filter(pk=broadcast.pk).update(updated_at=timezone.now())
            # Likewise for the scheduler's lock, or a send longer than its limit would let
            # a second run start on the same people.
            SchedulerState.objects.filter(locked_at__isnull=False).update(locked_at=timezone.now())
        claims = Delivery.objects.filter(
            broadcast=broadcast, status=Delivery.STATUS_SENDING,
            subscription_id__in=[s.pk for s in batch])
        try:
            if mode == "dry_run":
                logger.info("DRY_RUN: would send broadcast %s to %d recipient(s): %s",
                            broadcast.pk, len(batch), [s.email for s in batch])
                refused = set()
            elif mode == "mailgun":
                refused = _send_mailgun(broadcast, html, batch, connection)
            else:
                refused = _send_local(broadcast, html, batch, connection)
        except Exception as exc:
            if _surely_not_sent(exc):
                claims.delete()
            else:
                claims.update(status=Delivery.STATUS_UNKNOWN)
            raise
        if refused:
            claims.filter(subscription_id__in=[s.pk for s in batch if s.email in refused]
                          ).update(status=Delivery.STATUS_FAILED)
        claims.update(status=Delivery.STATUS_SENT)


def delivery_counts(broadcast):
    """(sent, failed) so far, across every attempt."""
    sent = broadcast.deliveries.filter(status=Delivery.STATUS_SENT).count()
    return sent, broadcast.deliveries.count() - sent


def forget_unknown(broadcast):
    """Make people whose copy may not have gone out eligible again. A person decides
    this, never the scheduler: some of them may get the email twice."""
    from .models import CampaignMember

    unknown = broadcast.deliveries.filter(status=Delivery.STATUS_UNKNOWN)
    people = list(unknown.values_list("subscription_id", flat=True))
    if broadcast.campaign_id:
        CampaignMember.objects.filter(
            campaign=broadcast.campaign_id, subscription__in=people,
            done_position=broadcast.position,
        ).update(done_position=max(broadcast.position - 1, 0))
    unknown.delete()
    return len(people)


def _build_message(*, subject, html, subscriptions, broadcast=None):
    """One AnymailMessage covering a batch of up to BATCH_SIZE recipients."""
    merge_data = {s.email: subscription_context(s) for s in subscriptions}

    message = AnymailMessage(
        subject=subject,
        body=strip_tags(html),  # plain-text fallback
        from_email=_from_email(),
        to=list(merge_data.keys()),
    )
    message.attach_alternative(html, "text/html")
    message.merge_data = merge_data
    message.merge_global_data = {"name": "", "unsubscribe_url": "", "oneclick_url": ""}

    # Per-recipient id, so a future click/event webhook can attribute correctly. Must
    # be merge_metadata, not metadata: a plain custom variable would apply to the whole
    # batch and pin every event to one person.
    message.merge_metadata = {
        s.email: {"subscription_id": str(s.pk)} for s in subscriptions
    }
    if broadcast is not None:
        message.metadata = {"broadcast_id": str(broadcast.pk)}
        message.tags = [f"broadcast-{broadcast.pk}"]

    # RFC 8058 one-click unsubscribe — required by Gmail/Yahoo for bulk since 2024.
    message.extra_headers = {
        "List-Unsubscribe": "<%recipient.oneclick_url%>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    reply_to = get_setting("REPLY_TO")
    if reply_to:
        message.reply_to = [reply_to]
    return message


def send_test(broadcast, email):
    """Send one test copy to `email`. Merge tags get dummy values so they render."""
    html = render_email_html(broadcast)
    mode = _delivery()

    if mode == "dry_run":
        logger.info("DRY_RUN: would send TEST of broadcast %s to %s (%d bytes HTML)",
                    broadcast.pk, email, len(html))
        return

    if mode in ("console", "local"):
        # No Mailgun to expand placeholders — fill dummies in ourselves.
        personal_html = _personalize(
            html, {"name": "there", "email": email, "unsubscribe_url": "#", "oneclick_url": "#"})
        message = EmailMultiAlternatives(
            subject=f"[TEST] {broadcast.subject}",
            body=strip_tags(personal_html),
            from_email=_from_email(),
            to=[email],
        )
        message.attach_alternative(personal_html, "text/html")
        _deliver(message, _local_connection(mode))
        return

    message = AnymailMessage(
        subject=f"[TEST] {broadcast.subject}",
        body=strip_tags(html),
        from_email=_from_email(),
        to=[email],
    )
    message.attach_alternative(html, "text/html")
    message.merge_global_data = {
        "name": "there", "unsubscribe_url": "#", "oneclick_url": "#",
    }
    message.metadata = {"broadcast_id": str(broadcast.pk), "test": "1"}
    _deliver(message)


def _optin_html(action, html_t, context):
    """The HTML half of the opt-in email: ours by default, the host's if they wrote one.

    django-newsletter's own subscribe.html is unstyled, so we render a branded one
    instead — but only while nobody else has claimed that template name. A host (or
    another app) that provides `newsletter/message/subscribe.html` has said what they
    want the email to look like, and silently ignoring that would be the wrong kind of
    helpful.
    """
    if action != "subscribe":
        # Only the subscribe email has a styled counterpart here.
        return html_t.render(context) if html_t else None

    if html_t is not None and not _is_django_newsletter_default(html_t):
        return html_t.render(context)

    return render_to_string("prblm_mailer/optin/subscribe.html", {
        **context,
        "brand_color": get_setting("BRAND_COLOR"),
        "from_name": get_setting("FROM_NAME"),
    })


def _is_django_newsletter_default(template):
    """True when this template is the copy that ships inside django-newsletter.

    Origin paths are a Django implementation detail, so a failure to read one means
    "assume the host overrode it" — the conservative answer, since it keeps whatever
    template was actually resolved.
    """
    try:
        import newsletter as django_newsletter

        package_dir = str(pathlib.Path(django_newsletter.__file__).resolve().parent)
        origin = str(pathlib.Path(template.origin.name).resolve())
    except Exception:  # noqa: BLE001
        return False
    return origin.startswith(package_dir)


def send_optin(subscription, action="subscribe"):
    """Send django-newsletter's opt-in/confirmation email via the plugin's DELIVERY.

    django-newsletter would send it through Django's EMAIL_BACKEND, ignoring our
    delivery mode — so a dev with DELIVERY="local" still wouldn't see it in mailcrab.
    We reuse its templates and activation URL (so the confirm link is identical) but
    route the send the same way broadcasts go: logged under dry_run, printed under
    console, to the local inbox under local, via Mailgun under mailgun.
    """
    from django.contrib.sites.models import Site
    from newsletter.models import get_render_context

    newsletter = subscription.newsletter
    subject_t, text_t, html_t = newsletter.get_templates(action)
    context = get_render_context(
        date=subscription.subscribe_date,
        site=Site.objects.get_current(),
        newsletter=newsletter,
        subscription=subscription,
    )
    subject = subject_t.render(context).strip()
    text = text_t.render(context)
    html = _optin_html(action, html_t, context)

    mode = _delivery()
    if mode == "dry_run":
        logger.info("DRY_RUN: would send opt-in (%s) to %s", action, subscription.email)
        return

    connection = _local_connection(mode) if mode in ("console", "local") else None
    message = EmailMultiAlternatives(
        subject, text, from_email=newsletter.get_sender(),
        to=[subscription.email],
    )
    if html:
        message.attach_alternative(html, "text/html")
    _deliver(message, connection)


def send_broadcast(broadcast_id, from_statuses=Broadcast.SENDABLE):
    """Send a newsletter to its audience. Campaign emails go through campaigns.py."""
    # One UPDATE decides who sends: a second click or an overlapping cron run matches
    # no row and stops here.
    claimed = Broadcast.objects.filter(
        pk=broadcast_id, campaign__isnull=True, status__in=from_statuses,
    ).update(status=Broadcast.STATUS_SENDING, updated_at=timezone.now())
    broadcast = Broadcast.objects.get(pk=broadcast_id)
    if not claimed:
        logger.warning("Broadcast %s is %s — refusing to send it",
                       broadcast_id, broadcast.status)
        return False

    try:
        html = render_email_html(broadcast)
        deliver(broadcast, html, list(audience.resolve(broadcast)))
    except Exception as exc:  # noqa: BLE001 — record the reason rather than swallow it
        broadcast.status = Broadcast.STATUS_FAILED
        broadcast.error = str(exc)
        broadcast.save(update_fields=["status", "error", "updated_at"])
        logger.exception("Broadcast %s failed", broadcast_id)
        raise

    sent, failed = delivery_counts(broadcast)
    broadcast.mark_sent(html=html, sent=sent, failed=failed)
    alerts.settle(broadcast)
    logger.info("Broadcast %s sent to %s recipient(s) (%s failed) [%s]",
                broadcast_id, sent, failed, _delivery())
    return True


def send_alert_email(recipients, subject, text):
    """A plain note to the site's own admins, routed by DELIVERY like everything else."""
    mode = _delivery()
    if mode == "dry_run":
        logger.info("DRY_RUN: would send alert to %s: %s", ", ".join(recipients), subject)
        return
    connection = _local_connection(mode) if mode != "mailgun" else None
    _deliver(EmailMultiAlternatives(
        subject, text, from_email=_from_email(), to=list(recipients)), connection)
