"""The campaign settings form: fields the current choices don't use are ignored."""
from wagtail.admin.forms import WagtailAdminModelForm

ALERT_FIELDS = ("alert_not_ready", "alert_paused", "alert_failed", "alert_finished")


class CampaignForm(WagtailAdminModelForm):
    """`campaign_form.js` hides those fields; this makes the server agree, so a leftover
    value can't fail validation on a field nobody can see."""

    class Media:
        css = {"all": ["prblm_mailer/css/campaign_form.css"]}
        js = ["prblm_mailer/js/campaign_form.js"]

    def full_clean(self):
        if self.is_bound:
            for name in self._unused_fields():
                if name in self.fields:
                    # Django ignores what was submitted for a disabled field and keeps
                    # its initial value: the saved one, or the default.
                    self.fields[name].disabled = True
        super().full_clean()
        # Only for cleaning. If the form is shown again, the script decides what's usable.
        for field in self.fields.values():
            field.disabled = False

    def clean(self):
        cleaned = super().clean()
        if self.instance.audience_lost:
            if cleaned.get("send_to_tags") or cleaned.get("include_ungrouped"):
                self.instance.audience_lost = False
            else:
                # Saving some other setting must not quietly turn it into "everyone".
                self.add_error("send_to_tags", (
                    "The group this was for has been deleted. Tick who gets it now. For "
                    "everyone, tick every group and “Also subscribers with no group”."))
        return cleaned

    def _unused_fields(self):
        def value(name):
            return self[name].data

        unused = []
        if value("kind") == "dates":
            unused += ["start_date", "interval_days"]
        if value("late_joiners") != "catch_up":
            unused.append("catch_up_days")
        if value("late_joiners") == "remaining":
            # Not merely unused: left on, it would contradict this choice.
            self.initial["keep_open"] = False
            unused.append("keep_open")
        if not any(self[name].data for name in ALERT_FIELDS if name in self.fields):
            unused.append("alert_emails")
        return unused
