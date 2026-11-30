"""Deciding what one publish would write, before writing any of it.

The plan is built entirely from the database — no raster is opened — so an
unpublishable run is refused in milliseconds rather than after 70 MB of reads.
Four things it settles:

**Which run.** The latest *closed* ``RunIngestion``. Closed is an optimisation
rather than a guarantee — a run reopens on any later arrival and closes again at a
higher revision — which is exactly why the version carries the revision: a
republish always outranks its predecessor, and a backfilled older run never
outranks a newer one.

**Which version.** ``run.version * 100 + generation``, ordered model time, then
republish of that run, then configuration generation (D25, superseding D8). The
run's own version answers *"which run is this?"*; a reader that reloads only on a
strictly greater integer needs the answer to *"are these the same bytes I already
have?"*, and the two part company the moment anything but the run can change the
bytes. The generation is the term that moves when the run does not, and it is
reset here rather than stored as a second authority — see :func:`_generation_for`.

**Which steps.** The **intersection** across every variable the publication reads.
Variables of one run ingest independently and really do finish at different step
counts — 13 to 16 of 16 observed on a live run — and a step present for some
variables and missing for others is a partial forecast, which Forti has no way to
express. Publishing the intersection is the only honest answer.

**Which parameters.** Those whose windows the run's own time index can express.
ECMWF is 3-hourly to 144 h and 6-hourly beyond, so a 6-hour window exists
throughout and a 1-hour window exists nowhere; the 1-hour parameters drop out
without anybody configuring it.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from georiva.core import values
from georiva.core.build_discipline import BuildBlocked, BuildNoData
from georiva.core.models import Asset, Item
from georiva.ingestion.models import RunIngestion

from . import parameters as params
from . import units
from .models import GENERATIONS_PER_REVISION
from .prose import stamp
from .reader import ZERO
from .windows import publishable

#: Why a collection nobody may read anonymously is not published, said once for
#: both surfaces that say it: this refusal, and the readiness finding that
#: reports it before the refusal is met. Same reason
#: :data:`~.models.NOT_A_FORECAST` is a constant.
NOT_PUBLIC = (
    "{slug} is {visibility}. Only public collections can be published to Forti — change the collection's visibility."
)


#: Why a collection or catalog that is switched off is not published. Said once
#: for the refusal and the readiness finding, as :data:`NOT_PUBLIC` is.
SWITCHED_OFF = (
    "{slug} is switched off ({what} is not active). Nothing is served from an inactive collection, "
    "so it cannot be published to Forti — switch it back on."
)


class NothingToPublish(BuildNoData):
    """The run cannot be published, and no amount of retrying changes that.

    Distinct from a failure: the publication is parked as NO_DATA rather than
    FAILED, because the sweep retrying it every five minutes cannot help.
    """


class PublicationRefused(Exception):
    """The publication is configured in a way that would publish wrong data."""


class ConfigurationRefused(PublicationRefused, BuildBlocked):
    """A refusal only somebody changing the configuration can lift.

    Core's blocking refusal (ADR 0054): raised inside ``build_attempt`` it logs
    the attempt as blocked and parks the publication BLOCKED rather than FAILED.
    Only for what :meth:`~.models.FortiPublication.blocked_reason` also names —
    the collection, the mapping, the units — so the sweep's re-check agrees
    with the build about when it is lifted. A refusal the readiness findings do
    not name (the generation ceiling, a derivation with no code) stays a plain
    :class:`PublicationRefused`, a failure retried with backoff: blocking on it
    would be unblocked by the next sweep and refused again, once a pass.
    """


@dataclass
class PublishPlan:
    """Everything the writer needs, and nothing it has to look up again."""

    publication: object
    run: object
    reference_time: datetime
    run_version: int
    generation: int
    times: list
    parameters: list
    assets: dict = field(default_factory=dict)
    """``{slot key: [Asset per step, in ``times`` order]}``."""

    mapping: dict = field(default_factory=dict)
    """``{slot key: variable id}`` — which variable was resolved into each slot."""

    geometry_asset: object = None
    """The asset the read fixes its window from: see :func:`geometry_asset`."""

    time_until_next: timedelta | None = None

    @property
    def version(self) -> int:
        """The integer ``latest/<area key>`` will hold.

        Derived rather than stored so that the two halves cannot be set
        inconsistently: everything downstream — the key prefix, the pointer, the
        stored ``published_version`` — reads this one expression.
        """
        return self.run_version * GENERATIONS_PER_REVISION + self.generation

    @property
    def step_count(self) -> int:
        return len(self.times)

    @property
    def fingerprint(self) -> str:
        """Identity of the inputs, for the build's skip check.

        The run version alone is not enough in either direction. A run whose
        *step count* grew while its version stayed put is a different publish — a
        variable finishing late extends the intersection — so the fingerprint
        covers what was actually read. And a *configuration* change moves none of
        the run, the step count, the valid times or the parameter names, so
        without the generation the skip check returns early on inputs that are
        genuinely unchanged and the bump that was the whole point is never
        written. That is the trap the slug rename hit in the cutover.

        The **mapping** is in here for the same reason from the other side: the
        same run under a different mapping is different bytes, and the same run
        under the same mapping is the same bytes. The generation would catch a
        remap on its own — it is raised by the same edit — but a fingerprint
        that did not name the inputs it actually read would call two different
        reads identical, which is precisely what this value is for.
        """
        material = "|".join(
            [
                str(self.run_version),
                str(self.generation),
                str(self.step_count),
                self.times[0].isoformat() if self.times else "",
                self.times[-1].isoformat() if self.times else "",
                ",".join(parameter.name for parameter in self.parameters),
                ",".join(f"{slot}={self.mapping[slot]}" for slot in sorted(self.mapping)),
            ]
        )
        return hashlib.sha256(material.encode()).hexdigest()[:32]


def plan(publication) -> PublishPlan:
    """What publishing this publication right now would write.

    Raises ``NothingToPublish`` when there is no closed run or no step every
    variable shares, and ``PublicationRefused`` when the mapping has a blank
    slot or fills one from a variable in the wrong unit.
    """
    collection = publication.collection
    _refuse_unpublishable_collection(collection)

    run = RunIngestion.latest_closed(collection)
    if run is None:
        raise NothingToPublish(
            f"{collection.slug} has no closed run. A run closes when its arrival route "
            f"says the last file landed; until then there is no complete forecast to "
            f"transpose."
        )

    by_slot = _resolve_slots(publication)

    assets_by_slot = readable_assets(collection, run.reference_time, by_slot)
    times = shared_times(assets_by_slot)
    if not times:
        raise NothingToPublish(
            f"{collection.slug} @ {stamp(run.reference_time)}: no timestep has data "
            f"for every variable. Variables of one run ingest independently, so this "
            f"resolves itself as the stragglers land."
        )

    chosen = publishable(times, params.parameters_for(by_slot))
    if not spans_a_period(chosen):
        raise NothingToPublish(
            f"{collection.slug} @ {stamp(run.reference_time)}: {len(times)} step(s) "
            f"span no period window at all. Instant values alone are a forecast with no "
            f"precipitation and no symbol."
        )

    assets = {slot: [assets_by_slot[slot][time] for time in times] for slot in assets_by_slot}
    return PublishPlan(
        publication=publication,
        run=run,
        reference_time=run.reference_time,
        run_version=run.version,
        generation=_generation_for(publication, run),
        times=times,
        parameters=chosen,
        assets=assets,
        mapping={slot: variable.pk for slot, variable in by_slot.items()},
        geometry_asset=geometry_asset(assets),
        time_until_next=_time_until_next(publication, collection, run),
    )


def _generation_for(publication, run) -> int:
    """The generation this publish would carry, reset if the run has moved on.

    The generation counts changes to the *bytes* that are not changes to the run,
    so it belongs to a run and not to the publication for all time. It resets
    whenever the run being published is not the one it was last raised against —
    and it may reset *downwards* by 99, which is safe because the term above it
    has moved up: a new run at generation 0 outranks any generation of the run
    before it, which is what keeps D8's model-time-first ordering intact.

    What the row actually holds is :meth:`FortiPublication.stored_generation_for`'s
    to answer — including the reset, and including reading it from the database
    rather than from a possibly-stale instance. What is left here is the part
    that belongs to *planning a publish*: whether the answer can be published at
    all.

    Refuses at ``GENERATIONS_PER_REVISION`` rather than wrapping. That constant is
    not a field width: the generation occupies the same two digits the run's
    revision would shift into, so generation 100 *is* the stamp ``revision + 1``
    produces at generation 0. Two different sets of bytes would then claim one
    integer, and the reader — reloading on strictly greater — would read the
    second as one it already holds. Silent, and indistinguishable from a healthy
    instance.
    """
    generation = publication.stored_generation_for(run.version)

    if generation >= GENERATIONS_PER_REVISION:
        raise PublicationRefused(
            f"{publication.slug} is at generation {generation}, which is as many as fit "
            f"beneath one run revision. "
            f"The generation is the low two digits of the version, so publishing here "
            f"would produce {run.version * GENERATIONS_PER_REVISION + generation} — the same "
            f"integer this run claims at revision {run.revision + 1}, generation 0. The "
            f"reader reloads only on a strictly greater version and would read the "
            f"second set of bytes as one it already holds. Wait for the next run, which "
            f"resets the generation, or publish a second model."
        )
    return generation


def readable_without_credentials(collection) -> bool:
    """Whether a reader presenting nothing may be served this collection.

    The reader is Forti's — ``rawdataforecaster`` and ``jsonfrontend`` serve
    what is published to anybody who can reach them — not the publisher's own
    read of the assets, which goes through core's read module with the worker's
    credentials. So the rule stands now that the publisher no longer reads a
    public-read bucket by URL: it is about who sees the output.

    A predicate rather than only a refusal, because :mod:`~.readiness` asks the
    same question before a publish and has to get the same answer: a rule stated
    twice is one that disagrees with itself the first time either copy is edited.
    """
    return collection.visibility == collection.Visibility.PUBLIC


def switched_off(collection) -> str | None:
    """What is inactive of the collection and its catalog, or None.

    An inactive collection or catalog is served by nothing (core's
    ``servable``), so publishing it to Forti would serve what the instance
    itself has retired. A predicate for :mod:`~.readiness`, as
    :func:`readable_without_credentials` is.
    """
    if not collection.is_active:
        return "the collection"
    if not collection.catalog.is_active:
        return f"its catalog {collection.catalog.slug}"
    return None


def _refuse_unpublishable_collection(collection) -> None:
    what = switched_off(collection)
    if what is not None:
        raise ConfigurationRefused(SWITCHED_OFF.format(slug=collection.slug, what=what))
    if not readable_without_credentials(collection):
        raise ConfigurationRefused(NOT_PUBLIC.format(slug=collection.slug, visibility=collection.visibility))


def _resolve_slots(publication) -> dict:
    """``{slot key: Variable}`` — every required slot filled, and every unit checked.

    An optional slot nothing fills is simply absent from the result, so the
    series that read it are not built.

    Through the publication's own mapping rather than by slug. The rule the
    mapping is seeded with *is* the old exact-slug match, so a conventionally
    named collection resolves to what it always resolved to; what has changed is
    that a collection naming its variables otherwise can now be published at all,
    by an operator editing its rows rather than by renaming variables the rest
    of the instance already uses.

    Three refusals, in the order an operator can act on them. A **blank slot** is
    a configuration that is not finished — legal to save, impossible to publish —
    and so is **wind** given neither way completely, or both ways at once
    (:func:`~.parameters.unresolved_alternatives`).
    A variable from **another collection** would have no asset at any timestep,
    and refusing here says so instead of letting the step intersection come back
    empty and blame the run. And a **unit that cannot be converted**: every slot
    is read in the unit its parameter publishes — Forti copies the label out of
    ``meta.json`` without interpreting it — converted on read from the
    variable's source unit (ADR 0046 §11). Kelvin is read as celsius; a
    pressure cannot be, and is refused here rather than at the read.

    The last two are checked at the mapping too, and deliberately twice: that
    check is what a form can show, and this one is what holds when nothing went
    through a form — the shell, a migration, or a *publication* whose collection
    was changed under mappings that were valid when they were made.
    """
    collection = publication.collection
    by_slot = publication.mapped_variables()

    blank = publication.unmapped_slots(by_slot)
    if blank:
        raise ConfigurationRefused(
            f"{publication.slug} has nothing mapped to {', '.join(blank)}. Every required slot in "
            f"the parameter map has to name a variable of {collection.slug} before this can "
            f"publish — fill the blank ones in on the publication."
        )
    gaps = publication.unresolved_alternatives(by_slot)
    if gaps:
        raise ConfigurationRefused(f"{publication.slug} cannot publish yet. " + " ".join(gap.message for gap in gaps))
    # What is left blank is optional, and is not part of this publish.
    by_slot = {key: variable for key, variable in by_slot.items() if variable is not None}

    foreign = [
        f"{key} ← {variable.slug}" for key, variable in by_slot.items() if variable.collection_id != collection.pk
    ]
    if foreign:
        raise ConfigurationRefused(
            f"{publication.slug} maps {', '.join(foreign)} from outside {collection.slug}. A "
            f"publication reads its own collection's assets, so those slots have no asset at "
            f"any timestep. Remap them, or publish the collection they belong to."
        )

    wrong = []
    for key, variable in by_slot.items():
        want = params.BY_SLOT[key].units
        reason = units.refusal(variable, want)
        if reason is not None:
            wrong.append(
                f"{key} ← {variable.slug} is stored in {units.source_symbol(variable)!r}, "
                f"which cannot be read in {want!r} ({reason})"
            )
    if wrong:
        raise ConfigurationRefused(
            "Each slot is read in the unit its parameter publishes, and these cannot be: "
            + "; ".join(wrong)
            + ". Map a variable whose values can be converted to that unit."
        )

    return by_slot


def readable_assets(collection, reference_time, by_slot) -> dict:
    """``{slot key: {time: Asset}}`` for the assets of one run that have values.

    Which assets those are is core's question, not this plugin's:
    :func:`georiva.core.values.readable` answers it — a COG, local or Remote,
    or a Store asset a store harvest made (ADR 0044) — and the read module that
    answers it is the one that reads them (ADR 0046 §10). A texture is never
    among them, so an encoded PNG of a variable is never a slot's values. An
    ingested run and a harvested run are planned alike.

    Public because :mod:`~.readiness` asks the same question ahead of a publish
    rather than during one, and the step count it reports has to be the count
    this produces. Two readings of "which assets does this run have" is the
    arrangement in which the form promises a number the build then disagrees
    with.

    A slot whose Variable declares itself a running total since its run
    started (``Variable.zero_at_run_start``, ADR 0051) gets
    :data:`~.reader.ZERO` at the reference time when it has no asset there:
    it is zero there by definition, and a non-instant Variable has no step
    there to be written, so without it the first window — and the weather
    symbols built on it — would never be published. Here, so the step set
    readiness counts includes it exactly as the build's does; at the
    reference time only, so a step missing anywhere else stays missing and is
    never read as zero rain. An asset that is there is read as provided. The
    zero then takes part in the intersection like any other step: an instant
    slot lacking the reference time still drops it.

    Keyed by slot and gathered by variable **id**, not by slug: the slug is no
    longer the slot's name, and one variable may legitimately fill two slots —
    an instance that derives dew point and temperature from one field, say — in
    which case its assets belong to both.
    """
    assets = values.readable(
        Asset.objects.filter(
            item__collection=collection,
            item__reference_time=reference_time,
            variable__in=set(by_slot.values()),
        )
    ).select_related("item")

    slots_by_variable = {}
    for slot, variable in by_slot.items():
        slots_by_variable.setdefault(variable.pk, []).append(slot)

    found = {slot: {} for slot in by_slot}
    for asset in assets:
        for slot in slots_by_variable[asset.variable_id]:
            found[slot][asset.item.time] = asset

    for slot, variable in by_slot.items():
        if variable.zero_at_run_start:
            found[slot].setdefault(reference_time, ZERO)
    return found


def spans_a_period(parameters) -> bool:
    """Whether a run publishing these parameters publishes a period series.

    Instant values alone are a forecast with no precipitation and no symbol, so
    :func:`plan` refuses one — and :mod:`~.readiness` reports the same condition
    ahead of it. The rule lives here, once, rather than as the same comprehension
    written on both sides of the refusal.
    """
    return any(parameter.is_period for parameter in parameters)


def geometry_asset(assets) -> object:
    """The asset a publish fixes its window from, out of ``{slot: [asset per step]}``.

    Taken from a slot whose first step is an asset that was read: a supplied
    :data:`~.reader.ZERO` has no geometry, and is only ever a run's first step
    (:func:`readable_assets`), so every step of such a slot is an asset. A
    publication maps required instant slots, so one is always there; a plan
    without one is refused here rather than failing inside the read.
    """
    for steps in assets.values():
        if steps and steps[0] is not ZERO:
            return steps[0]
    raise NothingToPublish(
        f"{', '.join(assets) or 'Nothing'} is accumulated from the run's start, which leaves "
        f"no asset to fix the window from. Map a slot read at every step."
    )


def shared_times(assets_by_slot) -> list:
    """The timesteps every slot has, in order."""
    if not assets_by_slot:
        return []
    shared = set.intersection(*(set(times) for times in assets_by_slot.values()))
    return sorted(shared)


def _time_until_next(publication, collection, run) -> timedelta | None:
    """How long until the next run is expected, for ``complete.json``.

    An explicit override wins. Otherwise it is the gap between the last two
    closed runs, which is a measurement rather than a guess — a feed reconfigured
    from 12-hourly to 6-hourly reports the truth on its second run without
    anybody editing anything. With only one closed run there is nothing to
    measure and the field is omitted.
    """
    if publication.time_until_next_hours:
        return timedelta(hours=publication.time_until_next_hours)

    previous = (
        RunIngestion.objects.filter(
            collection=collection,
            status=RunIngestion.Status.CLOSED,
            reference_time__lt=run.reference_time,
        )
        .order_by("-reference_time")
        .first()
    )
    if previous is None:
        return None
    return run.reference_time - previous.reference_time


def latest_item_geometry(collection, reference_time):
    """One Item of the run, to read the raster geometry from.

    The grid comes from the collection's raster geometry and the publication's
    bbox, so any item of the run will do — they all share a transform.
    """
    return Item.objects.filter(collection=collection, reference_time=reference_time).order_by("time").first()
