"""The operator's surfaces: one publication, a list of them, and the serving plane.

Almost everything on the model is *output* — the pinned grid, what was last
published, the lock bookkeeping — so the form offers only the handful of fields
that are genuinely decisions: which collection, what the model is called, who may
ask for it, how far it reaches, and whether it is on.

The one decision the form *guards* is which collection: the chooser offers
forecast collections and nothing else, for the reason
:class:`ForecastCollectionsOnly` gives. Everything else that would stop a publish
is diagnosis rather than a filter, and is not this form's business.

The one action worth a button is a re-queue. It goes through ``queue_rebuild``
rather than dispatching, so it shares the sweep's locking exactly and cannot take
a publication out from under a worker that is mid-write.

The other surface is :func:`verification_panel`, which renders
:func:`~.verification.report` — the four hops a config document makes between
this database and the process serving from it (D23). Where it lives and who may
see it are the two decisions the plan left open, and both are settled here:

**A ``register_admin_urls`` view with a Settings menu item, not a snippet
view.** It is about neither one publication nor a list of them: three of its
four hops are facts about the instance's deployment, and two of its tables have
no publication in them at all. Hanging it off ``FortiPublicationViewSet`` would
have put an instance-wide page inside a per-organisation listing, which is
exactly the confusion the access rule below exists to prevent.

**Visible to the instance admin, and to nobody else.** Every figure on the page
is instance-wide — ``rawdataforecaster.json`` names *every* organisation's area
keys, one sha describes one document governing every tenant, and the two status
files describe one process serving all of them — so rendering it inside one
organisation's admin would hand ``ke-kmd.ecmwf-ifs`` to another organisation's
administrator. That is the leak; it is not the argument. The argument is the
audience: every action this page prompts — restart the pair, fix the endpoint,
re-fetch the compose file at the pinned tag — belongs to whoever deployed the
compose file, which is the instance admin. There is consequently nothing here to
narrow, and no ``scoped_queryset``: narrowing a sha is not a thing that can be
done, and a page showing half a chain would answer a question nobody asked.

What that gave up, explicitly, was that an organisation administrator could not
see whether their own model is resident and at which version. That is repaired
where it was always going to be — beside the publication, whose organisation
*is* known — by the residency on each card of the listing
(:class:`FortiPublicationIndexView`), and **not** by widening
this page's audience to the documents it cannot narrow. An area row is one key,
one version and one organisation; a configuration sha describes one document
governing every tenant and narrows to nobody. That difference is the whole of
why one of these is an organisation's and the other is not.

The publication itself has three pages, and the split between them is the
difference between changing a thing and reading it:

**The form** is the decisions and nothing else. Everything the model *reports* —
its readiness, its status, what it last published, every attempt it has made —
used to be rendered on the edit page too, and an operator who opened it to
correct a bbox was reading a diagnosis first.

**The inspect page** is where that reporting went. It is the publication's home:
what it is, whether it would publish, what fills each slot, what it last wrote,
and everything it has attempted — in that order, which is the order the
questions arrive in. Every save of the form and of the mapping returns here, so
the consequence of a change is read where it shows. It reads the database and
nothing else, for the reason the history panel always gave: a page behind object
storage's deadline is one that cannot be opened while the bucket is slow.

**The mapping page** is the slots on a page of their own, reached from the
listing and from the inspect page, and the page a new publication lands on so
that what auto-match found is read by the one person who can judge it. Its rule
is in :mod:`~.forms`.

Every page that takes a pk narrows to the active organisation: the snippet views
through ``OrgScopedViewSetMixin``, the hand-written ones through
``get_org_object_or_404`` — so a foreign pk is a 404 before anything is built.
"""

import json
import logging
from dataclasses import dataclass

from django.contrib import messages
from django.db.models import Q
from django.forms import Select
from django.forms.models import ModelChoiceIterator
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import path, reverse, reverse_lazy
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timesince import timesince
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from wagtail import hooks
from wagtail.admin.auth import permission_denied
from wagtail.admin.menu import MenuItem
from wagtail.admin.panels import FieldPanel, MultiFieldPanel, ObjectList
from wagtail.permissions import ModelPermissionPolicy
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views.snippets import CreateView, EditView, IndexView, InspectView, SnippetViewSet

from georiva.core.build_discipline.states import BUILD_STATES, BuildState, build_state
from georiva.core.menus import INSTANCE_MENU_HOOK, PUBLICATIONS_MENU_HOOK
from georiva.core.models import Collection
from georiva.core.views.badges import Badge
from georiva.core.views.cards import CardListingMixin, CardRow, ChipGroup, ChipOption, SortOption
from georiva.organisations.access import get_org_object_or_404
from georiva.organisations.scoping import OrgScopedViewSetMixin

from . import forms, history, moved_grid, now, readiness, verification
from .area import AreaPanel, catalog_boundary, recent_item_extents
from .links import SNIPPET, inspect_url
from .models import FortiPublication, FortiPublicationBuildLog

logger = logging.getLogger(__name__)


class PublishableCollections(ModelChoiceIterator):
    """The forecast collections, internal ones apart, of whatever queryset the field ends up with.

    The **offered** rows, not the **accepted** ones, and the distinction is the
    whole design. Narrowing the field's queryset would have been shorter and
    would have made the form answer a non-forecast id with "Select a valid
    choice. That choice is not one of the available choices." — because a field
    that rejects a value excludes it from model validation, so
    :meth:`FortiPublication.clean`'s sentence would never reach the page. Leaving
    the queryset alone keeps the two halves distinct: the dropdown is the hint,
    and the refusal an operator reads is the model's.

    It also keeps the *other* refusal honest. The same field is narrowed to the
    active organisation by ``scope_form_fields``, and a foreign id has to be
    turned away as absent — not told to tick a box on a collection that is
    already a forecast and simply is not theirs.

    The filter is applied per iterator rather than once, because the field builds
    a fresh one each time its queryset is assigned: ``scope_form_fields`` runs
    after this mixin and reassigns it, and the rebuilt iterator then filters the
    organisation's rows rather than the instance's.

    The collection a publication is already of stays listed whatever has become
    of it since: left out, the page would show none chosen.
    """

    def __init__(self, field):
        super().__init__(field)
        publishable = Q(is_forecast=True) & ~Q(visibility=Collection.Visibility.INTERNAL)
        self.queryset = self.queryset.filter(publishable | Q(pk=field.already))


class VisibilitySelect(Select):
    """Lists Public only while the collection chosen is public itself.

    A publication may not be more open than its collection. Wagtail's ``w-rules``
    controller hides the choice as the collection changes; it is still posted if
    it was chosen first, and then :meth:`FortiPublication.clean` says why not.
    """

    #: The form's collection field, read when the page is drawn: the active
    #: organisation's rows are all it holds by then.
    collection = None
    #: The collection of a publication that is Public already, whose own value stays listed.
    already = None

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if value == FortiPublication.Visibility.PUBLIC and self.collection is not None:
            public = Q(visibility=Collection.Visibility.PUBLIC) | Q(pk=self.already)
            open_to_all = self.collection.queryset.filter(public).values_list("pk", flat=True)
            rule = {"collection": ["", *(str(pk) for pk in open_to_all)]}
            option["attrs"] |= {"data-w-rules-target": "show", "data-w-rules": json.dumps(rule)}
        return option


class PublishableCollectionsMixin:
    """Offers the choosers only what this plugin can actually publish.

    The widget half of the forecast rule; :meth:`FortiPublication.clean` is the
    other half, and neither is sufficient alone. A filtered dropdown is a hint an
    operator meets before choosing wrongly, and a posted id never goes near it;
    model validation is the rule, and an operator meets it only after filling in
    the whole form.
    """

    def get_form(self, *args, **kwargs):
        form = super().get_form(*args, **kwargs)
        field = form.fields["collection"]
        field.already = form.instance.collection_id
        field.iterator = PublishableCollections
        # The widget is still holding the iterator built with the field, so the
        # new class governs nothing until the choices are rebuilt through it.
        field.widget.choices = field.choices
        visibility = form.fields["visibility"].widget
        visibility.collection = field
        if form.instance.visibility == FortiPublication.Visibility.PUBLIC:
            visibility.already = form.instance.collection_id
        return form


#: The fields the inspect page reads as the publication's identity, and the
#: ones it reads as its last build. Named here rather than left to Wagtail's
#: "every concrete field" default because that default would also list the lock
#: bookkeeping, which is nobody's question.
IDENTITY_FIELDS = (
    "collection",
    "slug",
    "visibility",
    "is_enabled",
    "west",
    "south",
    "east",
    "north",
    "time_until_next_hours",
    "generation",
)
LAST_BUILD_FIELDS = (
    "status",
    "built_at",
    "published_version",
    "published_reference_time",
    "published_step_count",
    "published_parameters",
    "point_count",
    "grid_id",
    "error",
)


def can_change(user) -> bool:
    """The one gate the mapping page and the re-queue share with the form.

    Wagtail's own ``change`` permission on the model, which is what the snippet
    edit view asks — so an operator who may edit the publication may map it and
    re-queue it, and one who may only look at it may do neither.
    """
    return ModelPermissionPolicy(FortiPublication).user_has_permission(user, "change")


class FortiPublicationInspectView(InspectView):
    """The publication's home: what it is, and everything it reports.

    Five sections in the order an operator's questions arrive — what is this,
    can it publish, what does it publish, what did it last publish, what has it
    been doing. The first and fourth are model fields rendered by Wagtail's own
    machinery; the other three are :mod:`~.readiness`, the mapping and
    :mod:`~.history`, each of which decides its words before the template sees
    them. Nothing here reads the serving plane; residency is the listing's.
    """

    template_name = "georiva_publisher_forti/inspect.html"
    fields = [*IDENTITY_FIELDS, *LAST_BUILD_FIELDS]

    def get_field_display_value(self, field_name, field):
        """Wagtail's own reading, with three things it renders badly read for
        it: an absent value prints as ``None``, a boolean as ``True`` and a JSON
        list as its Python repr."""
        value = super().get_field_display_value(field_name, field)
        if value is None or value == "":
            return "—"
        if value is True or value is False:
            return _("Yes") if value else _("No")
        if isinstance(value, list):
            return ", ".join(str(item) for item in value)
        return value

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        by_name = dict(zip(self.fields, context["fields"], strict=True))
        context["identity"] = [by_name[name] for name in IDENTITY_FIELDS]
        context["last_build"] = [by_name[name] for name in LAST_BUILD_FIELDS]
        context["readiness"] = readiness.report(self.object)
        context["mapping"] = forms.mapping_summary(self.object)
        context["history"] = history.report(self.object)
        context["now"] = now.report(self.object)
        context["mapping_url"] = reverse("forti_publication_mapping", args=[self.object.pk])
        context["queue_rebuild_url"] = reverse("forti_publication_queue_rebuild", args=[self.object.pk])
        context["try_it"] = {
            "url": reverse("georiva_publisher_forti:forecast", args=[self.object.slug]),
            "bbox": list(self.object.bbox),
            # Published, not resident: residency is a read of the serving plane
            # and this page makes none. A published model that is not loaded
            # answers 503 on the first click, and the panel says so.
            "servable": self.object.published_version is not None,
        }
        context["can_change"] = can_change(self.request.user)
        # Offered only while a publish has found the grid moved and recorded
        # what to: there is nothing to accept otherwise.
        context["accept_grid_url"] = (
            reverse("forti_publication_accept_grid", args=[self.object.pk])
            if self.object.moved_grid and self.object.grid_id
            else ""
        )
        context["incomplete_label"] = forms.INCOMPLETE_LABEL
        return context


#: A publication switched off by its operator: still listed, read as set aside, last.
DISABLED = BuildState("disabled", _("Disabled"), "grey", "no-view", 90)


@dataclass(kw_only=True)
class PublicationRow(CardRow):
    """One publication's card on the listing."""

    publication: FortiPublication
    #: What ``rawdataforecaster`` holds for it, a :class:`~.verification.Residency`: set for a
    #: page by :meth:`FortiPublicationIndexView.decorate_page`.
    residency: object = None

    @classmethod
    def of(cls, publication):
        collection = publication.collection
        return cls(
            name=publication.slug,
            detail_url=inspect_url(publication),
            icon="site",
            status=build_state(publication.status) if publication.is_enabled else DISABLED,
            is_inactive=not publication.is_enabled,
            search_texts=[collection.name, collection.slug, collection.catalog.name],
            publication=publication,
        )

    @property
    def collection_badges(self):
        publication = self.publication
        return [
            Badge(publication.collection.name),
            Badge(publication.get_visibility_display(), style=publication.visibility),
        ]

    @property
    def last_built_label(self):
        # timesince says "1 week, 5 days"; on a scan surface the leading unit is the signal.
        built_at = self.publication.built_at
        return timesince(built_at).split(",")[0] if built_at else ""

    @property
    def error(self):
        """Why the last publish failed or what blocks it, while that is still its status."""
        publication = self.publication
        failing = publication.status in (FortiPublication.Status.FAILED, FortiPublication.Status.BLOCKED)
        return publication.error if publication.is_enabled and failing else ""


def _by_status(row):
    return (row.status.rank, row.name)


def _by_last_built(row):
    # Newest first, a publication never built last.
    built_at = row.publication.built_at
    return (built_at is None, -built_at.timestamp() if built_at else 0, row.name)


class FortiPublicationIndexView(CardListingMixin, IndexView):
    """The listing: a card listing (core/views/cards.py), one card per publication.

    **One residency read for the whole page.** ``rawdataforecaster``'s status document
    lists every area at once, so :meth:`decorate_page` reads it once, for the page's
    cards only, and each card is a dictionary lookup. A read per card would put object
    storage's deadline on the *page* rather than on the read, and a listing of twenty
    models would be twenty round trips; a page with no cards makes no read at all.

    **Narrowed by construction.** :meth:`~.verification.ResidentAreas.of` takes the
    publication whose card is being built, so a card can only ever ask about the area it
    already holds — there is no call shape here that returns somebody else's. Why that is
    safe on a page the verification panel is not is argued once, in this module's
    docstring.
    """

    noun_plural = _("publications")
    add_label = _("Add your first publication")
    chip_groups = [
        ChipGroup(
            param="status",
            label=_("Status"),
            all_label=_("Any status"),
            options=[
                ChipOption(state.key, state.label)
                for state in sorted([*BUILD_STATES.values(), DISABLED], key=lambda state: state.rank)
            ],
            key_of=lambda row: row.status.key,
        ),
        ChipGroup(
            param="visibility",
            label=_("Visibility"),
            all_label=_("Any visibility"),
            options=[ChipOption(value, label) for value, label in FortiPublication.Visibility.choices],
            key_of=lambda row: row.publication.visibility,
        ),
    ]
    sort_options = [
        SortOption("status", _("Status"), _by_status),
        SortOption("name", _("Name A–Z"), lambda row: row.name),
        SortOption("last_built", _("Last built"), _by_last_built),
    ]

    def get_rows(self):
        # area_key reaches through the catalog to the organisation, and every card asks for one.
        publications = self.get_base_queryset().select_related("collection__catalog__organisation")
        return [PublicationRow.of(publication) for publication in publications]

    def decorate_page(self, rows):
        if not rows:
            return
        resident = verification.resident_areas()
        for row in rows:
            row.residency = resident.of(row.publication)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        context["can_change"] = can_change(user)
        context["can_delete"] = ModelPermissionPolicy(FortiPublication).user_has_permission(user, "delete")
        return context


class FortiPublicationCreateView(PublishableCollectionsMixin, CreateView):
    def get_success_url(self):
        """Straight to the mapping page, not the listing.

        Creation has just seeded a row per slot by auto-match, and whether it
        filled all of them or half is a thing only the operator can judge — so they are shown
        it now, while the collection is still in mind, rather than left to
        re-open the publication and find out.
        """
        return reverse("forti_publication_mapping", args=[self.object.pk])


class FortiPublicationEditView(PublishableCollectionsMixin, EditView):
    def get_success_url(self):
        """Back to the inspect page, where the consequence of the edit shows."""
        return inspect_url(self.object)

    def save_instance(self):
        """A saved publication is retried now, not after its backoff (ADR 0054 §6)."""
        instance = super().save_instance()
        # Wagtail says it was saved; this says only what still blocks it.
        say_what_happens_next(self.request, instance)
        return instance


class FortiPublicationViewSet(OrgScopedViewSetMixin, SnippetViewSet):
    model = FortiPublication
    icon = "site"
    # "Forti" under a group already called Publications — the page heading and
    # the model keep the longer name, which they carry without a parent.
    menu_label = "Forti"
    # Into core's Publications group, which is what makes this a plugin's entry
    # rather than a plugin deciding it deserves top-level rank in the sidebar.
    menu_hook = PUBLICATIONS_MENU_HOOK
    # A card listing rather than Wagtail's table: its own page and results templates, and
    # its chips in place of the filter drawer.
    index_view_class = FortiPublicationIndexView
    index_template_name = "georiva_publisher_forti/listing/index.html"
    index_results_template_name = "georiva_publisher_forti/listing/results.html"
    add_view_class = FortiPublicationCreateView
    edit_view_class = FortiPublicationEditView
    inspect_view_enabled = True
    inspect_view_class = FortiPublicationInspectView
    # A copy would carry the name, which is refused as taken, and the area,
    # which is the one thing a second publication of the same collection may
    # not share. There is nothing here worth copying.
    copy_view_enabled = False
    # An ``ObjectList`` rather than ``panels``, for the one thing only it can
    # carry: the base form class, which holds the one mapping rule the form
    # still enforces.
    edit_handler = ObjectList(
        [
            MultiFieldPanel(
                [
                    FieldPanel("collection"),
                    FieldPanel("slug"),
                    FieldPanel("visibility", widget=VisibilitySelect),
                    FieldPanel("is_enabled"),
                ],
                heading="Forecast",
                help_text="Which collection to publish, and what to call it in the Forti app.",
                # Which visibilities are listed follows the collection.
                attrs={"data-controller": "w-rules", "data-action": "change->w-rules#resolve"},
            ),
            AreaPanel(
                heading="Area",
                help_text=(
                    "The area the forecast covers. Pick a country or a sample item to start from. "
                    "Cannot be changed after the first publish."
                ),
            ),
            MultiFieldPanel(
                [
                    FieldPanel("time_until_next_hours"),
                    FieldPanel("generation"),
                ],
                heading="Advanced",
                help_text="Usually left alone.",
            ),
        ],
        base_form_class=forms.FortiPublicationForm,
    )


register_snippet(FortiPublicationViewSet)


@hooks.register("register_admin_urls")
def register_forti_admin_urls():
    return [
        path(
            "forti/publication/<int:publication_pk>/mapping/",
            mapping_page,
            name="forti_publication_mapping",
        ),
        path(
            "forti/publication/<int:publication_pk>/accept-grid/",
            accept_grid,
            name="forti_publication_accept_grid",
        ),
        path(
            "forti/publication/<int:publication_pk>/queue-rebuild/",
            queue_rebuild,
            name="forti_publication_queue_rebuild",
        ),
        path(
            "forti/publication/<int:publication_pk>/builds/<int:build_pk>/",
            build_page,
            name="forti_publication_build",
        ),
        path(
            "forti/publication/<int:publication_pk>/builds/<int:build_pk>/progress.json",
            build_progress,
            name="forti_publication_build_progress",
        ),
        path(
            "forti/area/items/",
            area_items,
            name="forti_area_items",
        ),
        path(
            "forti/serving/",
            verification_panel,
            name="forti_verification_panel",
        ),
    ]


class SuperuserMenuItem(MenuItem):
    """Shown to the instance admin alone, matching core's own precedent.

    The menu is decoration and not the gate — :func:`verification_panel` checks
    the same thing itself — but the two read one condition so an organisation
    administrator never sees an entry that would turn them away.
    """

    def is_shown(self, request):
        return bool(request.user.is_superuser)


@hooks.register(INSTANCE_MENU_HOOK)
def register_forti_serving_menu_item():
    """Settings › Instance rather than the sidebar: this is how the instance is
    deployed, not data anybody browses — beside core's Users, Groups and
    Unattributed events, for the instance admin alone."""
    return SuperuserMenuItem(
        _("Forecast serving status"),
        reverse_lazy("forti_verification_panel"),
        icon_name="site",
        order=100,
    )


def area_items(request):
    """The distinct footprints of one collection's recent items, as JSON.

    Feeds the Area panel's "sample item" chooser. The collection is resolved
    through the organisation scope, so a collection of another organisation is
    absent here exactly as it is in the chooser it is asked from.
    """
    from django.http import Http404, JsonResponse

    from georiva.core.models import Collection

    try:
        pk = int(request.GET.get("collection", ""))
    except ValueError:
        raise Http404 from None
    collection = get_org_object_or_404(request, Collection, pk=pk)
    return JsonResponse({"items": recent_item_extents(collection), "boundary": catalog_boundary(collection)})


def verification_panel(request):
    """Read-only, and that is the decision rather than the limitation (D23).

    GeoRiva's database is the single authority and ``refresh_forti_config``
    rewrites the bucket from it every five minutes, so a form here that wrote a
    config document would be reverted within one reconciler tick while still
    showing what somebody typed. There is no honest way to offer an edit whose
    effect expires in 60 seconds, so none is offered.

    Wagtail already gates every ``register_admin_urls`` pattern behind
    ``require_admin_access``; this adds the instance-admin condition on top,
    because admin access is what an organisation's editors have.
    """
    if not request.user.is_superuser:
        return permission_denied(request)

    context = {
        "breadcrumbs_items": [
            {"url": reverse("wagtailadmin_home"), "label": _("Home")},
            {"url": None, "label": _("Forecast serving status")},
        ],
        "header_title": _("Forecast serving status"),
        "header_icon": "site",
        "report": verification.report(),
    }
    return render(request, "georiva_publisher_forti/verification_panel.html", context)


def _scoped_publication(request, publication_pk):
    """This organisation's publication or a 404, with the two joins every
    hand-written page reads on the way to a breadcrumb."""
    return get_org_object_or_404(
        request,
        FortiPublication.objects.select_related("collection", "collection__catalog"),
        pk=publication_pk,
    )


def blocked_message(publication, reason: str) -> str:
    return _("%(slug)s cannot be published yet: %(reason)s") % {"slug": publication.slug, "reason": reason}


def say_what_happens_next(request, publication, saved: str = "") -> None:
    """After a configuration save: published within minutes, or why not.

    The save itself resets the backoff and lifts a cleared block
    (:meth:`~.models.FortiPublication.configuration_saved`), so "within a few
    minutes" is true — the next sweep tries. ``saved`` is what was saved, said
    first; without it, a save that still publishes says nothing.
    """
    reason = publication.configuration_saved()
    if reason:
        messages.warning(request, f"{saved} {blocked_message(publication, reason)}".strip())
    elif saved:
        messages.success(request, f"{saved} {_('It will be published within a few minutes.')}")


def mapping_page(request, publication_pk):
    """The slots, on the page that knows which collection they are of.

    Reached from the listing, from the inspect page, and as the page a new
    publication lands on. Saving returns to the inspect page: every path in
    here ends with the same question — is it ready now? — and that page's
    readiness is the answer. Everything rendered is decided in :mod:`~.forms`.
    """
    publication = _scoped_publication(request, publication_pk)
    if not can_change(request.user):
        return permission_denied(request)

    if request.method == "POST":
        form = forms.VariableMappingForm(publication, request.POST)
        if form.is_valid():
            form.save()
            say_what_happens_next(request, publication, _("The variables of %s are saved.") % publication.slug)
            return redirect(inspect_url(publication))
    else:
        form = forms.VariableMappingForm(publication)

    context = {
        "breadcrumbs_items": [
            {"url": reverse("wagtailadmin_home"), "label": _("Home")},
            {"url": reverse(f"{SNIPPET}:list"), "label": _("Forti publications")},
            {"url": inspect_url(publication), "label": publication.slug},
            {"url": None, "label": _("Variables")},
        ],
        "header_title": _("Variables — %s") % publication.slug,
        "header_icon": "list-ul",
        "publication": publication,
        "form": form,
        "rows": form.mapping_rows(),
        "gaps": form.mapping_gaps(),
        "acknowledgement": form.acknowledgement,
        "offer": form.offer,
        "incomplete_label": forms.INCOMPLETE_LABEL,
        "checks_made": forms.CHECKS_MADE,
        "checks_not_made": forms.CHECKS_NOT_MADE,
    }
    return render(request, "georiva_publisher_forti/mapping_page.html", context)


def build_page(request, publication_pk, build_pk):
    """One publish attempt or retention pass, on a page of its own.

    The row exists from the moment a publish starts (core ADR 0055 §1), so this
    page answers both "what is it doing" and "what did it do". The attempt is
    looked up under its publication, and the publication under the active
    organisation, so another organisation's attempt — or this organisation's
    under the wrong publication — is not found. Read-only, so anybody who may
    see the publication may see it. What it says is decided in :mod:`~.history`.
    """
    publication, attempt = _scoped_attempt(request, publication_pk, build_pk)
    build = history.build(attempt)
    label = _("%(kind)s of %(when)s") % {
        "kind": build.entry.kind_label,
        "when": date_format(timezone.localtime(build.entry.started_at), "j M Y H:i"),
    }

    context = {
        "breadcrumbs_items": [
            {"url": reverse("wagtailadmin_home"), "label": _("Home")},
            {"url": reverse(f"{SNIPPET}:list"), "label": _("Forti publications")},
            {"url": inspect_url(publication), "label": publication.slug},
            {"url": None, "label": label},
        ],
        "header_title": f"{label} — {publication.slug}",
        "header_icon": "history",
        "publication": publication,
        "build": build,
    }
    return render(request, "georiva_publisher_forti/build_page.html", context)


def build_progress(request, publication_pk, build_pk):
    """The attempt as a page watching it polls it while it runs (#843).

    Scoped exactly as :func:`build_page` — it is the same row, read the same way,
    only smaller. No Redis: a build takes minutes and the row is saved every few
    seconds, so reading the row is all watching needs (core ADR 0055).
    """
    _, attempt = _scoped_attempt(request, publication_pk, build_pk)
    return JsonResponse(history.build(attempt).as_json())


def _scoped_attempt(request, publication_pk, build_pk):
    """The publication under the active organisation, and the attempt under it,
    so another organisation's attempt — or this organisation's under the wrong
    publication — is not found."""
    publication = _scoped_publication(request, publication_pk)
    attempt = get_org_object_or_404(
        request,
        FortiPublicationBuildLog.objects.filter(publication=publication),
        pk=build_pk,
    )
    return publication, attempt


def accept_grid(request, publication_pk):
    """Show the pinned grid beside the one a publish found, and accept it (#62).

    A GET shows both and what accepting costs; a POST accepts. Gated like the
    form: accepting unlocks the area and changes what is published. Reached only
    while a moved grid is recorded — otherwise there is nothing to compare, and
    the inspect page does not offer it.
    """
    from .publisher import accept_moved_grid

    publication = _scoped_publication(request, publication_pk)
    if not can_change(request.user):
        return permission_denied(request)

    if not (publication.moved_grid and publication.grid_id):
        messages.info(request, _("%s has no moved grid to accept.") % publication.slug)
        return redirect(inspect_url(publication))

    if request.method == "POST":
        if accept_moved_grid(publication):
            publication.refresh_from_db()
            say_what_happens_next(
                request,
                publication,
                _("The new grid of %s is accepted. The area can be changed until the next publish pins it.")
                % publication.slug,
            )
        else:
            messages.warning(
                request, _("The grid of %s changed while you were looking. Check it again.") % publication.slug
            )
        return redirect(inspect_url(publication))

    moved = publication.moved_grid
    context = {
        "breadcrumbs_items": [
            {"url": reverse("wagtailadmin_home"), "label": _("Home")},
            {"url": reverse(f"{SNIPPET}:list"), "label": _("Forti publications")},
            {"url": inspect_url(publication), "label": publication.slug},
            {"url": None, "label": _("Accept the new grid")},
        ],
        "header_title": _("Accept the new grid — %s") % publication.slug,
        "header_icon": "warning",
        "publication": publication,
        "moved": moved,
        "cause": moved_grid.cause(publication),
        "past_clip": moved_grid.past_the_clip(publication),
        "accept_url": reverse("forti_publication_accept_grid", args=[publication.pk]),
        "cancel_url": inspect_url(publication),
    }
    return render(request, "georiva_publisher_forti/accept_grid.html", context)


@require_POST
def queue_rebuild(request, publication_pk):
    """Re-queue a publication for the next sweep.

    Deliberately not a dispatch. ``queue_rebuild`` is a single conditional UPDATE
    that refuses a publication a worker is actively holding, so an impatient
    operator cannot start a second writer on one area — and the sweep picks the
    row up on its normal cadence either way.

    POST only and gated like the form, as the virtual-Zarr re-queue is: a GET
    that changed state would be one a link preview could trigger.
    """
    publication = _scoped_publication(request, publication_pk)
    if not can_change(request.user):
        return permission_denied(request)

    if publication.queue_rebuild():
        messages.success(request, _("%s will be republished within a few minutes.") % publication.slug)
    else:
        # Refused for one of two reasons, told apart by the status it left: a
        # reason only a person can fix (now BLOCKED), or a live claim — a dead
        # one is reset by ``queue_rebuild`` itself, so "right now" is true.
        publication.refresh_from_db()
        if publication.status == FortiPublication.Status.BLOCKED:
            messages.warning(request, blocked_message(publication, publication.blocked_because))
        else:
            messages.warning(
                request,
                _("%s is being published right now — try again once it finishes.") % publication.slug,
            )

    return redirect(inspect_url(publication))
