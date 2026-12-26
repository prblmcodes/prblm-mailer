"""Wagtail admin wiring: Newsletters, Campaigns, Templates + Subscribers, the Send page, the
Save & send button, and the block-editor CSS/JS."""
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import path, reverse
from wagtail import hooks
from wagtail.admin import messages as admin_messages
from wagtail.admin.action_menu import ActionMenuItem
from wagtail.admin.widgets import HeaderButton
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views.snippets import (
    CreateView, EditView, IndexView, InspectView, SnippetViewSet, SnippetViewSetGroup,
)

from . import admin_views, campaign_views
from .models import Broadcast, Campaign, EmailTemplate, Subscriber

# The "Save & send" submit button: saves like a normal save, then redirects to send.
SEND_ACTION = "action-send-newsletter"


class _SaveAndSendMixin:
    def get_success_url(self):
        if SEND_ACTION in self.request.POST and getattr(self, "object", None):
            return reverse("prblm_mailer_send", args=[self.object.pk])
        if getattr(self, "object", None) and self.object.campaign_id:
            return reverse("prblm_mailer_campaign", args=[self.object.campaign_id])
        return super().get_success_url()


class BroadcastCreateView(_SaveAndSendMixin, CreateView):
    pass


class BroadcastEditView(_SaveAndSendMixin, EditView):
    def dispatch(self, request, *args, **kwargs):
        # A sent newsletter is a permanent record; a scheduled one, or one in a running
        # campaign, could go out half-edited. Answer both GET and POST elsewhere.
        obj = Broadcast.objects.select_related("campaign").filter(pk=kwargs.get("pk")).first()
        if obj is not None and obj.edit_block:
            messages.info(request, obj.edit_block)
            if obj.campaign_id:
                return redirect("prblm_mailer_campaign", pk=obj.campaign_id)
            return redirect("prblm_mailer_send", pk=obj.pk)
        if obj is not None and obj.campaign_id and request.method == "GET" and obj.deliveries.exists():
            messages.warning(
                request,
                f"{obj.emails_sent or 'Some'} people already got the earlier version. Changes "
                "only reach people who haven't had this email yet.",
            )
        return super().dispatch(request, *args, **kwargs)


class _NoticesMixin:
    """Say on our listings when something needs attention: the places an admin already
    looks, rather than one more menu item to remember."""

    def get(self, request, *args, **kwargs):
        if not getattr(self, "results_only", False):
            campaign_views.show_notices(request)
        return super().get(request, *args, **kwargs)


class BroadcastIndexView(_NoticesMixin, IndexView):
    def get_header_buttons(self):
        buttons = super().get_header_buttons()
        buttons.append(HeaderButton(
            "New from template", url=reverse("prblm_mailer_use_template"),
            icon_name="copy", priority=20,
        ))
        return buttons


class BroadcastViewSet(SnippetViewSet):
    model = Broadcast
    icon = "mail"
    menu_label = "Newsletters"
    menu_name = "newsletters"
    menu_order = 100
    add_view_class = BroadcastCreateView
    edit_view_class = BroadcastEditView
    index_view_class = BroadcastIndexView
    list_display = ["subject", "status", "scheduled_column", "sent_at", "clicks_column", "opens_column"]
    list_filter = ["status"]
    search_fields = ["subject"]

    def get_queryset(self, request):
        # Count clicks/opens per row in one query, not one per row (the column
        # methods read these annotations when present).
        from django.db.models import Count, Q
        from .models import EngagementEvent

        queryset = super().get_queryset(request)
        if queryset is None:
            queryset = self.model._default_manager.all()
        # A campaign's emails are listed on its own page.
        return queryset.filter(campaign__isnull=True).annotate(
            click_total=Count("engagement", distinct=True,
                               filter=Q(engagement__kind=EngagementEvent.KIND_CLICK)),
            open_total=Count("engagement", distinct=True,
                             filter=Q(engagement__kind=EngagementEvent.KIND_OPEN)),
        )


class _CampaignPageMixin:
    def get_success_url(self):
        return reverse("prblm_mailer_campaign", args=[self.object.pk])


class CampaignCreateView(_CampaignPageMixin, CreateView):
    pass


class CampaignEditView(_CampaignPageMixin, EditView):
    def dispatch(self, request, *args, **kwargs):
        campaign = Campaign.objects.filter(pk=kwargs.get("pk")).first()
        if campaign is not None and campaign.status == Campaign.STATUS_RUNNING:
            messages.info(request, "This campaign is running. Pause it to change its settings.")
            return redirect("prblm_mailer_campaign", pk=campaign.pk)
        if campaign is not None and campaign.status == Campaign.STATUS_FINISHED:
            messages.info(request, "This campaign has finished, so it's read-only.")
            return redirect("prblm_mailer_campaign", pk=campaign.pk)
        return super().dispatch(request, *args, **kwargs)


class CampaignIndexView(_NoticesMixin, IndexView):
    def get_edit_url(self, instance):
        # A campaign's own page is where it is worked on; its settings are one click on.
        return reverse("prblm_mailer_campaign", args=[instance.pk])


class CampaignViewSet(SnippetViewSet):
    model = Campaign
    icon = "calendar-alt"
    menu_label = "Campaigns"
    menu_name = "newsletter-campaigns"
    menu_order = 200
    copy_view_enabled = False
    add_view_class = CampaignCreateView
    edit_view_class = CampaignEditView
    index_view_class = CampaignIndexView
    list_display = ["name", "status", "kind", "sent_count", "email_count"]
    list_filter = ["status"]
    search_fields = ["name"]


class EmailTemplateViewSet(SnippetViewSet):
    model = EmailTemplate
    icon = "doc-full"
    menu_label = "Email templates"
    menu_name = "email-templates"
    menu_order = 300
    list_display = ["name", "updated_at"]
    search_fields = ["name"]


class _NoEditUrl:
    """Report that subscribers have no edit URL, so no view offers one.

    Wagtail builds the Edit button *and* the listing's title link from
    `get_edit_url`, and it does so in both Wagtail 6 and 7 — where the permission
    policy alone is read differently between the two. Returning None removes the
    button everywhere without version-specific code; `SubscriberEditView` still
    guards the URL itself for anyone who types it.
    """

    def get_edit_url(self, *args, **kwargs):
        return None


class SubscriberIndexView(_NoEditUrl, IndexView):
    """Adds Import/Export to the listing header.

    The CSV pair existed only as management commands, which the people who actually
    curate a mailing list rarely have a shell for.
    """

    def get_header_buttons(self):
        buttons = super().get_header_buttons()
        buttons.append(HeaderButton(
            "Import CSV", url=reverse("prblm_mailer_import_subscribers"),
            icon_name="upload", priority=20,
        ))
        buttons.append(HeaderButton(
            "Export CSV", url=reverse("prblm_mailer_export_subscribers"),
            icon_name="download", priority=30,
        ))
        return buttons


class SubscriberInspectView(_NoEditUrl, InspectView):
    pass


class SubscriberEditView(EditView):
    """Subscribers aren't hand-edited — editing would corrupt the opt-in/confirm
    state — so any edit request redirects to the read-only inspect view."""

    def dispatch(self, request, *args, **kwargs):
        return redirect("wagtailsnippets_prblm_mailer_subscriber:inspect", pk=kwargs.get("pk"))


class SubscriberCreateView(CreateView):
    """Nobody is added by hand either. Hiding the Add button (add_url_name=None) left
    the add/ URL registered, and Wagtail's CreateView raises ImproperlyConfigured
    without an add_url_name — so the URL is answered deliberately instead. It stays
    registered: other Wagtail code may still reverse it."""

    def dispatch(self, request, *args, **kwargs):
        admin_messages.info(
            request,
            "Subscribers join through a signup form's double opt-in or a CSV import, "
            "not by hand.",
            buttons=[admin_messages.button(
                reverse("prblm_mailer_import_subscribers"), "Import CSV")],
        )
        return redirect("wagtailsnippets_prblm_mailer_subscriber:list")


class SubscriberViewSet(SnippetViewSet):
    """The list: read it, prune it, but don't hand-edit it. People join via the
    signup form (double opt-in) and leave via unsubscribe or a hard bounce."""

    model = Subscriber
    icon = "group"
    menu_label = "Subscribers"
    menu_name = "subscribers"
    menu_order = 400
    inspect_view_enabled = True
    copy_view_enabled = False
    add_view_class = SubscriberCreateView
    edit_view_class = SubscriberEditView
    index_view_class = SubscriberIndexView
    inspect_view_class = SubscriberInspectView
    inspect_view_fields = [
        "email_field", "name_field", "status_label", "groups_label",
        "subscribe_date", "unsubscribe_date", "create_date",
    ]
    list_display = ["email_field", "name_field", "status_label", "groups_label", "subscribe_date"]
    list_filter = ["subscribed", "unsubscribed", "newsletter", "tags"]
    search_fields = ["email_field", "name_field"]

    def get_queryset(self, request):
        # One query for everyone's groups + the newsletter, not one per row.
        queryset = super().get_queryset(request)
        if queryset is None:
            queryset = self.model._default_manager.all()
        return queryset.select_related("newsletter").prefetch_related("tags")

    def get_common_view_kwargs(self, **kwargs):
        # No "Add subscriber" button — people join only via double opt-in.
        kwargs = super().get_common_view_kwargs(**kwargs)
        kwargs["add_url_name"] = None
        return kwargs



class MailerViewSetGroup(SnippetViewSetGroup):
    """One menu entry for the whole package, opening a side menu like Wagtail's Reports."""

    items = (BroadcastViewSet, CampaignViewSet, EmailTemplateViewSet, SubscriberViewSet)
    menu_label = "Prblm Mailer"
    menu_name = "prblm-mailer"
    menu_icon = "mail"
    menu_order = 250


register_snippet(MailerViewSetGroup)


@hooks.register("register_admin_urls")
def register_send_url():
    return [
        path("newsletters/<int:pk>/send/", admin_views.send_newsletter, name="prblm_mailer_send"),
        path("newsletters/<int:pk>/send/confirm/", admin_views.confirm_send, name="prblm_mailer_confirm"),
        path("newsletters/<int:pk>/duplicate/", admin_views.duplicate_newsletter, name="prblm_mailer_duplicate"),
        path("newsletters/<int:pk>/save-as-template/", campaign_views.save_as_template, name="prblm_mailer_save_template"),
        path("newsletters/from-template/", campaign_views.use_template, name="prblm_mailer_use_template"),
        path("newsletters/alerts/", campaign_views.alert_list, name="prblm_mailer_alerts"),
        path("newsletters/versions/<int:pk>/", campaign_views.sent_version, name="prblm_mailer_version"),
        path("campaigns/<int:pk>/", campaign_views.campaign_page, name="prblm_mailer_campaign"),
        path("campaigns/<int:pk>/resume/", campaign_views.resume_page, name="prblm_mailer_resume"),
        path("subscribers/export/", admin_views.export_subscribers, name="prblm_mailer_export_subscribers"),
        path("subscribers/import/", admin_views.import_subscribers, name="prblm_mailer_import_subscribers"),
    ]


@hooks.register("before_delete_snippet")
def keep_what_is_in_use(request, instances):
    """Refuse to delete something that is running, scheduled or part of a record. Wagtail
    calls this for one item and for a bulk delete alike, before showing or doing anything."""
    ours = [i for i in instances if isinstance(i, (Broadcast, Campaign))]
    reasons = [reason for reason in (i.delete_block for i in ours) if reason]
    if not reasons:
        return None
    for reason in reasons:
        messages.error(request, f"{reason} Nothing was deleted.")
    item = ours[0]
    if len(instances) > 1:
        return redirect(item.snippet_viewset.get_url_name("list"))
    if isinstance(item, Campaign):
        return redirect("prblm_mailer_campaign", pk=item.pk)
    if item.campaign_id:
        return redirect("prblm_mailer_campaign", pk=item.campaign_id)
    return redirect("prblm_mailer_send", pk=item.pk)


class SaveAndSendMenuItem(ActionMenuItem):
    """A 'Save & send' button in the editor: saves, then the views redirect to send."""

    name = SEND_ACTION
    label = "Save & send"
    icon_name = "mail"
    order = 90

    def is_shown(self, context):
        # A campaign sends its own emails; there is no Send page step for them.
        instance = context.get("instance")
        return not (instance is not None and getattr(instance, "campaign_id", None))


@hooks.register("register_snippet_action_menu_item")
def add_send_action(model):
    if model is Broadcast:
        return SaveAndSendMenuItem()


@hooks.register("insert_global_admin_css")
def email_block_field_layout():
    """Lay the block fields into rows (6-col grid), and make select/chooser fields
    fill their cell. Self-contained so the package needs no host CSS."""
    from django.utils.safestring import mark_safe

    # Nested StructBlocks need their own entry: the rule below reaches direct
    # children only, so a card's or a profile's fields are invisible to the parent's
    # grid and would stack full-width.
    glist = (".hdr-fields,.ftr-fields,.content-fields,.twocol-fields,.img-fields,.spacer-fields,"
             ".social-fields,.twocoltext-fields,.twoimg-fields,.card-fields,"
             ".social-link-fields").split(",")
    cells = ",".join(f"{g}>[data-contentpath]" for g in glist)

    def scoped(selector):
        """`selector` inside each of our blocks, and nowhere else."""
        return ",".join(f"{g} {selector}" for g in glist)

    css = (
        f"{','.join(glist)}{{display:grid;grid-template-columns:repeat(6,1fr);gap:0 1rem}}"
        f"{cells}{{grid-column:span 3;min-width:0}}"
        ".content-fields>[data-contentpath='heading'],"
        ".content-fields>[data-contentpath='description'],"
        ".twocol-fields>[data-contentpath='description'],"
        # The profile list and each text card manage their own inner layout, so
        # give them the full row rather than squeezing them into half of it.
        ".social-fields>[data-contentpath='links'],"
        ".twocoltext-fields>[data-contentpath='left'],"
        ".twocoltext-fields>[data-contentpath='right'],"
        ".card-fields>[data-contentpath='heading'],"
        ".card-fields>[data-contentpath='description']{grid-column:1/-1}"
        # A profile is three short fields; three to a row beats two and a widow.
        ".social-link-fields>[data-contentpath]{grid-column:span 2}"
        # A chooser shows the chosen file's name, and a long one used to run out of
        # its cell and across the next field. Ellipsis it instead: the grid cell has
        # min-width:0 above, but the flex row inside the chooser needs its own.
        # Scoped to these blocks — the package has no business restyling the choosers
        # on the host's own pages.
        f"{scoped('.chooser')},{scoped('.chooser .chosen')}{{min-width:0}}"
        f"{scoped('.chooser__title')}"
        "{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}"
        # Make select + chooser fields fill their grid cell (Wagtail shrinks them).
        ".w-field--select{display:block}"
        ".w-field--select select{width:100%;box-sizing:border-box}"
        ".w-field[class*=chooser]{display:block}"
        ".w-field[class*=chooser] .w-field__input{width:100%;max-width:none}"
    )
    return mark_safe(f"<style>{css}</style>")


@hooks.register("insert_global_admin_js")
def color_picker_js():
    """Swatch enhancer for the blocks' colour fields."""
    from django.templatetags.static import static
    from django.utils.safestring import mark_safe

    return mark_safe(f'<script src="{static("prblm_mailer/js/color_picker.js")}"></script>')
