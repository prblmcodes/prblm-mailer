"""Campaigns: dates, late joiners, pausing, failures, alerts and the admin pages."""
import datetime
from unittest import mock

from django.core import mail
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from newsletter.models import Subscription

from prblm_mailer import campaigns, scheduler, sending
from prblm_mailer.checks import check_prblm_mailer_settings
from prblm_mailer.models import Alert, Broadcast, Campaign, EmailTemplate, SubscriberTag

from .test_scheduling import BODY, SchedulingBase, subscriber

DAY = datetime.timedelta(days=1)
D0 = datetime.date(2090, 3, 1)


def moment(day, hour=9, minute=1):
    """`day` days after D0, just after the 9:00 send time unless told otherwise."""
    return datetime.datetime.combine(
        D0 + day * DAY, datetime.time(hour, minute), tzinfo=timezone.get_default_timezone())


class CampaignBase(SchedulingBase):
    def campaign(self, emails=3, start=True, dates=None, **kw):
        campaign = Campaign.objects.create(**{
            "name": "Spring", "start_date": D0, "interval_days": 7,
            "kind": "dates" if dates else "repeat", **kw})
        for n in range(1, (len(dates) if dates else emails) + 1):
            Broadcast.objects.create(
                campaign=campaign, position=n, subject=f"E{n}", body=BODY, ready=True,
                send_date=D0 + dates[n - 1] * DAY if dates else None)
        if start:
            campaigns.start(campaign, moment(-1))
        return self.fresh(campaign)

    def fresh(self, obj):
        return type(obj).objects.get(pk=obj.pk)

    def tick(self, campaign, now):
        campaign = self.fresh(campaign)
        if campaign.status == "running":
            campaigns.run(campaign, now)

    def run_days(self, campaign, first, last):
        """Cron, twice a day (9:01 and 21:01) from day `first` to day `last`."""
        for day in range(first, last + 1):
            for hour in (9, 21):
                self.tick(campaign, moment(day, hour))

    def log(self, sub):
        """[(email subject, day it arrived)] for one person, in order."""
        return self._log_from_clock[sub.pk] if sub.pk in self._log_from_clock else []

    def setUp(self):
        super().setUp()
        self._log_from_clock = {}
        real = campaigns._send

        def spy(email, members, now):
            result = real(email, members, now)
            for member in members:
                self._log_from_clock.setdefault(member.subscription_id, []).append(
                    (email.subject, (campaigns.local_date(now) - D0).days))
            return result

        patch = mock.patch.object(campaigns, "_send", spy)
        patch.start()
        self.addCleanup(patch.stop)


class TimingTests(CampaignBase):
    def test_repeating_campaign_runs_and_finishes(self):
        c = self.campaign()
        self.run_days(c, -1, 20)
        self.assertEqual(self.log(self.sub), [("E1", 0), ("E2", 7), ("E3", 14)])
        self.assertEqual(self.fresh(c).status, "finished")

    def test_nothing_goes_before_the_time_of_day(self):
        c = self.campaign()
        self.tick(c, moment(0, 8, 59))
        self.assertEqual(self.log(self.sub), [])

    def test_custom_dates_go_in_date_order(self):
        c = self.campaign(dates=[9, 0, 24])
        self.run_days(c, -1, 25)
        self.assertEqual(self.log(self.sub), [("E2", 0), ("E1", 9), ("E3", 24)])

    def test_an_email_can_have_its_own_time(self):
        c = self.campaign(start=False)
        c.emails.filter(position=1).update(send_time=datetime.time(15, 0))
        campaigns.start(c, moment(-1))
        self.tick(c, moment(0))
        self.assertEqual(self.log(self.sub), [])
        self.tick(c, moment(0, 15))
        self.assertEqual(self.log(self.sub), [("E1", 0)])

    @override_settings(TIME_ZONE="Europe/London")
    def test_time_of_day_survives_a_clock_change(self):
        # UK clocks go forward on 26 March 2090.
        c = self.campaign(emails=2, start=False, start_date=datetime.date(2090, 3, 24))
        hours = [timezone.localtime(e.planned, timezone.get_default_timezone()).hour
                 for e in campaigns.plan(c)]
        self.assertEqual(hours, [9, 9])


class StartTests(CampaignBase):
    def assertRefused(self, campaign, text, now=None):
        with self.assertRaises(campaigns.CampaignError) as ctx:
            campaigns.start(campaign, now or moment(-1))
        self.assertIn(text, str(ctx.exception))
        self.assertEqual(self.fresh(campaign).status, "draft")

    def test_refuses_until_everything_is_ready(self):
        self.assertRefused(self.campaign(emails=0, start=False), "at least one email")
        c = self.campaign(start=False)
        c.emails.filter(position=2).update(ready=False)
        self.assertRefused(c, "Email 2")
        self.assertRefused(self.campaign(start=False), "already passed", moment(0, 10))
        self.assertRefused(self.campaign(dates=[3, 3], start=False), "same date")

    def test_settings_that_make_no_sense(self):
        for bad in ({"keep_open": True}, {"start_date": None}, {"interval_days": 0},
                    {"late_joiners": "catch_up", "catch_up_days": 7},
                    {"alert_emails": "me@x.co, nope"}):
            with self.subTest(bad), self.assertRaises(ValidationError):
                Campaign(**{"name": "x", "start_date": D0, **bad}).full_clean()

    def test_daily_campaign_may_catch_up_daily(self):
        Campaign(name="x", start_date=D0, interval_days=1).full_clean()


class LateJoinerTests(CampaignBase):
    """Joins on day 10, after E1 (day 0) and E2 (day 7) of five weekly emails."""

    def join(self, **kw):
        c = self.campaign(emails=5, **kw)
        self.run_days(c, -1, 9)
        self.tick(c, moment(10, 8))
        late = subscriber(self.newsletter, "late@x.co")
        self.tick(c, moment(10, 8, 30))
        return c, late

    def test_remaining_only(self):
        c, late = self.join()
        self.run_days(c, 10, 40)
        self.assertEqual(self.log(late), [("E3", 14), ("E4", 21), ("E5", 28)])
        self.assertEqual(self.fresh(c).status, "finished")

    def test_restart_keeps_the_gaps_and_the_campaign_waits_for_them(self):
        c, late = self.join(late_joiners="restart")
        self.run_days(c, 10, 37)
        self.assertEqual(self.fresh(c).status, "running")
        self.run_days(c, 38, 40)
        self.assertEqual(self.log(late), [("E1", 10), ("E2", 17), ("E3", 24), ("E4", 31), ("E5", 38)])
        self.assertEqual(self.fresh(c).status, "finished")

    def test_catch_up_then_joins_everyone(self):
        c, late = self.join(late_joiners="catch_up", catch_up_days=2)
        self.run_days(c, 10, 40)
        self.assertEqual(self.log(late), [("E1", 10), ("E2", 12), ("E3", 14), ("E4", 21), ("E5", 28)])

    def test_catching_up_never_means_two_emails_at_once(self):
        # E1 on day 10 and E2 on day 14 would collide with everyone's E3.
        c, late = self.join(late_joiners="catch_up", catch_up_days=4)
        self.run_days(c, 10, 40)
        self.assertEqual(self.log(late), [("E1", 10), ("E2", 14), ("E3", 18), ("E4", 21), ("E5", 28)])

    def test_custom_dates_restart_uses_the_original_gaps(self):
        c = self.campaign(dates=[0, 9, 24], late_joiners="restart")
        self.run_days(c, -1, 10)
        late = subscriber(self.newsletter, "late@x.co")
        self.run_days(c, 11, 45)
        # Enrolled by the 9:01 run on day 11, just past that day's send time: day 12.
        self.assertEqual(self.log(late), [("E1", 12), ("E2", 21), ("E3", 36)])

    def test_existing_subscriber_added_to_the_group_counts_as_late(self):
        tag = SubscriberTag.objects.create(group_name="I", value_slug="g", value_label="G")
        tag.subscriptions.add(self.sub)
        old = subscriber(self.newsletter, "old@x.co")
        c = self.campaign(start=False)
        c.send_to_tags.add(tag)
        campaigns.start(c, moment(-1))
        self.run_days(c, -1, 8)
        self.assertEqual(self.log(old), [])
        tag.subscriptions.add(old)
        self.run_days(c, 9, 20)
        self.assertEqual(self.log(old), [("E3", 14)])

    def test_leaving_stops_and_coming_back_continues_without_a_flood(self):
        tag = SubscriberTag.objects.create(group_name="I", value_slug="g", value_label="G")
        # Someone has to stay, or the campaign pauses for want of anyone to send to.
        tag.subscriptions.add(self.sub, subscriber(self.newsletter, "stays@x.co"))
        c = self.campaign(emails=5, start=False)
        c.send_to_tags.add(tag)
        campaigns.start(c, moment(-1))
        self.run_days(c, -1, 1)
        tag.subscriptions.remove(self.sub)
        self.run_days(c, 2, 15)
        self.assertEqual(self.log(self.sub), [("E1", 0)])
        tag.subscriptions.add(self.sub)
        self.run_days(c, 16, 60)
        self.assertEqual(self.log(self.sub),
                         [("E1", 0), ("E2", 17), ("E3", 24), ("E4", 31), ("E5", 38)])

    def test_unsubscribing_stops_everything(self):
        c = self.campaign()
        self.run_days(c, -1, 1)
        Subscription.objects.filter(pk=self.sub.pk).update(subscribed=False, unsubscribed=True)
        self.run_days(c, 2, 20)
        self.assertEqual(len(self.log(self.sub)), 1)

    def test_after_the_end(self):
        shut, still = self.campaign(emails=2), self.campaign(
            emails=2, late_joiners="restart", keep_open=True)
        self.run_days(shut, -1, 10), self.run_days(still, -1, 10)
        self._log_from_clock.clear()
        late = subscriber(self.newsletter, "late@x.co")
        self.assertEqual((self.fresh(shut).status, self.fresh(still).status), ("finished", "running"))
        self.run_days(still, 11, 30)
        self.assertEqual(self.log(late), [("E1", 12), ("E2", 19)])
        campaigns.finish(still)
        self.assertEqual(self.fresh(still).status, "finished")


class PauseTests(CampaignBase):
    def paused(self, **kw):
        """Paused on day 1, looked at again on day 10: E2 (day 7) was missed."""
        c = self.campaign(emails=4, **kw)
        self.run_days(c, -1, 1)
        campaigns.pause(c)
        self.run_days(c, 2, 9)
        self.assertEqual(self.log(self.sub), [("E1", 0)])
        return c

    def resume(self, c, choice):
        campaigns.resume(c, choice, moment(10, 10))
        self.run_days(c, 10, 60)
        return self.log(self.sub)[1:]

    def test_shift(self):
        c = self.paused()
        shown = [(e.planned.date() - D0).days
                 for e in campaigns.resume_options(c, moment(10, 10))["shifted"]]
        self.assertEqual(shown, [11, 18, 25])
        self.assertEqual(self.resume(c, "shift"), [("E2", 11), ("E3", 18), ("E4", 25)])

    def test_shift_custom_dates(self):
        c = self.paused(dates=[0, 7, 9, 30])
        self.assertEqual(self.resume(c, "shift"), [("E2", 11), ("E3", 13), ("E4", 34)])

    def test_send_now_leaves_the_other_dates(self):
        c = self.paused()
        campaigns.resume(c, "now", moment(10, 10))
        self.run_days(c, 10, 11)
        campaigns.pause(c)                      # a later pause must not move them either
        campaigns.resume(c, "", moment(12))
        self.run_days(c, 12, 60)
        self.assertEqual(self.log(self.sub)[1:], [("E2", 10), ("E3", 14), ("E4", 21)])

    def test_skip(self):
        c = self.paused()
        self.assertEqual(self.resume(c, "skip"), [("E3", 14), ("E4", 21)])

    def test_resume_needs_a_choice_and_ready_emails(self):
        c = self.paused()
        with self.assertRaises(campaigns.CampaignError):
            campaigns.resume(c, "", moment(10, 10))
        c.emails.filter(position=3).update(ready=False)
        with self.assertRaises(campaigns.CampaignError):
            campaigns.resume(c, "skip", moment(10, 10))
        self.assertFalse(c.emails.filter(status="skipped").exists())    # rolled back

    def test_shifting_twice_adds_up(self):
        c = self.paused()
        campaigns.resume(c, "shift", moment(10, 10))        # E2 → 11, E3 → 18, E4 → 25
        self.run_days(c, 10, 12)
        campaigns.pause(c)
        campaigns.resume(c, "shift", moment(20, 10))        # E3 → 21, E4 → 28
        self.run_days(c, 20, 60)
        self.assertEqual(self.log(self.sub)[1:], [("E2", 11), ("E3", 21), ("E4", 28)])

    def test_people_on_their_own_pace_are_paused_too(self):
        c = self.campaign(emails=3, late_joiners="restart")
        self.run_days(c, -1, 9)
        late = subscriber(self.newsletter, "late@x.co")
        self.run_days(c, 10, 11)
        self.assertEqual(self.log(late), [("E1", 11)])
        campaigns.pause(c)
        campaigns.resume(c, "shift", moment(30, 10))
        self.run_days(c, 30, 60)
        # E2 was due on day 18; E3 moved to day 31 for the main audience.
        self.assertEqual(self.log(late), [("E1", 11), ("E2", 31), ("E3", 38)])

    def test_emails_added_while_paused_go_to_everyone(self):
        c = self.campaign(emails=2, late_joiners="restart", keep_open=True)
        self.run_days(c, -1, 8)
        campaigns.pause(c)
        email, = campaigns.add_emails(c)
        email.subject, email.body, email.ready = "E3", BODY, True
        email.save()
        campaigns.resume(c, "", moment(9))
        self.run_days(c, 9, 20)
        self.assertEqual(self.log(self.sub), [("E1", 0), ("E2", 7), ("E3", 14)])

    def test_edited_email_reaches_only_later_people_and_keeps_both_versions(self):
        c = self.campaign(emails=2, late_joiners="restart")
        self.run_days(c, -1, 1)
        campaigns.pause(c)
        c.emails.filter(position=1).update(subject="Fixed")
        campaigns.resume(c, "", moment(2))
        late = subscriber(self.newsletter, "late@x.co")
        self.run_days(c, 2, 20)
        self.assertEqual(self.log(self.sub), [("E1", 0), ("E2", 7)])
        self.assertEqual(self.log(late)[0][0], "Fixed")
        self.assertEqual([v.subject for v in c.emails.get(position=1).versions.all()], ["E1", "Fixed"])
        self.assertEqual(c.emails.get(position=1).emails_sent, 2)


class OutageTests(CampaignBase):
    def test_a_few_hours_late_still_goes(self):
        c = self.campaign()
        self.tick(c, moment(0, 20))
        self.assertEqual(self.log(self.sub), [("E1", 0)])

    def test_more_than_a_day_late_pauses_and_alerts(self):
        c = self.campaign()
        self.tick(c, moment(1, 10))
        self.assertEqual(self.log(self.sub), [])
        self.assertEqual(self.fresh(c).status, "paused")
        self.assertEqual(Alert.objects.filter(campaign=c).count(), 1)

    def test_own_pace_after_an_outage_gets_one_at_a_time(self):
        c = self.campaign(emails=3, late_joiners="restart", interval_days=2, keep_open=True)
        self.run_days(c, -1, 4)
        late = subscriber(self.newsletter, "late@x.co")
        self.run_days(c, 5, 6)
        self.run_days(c, 20, 30)
        self.assertEqual(self.log(late), [("E1", 6), ("E2", 21), ("E3", 23)])

    def test_failed_send_pauses_and_is_not_repeated(self):
        c = self.campaign()
        with mock.patch.object(sending, "deliver", side_effect=TimeoutError("no answer")):
            self.tick(c, moment(0))
        self.assertEqual(self.fresh(c).status, "paused")
        self.assertIn("no answer", Alert.objects.get(campaign=c).message)
        campaigns.resume(c, "now", moment(0, 12))
        self.tick(c, moment(0, 13))
        self.assertEqual(self.log(self.sub), [("E1", 0)])

    def test_unclear_copies_wait_for_a_decision(self):
        c = self.campaign()
        with override_settings(PRBLM_MAILER={"FROM_EMAIL": "h@x.co", "DELIVERY": "mailgun"}):
            with mock.patch.object(sending, "_send_mailgun", side_effect=TimeoutError("x")):
                self.tick(c, moment(0))
            email = c.emails.get(position=1)
            self.assertEqual(campaigns.unknown_count(email), 1)
            self.client.post(reverse("prblm_mailer_campaign", args=[c.pk]),
                             {"action": "retry", "email": email.pk})
            campaigns.resume(c, "now", moment(0, 12))
            self.tick(c, moment(0, 13))
            self.assertEqual([m.to for m in mail.outbox], [["a@x.co"]])
        email.refresh_from_db()
        self.assertEqual((email.emails_sent, email.emails_failed), (1, 0))


class AlertTests(CampaignBase):
    def emails(self, **kw):
        """Addresses the "not started" alert is emailed to."""
        with mock.patch.object(sending, "send_alert_email") as send:
            campaigns.remind(self.campaign(start=False, **kw), moment(-2))
        return send.call_args[0][0] if send.called else None

    def test_who_is_told(self):
        self.assertIsNone(self.emails())
        self.assertEqual(Alert.objects.count(), 1)          # still shown in the admin
        with override_settings(PRBLM_MAILER={"ALERT_EMAIL": "site@x.co", "DELIVERY": "dry_run"}):
            self.assertEqual(self.emails(), ["site@x.co"])
            self.assertEqual(self.emails(alert_emails="a@x.co, b@x.co"), ["a@x.co", "b@x.co"])
            self.assertIsNone(self.emails(alert_not_ready=False))
        self.assertEqual(Alert.objects.count(), 4)

    def test_reminders_respect_the_lead_time_and_come_once(self):
        c = self.campaign(start=False, remind_days=3)
        campaigns.remind(c, moment(-5))
        self.assertFalse(Alert.objects.exists())
        campaigns.remind(c, moment(-2))
        campaigns.remind(c, moment(-1))
        self.assertEqual(Alert.objects.count(), 1)

    def test_paused_and_finished(self):
        c = self.campaign(emails=2)
        self.run_days(c, -1, 1)
        campaigns.pause(c)
        campaigns.remind(self.fresh(c), moment(6))
        self.assertIn("is paused", Alert.objects.get().message)
        campaigns.resume(c, "", moment(6))
        self.run_days(c, 6, 9)
        self.assertIn("has gone out", Alert.objects.first().message)
        self.assertEqual(Alert.objects.count(), 2)

    def test_acting_on_a_reminder_clears_it(self):
        c = self.campaign(start=False)
        campaigns.remind(c, moment(-2))
        campaigns.start(c, moment(-1))
        self.assertFalse(c.alerts.filter(dismissed_at__isnull=True).exists())
        campaigns.pause(c)
        campaigns.remind(self.fresh(c), moment(-1))
        self.assertTrue(c.alerts.filter(dismissed_at__isnull=True).exists())
        campaigns.resume(c, "", moment(-1, 12))
        self.assertFalse(c.alerts.filter(dismissed_at__isnull=True).exists())

    def test_scheduler_runs_campaigns(self):
        c = self.campaign()
        with mock.patch.object(scheduler.timezone, "now", return_value=moment(0)):
            scheduler.run()
        self.assertEqual(self.log(self.sub), [("E1", 0)])
        self.assertEqual(self.fresh(c).status, "running")


class CampaignAdminTests(CampaignBase):
    def page(self, c):
        return reverse("prblm_mailer_campaign", args=[c.pk])

    def test_create_from_the_form(self):
        url = "/admin/snippets/prblm_mailer/campaign/add/"
        self.assertEqual(self.client.get(url).status_code, 200)
        resp = self.client.post(url, {
            "name": "New", "kind": "repeat", "start_date": "2090-03-01", "interval_days": "3",
            "send_time": "09:00", "late_joiners": "remaining", "catch_up_days": "2",
            "remind_days": "2", "alert_failed": "on"})
        c = Campaign.objects.get()
        self.assertRedirects(resp, self.page(c))
        self.assertEqual((c.interval_days, c.alert_failed, c.alert_paused), (3, True, False))

    def test_hidden_fields_cannot_block_saving(self):
        """What the form's script hides is ignored, whatever was left in it."""
        url = "/admin/snippets/prblm_mailer/campaign/add/"
        resp = self.client.post(url, {
            "name": "New", "kind": "dates", "start_date": "nonsense", "interval_days": "0",
            "send_time": "09:00", "late_joiners": "remaining", "keep_open": "on",
            "catch_up_days": "", "alert_emails": "not an address", "remind_days": "2"})
        c = Campaign.objects.get()
        self.assertRedirects(resp, self.page(c))
        self.assertEqual((c.start_date, c.interval_days, c.catch_up_days), (None, 7, 2))
        self.assertEqual((c.keep_open, c.alert_emails), (False, ""))

    def test_visible_fields_are_still_checked(self):
        resp = self.client.post("/admin/snippets/prblm_mailer/campaign/add/", {
            "name": "New", "kind": "repeat", "start_date": "", "interval_days": "3",
            "send_time": "09:00", "late_joiners": "catch_up", "catch_up_days": "5",
            "alert_failed": "on", "alert_emails": "not an address", "remind_days": "2"})
        form = resp.context["form"]
        self.assertEqual(set(form.errors), {"start_date", "catch_up_days", "alert_emails"})
        self.assertFalse(any(field.disabled for field in form.fields.values()))
        self.assertContains(resp, "prblm_mailer/js/campaign_form.js")

    def test_one_menu_entry_holds_everything(self):
        from wagtail.admin.menu import admin_menu
        request = self.client.get("/admin/").wsgi_request
        items = {item.name: item for item in admin_menu.menu_items_for_request(request)}
        self.assertNotIn("newsletters", items)
        entry = items["prblm-mailer"]
        self.assertEqual(entry.label, "Prblm Mailer")
        self.assertEqual([i.label for i in entry.menu.menu_items_for_request(request)],
                         ["Newsletters", "Campaigns", "Email templates", "Subscribers"])

    def test_build_and_start_through_the_page(self):
        template = EmailTemplate.objects.create(name="T", body=BODY)
        c = self.campaign(emails=0, start=False)
        self.client.post(self.page(c), {"action": "add", "count": "2", "template": template.pk})
        first, second = c.emails.order_by("position")
        for email in (first, second):
            self.client.post(self.page(c), {"action": "ready", "email": email.pk})
        self.client.post(self.page(c), {"action": "down", "email": first.pk})
        self.client.post(self.page(c), {
            "action": "dates", f"time_{first.pk}": "15:30", f"time_{second.pk}": ""})
        self.client.post(self.page(c), {"action": "start"})
        self.assertEqual(self.fresh(c).status, "running")
        first.refresh_from_db(), second.refresh_from_db()
        self.assertEqual([second.position, first.position], [1, 2])
        self.assertEqual(first.send_time, datetime.time(15, 30))
        self.assertEqual((first.scheduled_at.date() - second.scheduled_at.date()).days, 7)

    def test_running_campaign_is_locked(self):
        c = self.campaign()
        email = c.emails.first()
        for url in (f"campaign/edit/{c.pk}/", f"broadcast/edit/{email.pk}/"):
            self.assertRedirects(self.client.get(f"/admin/snippets/prblm_mailer/{url}"), self.page(c))
        for data in ({"action": "remove"}, {"action": "unready"}, {"action": "up"},
                     {"action": "add"}, {"action": "dates", f"time_{email.pk}": "10:00"}):
            self.client.post(self.page(c), {"email": email.pk, **data})
        email.refresh_from_db()
        self.assertEqual((email.campaign_id, email.ready, email.send_time), (c.pk, True, None))
        self.assertEqual(c.emails.count(), 3)

    def test_campaign_email_cannot_be_sent_on_its_own(self):
        c = self.campaign(start=False)
        email = c.emails.first()
        self.client.post(reverse("prblm_mailer_confirm", args=[email.pk]))
        self.assertFalse(sending.send_broadcast(email.pk))
        self.assertNotContains(self.client.get(reverse("prblm_mailer_send", args=[email.pk])),
                               "Proceed to send")

    def test_pages_in_every_state(self):
        c = self.campaign(late_joiners="restart")
        resume = reverse("prblm_mailer_resume", args=[c.pk])
        self.assertContains(self.client.get(self.page(c)), "a@x.co")
        self.run_days(c, -1, 1)
        subscriber(self.newsletter, "late@x.co")
        self.tick(c, moment(2))
        self.assertContains(self.client.get(self.page(c)), "Own pace")
        self.client.post(self.page(c), {"action": "pause"})
        self.assertContains(self.client.get(self.page(c)), "Resume")
        self.assertEqual(self.client.get(resume).status_code, 200)
        email = c.emails.get(position=1)
        self.assertContains(
            self.client.get(f"/admin/snippets/prblm_mailer/broadcast/edit/{email.pk}/"),
            "already got the earlier version")
        self.client.get(reverse("prblm_mailer_version", args=[email.versions.get().pk]))
        self.client.post(self.page(c), {"action": "finish"})
        self.assertContains(self.client.get(self.page(c)), "Finished")
        self.assertEqual(self.client.get("/admin/snippets/prblm_mailer/campaign/").status_code, 200)

    def test_resume_page_offers_choices_for_missed_emails(self):
        c = self.campaign()
        self.run_days(c, -1, 1)
        campaigns.pause(c)
        c.emails.filter(position=1).update(send_date=datetime.date(2020, 1, 1))
        url = reverse("prblm_mailer_resume", args=[c.pk])
        self.assertContains(self.client.get(url), "Move the remaining dates back")
        self.client.post(url, {"choice": "shift"})
        self.assertEqual(self.fresh(c).status, "running")

    def test_removed_email_becomes_a_draft_newsletter(self):
        c = self.campaign(start=False)
        email = c.emails.get(position=1)
        listing = "/admin/snippets/prblm_mailer/broadcast/"
        self.assertNotContains(self.client.get(listing), "E1")
        self.client.post(self.page(c), {"action": "remove", "email": email.pk})
        self.assertContains(self.client.get(listing), "E1")

    def test_deleting_a_campaign_keeps_its_emails(self):
        c = self.campaign()
        c.delete()
        self.assertEqual(Broadcast.objects.count(), 3)

    def test_alerts_page_and_listing_notice(self):
        campaigns.remind(self.campaign(start=False), moment(-1))
        self.assertContains(self.client.get("/admin/snippets/prblm_mailer/campaign/"), "View alerts")
        url = reverse("prblm_mailer_alerts")
        self.assertContains(self.client.get(url), "hasn&#x27;t been started")
        self.client.post(url, {"alert": "all"})
        self.assertContains(self.client.get(url), "Nothing needs your attention")


class InUseTests(CampaignBase):
    """What the end-to-end simulation of 2026-12-26 turned up."""

    def test_lost_group_pauses_until_someone_chooses(self):
        tag = SubscriberTag.objects.create(group_name="G", value_slug="a", value_label="A")
        self.sub.tags.add(tag)
        c = self.campaign(start=False)
        c.send_to_tags.set([tag])
        campaigns.start(c, moment(-1))
        with self.captureOnCommitCallbacks(execute=True):
            tag.delete()
        c = self.fresh(c)
        self.assertEqual((c.status, c.audience_lost), ("paused", True))
        self.assertIn("it was paused", c.alerts.get().message)
        with self.assertRaises(campaigns.CampaignError):
            campaigns.resume(c, "", moment(-1, 12))

        # Saving some other setting is not a choice of audience.
        url = f"/admin/snippets/prblm_mailer/campaign/edit/{c.pk}/"
        data = {"name": "New", "kind": "repeat", "start_date": D0.isoformat(), "interval_days": "7",
                "send_time": "09:00", "late_joiners": "remaining", "remind_days": "2"}
        self.assertIn("send_to_tags", self.client.post(url, data).context["form"].errors)
        self.client.post(url, {**data, "include_ungrouped": "on"})
        campaigns.resume(self.fresh(c), "", moment(-1, 12))
        self.assertEqual(self.fresh(c).status, "running")

    def test_nobody_to_send_to_pauses(self):
        c = self.campaign()
        Subscription.objects.all().update(subscribed=False, unsubscribed=True)
        self.tick(c, moment(0))
        self.assertEqual(self.fresh(c).status, "paused")
        self.assertIn("Nobody in its groups", c.alerts.get().message)

    def test_skipping_the_only_email_finishes(self):
        c = self.campaign(emails=1)
        campaigns.pause(c)
        campaigns.resume(c, "skip", moment(1))
        self.tick(c, moment(1, 10))
        self.assertEqual(self.fresh(c).status, "finished")

    def test_deleting_what_is_in_use(self):
        c = self.campaign()
        first, second, _ = c.emails.order_by("position")
        delete = "/admin/snippets/prblm_mailer/{}/delete/{}/".format
        self.client.post(delete("campaign", c.pk))
        self.client.post(delete("broadcast", second.pk))
        self.tick(c, moment(0))
        campaigns.pause(c)
        self.client.post(delete("campaign", c.pk))
        self.client.post(delete("broadcast", first.pk))
        self.assertEqual((Campaign.objects.count(), Broadcast.objects.count()), (1, 3))
        self.client.post(delete("broadcast", second.pk))        # nobody has this one
        campaigns.finish(self.fresh(c))
        self.client.post(delete("campaign", c.pk))
        self.assertEqual((Campaign.objects.count(), Broadcast.objects.count()), (0, 2))

    def test_an_email_some_may_have_stays_put(self):
        """A crash before its status was saved leaves only the delivery rows."""
        c = self.campaign(start=False)
        first, second, _ = c.emails.order_by("position")
        first.deliveries.create(subscription=self.sub, status="unknown")
        campaigns.move(c, first, up=False)
        self.client.post(reverse("prblm_mailer_campaign", args=[c.pk]),
                         {"action": "remove", "email": first.pk})
        first = self.fresh(first)
        self.assertEqual((first.position, first.campaign_id), (1, c.pk))

    @override_settings(USE_TZ=False)
    def test_without_time_zones_it_says_so(self):
        c = Campaign.objects.create(name="x", start_date=D0)
        page = reverse("prblm_mailer_campaign", args=[c.pk])
        self.assertContains(self.client.post(page, {"action": "start"}, follow=True), "USE_TZ")
        self.assertEqual(self.fresh(c).status, "draft")
        self.assertIn("prblm_mailer.W005", [i.id for i in check_prblm_mailer_settings(None)])
