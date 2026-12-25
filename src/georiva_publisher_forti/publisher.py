"""The engine: plan, read, derive, stage, and only then publish the markers.

The order is the whole design. Everything up to ``publish_markers`` is invisible
to a reader — objects appearing under a version nothing points at — and the two
markers at the end are what make the version real. M0 confirmed both halves
against met.no's ``rawdataforecaster``: bytes left staged for four seconds with
the marker withheld drew no load attempt at all, and the load began within two
seconds of the marker appearing.

Retention runs *after* the markers, never before. A version is only superseded
once ``latest/<area>`` says so. The serving config runs after both, and after
``mark_ready`` — it advertises what the markers made real, and it reads the field
only ``mark_ready`` writes.
"""

import logging
import time

import numpy as np
from django.db import transaction
from django.db.models import F, IntegerField, Value
from django.db.models.functions import Greatest

from georiva.core import values
from georiva.core.build_discipline import BuildFacts
from georiva.events.context import EventContext, current_context, ensure_context, new_context, use_context
from georiva.events.recording import record

from . import derivations, moved_grid
from . import parameters as params
from .history import BYTES_FETCHED
from .models import (
    ACTOR,
    GENERATIONS_PER_REVISION,
    SINK_ROOT,
    FortiPublication,
    GridAccepted,
    PublicationBlocked,
    PublicationFailed,
    PublicationWritten,
)
from .planner import ConfigurationRefused, NothingToPublish, PublicationRefused, latest_item_geometry, plan
from .reader import WindowReader
from .symbol import weather_symbol
from .windows import find_windows
from .writer import STAGED_OBJECTS, Series, completion_markers, stage_version

logger = logging.getLogger(__name__)

#: How many runs of an area survive a retention pass, every generation of each
#: kept, and the version ``latest/<area>`` names kept whatever run it belongs to.
#: At roughly 3 MB a version, history is nearly free — and being able to point a
#: reader back one run is what makes a bad publish recoverable in seconds.
#: Counted in runs rather than versions so that a remap never evicts the run a
#: bad run would be rolled back to (ADR 0009).
RUNS_KEPT = 5


class GridMoved(ConfigurationRefused):
    """The point list is not the one pinned on the publication.

    Refused rather than published: ``rawdataforecaster`` caches its s2 index
    under the MD5 of the coordinates and never frees it (`dataset.go:123`), so a
    grid that changes shape leaks an index per run — and every stored value is
    addressed by an ordinal into a list that just moved.

    Blocking, not failing (#62): no retry can succeed until somebody accepts the
    new grid or puts back what moved it, so the publication is parked BLOCKED
    rather than retried every hour. What it moved to is recorded first
    (:func:`~.moved_grid.record`), which is what the readiness finding that keeps
    it blocked reads.
    """


#: What a publish goes through, in order — the phases an operator watches it in
#: (core ADR 0055 §2). A publish that finds itself up to date stops after the
#: first and leaves the rest pending.
PHASES = ("plan", "read", "transpose", "write", "markers", "config")


def publish(publication, facts: BuildFacts | None = None) -> dict:
    """Publish one publication's latest closed run. Returns what it did.

    ``facts`` is what ``build_attempt`` yields, filled in as we go so an attempt
    that dies half-way still reports what it had established, and moved through
    :data:`PHASES` so a publish can be watched while it runs. Called without
    one, the phases are tracked and recorded nowhere.
    """
    facts = facts if facts is not None else BuildFacts()
    started = time.monotonic()

    facts.expect(*PHASES)
    facts.phase("plan")
    # Before the plan, so that an edit landing between the two reads as one made
    # during the publish: a republish too many, never one too few.
    generation_before = _stored_generation(publication)
    publish_plan = plan(publication)
    facts["version"] = publish_plan.version
    facts["step_count"] = publish_plan.step_count
    facts["parameter_count"] = len(publish_plan.parameters)

    if publication.is_up_to_date(publish_plan.fingerprint):
        logger.info(
            "%s: run %s already published at version %d — nothing to do",
            publication.area_key,
            publish_plan.reference_time,
            publish_plan.version,
        )
        return {"skipped": True, "version": publish_plan.version}

    facts.phase("read", total=sum(len(assets) for assets in publish_plan.assets.values()))
    grid, cubes = _read(publication, publish_plan, facts)
    facts["point_count"] = grid.point_count

    facts.phase("transpose", total=len(publish_plan.parameters))
    all_series = _derive(publish_plan, grid, cubes, facts)

    facts.phase("write", total=len(STAGED_OBJECTS))
    sink = publication.sink()
    staged = stage_version(
        sink, publication.area_key, publish_plan.version, grid, all_series, each=lambda name: facts.advance(label=name)
    )
    facts["objects_written"] = len(staged["objects"])

    # Started before the transaction below, never inside it: a phase change is
    # saved straight away, and it has no business waiting on the publish's
    # commit.
    facts.phase("markers")
    # The markers, last, in order, and only once the bytes they promise exist.
    sink.publish_markers(
        completion_markers(publication.area_key, publish_plan.version, publish_plan.time_until_next),
        require_staged=[staged["witness"]],
    )

    pruned = _prune_after_publish(publication)
    facts["versions_pruned"] = pruned

    # The row and the event commit together or not at all (ADR 0030 in core):
    # an event without ``mark_ready`` claims a version the row does not, and a
    # ``mark_ready`` without the event is a publish nobody can trace.
    with transaction.atomic(), ensure_context(actor=ACTOR, organisation_id=publication.organisation.pk):
        settled = publication.mark_ready(
            input_fingerprint=publish_plan.fingerprint,
            grid_id=grid.identifier,
            point_count=grid.point_count,
            moved_grid={},
            # Written back because the planner may have *reset* it: a new run
            # publishes at generation 0 whatever the field said, and a row left
            # reading 4 while its stamp ends 00 is a row whose next hand-raise to 5
            # names bytes that were never written. The plan is the authority here —
            # it is the value the stamp on the bucket was built from.
            #
            # Plus whatever an edit raised it by while this ran: those bytes were
            # not read here, and republished under this version they would never
            # be loaded.
            generation=Greatest(
                F("generation") - generation_before + publish_plan.generation,
                Value(publish_plan.generation),
                output_field=IntegerField(),
            ),
            published_version=publish_plan.version,
            published_reference_time=publish_plan.reference_time,
            published_step_count=publish_plan.step_count,
            published_parameters=[parameter.name for parameter in publish_plan.parameters],
        )
        # False, not falsy: a core from before georiva#1081 returns None, having
        # settled the row whoever held it.
        if settled is False:
            logger.warning(
                "%s: wrote version %d after losing its claim — leaving the publication to its replacement",
                publication.area_key,
                publish_plan.version,
            )
            return {"skipped": True, "lost_claim": True, "version": publish_plan.version}
        _record_written(publication, publish_plan, grid, facts)

    # The config, last, and inline. It advertises this area and its parameters,
    # so it must follow the markers — but "after the markers" is not enough: it
    # has to follow ``mark_ready``, because ``rdfconfig.servable`` reads
    # ``published_version`` and only ``mark_ready`` sets it. A refresh landing
    # between the two writes an area list that omits the very run that triggered
    # it, and nothing anywhere reports that.
    #
    # Inline rather than queued for exactly that reason: here the ordering is a
    # property of this function, and a queued refresh would make it a property of
    # when a worker happened to pick the message up.
    facts.phase("config")
    _refresh_config(publication)

    logger.info(
        "%s: published version %d — %d point(s), %d step(s), %d parameter(s), %d old version(s) pruned, in %.1f s",
        publication.area_key,
        publish_plan.version,
        grid.point_count,
        publish_plan.step_count,
        len(publish_plan.parameters),
        pruned,
        time.monotonic() - started,
    )

    return {
        "skipped": False,
        "version": publish_plan.version,
        "points": grid.point_count,
        "steps": publish_plan.step_count,
        "pruned": pruned,
    }


def _stored_generation(publication) -> int:
    """The generation the database holds now, whatever run it was raised against."""
    return FortiPublication.objects.values_list("generation", flat=True).get(pk=publication.pk)


def _prune_after_publish(publication) -> int:
    """Retention, without letting it fail a good publish.

    The markers are out and a reader is already loading the version. Failing
    here — a listing the bucket did not answer raises (georiva#1081) — would
    announce a failure over it and publish it all again. The next publish and
    the daily pass prune what this one left.
    """
    try:
        return prune(publication, keep=RUNS_KEPT)
    except Exception:
        logger.warning("%s: published, but its old versions were not pruned", publication.area_key, exc_info=True)
        return 0


def _record_written(publication, publish_plan, grid, facts: BuildFacts) -> None:
    """``PublicationWritten``, in the chain the publish was dispatched in, naming its attempt.

    The run's close when the receiver dispatched it, the publication's last
    chain when the sweep did; a fresh one only for a publish started by hand.
    """
    record(
        PublicationWritten,
        **_identity(publication, facts.attempt_pk),
        run=publish_plan.run,
        root=SINK_ROOT,
        reference_time=publish_plan.reference_time,
        revision=publish_plan.run.revision,
        version=publish_plan.version,
        point_count=grid.point_count,
        step_count=publish_plan.step_count,
        parameter_count=len(publish_plan.parameters),
        objects_written=facts["objects_written"],
        versions_pruned=facts["versions_pruned"],
    )


def record_failed(publication, error: str, attempt_id: int | None) -> None:
    """``PublicationFailed``, in the chain the publish was dispatched in (georiva#845).

    Called once the attempt is completed and the publication marked FAILED — by
    the task, or for a task that failed before its build started by the receiver
    of core's ``build_task_failed`` — so it names the attempt the build page
    shows. Never raises: the publish has already failed, and a failure to say so
    must not replace the reason it did.
    """
    try:
        _record_attempt_event(PublicationFailed, publication, error, attempt_id)
    except Exception:
        logger.exception("%s: could not record the failed publish", publication.area_key)


def record_blocked(publication, reason: str, attempt=None) -> None:
    """``PublicationBlocked``, in the chain of the run it would have published (georiva#847).

    Called on core's ``build_blocked``, the change into BLOCKED. ``attempt`` is
    the build that met the refusal, or None when the block was found before a
    claim.
    """
    with use_context(_chain_for_block(publication)):
        _record_attempt_event(PublicationBlocked, publication, reason, attempt.pk if attempt else None)


def accept_moved_grid(publication) -> bool:
    """Let go of the pinned grid for the one a publish found (#62); whether it did.

    Clears ``grid_id``, which unlocks the area, so the next publish pins
    whatever grid it reads; empties ``moved_grid``, which lifts the block it
    caused; and records :class:`GridAccepted` under whoever is acting. The
    generation is raised as for any change to the bytes of a run already
    published: the same run under a new grid has to outrank what the reader
    holds. Conditional on the grid still being the one pinned, so two operators
    accepting at once record one acceptance.
    """
    moved = publication.moved_grid
    if not moved or not publication.grid_id:
        return False
    with transaction.atomic(), ensure_context(actor=ACTOR, organisation_id=publication.organisation.pk):
        cleared = FortiPublication.objects.filter(pk=publication.pk, grid_id=publication.grid_id).update(
            grid_id="", moved_grid={}
        )
        if not cleared:
            return False
        record(
            GridAccepted,
            **_identity(publication, None),
            replaced_grid_id=publication.grid_id,
            replaced_point_count=publication.point_count,
            accepted_grid_id=moved["grid_id"],
            accepted_point_count=moved["point_count"],
        )
        publication.register_configuration_change()
    publication.grid_id = ""
    publication.moved_grid = {}
    return True


def _chain_for_block(publication) -> EventContext:
    """The chain in hand when it is one of the run's — a close's dispatch, a
    sweep's revival, the build either queued — else the run's latest close's,
    under whoever is acting: an operator's re-queue is a request of its own, but
    what it blocked is the run's story. With no closed run, the chain in hand or
    a new one in the publication's organisation.
    """
    current = current_context()
    run, closes = _run_closes(publication)
    if current is not None and (run is None or closes.filter(correlation_id=current.correlation_id).exists()):
        return current
    return _chain_of(publication, closes, actor=current.actor if current is not None else ACTOR)


def run_chain(publication, actor: str) -> EventContext:
    """The chain of the run a publish would publish, as ``actor`` and with no Caused-by.

    The run is the planner's: the collection's latest closed one, and the chain
    its latest close's. A publication with no closed run, or one closed before
    events were recorded, has no chain to continue and starts one in its own
    organisation — a chain is single-organisation.
    """
    _, closes = _run_closes(publication)
    return _chain_of(publication, closes, actor)


def _run_closes(publication):
    """The collection's latest closed run, and its closes (none without one)."""
    from georiva.ingestion.models import RunIngestion, RunIngestionClosed

    run = RunIngestion.latest_closed(publication.collection)
    return run, RunIngestionClosed.objects.filter(run=run) if run else RunIngestionClosed.objects.none()


def _chain_of(publication, closes, actor: str) -> EventContext:
    closed = closes.order_by("-occurred_at").first()
    if closed is None:
        return new_context(actor=actor, organisation_id=publication.organisation.pk)
    return EventContext(correlation_id=closed.correlation_id, actor=actor, organisation_id=closed.organisation_id)


def _record_attempt_event(event_type, publication, error: str, attempt_id: int | None) -> None:
    """One ``PublishAttemptEvent`` of ``event_type``; the chain's, or a new one in the publication's organisation."""
    with ensure_context(actor=ACTOR, organisation_id=publication.organisation.pk):
        record(event_type, **_identity(publication, attempt_id), error=error)


def _identity(publication, attempt_id: int | None) -> dict:
    """What every publish event names (``PublishEvent``)."""
    collection = publication.collection
    return {
        "publication": publication,
        "build_attempt_id": attempt_id,
        "publication_slug": publication.slug,
        "area_key": publication.area_key,
        "collection_slug": collection.slug,
        "catalog_slug": collection.catalog.slug,
    }


def _refresh_config(publication) -> None:
    """Reconcile the serving configs, without letting them fail a good publish.

    The bytes are on the bucket and ``latest/<area key>`` points at them: the
    publish succeeded whatever happens here, and marking it FAILED would send the
    sweep to redo work that is already done. A config that did not get written is
    a *serving* fault, and the five-minute reconciler is what it is for — so this
    is logged loudly and swallowed.

    It re-reads the publications rather than using the one in hand. The build
    discipline writes every transition with a queryset ``update()``, so this
    instance's ``published_version`` is stale by exactly the ``mark_ready`` that
    just ran — the transition the config is here to describe.
    """
    from . import config

    try:
        written = config.refresh()
    except Exception:
        logger.exception(
            "%s: published, but the serving config was not refreshed — the reconciler will retry",
            publication.area_key,
        )
    else:
        if written:
            logger.info("%s: refreshed %s", publication.area_key, ", ".join(written))


def _read(publication, publish_plan, facts: BuildFacts):
    """The grid, and one ``(time, point)`` cube per slot.

    Keyed by **slot**, not by variable slug, which is what lets everything below
    go on saying ``cubes["2t"]`` while the variable behind that slot is whatever
    the publication's mapping named.
    """
    item = latest_item_geometry(publication.collection, publish_plan.reference_time)
    if item is None:
        raise NothingToPublish(f"{publication.collection.slug} has no item for {publish_plan.reference_time}")

    # One reading session per publish (ADR 0046 §12), and every slot read in
    # the unit its parameter publishes: the bytes are in each Variable's source
    # unit, and Forti copies the unit label out of meta.json without
    # interpreting it, so the conversion happens here or nowhere (§20).
    with values.session() as session:
        reader = WindowReader(session, publication.bbox)
        grid = reader.resolve(publish_plan.geometry_asset)
        facts.count("points", grid.point_count)

        # Not pinned past the clip: a grid pinned there moves whenever the clip
        # does (#62). ``blocked_reason`` says the same before any claim.
        if not publication.grid_id:
            clip = moved_grid.past_the_clip(publication)
            if clip is not None:
                raise ConfigurationRefused(f"{publication.area_key}: {moved_grid.unpinnable(clip)}")

        if publication.grid_id and publication.grid_id != grid.identifier:
            moved_grid.record(publication, grid, publish_plan.geometry_asset, publish_plan.reference_time)
            raise GridMoved(
                f"{publication.area_key}: the point list changed — pinned {publication.grid_id} "
                f"({publication.point_count} points), now {grid.identifier} ({grid.point_count} points). "
                f"{moved_grid.cause(publication)} If the new grid is right, accept it on the "
                f"publication's page; otherwise put back what moved it."
            )

        def step_read(slot):
            _count_fetched(session, facts)
            facts.advance(label=slot)

        cubes = {
            slot: reader.read_series(assets, in_unit=params.BY_SLOT[slot].units, each=lambda slot=slot: step_read(slot))
            for slot, assets in publish_plan.assets.items()
        }
    return grid, cubes


def _count_fetched(session, facts: BuildFacts) -> None:
    """What the read has pulled from an upstream store so far (georiva#838): so
    an operator can tell a slow upstream from a large area. A read of COGs
    fetches nothing a session counts, and says nothing."""
    fetched = session.fetched
    if fetched.reads:
        facts.count(BYTES_FETCHED, fetched.bytes)
        facts.count("reads", fetched.reads)


def _derive(publish_plan, grid, cubes, facts: BuildFacts) -> list[Series]:
    """Every published series, in ``meta.json`` order.

    Windows are found once per length and shared by every parameter of that
    length, which is also what keeps a symbol and its precipitation describing
    the same span.
    """
    windows_by_hours = {}
    for parameter in publish_plan.parameters:
        if parameter.is_period and parameter.offset not in windows_by_hours:
            windows_by_hours[parameter.offset] = find_windows(publish_plan.times, parameter.offset)

    all_series = []
    for parameter in publish_plan.parameters:
        windows = windows_by_hours.get(parameter.offset, [])
        times = [window.end_time for window in windows] if parameter.is_period else publish_plan.times
        values = _values_for(parameter, publish_plan, grid, cubes, windows)
        all_series.append(Series(parameter=parameter, times=times, values=values))
        facts.advance(label=parameter.name)

    return all_series


def _values_for(parameter, publish_plan, grid, cubes, windows) -> np.ndarray:
    if parameter.source:
        if parameter.source in cubes:
            return cubes[parameter.source]
        # Mapped through other slots instead — wind as its u and v components —
        # and derived from them here, on the transposed cubes, like the rest.
        recipe, inputs = params.SOURCE_DERIVATIONS[parameter.source]
        return recipe(*(cubes[key] for key in inputs)).astype(np.float32)

    if parameter.derivation == "relative_humidity":
        return derivations.relative_humidity(cubes["2t"], cubes["2d"])

    if parameter.derivation == "precipitation_window":
        return derivations.accumulation_window(cubes["tp"], windows)

    if parameter.derivation == "temperature_max":
        return derivations.window_max(cubes["2t"], windows)

    if parameter.derivation == "temperature_min":
        return derivations.window_min(cubes["2t"], windows)

    if parameter.derivation == "weather_symbol":
        return weather_symbol(
            precipitation_mm=derivations.accumulation_window(cubes["tp"], windows),
            cloud_percent=derivations.window_mean(cubes["tcc"], windows),
            end_times=[window.end_time for window in windows],
            latitude=grid.latitude,
            longitude=grid.longitude,
            hours=parameter.offset,
        ).astype(np.float32)

    raise PublicationRefused(f"No derivation named {parameter.derivation!r} for {parameter.name}")


def prune(publication, keep: int = RUNS_KEPT) -> int:
    """Drop every version that does not belong to the newest ``keep`` runs.

    A run is ``version // GENERATIONS_PER_REVISION`` — reference time and
    revision, as D8 counted them — so the generations a remap adds ride free:
    four remaps of one run cannot evict the run before it, which is the one a
    bad run is rolled back to. A bad remap is rolled back to the previous
    generation of the same run, and that is kept too.

    Count-based rather than age-based, and the version ``latest/<area key>``
    names is never a candidate however old it is — an area whose feed has
    stopped still has a reader following its last good version.

    A superseded version is deleted **whole**, its own ``complete.json``
    included: that file is a completion marker, and a version directory that
    cannot lose it never goes away.

    Every path below is derived from :attr:`area_key`, and that is the whole of
    retention's tenancy safety now that the root is shared. Core refuses only
    ``delete_prefix("")``; it cannot refuse ``delete_prefix("latest")`` or
    ``("config")``, because which names under the root are areas is this
    plugin's grammar and not core's. What makes those unreachable from here is
    that an area key always contains a ``.`` and those names never do — so no
    publication can name one, whatever it is called.
    """
    sink = publication.sink()
    area_key = publication.area_key

    try:
        current = int(sink.read_bytes(publication.marker_path()).decode().strip())
    except Exception:
        logger.warning(
            "%s: cannot read %s — skipping retention rather than guessing which version a reader is following",
            area_key,
            publication.marker_path(),
        )
        return 0

    versions = [int(name) for name in sink.children(area_key) if name.isdigit()]
    runs_kept = sorted({version // GENERATIONS_PER_REVISION for version in versions}, reverse=True)[:keep]
    doomed = sorted(
        version for version in versions if version // GENERATIONS_PER_REVISION not in runs_kept and version != current
    )

    for version in doomed:
        sink.delete_prefix(publication.version_prefix(version), include_markers=True)
        logger.info("%s: pruned version %d", area_key, version)

    return len(doomed)
