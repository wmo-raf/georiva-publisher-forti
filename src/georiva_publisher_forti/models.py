"""One collection published as one Forti area.

A publication is not a copy of a collection — it is the same run, transposed. The
collection stores one COG per variable per timestep, which is what a map tile
wants and the worst possible shape for a point query: ~950 range reads and ~93 MB
across 14 API calls to answer "what is the weather at this coordinate". The same
point out of Forti's layout is one read of about 2 KB.

The unit of publication is an **area**, and an area is one collection. Every
area on the instance lives under **one** prefix, because ``rawdataforecaster``
now filters by area per request and reports which area answered: one process can
hold every organisation's areas, and a prefix per organisation would have meant a
process per organisation (D14/D15).

So the prefix stops being the tenancy boundary. What is left of it here is the
**area key** — ``{org}.{slug}``, one path segment, carrying the owning
organisation in the name rather than in the path. Which tenant a request may be
answered from is now a Django query and a check on every response, not a property
of the storage layout; see ADR 0027's amendment in core.

That also moves what the name *means*. An area used to describe a **window** —
the first row on the dev instance was called ``kenya`` — and now it names a
**model**: that row is ``ecmwf-ifs``, with Kenya implied by the bbox. One request
names exactly one area and no two are ever blended (D16), so what a consumer
picks between is the model, and ``FortiPublication.slug`` is the name it picks by
(D17). Renaming it is what ``rename_forti_model`` exists for and what
``_published_under_another_slug`` otherwise refuses.
"""

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models

from georiva.core.build_discipline import BuildAttemptLog, BuildDisciplinedModel
from georiva.core.models import Collection, visible_visibilities
from georiva.events.models import DomainEvent, FailureGroup, OutcomeClass

from . import parameters as params
from . import units
from .mapping import auto_match

#: How many generations fit beneath one run revision — the place value the
#: generation occupies in the published version, and therefore also the first
#: generation that has nowhere to go.
#:
#: The two are necessarily the same number, which is why this is one constant and
#: not two. ``run.version * 100 + 100`` is exactly ``(run.version + 1) * 100``:
#: the stamp the run's *next revision* claims at generation 0. A collision by
#: equality is the one the reader cannot see — ``forecast.go:293`` reloads on
#: strictly greater, so it reads the second of two identical stamps as "I already
#: have this" — so publishing there is refused rather than wrapped.
GENERATIONS_PER_REVISION = 100

#: The one prefix every Forti publication on this instance writes into, and the
#: whole of ``rawdataforecaster``'s ``?prefix=``. It cannot be shadowed by a
#: tenant and cannot be inherited by one registered later: ``_`` is outside the
#: organisation slug grammar, so no organisation can ever be called ``_forti``.
SINK_ROOT = "_forti"

#: Paths under that root whose appearance means "ready". ``latest/<area key>`` is
#: the load trigger — polled every 3 s (`forecast.go:126`) — and **not**
#: ``complete.json``, whatever the internalformat README says. Both are written by
#: the engine, after the bytes, in that order.
MARKER_PATTERNS = ("latest/*", "*/complete.json")


#: Stands for "this row is not in the database yet" where ``None`` already means
#: "mapped to nothing". Without it a row created blank compares equal to the
#: nothing it came from and the slot becoming answerable would go uncounted.
_NOT_STORED = object()

#: How open each tier is. ``internal`` is here because a *collection* can be it,
#: not because a publication can: the choices offer two tiers, so refusing the
#: third is a matter of never having offered it.
_OPENNESS = {"public": 2, "private": 1, "internal": 0, "": 0}

#: Why a collection that is not a forecast can never be published, said in terms
#: of the setting an operator can actually change. The failure it replaces was
#: ``NothingToPublish: has no closed run`` — true, one step downstream of the
#: cause, and recorded in a build log nothing renders.
NOT_A_FORECAST = (
    "Only a forecast collection can be published. If this collection holds forecasts, "
    "tick 'Is forecast' on the collection first."
)

#: The slug is a segment of every key already on the bucket: a rename would leave
#: ``latest/<org>.<stored>`` pointing at bytes no retention pass looks at, while
#: readers keep serving the old name and the new one has nothing under it until
#: the next run. Said to the operator only as the consequence.
_RENAME_REFUSED = (
    "This forecast has already been published as {stored!r} and cannot be renamed to "
    "{wanted!r}. Create a new publication instead."
)


def marker_path(area_key: str) -> str:
    """The pointer a reader polls for one area, relative to the sink root.

    A function as well as :meth:`FortiPublication.marker_path`, because the
    pointer outlives the row: an operator sweeping an area key nothing owns any
    more has the key and no publication to ask. One spelling either way — a
    second is a second grammar, and the reader only understands one.
    """
    return f"latest/{area_key}"


def instance_sink():
    """The sink every Forti publication on this instance shares.

    One function rather than a construction at each call site, because the root
    and the marker rule have to be the same everywhere: a second spelling of
    either is a second grammar, and the reader only understands one.
    """
    from georiva.core.publishing import PublicationSink

    return PublicationSink.instance_wide(SINK_ROOT, marker_patterns=MARKER_PATTERNS)


class FortiPublicationQuerySet(models.QuerySet):
    """Query vocabulary shared by every surface that serves models.

    Written here rather than in the view because the **listing and the detail
    route must not be able to disagree**. D18's rule is that a model the caller
    may not see is absent from ``GET /api/forecast/`` *and* 404s on
    ``GET /api/forecast/{slug}/``, so that the endpoint cannot be used to
    enumerate what a tenant publishes. Two filters written out at two call sites
    is exactly the arrangement in which one of them is later narrowed and the
    other is not — and the failure is silent in the direction that matters: a
    model missing from a listing still answers on its own URL.

    It deliberately mirrors :class:`~georiva.core.models.collection.CollectionQuerySet`
    — ``servable`` / ``public`` / ``visible_to``, in that shape and with those
    names — because a reader who knows what a collection's ``visible_to`` means
    should not have to check whether a publication's means something else.
    """

    def servable(self):
        """Everything this instance could serve to *somebody*.

        Three conditions that travel together and are nothing to do with the
        caller:

        - **enabled**, which is the operator switch;
        - **published**, because ``published_version`` is set only after
          ``latest/<area key>`` is on the bucket. This is the same test
          :func:`rdfconfig.servable` applies when it builds the area list, and
          it has to be applied here too: a model advertised before its first
          publish is one ``rawdataforecaster`` has never been told to load, so
          the request comes back "Outside of coverage area" — a 404 blaming the
          caller's coordinates for a model that has simply never run;
        - the **collection is active and so is its catalog**, which is
          :meth:`CollectionQuerySet.servable`'s other half. A retired collection
          stops being served everywhere else on the instance and must stop being
          served here.

        This set is deliberately a *subset* of what the area list names, never a
        superset: a reader holding an area nothing serves is wasted memory,
        while a route serving an area no reader holds is a 503.
        """
        return self.filter(
            is_enabled=True,
            published_version__isnull=False,
            collection__is_active=True,
            collection__catalog__is_active=True,
        )

    def public(self):
        """The models this instance will serve to anybody who asks.

        Both tiers, because the effective one is the narrower of the two — see
        :attr:`FortiPublication.effective_visibility`. This is the predicate the
        ``Cache-Control: public`` marking is allowed to key on and nothing else:
        the ``/api/`` cache key carries no identity (ADR 0029), so "public" has
        to mean "safe to hand to the next caller, whoever they are".
        """
        return self.servable().filter(
            visibility=FortiPublication.Visibility.PUBLIC,
            collection__visibility=Collection.Visibility.PUBLIC,
        )

    def visible_to(self, request):
        """The models ``request`` may be served, by tier and by audience.

        The audience rule is core's, imported rather than restated:
        :func:`~georiva.core.models.visible_visibilities` asks
        ``organisations.access.may_see_private``, which is the same function the
        STAC API and the dataset pages ask. A caller who may not see a private
        model gets no 403 out of this — the model is simply absent, so the
        listing omits it and a fetch by name 404s (#273).

        **Both tiers are filtered, the publication's and the collection's.**
        ``clean()`` already refuses a publication more open than its collection,
        but validation runs when the *publication* is saved and the collection
        can be narrowed afterwards — by an editor who has no reason to know a
        Forti publication exists. Reading the pair means the invariant holds at
        the moment it is used rather than at the moment it was last checked, and
        it is what makes ``internal`` unservable here without naming it: no tier
        this returns ever includes it.

        Says nothing about *whose* rows these are. The organisation filter stays
        at the call site, wrapped in ``scoped_queryset`` (ADR 0011).
        """
        tiers = visible_visibilities(request)
        return self.servable().filter(visibility__in=tiers, collection__visibility__in=tiers)


class FortiPublication(BuildDisciplinedModel):
    """One collection's runs, published as one Forti area.

    Rebuilt when a ``RunIngestion`` closes. The build discipline — the six
    states, the claim at dispatch, the stale-lock recovery — comes from the base;
    everything here is what makes it a *Forti* publication.
    """

    objects = FortiPublicationQuerySet.as_manager()

    ORGANISATION_LOOKUP = "collection__catalog__organisation"

    collection = models.OneToOneField(
        "georivacore.Collection",
        on_delete=models.CASCADE,
        related_name="forti_publication",
        help_text="The forecast collection to publish. Only forecast collections can be published.",
    )

    slug = models.SlugField(
        max_length=50,
        blank=True,
        verbose_name="Name",
        help_text=(
            "The name this forecast is served under, e.g. 'kenya'. Leave blank to use the "
            "catalog's name. Cannot be changed after the first publish."
        ),
    )

    class Visibility(models.TextChoices):
        PUBLIC = "public", "Public"
        PRIVATE = "private", "Private"

    visibility = models.CharField(
        max_length=10,
        choices=Visibility.choices,
        blank=True,
        default="",
        help_text=(
            "Who can see this forecast. Leave blank to use the collection's setting. "
            "It can be more restricted than the collection, never less."
        ),
    )

    is_enabled = models.BooleanField(
        default=True,
        verbose_name="Enabled",
        help_text="Untick to stop publishing this forecast without deleting it.",
    )

    # =========================================================================
    # Extent — the points that exist
    # =========================================================================

    west = models.FloatField(verbose_name="West edge", help_text="Longitude, in degrees.")
    south = models.FloatField(verbose_name="South edge", help_text="Latitude, in degrees.")
    east = models.FloatField(verbose_name="East edge", help_text="Longitude, in degrees.")
    north = models.FloatField(verbose_name="North edge", help_text="Latitude, in degrees.")

    # =========================================================================
    # The pinned grid (D9)
    # =========================================================================

    grid_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        editable=False,
        verbose_name="Grid",
        # Operator-facing: the *why* — a fingerprint of the point list, pinned
        # at the first build so a moved grid is refused — is in docs/publications.md.
        help_text="Fingerprint of the grid of points, fixed at the first publish.",
    )
    point_count = models.PositiveIntegerField(default=0, editable=False, verbose_name="Grid points")

    # =========================================================================
    # What was last published (derived cache)
    # =========================================================================

    published_version = models.BigIntegerField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Published version",
        # ``run.version * 100 + generation``: the run's half is
        # ``ref_epoch_seconds * 100 + revision``, so the whole stamp orders by
        # model time, then by republish of that run, then by configuration
        # generation. docs/design.md has the long form.
        help_text="Version number of what was last published. Goes up with every publish.",
    )
    published_reference_time = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name="Forecast run time"
    )

    published_step_count = models.PositiveIntegerField(default=0, editable=False, verbose_name="Steps published")
    published_parameters = models.JSONField(
        default=list,
        blank=True,
        editable=False,
        verbose_name="Parameters published",
        help_text="The Forti parameters the last publish included.",
    )

    # =========================================================================
    # Configuration
    # =========================================================================

    # The generation is the low two digits of the published version, and
    # ``rawdataforecaster`` reloads only on a strictly greater version — so
    # republishing one run under a changed configuration needs a term the run
    # does not supply. It resets when a new run is published, because a new run
    # at generation 0 already outranks any generation of the one before it. The
    # "Republishing one run after a configuration change" section in docs/publications.md
    # has the rest.
    generation = models.PositiveSmallIntegerField(
        default=0,
        verbose_name="Republish counter",
        validators=[
            MaxValueValidator(
                GENERATIONS_PER_REVISION - 1,
                message=(
                    "At most %(limit_value)s republishes of one run. Wait for the next run, which resets the counter."
                ),
            )
        ],
        help_text=(
            "Usually leave at 0. Raise it by 1 to republish the current run after changing "
            "settings. Resets when a new run is published."
        ),
    )

    time_until_next_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="Hours until the next run",
        help_text="Leave blank to work it out from the gap between the last two runs.",
    )

    class Meta:
        ordering = ["collection__slug"]
        verbose_name = "Forti publication"
        indexes = [
            models.Index(fields=["status"], name="idx_forti_pub_status"),
        ]

    def __str__(self):
        return f"{self.slug} ← {self.collection.slug} [{self.status}]"

    # =========================================================================
    # Identity
    # =========================================================================

    @property
    def organisation(self):
        return self.collection.catalog.organisation

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.west, self.south, self.east, self.north)

    def stored_generation_for(self, run_version: int) -> int:
        """This row's generation as the *database* has it, reset if the run moved on.

        Read from the database rather than from this instance, for the same
        reason :meth:`_published_under_another_slug` does and on the same field:
        the build discipline writes every transition with a queryset ``update()``,
        so an in-memory instance's idea of ``published_version`` is routinely
        stale by exactly the transition that matters. A stale caller here would
        see no publish, reset to 0, and move the pointer *backwards* — which is
        the failure this whole mechanism exists to prevent.

        Which run the generation was raised against is recovered from the stamp
        by integer division rather than kept in a column of its own. A second
        column would be a second authority on one fact, and the two would part
        company — most plausibly when a publish died between the two writes,
        which is precisely when an operator is reading them to work out what
        happened.

        Rows published by an older version of this plugin hold a *run* version in
        ``published_version``, not a publication one, so the division yields
        roughly the reference time's epoch seconds — a number no live run's
        version equals, and the generation resets. That is the right answer for
        an unknown predecessor, and the new stamp is ~100x the old one, so the
        pointer still only ever moves forwards.
        """
        stored = type(self).objects.filter(pk=self.pk).values("published_version", "generation").first()
        if stored is None or stored["published_version"] is None:
            return 0
        if stored["published_version"] // GENERATIONS_PER_REVISION != run_version:
            return 0
        return stored["generation"]

    @property
    def effective_visibility(self) -> str:
        """The tier this model is actually served at: the narrower of the two.

        ``clean()`` refuses a publication more open than its collection, but it
        runs when the *publication* is saved. Narrowing the collection
        afterwards is an ordinary edit made by somebody who need not know a
        Forti publication exists, and it must not leave a stored ``public`` on
        this row serving what the rest of the instance has stopped serving.

        The read side of that is :meth:`FortiPublicationQuerySet.visible_to`,
        which filters both tiers and so returns exactly the rows whose effective
        tier admits the caller. This is the same answer for one row in hand —
        used where a query cannot be: deciding whether a *response* may carry
        ``Cache-Control: public``, and saying which tier the listing reports.
        """
        collection_visibility = self.collection.visibility
        if _OPENNESS[self.visibility] <= _OPENNESS[collection_visibility]:
            return self.visibility
        return collection_visibility

    @property
    def area_key(self) -> str:
        """The name this area answers to — everywhere, and to everyone.

        ``{org}.{slug}``, and it must stay **one path segment**. ``GetGridInfo``
        (`forti-internalformat/client.go:150`) splits every key on ``/`` and
        skips anything that is not exactly four parts, then reads the third as
        the grid id. ``{org}/{slug}/{version}/{grid}/`` is five, so a nested key
        means every grid is skipped and the dataset loads with **no grids and no
        error**. ``forti-internalformat`` is unforked and pinned at v1.0.0, so
        the dot is the fix.

        It is also what keeps an area from colliding with the documents beside
        it under the shared root: every area key contains a ``.``, and
        ``latest``, ``config`` and ``status`` do not.
        """
        return f"{self.organisation.slug}.{self.slug}"

    def sink(self):
        """The instance-wide Forti prefix, with the marker rule attached.

        Not this organisation's — every organisation publishes here. What is
        this publication's is :attr:`area_key`, and every path derived below
        starts with it.
        """
        return instance_sink()

    def version_prefix(self, version: int) -> str:
        """Where one version's bytes live, relative to the sink root."""
        return f"{self.area_key}/{version}"

    def marker_path(self) -> str:
        """The pointer a reader polls for this area, relative to the sink root."""
        # The module-level function, which is where the grammar lives; a bare
        # name in a method body resolves to the global, not to this method.
        return marker_path(self.area_key)

    # =========================================================================
    # Validation
    # =========================================================================

    def clean(self):
        super().clean()
        self.inherit_from_collection()
        errors = {}

        if self.collection_id:
            collection = self.collection
            # Chained ahead of the visibility pair because it is the further-back
            # fact: a collection with no runs has nothing to be visible *of*.
            if not collection.is_forecast:
                errors["collection"] = NOT_A_FORECAST
            elif collection.visibility == collection.Visibility.INTERNAL:
                errors["collection"] = (
                    "An internal collection cannot be published. Internal collections are "
                    "working data, not something people look at."
                )
            elif _OPENNESS[self.visibility] > _OPENNESS[collection.visibility]:
                errors["visibility"] = (
                    f"The collection is {collection.get_visibility_display().lower()}, so this "
                    f"forecast cannot be {self.get_visibility_display().lower()}. It can be more "
                    f"restricted than the collection, never less."
                )

            if self.slug and self._slug_taken(collection):
                errors["slug"] = f"The name {self.slug!r} is already used by another publication. Choose another."

        renamed = self._published_under_another_slug()
        if renamed is not None:
            errors["slug"] = _RENAME_REFUSED.format(stored=renamed, wanted=self.slug)

        if self.west is not None and self.east is not None and self.west >= self.east:
            errors["east"] = "The east edge must be greater than the west edge."
        if self.south is not None and self.north is not None and self.south >= self.north:
            errors["north"] = "The north edge must be greater than the south edge."

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        """Enforced here as well as in ``clean()``, for the two that are not
        validation niceties.

        A slug change after a publish is a storage fact, exactly as
        ``Organisation.slug`` is: keys already carry the old one. And a blank
        visibility is a *form* state, never a stored one — a row that reached the
        database without a tier would be missing from every serving query, which
        reads as "no such model" rather than as anything having gone wrong. Code
        paths that skip ``full_clean()`` must not be able to produce either.
        """
        self.inherit_from_collection()

        renamed = self._published_under_another_slug()
        if renamed is not None:
            raise ValidationError(
                {"slug": _RENAME_REFUSED.format(stored=renamed, wanted=self.slug)},
                code="immutable_published_slug",
            )

        creating = self._state.adding
        result = super().save(*args, **kwargs)
        if creating:
            self.seed_mapping()
        return result

    def inherit_from_collection(self) -> None:
        """Fill what the collection decides, where nothing else has decided it.

        The slug is prefilled from ``catalog.slug`` because that is already the
        right name and the right scope: ``Catalog``'s own docstring calls it *"a
        data source that produces multiple collections. Examples: GFS, CHIRPS,
        ERA5, MSG"*, and its slug is unique per organisation, which is exactly
        what a public model name needs to be.

        Visibility defaults from the collection because deriving it is right
        almost always, and the field exists for the case it is not: an NMHS may
        reasonably serve maps publicly and point forecasts to members only, which
        deriving cannot express in either direction.
        """
        if (self.slug and self.visibility) or not self.collection_id:
            return

        collection = self.collection
        if not self.slug:
            self.slug = collection.catalog.slug
        if not self.visibility:
            # An internal collection lands here as an unspellable tier. That is
            # the safe direction — no serving query matches it — and ``clean()``
            # refuses the collection outright.
            self.visibility = collection.visibility

    def _slug_taken(self, collection) -> bool:
        return (
            type(self)
            .objects.filter(
                slug=self.slug,
                collection__catalog__organisation=collection.catalog.organisation_id,
            )
            .exclude(pk=self.pk)
            .exists()
        )

    def _published_under_another_slug(self) -> str | None:
        """The stored slug, if this row has published and is being renamed.

        Read from the database rather than from ``__init__``'s copy: the build
        discipline writes every transition with a queryset ``update()``, so an
        in-memory instance's idea of ``published_version`` is routinely stale by
        exactly the transition that matters.
        """
        if not self.pk:
            return None

        stored = type(self).objects.filter(pk=self.pk).values("slug", "published_version").first()
        if stored is None or stored["published_version"] is None:
            return None
        if stored["slug"] == self.slug:
            return None
        return stored["slug"]

    def seed_extent_from_catalog(self, margin_degrees: float = 0.5) -> bool:
        """Fill the extent from the catalog's clipping boundary, plus a margin.

        The margin is not decoration: a point forecast for a border town is asked
        for from both sides of the border, and an area that stops exactly at the
        boundary answers "outside coverage" to half of them. Returns whether
        anything was seeded.
        """
        boundary = getattr(self.collection.catalog, "boundary", None)
        geom = getattr(boundary, "geom", None)
        if geom is None:
            return False

        west, south, east, north = geom.extent
        self.west = west - margin_degrees
        self.south = south - margin_degrees
        self.east = east + margin_degrees
        self.north = north + margin_degrees
        return True

    # =========================================================================
    # The variable mapping
    # =========================================================================

    def seed_mapping(self) -> int:
        """Give this publication a row for every slot it does not have yet.

        By slug auto-match, which is the rule the planner used before there was
        a mapping — so a conventionally-named collection publishes exactly what
        it published before, with nobody configuring anything, and a collection
        that names its variables otherwise gets blank rows to fill in rather
        than a refusal it can do nothing about.

        Only the *absent* slots, which after the first call is none of them. A
        row that exists and is blank stays blank — re-matching it would undo the
        edit at the next save, and a publication configured ahead of the
        collection that will fill it is never re-matched behind anybody's back.
        The mapping page offers the match instead (#22), and an operator applies
        it — see :func:`~.mapping.fillable`.

        Written with ``bulk_create``, which is not an optimisation — it is what
        keeps seeding from going through
        :meth:`FortiVariableMapping.save` and raising the generation once per
        slot. A publication being born is not its bytes changing; a first run
        published at a generation above 0 would carry a stamp that says it is
        already a correction of itself.
        """
        held = {row.slot: row.variable for row in self.variable_mappings.select_related("variable")}
        existing = set(held)
        # Told what is already held, so a row seeded beside a wind slot set one
        # way is never filled the other way — that would be a mix.
        matched = auto_match(self.collection.variables.all(), mapped=held)
        missing = [
            FortiVariableMapping(publication=self, slot=key, variable=variable)
            for key, variable in matched.items()
            if key not in existing
        ]
        FortiVariableMapping.objects.bulk_create(missing)
        return len(missing)

    def mapped_variables(self) -> dict:
        """``{slot key: Variable or None}`` — every slot, whether filled or not.

        Keyed by slot rather than by variable slug, which is the whole of the
        change: downstream code asks for "whatever fills 2t here" and no longer
        assumes the answer is called ``2t``.
        """
        rows = {
            row.slot: row.variable
            for row in self.variable_mappings.select_related("variable", "variable__unit", "variable__source_unit")
        }
        return {key: rows.get(key) for key in params.SLOT_KEYS}

    def unmapped_slots(self, mapped: dict | None = None) -> list[str]:
        """The *required* slots nothing fills, in vocabulary order.

        An optional slot (wind gust: not every model has one) is left out of
        this on purpose — blank is its ordinary state, and what asks "can this
        publish?" must not count it. :meth:`mapped_variables` still lists it.

        A blank slot is allowed at save — a publication may be configured while
        its collection is still declaring its variables — and this is how it
        reads as not ready rather than as broken.

        ``mapped`` is for a caller that has already read
        :meth:`mapped_variables` and would otherwise read it a second time to
        ask a question the first read can answer.
        """
        mapped = self.mapped_variables() if mapped is None else mapped
        return [key for key, variable in mapped.items() if variable is None and key in params.REQUIRED_SLOT_KEYS]

    def unresolved_alternatives(self, mapped: dict | None = None) -> tuple:
        """Why wind (or any quantity given one way out of several) does not
        resolve, as :class:`~.parameters.Gap` values — empty when it does.

        Not part of :meth:`unmapped_slots`, because the answer is not a list of
        blank slots: a mix is two filled ones that disagree. Allowed at save for
        the reason a blank slot is, and refused at the publish.
        """
        mapped = self.mapped_variables() if mapped is None else mapped
        return params.unresolved_alternatives(key for key, variable in mapped.items() if variable is not None)

    def register_configuration_change(self) -> None:
        """Raise the generation and ask for a republish.

        Called when something that decides the *bytes* changes while the run
        does not. ``rawdataforecaster`` reloads only on a strictly greater
        version (`forecast.go:293`), and a remap moves nothing the run knows
        about — so without this the corrected bytes land under the integer the
        reader already holds, are never loaded, and every surface reports
        agreement over a real disagreement.

        Two writes, both necessary and neither sufficient. The generation is
        what makes the next publish outrank the last; ``mark_stale`` is what
        makes there *be* a next publish before the next run closes, which for a
        twice-daily model is up to twelve hours away.

        ``mark_stale`` is a no-op on a row that is **building**, deliberately —
        overwriting BUILDING would drop a live claim. An edit landing inside
        that window is therefore published at the next run rather than within
        five minutes: the build in flight finishes under the old mapping and
        marks itself ready. Nothing is served wrong that was not already being
        served wrong, and the generation is already raised, so the correction
        cannot be lost — only delayed.

        Incremented with ``F()`` rather than from this instance: the build
        discipline writes every transition with a queryset ``update()``, so an
        in-memory generation is routinely stale, and two edits in one request
        would otherwise both write 1. It may pass
        :data:`GENERATIONS_PER_REVISION`, which is not wrapped and not clamped:
        the planner refuses to publish there, loudly, rather than this quietly
        discarding the change that a clamp would.
        """
        type(self).objects.filter(pk=self.pk).update(generation=models.F("generation") + 1)
        self.mark_stale()

    def blocked_reason(self) -> str | None:
        """Why this cannot publish until somebody changes something, or None.

        Core asks it before every claim and on every sweep while the
        publication is BLOCKED (ADR 0054). Read from :mod:`~.readiness`, the
        findings the inspect page renders, so the status and the Readiness
        section say the same thing: a blank slot, units that cannot convert, a
        collection that is not a forecast, not public or switched off. Waiting
        for a run is not a reason — it resolves itself.
        """
        from . import readiness

        details = [finding.detail for finding in readiness.blockers(self)]
        return " ".join(details) or None

    def on_blocked(self, reason: str, attempt=None) -> None:
        """Core says this has just entered BLOCKED: put it on the run's Timeline (georiva#847).

        Called on the change only, so a sweep finding it still blocked writes
        nothing. ``attempt`` is the build that met the refusal, when one did.
        """
        from .publisher import record_blocked

        record_blocked(self, reason, attempt)

    def configuration_saved(self) -> str | None:
        """An operator saved the publication or its variables: try again now.

        Resets the backoff and lifts a block whose reason has cleared, through
        core's :meth:`reset_backoff` (ADR 0054 §6) — whoever saved expects the
        next sweep to try, not one an hour away. Returns what still blocks it,
        or None, for the page to say.
        """
        self.reset_backoff()
        return self.blocked_reason()

    # =========================================================================
    # Queries
    # =========================================================================

    @classmethod
    def get_buildable(cls):
        """Buildable publications, minus the disabled ones.

        Disabling has to remove a publication from the *sweep*, not merely from
        the writer: a disabled publication left PENDING would be claimed and
        dispatched every five minutes forever.
        """
        return (
            super()
            .get_buildable()
            .filter(is_enabled=True)
            .select_related("collection", "collection__catalog", "collection__catalog__organisation")
        )

    @classmethod
    def for_collection(cls, collection):
        """The enabled publication of a collection, or None."""
        return cls.objects.filter(collection=collection, is_enabled=True).first()


class FortiVariableMapping(models.Model):
    """Which variable fills one slot of one publication.

    One row per slot per publication, and the slot set is fixed — so
    this is not a list an operator adds to and removes from. What is editable is
    the *variable* in each row, and a row with none is a slot waiting to be
    filled.

    A related model with a real foreign key rather than a JSON blob on the
    publication, for two things a blob cannot do. Deleting a mapped variable
    becomes a **database-level refusal** instead of a dangling name discovered
    at the next publish, by which time the operator who deleted it is somewhere
    else. And "which publications read this variable" becomes a query —
    ``variable.forti_slots`` — which is the question asked immediately before
    every rename and every deletion.
    """

    #: Through the publication, as the build log declares it through its own
    #: target. A model that declares nothing cannot be scoped and raises
    #: (ADR 0011), and this one is reachable from core's ``Variable`` by its
    #: related name, so it is exactly the kind of row a scoping caller is handed.
    ORGANISATION_LOOKUP = "publication__collection__catalog__organisation"

    publication = models.ForeignKey(
        FortiPublication,
        on_delete=models.CASCADE,
        related_name="variable_mappings",
    )

    slot = models.CharField(
        max_length=32,
        choices=params.SLOT_CHOICES,
        verbose_name="Forti parameter",
        help_text="The Forti parameter this variable is published as.",
    )

    variable = models.ForeignKey(
        "georivacore.Variable",
        null=True,
        blank=True,
        # RESTRICT, not PROTECT, and the difference is the whole of what it
        # admits. Both refuse to let a variable be deleted out from under a live
        # mapping, which is the point. PROTECT refuses *unconditionally* — and
        # a collection cascades to its variables and to its publication both, so
        # PROTECT would make deleting a published collection raise
        # ProtectedError over rows that were themselves about to be deleted.
        # RESTRICT admits exactly that case: the mapping may go if it is going
        # with the publication that owns it.
        on_delete=models.RESTRICT,
        related_name="forti_slots",
        help_text="The variable to publish as this Forti parameter. Leave blank if there is none yet.",
    )

    class Meta:
        verbose_name = "Forti variable mapping"
        ordering = ["publication", "slot"]
        constraints = [
            models.UniqueConstraint(
                fields=["publication", "slot"],
                name="unique_forti_slot_per_publication",
            )
        ]

    def __str__(self):
        return f"{self.slot} ← {self.variable.slug if self.variable else '—'}"

    def clean(self):
        super().clean()
        if self.variable is None:
            return

        # Chained rather than collected, because both land on ``variable`` and
        # the second would only overwrite the first — and the collection is the
        # further-back fact, exactly as ``FortiPublication.clean`` chains the
        # forecast condition ahead of the visibility pair. A variable from
        # another collection has no unit worth comparing against this slot.
        errors = {}
        if self.publication_id and self.variable.collection_id != self.publication.collection_id:
            errors["variable"] = (
                f"{self.variable.slug!r} belongs to a different collection. Only variables of "
                f"this publication's own collection can be used."
            )
        else:
            # Each slot is read in the unit its parameter publishes, converted
            # from what the variable's bytes hold. A source unit that cannot be
            # converted would leave the slot with nothing right to publish, so
            # the refusal names what would carry it.
            slot = params.BY_SLOT[self.slot]
            reason = units.refusal(self.variable, slot.units)
            if reason is not None:
                errors["variable"] = (
                    f"{self.variable.slug!r} is stored in {units.source_symbol(self.variable)}, which cannot be "
                    f"read as {slot.units}, the unit {self.slot} publishes: {reason} "
                    f"{', '.join(slot.feeds)} cannot be published from it."
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        """Save the row, and tell the publication only if its bytes have moved.

        A save that writes the variable the row already held is not a
        configuration change, and must not be counted as one. The editor of #13
        posts every row at every submit, so counting saves rather than
        changes would raise the generation by the slot count per submit against a ceiling
        of ninety-nine that **refuses to publish** — twelve idle submits inside
        one run window and the model cannot publish again until the next run.

        What it held is read from the database rather than remembered from
        ``__init__``, for the reason this file gives twice already on
        ``published_version``: an in-memory copy is stale exactly when it
        matters, and a concurrent writer's value is the one that decides whether
        these bytes are new.

        Seeding does not come through here at all — see
        :meth:`FortiPublication.seed_mapping` — because a publication being born
        is not a configuration change either.
        """
        was = self._stored_variable_id()
        result = super().save(*args, **kwargs)
        if was != self.variable_id:
            self.publication.register_configuration_change()
        return result

    def _stored_variable_id(self):
        """The variable this row holds in the database, or a sentinel for a row
        that is not in it yet.

        A row being *created* is a change whatever it holds: the slot was
        unanswered a moment ago and is answered now. The sentinel is what keeps
        that from reading as "unchanged" when the row is created blank.
        """
        if not self.pk:
            return _NOT_STORED
        stored = type(self).objects.filter(pk=self.pk).values_list("variable_id", flat=True)
        return stored[0] if stored else _NOT_STORED

    def delete(self, *args, **kwargs):
        """A slot losing its row changes the bytes exactly as a remap does.

        A cascade from the publication does not reach here, which is right: the
        publication is going, and there is nothing left to republish.
        """
        publication = self.publication
        result = super().delete(*args, **kwargs)
        publication.register_configuration_change()
        return result


class FortiPublicationBuildLog(BuildAttemptLog):
    """One publish attempt, or one retention pass, kept after the fact."""

    TARGET_FIELD = "publication"

    ORGANISATION_LOOKUP = "publication__collection__catalog__organisation"

    publication = models.ForeignKey(
        FortiPublication,
        on_delete=models.CASCADE,
        related_name="build_logs",
    )

    version = models.BigIntegerField(null=True, blank=True)
    step_count = models.PositiveIntegerField(default=0)
    point_count = models.PositiveIntegerField(default=0)
    parameter_count = models.PositiveIntegerField(default=0)
    objects_written = models.PositiveIntegerField(default=0)
    versions_pruned = models.PositiveIntegerField(default=0)

    class Meta(BuildAttemptLog.Meta):
        verbose_name = "Forti publication build log"
        indexes = [
            models.Index(fields=["started_at"], name="idx_forti_log_started"),
        ]

    def __str__(self):
        return f"{self.publication_id} {self.kind}/{self.outcome} @ {self.started_at:%Y-%m-%d %H:%M}"


#: Who a publish is attributed to when nothing upstream named anyone: the
#: receiver continuing a run's close, and a publish started from a shell.
ACTOR = "system:georiva_publisher_forti"


class PublicationWritten(DomainEvent):
    """A version was published and its markers written (ADR 0030 in core).

    The recorded answer to "which run, at which revision, is the app showing".
    Recorded with ``mark_ready``, after the markers, so a version that exists
    only as staged bytes is never claimed here; a publish that found nothing new
    to write records nothing.

    Every identifying fact is a snapshot. The publication row is overwritten by
    the next publish and the run row by the next reopen, and this has to stay
    true after both — so the links are ``SET_NULL`` conveniences and the columns
    beside them are the record.
    """

    label = "Forti publication written"

    publication = models.ForeignKey(
        FortiPublication, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    run = models.ForeignKey(
        "georivaingestion.RunIngestion", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    publication_slug = models.CharField(max_length=50)
    area_key = models.CharField(max_length=255)
    root = models.CharField(max_length=100, help_text="The sink root every area is published under.")
    collection_slug = models.CharField(max_length=255)
    catalog_slug = models.CharField(max_length=255)
    reference_time = models.DateTimeField()
    revision = models.PositiveIntegerField()
    version = models.BigIntegerField(help_text="The integer latest/<area key> was set to.")

    point_count = models.PositiveIntegerField()
    step_count = models.PositiveIntegerField()
    parameter_count = models.PositiveIntegerField()
    objects_written = models.PositiveIntegerField()
    versions_pruned = models.PositiveIntegerField()

    class Meta(DomainEvent.Meta):
        indexes = [models.Index(fields=["publication", "-occurred_at"], name="idx_forti_written_pub")]

    def summary(self):
        return (
            f"Published {self.area_key} version {self.version} from the "
            f"{self.reference_time:%Y-%m-%d %H:%M}Z run at revision {self.revision}"
        )

    def subject_url(self):
        if self.publication_id is None:
            return None
        from .wagtail_hooks import inspect_url

        return inspect_url(self.publication)


class PublishAttemptEvent(DomainEvent):
    """A publish attempt that ended without a publication, and why (georiva#837).

    The base of every attempt-outcome event but ``PublicationWritten``: a
    concrete type names its ``label`` and ``outcome_class`` and nothing else. It
    links to the attempt's build page, where the phases, what the build logged
    and its traceback are; the build page links back to this chain's Timeline.

    The attempt is a plain id, not a foreign key: build logs are pruned on their
    own retention, and an append-only table cannot have its link nulled by a
    delete it never whitelisted. The snapshot columns are the record; the links
    are conveniences that last as long as their rows.
    """

    publication = models.ForeignKey(
        FortiPublication, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    build_attempt_id = models.BigIntegerField(
        null=True, blank=True, help_text="The FortiPublicationBuildLog row of the attempt."
    )

    publication_slug = models.CharField(max_length=50)
    area_key = models.CharField(max_length=255)
    collection_slug = models.CharField(max_length=255)
    catalog_slug = models.CharField(max_length=255)
    error = models.TextField(blank=True)

    class Meta(DomainEvent.Meta):
        abstract = True

    def summary(self):
        return f"{self.label} for {self.area_key}: {self.error}" if self.error else f"{self.label} for {self.area_key}"

    def subject_url(self):
        """The attempt's build page, while the attempt is kept."""
        if self.publication_id is None or self.build_attempt_id is None:
            return None
        if not FortiPublicationBuildLog.objects.filter(
            pk=self.build_attempt_id, publication_id=self.publication_id
        ).exists():
            return None
        from django.urls import reverse

        return reverse("forti_publication_build", args=[self.publication_id, self.build_attempt_id])

    def extra_links(self):
        if self.publication_id is None:
            return []
        from .wagtail_hooks import inspect_url

        return [("Publication", inspect_url(self.publication))]

    def failure_group_key(self):
        return f"forti-publication:{self.publication_id}"

    def failure_group(self):
        url = None
        if self.publication_id is not None:
            from .wagtail_hooks import inspect_url

            url = inspect_url(self.publication)
        return FailureGroup(key=self.failure_group_key(), label=self.publication_slug, url=url)


class PublicationFailed(PublishAttemptEvent):
    """A publish attempt failed; the publication is FAILED and the sweep retries it.

    Not written for NO_DATA (nothing has arrived to publish, and nobody has
    anything to fix) nor for a build blocked by its configuration, which core's
    ``build_attempt`` parks BLOCKED and swallows (ADR 0054): that is
    :class:`PublicationBlocked`.
    """

    label = "Forti publish failed"

    @property
    def outcome_class(self):
        return OutcomeClass.FAILED


class PublicationBlocked(PublishAttemptEvent):
    """The publication entered BLOCKED: it cannot publish until somebody changes something.

    Written on the change into BLOCKED only (core's ``on_blocked``), never by a
    sweep that finds it still blocked; leaving and entering again writes a new
    one (georiva#847). Filed in the chain of the run it would have published.
    ``error`` is the reason. It names an attempt — and links to its build page —
    only when a build met the refusal; one blocked before a claim had none.

    Refused, not failed: nothing broke, but it is on the Failures page, because
    a publication that will not publish until somebody acts is what that page is
    for.
    """

    label = "Forti publication blocked"

    @property
    def outcome_class(self):
        return OutcomeClass.REFUSED
