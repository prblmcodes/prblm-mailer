"""Admin pages for campaigns, templates and alerts.

A view here reads the form, calls `campaigns.py`, and reports back; the rules
themselves live there so the scheduler and the admin can't disagree about them.
"""
import datetime

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from wagtail.admin import messages as admin_messages
from wagtail.admin.auth import require_admin_access

from . import alerts, campaigns, scheduler, sending
from .models import Broadcast, Campaign, CampaignMember, EmailTemplate, SentVersion

MAX_NEW_EMAILS = 52


def show_notices(request):
    """The "needs attention" messages shown on our listings."""
    if scheduler.stalled():
        messages.warning(
            request,
            "Scheduled emails aren't going out: the send_scheduled command isn't running on "
            "the server. Ask whoever looks after the site to check its cron job "
            "(python manage.py setup_cron --status).")
    count = alerts.open_alerts().count()
    if count:
        admin_messages.warning(
            request, f"{count} newsletter alert{'' if count == 1 else 's'} to look at.",
            buttons=[admin_messages.button(reverse("prblm_mailer_alerts"), "View alerts")])


@require_admin_access
def alert_list(request):
    if request.method == "POST":
        chosen = alerts.open_alerts()
        if request.POST.get("alert") != "all":
            pk = request.POST.get("alert", "")
            chosen = chosen.filter(pk=pk) if pk.isdigit() else chosen.none()
        chosen.update(dismissed_at=timezone.now())
        return redirect("prblm_mailer_alerts")
    rows = [(alert, alerts.admin_url(alert)) for alert in alerts.open_alerts()
            .select_related("campaign", "broadcast")[:200]]
    return render(request, "prblm_mailer/alerts.html", {"rows": rows})


# --------------------------------------------------------------- templates

@require_admin_access
def use_template(request):
    """Pick a template; get a new draft that starts as a copy of it."""
    if request.method == "POST":
        pk = request.POST.get("template", "")
        template = get_object_or_404(EmailTemplate, pk=pk if pk.isdigit() else 0)
        draft = Broadcast.objects.create(subject=template.name, body=template.body)
        messages.success(request, f"New draft from “{template.name}”. Change the subject and content below.")
        return redirect("wagtailsnippets_prblm_mailer_broadcast:edit", draft.pk)
    return render(request, "prblm_mailer/use_template.html", {"templates": EmailTemplate.objects.all()})


@require_admin_access
def save_as_template(request, pk):
    broadcast = get_object_or_404(Broadcast, pk=pk)
    name = (request.POST.get("name") or "").strip()[:255]
    if request.method != "POST" or not name:
        if request.method == "POST":
            messages.error(request, "Give the template a name.")
        return redirect("prblm_mailer_send", pk=pk)
    template = EmailTemplate.objects.create(name=name, body=broadcast.body)
    messages.success(request, f"Saved as the template “{template.name}”.")
    return redirect("wagtailsnippets_prblm_mailer_emailtemplate:edit", template.pk)


@require_admin_access
@xframe_options_sameorigin
def sent_version(request, pk):
    """Exactly what went out, for when an email was edited after some people had it."""
    return HttpResponse(get_object_or_404(SentVersion, pk=pk).html)


# --------------------------------------------------------------- campaigns

def _back(campaign):
    return redirect("prblm_mailer_campaign", pk=campaign.pk)


@require_admin_access
def campaign_page(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk)
    if request.method == "POST":
        handler = _ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
        else:
            try:
                handler(request, campaign)
            except campaigns.CampaignError as exc:
                for problem in exc.problems:
                    messages.error(request, problem)
        return _back(campaign)

    now = timezone.now()
    emails = campaigns.plan(campaign)
    running = campaign.status == Campaign.STATUS_RUNNING
    if running:
        # What is stored is what will happen ("send now" moves only the moment).
        emails.sort(key=lambda e: e.position)
        for email in emails:
            email.planned = email.scheduled_at
    upcoming = [e for e in emails if e.main_sent_at is None]
    for number, email in enumerate(emails, 1):
        email.number = number
        email.locked = campaigns.untouchable(email)
        email.unknown = campaigns.unknown_count(email)
        email.is_next = bool(upcoming) and email is upcoming[0]
        email.version_list = list(email.versions.all())

    page = Paginator(
        campaign.members.select_related("subscription").order_by("-joined_at", "pk"), 50,
    ).get_page(request.GET.get("p"))
    for member in page.object_list:
        _describe_member(member, campaign, emails, running)

    from .audience import describe, resolve
    return render(request, "prblm_mailer/campaign.html", {
        "campaign": campaign,
        "emails": emails,
        "skipped": campaign.emails.filter(status=Broadcast.STATUS_SKIPPED).order_by("position"),
        "next_email": upcoming[0] if upcoming else None,
        "ends": max((e.planned for e in emails if e.planned), default=None),
        "sent_total": len(emails) - len(upcoming),
        "problems": campaigns.problems(campaign, emails) if campaigns.editable(campaign) else [],
        "editable": campaigns.editable(campaign),
        "running": running,
        "custom_dates": campaign.kind == Campaign.KIND_DATES,
        "templates": EmailTemplate.objects.all(),
        "audience_label": describe(campaign),
        "audience_count": resolve(campaign).count(),
        "members": page,
        "alerts": campaign.alerts.filter(dismissed_at__isnull=True),
        "stalled": scheduler.stalled(),
        "time_zone": timezone.get_default_timezone_name(),
        "now": now,
    })


def _describe_member(member, campaign, emails, running):
    email, previous = campaigns.next_email(member, emails)
    member.got = sum(1 for e in emails if e.position <= member.done_position)
    member.due = None
    if email is None:
        member.state = "Has every email"
    elif not member.active:
        member.state = "Left the audience"
    else:
        member.state = {
            CampaignMember.MODE_MAIN: "With everyone else",
            Campaign.LATE_RESTART: "Own pace",
            Campaign.LATE_CATCH_UP: "Catching up",
        }.get(member.mode, member.mode)
        if member.mode == Campaign.LATE_CATCH_UP and campaigns.follows_main(member, email):
            member.state = "With everyone else"
        if running:
            member.due = campaigns.due_at(campaign, member, email, previous)


def _posted_email(request, campaign):
    pk = request.POST.get("email", "")
    return get_object_or_404(campaign.emails, pk=pk if pk.isdigit() else 0)


def _require_editable(campaign):
    if not campaigns.editable(campaign):
        raise campaigns.CampaignError("Pause the campaign before changing it.")


def _start(request, campaign):
    campaigns.start(campaign)
    messages.success(request, "The campaign is running.")


def _pause(request, campaign):
    campaigns.pause(campaign)
    messages.success(request, "Paused. Nothing goes out until you resume it.")


def _finish(request, campaign):
    campaigns.finish(campaign)
    messages.success(request, "Finished. No more emails will go out.")


def _add(request, campaign):
    count = request.POST.get("count", "1")
    count = min(max(int(count), 1), MAX_NEW_EMAILS) if count.isdigit() else 1
    chosen = request.POST.get("template", "")
    template = EmailTemplate.objects.filter(pk=chosen).first() if chosen.isdigit() else None
    campaigns.add_emails(campaign, count, template)
    messages.success(request, f"Added {count} email{'' if count == 1 else 's'}.")


def _ready(request, campaign):
    _require_editable(campaign)
    email = _posted_email(request, campaign)
    if not email.subject.strip() or not len(email.body):
        raise campaigns.CampaignError("That email has no content yet. Edit it first.")
    campaign.emails.filter(pk=email.pk).update(ready=True)


def _unready(request, campaign):
    _require_editable(campaign)
    campaign.emails.filter(pk=_posted_email(request, campaign).pk).update(ready=False)


def _dates(request, campaign):
    """Save the date and time boxes of the emails nobody has had yet."""
    _require_editable(campaign)
    changed = []
    for email in campaigns.live_emails(campaign):
        if campaigns.untouchable(email) or f"time_{email.pk}" not in request.POST:
            continue
        try:
            time = request.POST[f"time_{email.pk}"]
            email.send_time = datetime.time.fromisoformat(time) if time else None
            if campaign.kind == Campaign.KIND_DATES:
                date = request.POST.get(f"date_{email.pk}")
                email.send_date = datetime.date.fromisoformat(date) if date else None
        except ValueError:
            raise campaigns.CampaignError("One of the dates or times isn't valid. Nothing was saved.")
        changed.append(email)
    for email in changed:
        email.save(update_fields=["send_time", "send_date", "updated_at"])
    messages.success(request, "Dates and times saved.")


def _up(request, campaign):
    campaigns.move(campaign, _posted_email(request, campaign), up=True)


def _down(request, campaign):
    campaigns.move(campaign, _posted_email(request, campaign), up=False)


def _remove(request, campaign):
    """Take an email out of the series. It stays as an ordinary draft, so a slip of the
    mouse never costs anyone their writing."""
    _require_editable(campaign)
    email = _posted_email(request, campaign)
    if campaigns.untouchable(email):
        raise campaigns.CampaignError("Some people already have that email, so it stays in the campaign.")
    campaign.emails.filter(pk=email.pk).update(
        campaign=None, position=0, ready=False, send_date=None, send_time=None,
        shift_days=0, scheduled_at=None)
    messages.success(request, f"“{email.subject}” is out of the campaign. It's now a draft under Newsletters.")


def _retry(request, campaign):
    _require_editable(campaign)
    count = sending.forget_unknown(_posted_email(request, campaign))
    messages.success(request, f"{count} subscriber(s) will get that email after you resume.")


_ACTIONS = {
    "start": _start, "pause": _pause, "finish": _finish, "add": _add, "ready": _ready,
    "unready": _unready, "dates": _dates, "up": _up, "down": _down, "remove": _remove,
    "retry": _retry,
}


@require_admin_access
def resume_page(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk)
    if campaign.status != Campaign.STATUS_PAUSED:
        return _back(campaign)
    if request.method == "POST":
        try:
            campaigns.resume(campaign, request.POST.get("choice", ""))
        except campaigns.CampaignError as exc:
            for problem in exc.problems:
                messages.error(request, problem)
            return redirect("prblm_mailer_resume", pk=pk)
        messages.success(request, "The campaign is running again.")
        return _back(campaign)
    return render(request, "prblm_mailer/campaign_resume.html", {
        "campaign": campaign, **campaigns.resume_options(campaign)})
