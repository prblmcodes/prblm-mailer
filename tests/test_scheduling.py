"""Send later, the scheduler's safety rules, and email templates."""
import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from newsletter.models import Newsletter, Subscription
from wagtail.rich_text import RichText

from prblm_mailer import audience, scheduler, sending
from prblm_mailer.models import (
    Alert, Broadcast, Delivery, EmailTemplate, SchedulerState, SubscriberTag,
)

BODY = [("content", {"description": RichText("<p>x</p>")})]
DRY = {"FROM_EMAIL": "hi@x.co", "DELIVERY": "dry_run"}
HOUR = datetime.timedelta(hours=1)


def subscriber(newsletter, email, **kw):
    return Subscription.objects.create(
        newsletter=newsletter, email_field=email, **{"subscribed": True, **kw})


@override_settings(PRBLM_MAILER=DRY)
class SchedulingBase(TestCase):
    def setUp(self):
        self.newsletter = Newsletter.objects.create(slug="main", title="L", email="h@x.co", sender="X")
        self.sub = subscriber(self.newsletter, "a@x.co")
        self.client.force_login(
            get_user_model().objects.create_superuser("admin", "a@b.co", "pw"))
        self.now = timezone.now()

    def scheduled(self, late=HOUR, **kw):
        return Broadcast.objects.create(**{
            "subject": "Hi", "body": BODY, "status": Broadcast.STATUS_SCHEDULED,
            "scheduled_at": self.now - late, **kw})


class SendLaterTests(SchedulingBase):
    def post_schedule(self, broadcast, when):
        local = timezone.localtime(when, timezone.get_default_timezone())
        return self.client.post(reverse("prblm_mailer_confirm", args=[broadcast.pk]), {
            "action": "schedule", "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M")})

    def test_schedule_then_cancel(self):
        b = Broadcast.objects.create(subject="Hi", body=BODY)
        self.post_schedule(b, self.now + 48 * HOUR)
        b.refresh_from_db()
        self.assertEqual(b.status, "scheduled")
        self.assertLess(abs(b.scheduled_at - (self.now + 48 * HOUR)), datetime.timedelta(minutes=1))

        page = self.client.get(reverse("prblm_mailer_send", args=[b.pk]))
        self.assertContains(page, "Cancel the schedule")
        self.assertNotContains(page, "Proceed to send")

        self.client.post(reverse("prblm_mailer_send", args=[b.pk]), {"action": "unschedule"})
        b.refresh_from_db()
        self.assertEqual((b.status, b.scheduled_at), ("draft", None))

    @override_settings(TIME_ZONE="Asia/Dhaka")
    def test_time_is_read_in_the_site_time_zone(self):
        b = Broadcast.objects.create(subject="Hi", body=BODY)
        self.client.post(reverse("prblm_mailer_confirm", args=[b.pk]), {
            "action": "schedule", "date": "2090-01-02", "time": "09:00"})
        b.refresh_from_db()
        self.assertEqual(b.scheduled_at,
                         datetime.datetime(2090, 1, 2, 3, 0, tzinfo=datetime.timezone.utc))

    def test_past_and_garbage_times_are_refused(self):
        b = Broadcast.objects.create(subject="Hi", body=BODY)
        self.post_schedule(b, self.now - HOUR)
        self.client.post(reverse("prblm_mailer_confirm", args=[b.pk]),
                         {"action": "schedule", "date": "soon", "time": ""})
        b.refresh_from_db()
        self.assertEqual(b.status, "draft")

    def test_scheduled_newsletter_cannot_be_edited_or_sent_twice(self):
        b = self.scheduled(late=-HOUR)
        resp = self.client.get(f"/admin/snippets/prblm_mailer/broadcast/edit/{b.pk}/")
        self.assertRedirects(resp, reverse("prblm_mailer_send", args=[b.pk]))
        self.client.post(reverse("prblm_mailer_confirm", args=[b.pk]))
        b.refresh_from_db()
        self.assertEqual(b.status, "scheduled")


class SchedulerTests(SchedulingBase):
    def test_sends_what_is_due_and_leaves_the_rest(self):
        due, later = self.scheduled(), self.scheduled(late=-HOUR)
        call_command("send_scheduled")
        due.refresh_from_db(), later.refresh_from_db()
        self.assertEqual((due.status, due.emails_sent), ("sent", 1))
        self.assertEqual(later.status, "scheduled")

    def test_audience_is_decided_at_send_time(self):
        b = self.scheduled()
        subscriber(self.newsletter, "new@x.co")
        Subscription.objects.filter(pk=self.sub.pk).update(subscribed=False, unsubscribed=True)
        scheduler.run()
        self.assertEqual([d.subscription.email for d in b.deliveries.all()], ["new@x.co"])

    def test_more_than_a_day_late_is_held(self):
        b, ok = self.scheduled(late=25 * HOUR), self.scheduled(late=23 * HOUR)
        scheduler.run()
        b.refresh_from_db(), ok.refresh_from_db()
        self.assertEqual((b.status, ok.status), ("held", "sent"))
        self.assertEqual(Alert.objects.filter(broadcast=b).count(), 1)

    def test_empty_audience_is_held(self):
        Subscription.objects.all().delete()
        b = self.scheduled()
        scheduler.run()
        b.refresh_from_db()
        self.assertEqual(b.status, "held")

    def test_overlapping_runs_step_aside_but_a_dead_one_does_not_block_forever(self):
        b = self.scheduled()
        SchedulerState.objects.create(pk=1, locked_at=self.now)
        self.assertFalse(scheduler.run())
        b.refresh_from_db()
        self.assertEqual(b.status, "scheduled")

        SchedulerState.objects.update(locked_at=self.now - HOUR)
        self.assertTrue(scheduler.run())
        b.refresh_from_db()
        self.assertEqual(b.status, "sent")

    def test_a_send_that_died_is_reported_and_not_repeated(self):
        b = self.scheduled(status=Broadcast.STATUS_SENDING)
        Delivery.objects.create(broadcast=b, subscription=self.sub, at=self.now - HOUR)
        Broadcast.objects.update(updated_at=self.now - HOUR)
        scheduler.run()
        b.refresh_from_db()
        self.assertEqual(b.status, "failed")
        self.assertEqual(b.deliveries.get().status, "unknown")
        self.assertTrue(Alert.objects.exists())

    def test_one_broken_newsletter_does_not_stop_the_next(self):
        bad, good = self.scheduled(late=2 * HOUR, subject="bad"), self.scheduled()
        render = sending.render_email_html

        def explode(broadcast):
            if broadcast.subject == "bad":
                raise ValueError("boom")
            return render(broadcast)

        with mock.patch.object(sending, "render_email_html", explode):
            scheduler.run()
        bad.refresh_from_db(), good.refresh_from_db()
        self.assertEqual((bad.status, good.status), ("failed", "sent"))

    def test_stalled_only_when_something_is_waiting(self):
        self.assertFalse(scheduler.stalled())
        self.scheduled(late=-HOUR)
        self.assertTrue(scheduler.stalled())
        resp = self.client.get("/admin/snippets/prblm_mailer/broadcast/")
        self.assertContains(resp, "send_scheduled")
        scheduler.run()
        self.assertFalse(scheduler.stalled())


@override_settings(PRBLM_MAILER={"FROM_EMAIL": "hi@x.co", "DELIVERY": "mailgun"})
class NoDoubleSendTests(SchedulingBase):
    """The promise `Delivery` exists for."""

    def setUp(self):
        super().setUp()
        for n in range(3):
            subscriber(self.newsletter, f"p{n}@x.co")
        self.broadcast = Broadcast.objects.create(subject="Hi", body=BODY)

    def fail_on_second_batch(self, error):
        calls, real = [], sending._send_mailgun

        def send(broadcast, html, people, connection):
            calls.append([p.email for p in people])
            if len(calls) == 2:
                raise error
            return real(broadcast, html, people, connection)

        with mock.patch.object(sending, "BATCH_SIZE", 2), \
                mock.patch.object(sending, "_send_mailgun", send), \
                self.assertRaises(type(error)):
            sending.send_broadcast(self.broadcast.pk)
        self.broadcast.refresh_from_db()
        self.assertEqual(self.broadcast.status, "failed")
        return calls

    def sent_to(self):
        return [address for message in mail.outbox for address in message.to]

    def test_unclear_failure_is_never_retried_by_itself(self):
        self.fail_on_second_batch(TimeoutError("no answer"))
        sending.send_broadcast(self.broadcast.pk)
        self.assertEqual(len(self.sent_to()), 2)            # first batch only, once
        self.broadcast.refresh_from_db()
        self.assertEqual((self.broadcast.emails_sent, self.broadcast.emails_failed), (2, 2))

    def test_refusal_is_retried_without_repeating_the_first_batch(self):
        import requests
        from anymail.exceptions import AnymailRequestsAPIError
        response = requests.Response()
        response.status_code = 401
        response.request = requests.Request("POST", "https://api.example/").prepare()
        self.fail_on_second_batch(AnymailRequestsAPIError("bad key", response=response))
        sending.send_broadcast(self.broadcast.pk)
        self.assertEqual(len(self.sent_to()), 4)
        self.assertEqual(len(set(self.sent_to())), 4)

    def test_an_admin_can_choose_to_include_the_unclear_ones(self):
        self.fail_on_second_batch(TimeoutError("no answer"))
        url = reverse("prblm_mailer_send", args=[self.broadcast.pk])
        self.assertContains(self.client.get(url), "Include them again")
        self.client.post(url, {"action": "retry_unknown"})
        sending.send_broadcast(self.broadcast.pk)
        self.assertEqual(len(set(self.sent_to())), 4)

    def test_second_click_does_nothing(self):
        sending.send_broadcast(self.broadcast.pk)
        self.assertFalse(sending.send_broadcast(self.broadcast.pk))
        self.assertEqual(len(self.sent_to()), 4)


class TemplateTests(SchedulingBase):
    def test_new_email_is_a_copy(self):
        template = EmailTemplate.objects.create(name="Weekly", body=BODY)
        self.assertContains(self.client.get(reverse("prblm_mailer_use_template")), "Weekly")
        self.client.post(reverse("prblm_mailer_use_template"), {"template": template.pk})
        draft = Broadcast.objects.get()
        self.assertEqual((draft.subject, len(draft.body)), ("Weekly", 1))
        template.body = []
        template.save()
        draft.refresh_from_db()
        self.assertEqual(len(draft.body), 1)

    def test_save_newsletter_as_template(self):
        b = Broadcast.objects.create(subject="Hi", body=BODY)
        self.client.post(reverse("prblm_mailer_save_template", args=[b.pk]), {"name": "Mine"})
        self.assertEqual(len(EmailTemplate.objects.get(name="Mine").body), 1)

    def test_admin_pages_and_preview(self):
        template = EmailTemplate.objects.create(name="Weekly", body=BODY)
        for url in ("", "add/", f"edit/{template.pk}/"):
            resp = self.client.get(f"/admin/snippets/prblm_mailer/emailtemplate/{url}")
            self.assertEqual(resp.status_code, 200, url)
        self.assertIn(b"<html", template.serve_preview(None, "").content)


class LostGroupTests(SchedulingBase):
    """Deleting a group must never turn "that group" into "everyone"."""

    def setUp(self):
        super().setUp()
        self.a, self.b = (SubscriberTag.objects.create(
            group_name="G", value_slug=v, value_label=v) for v in "ab")
        self.sub.tags.add(self.b)

    def letter(self, *tags, **kw):
        letter = self.scheduled(**kw)
        letter.send_to_tags.set(tags)
        return letter

    def test_scheduled_letter_is_held_and_must_choose_again(self):
        letter = self.letter(self.a)
        with self.captureOnCommitCallbacks(execute=True):
            self.a.delete()
        letter.refresh_from_db()
        self.assertEqual(letter.status, "held")
        self.assertIn("was deleted", Alert.objects.get().message)
        scheduler.run()
        self.assertFalse(Delivery.objects.exists())

        send, confirm = (reverse(f"prblm_mailer_{n}", args=[letter.pk]) for n in ("send", "confirm"))
        self.assertNotContains(self.client.get(send), "checked")
        self.client.post(confirm)
        self.assertFalse(Delivery.objects.exists())
        self.client.post(send, {"action": "proceed", "groups": [self.b.pk]})
        self.client.post(confirm)
        self.assertEqual(Delivery.objects.count(), 1)
        self.assertFalse(Alert.objects.filter(dismissed_at__isnull=True).exists())

    def test_deleting_several_at_once(self):
        letter = self.letter(self.a, self.b)
        SubscriberTag.objects.all().delete()
        letter.refresh_from_db()
        self.assertEqual((letter.status, letter.audience_lost), ("held", True))

    def test_a_remaining_group_carries_on(self):
        letter = self.letter(self.a, self.b)
        with self.captureOnCommitCallbacks(execute=True):
            self.a.delete()
        letter.refresh_from_db()
        self.assertEqual((letter.status, letter.audience_lost), ("scheduled", False))
        self.assertIn("rest of its audience", Alert.objects.get().message)

    def test_drafts_and_their_copies_reach_nobody(self):
        letter = self.letter(self.a, status="draft")
        self.a.delete()
        letter.refresh_from_db()
        self.assertEqual(audience.resolve(letter).count(), 0)
        self.assertEqual(audience.resolve(letter.duplicate()).count(), 0)


class InUseTests(SchedulingBase):
    def test_scheduled_letter_cannot_be_deleted(self):
        letter = self.scheduled()
        base = "/admin/snippets/prblm_mailer/broadcast/"
        self.client.post(f"{base}delete/{letter.pk}/")
        other = Broadcast.objects.create(subject="Draft", body=BODY)
        self.client.post(f"/admin/bulk/prblm_mailer/broadcast/delete/?id={letter.pk}&id={other.pk}")
        self.assertEqual(Broadcast.objects.count(), 2)
        Broadcast.objects.filter(pk=letter.pk).update(status="draft")
        self.client.post(f"{base}delete/{letter.pk}/")
        self.assertEqual(Broadcast.objects.count(), 1)

    def test_long_send_keeps_the_lock_alive(self):
        SchedulerState.objects.create(pk=1, locked_at=self.now - 2 * HOUR)
        sending.send_broadcast(Broadcast.objects.create(subject="x", body=BODY).pk)
        self.assertGreater(SchedulerState.objects.get().locked_at, self.now - HOUR)

    def test_rescheduling_clears_the_held_alert(self):
        letter = self.scheduled(late=30 * HOUR)
        scheduler.run()
        self.assertEqual(Alert.objects.filter(dismissed_at__isnull=True).count(), 1)
        when = timezone.localtime(self.now + 48 * HOUR)
        self.client.post(reverse("prblm_mailer_confirm", args=[letter.pk]), {
            "action": "schedule", "date": when.strftime("%Y-%m-%d"), "time": "09:00"})
        self.assertEqual(Alert.objects.filter(dismissed_at__isnull=True).count(), 0)
