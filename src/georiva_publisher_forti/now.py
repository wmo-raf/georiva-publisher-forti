"""What a publication is doing right now, in one line, and what it is serving.

The inspect page's answer to "why is nothing publishing?" (forti#55). Built from
the row's status and claim — the same facts core's build discipline acts on —
so the line cannot say "running" about a claim the sweep would call abandoned,
or offer Republish where the re-queue would refuse.

Decided here, read by ``panels/now.html``: the module returns words, the
template prints them, as :mod:`~.readiness` and :mod:`~.history` do.

:attr:`Now.build_url` opens the running attempt's build page while a publish
runs (forti#56); a queued publish has no attempt row yet, so no link.
"""

from dataclasses import dataclass
from datetime import datetime

from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from . import links
from .prose import stamp

DISABLED = "disabled"
BLOCKED = "blocked"
RUNNING = "running"
QUEUED = "queued"
ABANDONED = "abandoned"
FAILED = "failed"
NO_DATA = "no_data"
WAITING = "waiting"
READY = "ready"

LABELS = {
    DISABLED: "disabled",
    BLOCKED: "blocked",
    RUNNING: "publishing",
    QUEUED: "queued",
    ABANDONED: "stalled",
    FAILED: "failed",
    NO_DATA: "waiting for data",
    WAITING: "waiting",
    READY: "up to date",
}

#: Wagtail's own utility classes, beside its ``w-status`` pill — as
#: :mod:`~.readiness` colours its states.
CLASSES = {
    BLOCKED: "w-text-critical-200",
    FAILED: "w-text-critical-200",
    ABANDONED: "w-text-warning-100",
    RUNNING: "w-text-positive-100",
    READY: "w-text-positive-100",
}

NOTHING_PUBLISHED = "Nothing published yet — the Forti services start after the first publish."

#: Which page fixes each blocking finding of :mod:`~.readiness`.
_VARIABLES = "variables"
_COLLECTION = "collection"
_CATALOG = "catalog"
_FIXED_ON = {
    "slots": _VARIABLES,
    "units": _VARIABLES,
    "forecast": _COLLECTION,
    "visibility": _COLLECTION,
    "active": _COLLECTION,
}


@dataclass(frozen=True)
class Fix:
    label: str
    url: str


@dataclass(frozen=True)
class Now:
    state: str
    sentence: str
    #: What the published version is, or that nothing is.
    serving: str
    #: When the current state began, where that is known.
    since: datetime | None = None
    #: The claim the row is held under while building: ``celery-<task id>``
    #: once a worker has started it, ``<who>-<uuid>`` while queued.
    claim: str = ""
    #: The running attempt's build-log row, while a publish runs.
    attempt: object = None
    retry_after: datetime | None = None
    #: Where to change what blocks it, while blocked.
    fix: Fix | None = None
    #: Whether Republish could start a publish: not blocked, nobody building.
    can_republish: bool = False

    @property
    def build_url(self) -> str:
        """The running attempt's build page, or nothing when none runs."""
        return links.build_url(self.attempt) if self.attempt else ""

    @property
    def label(self) -> str:
        return LABELS.get(self.state, self.state)

    @property
    def state_class(self) -> str:
        return CLASSES.get(self.state, "")


def report(publication) -> Now:
    """The line for one publication, from its row and its latest attempts."""
    serving = _serving(publication)
    status = publication.Status

    if not publication.is_enabled:
        return Now(DISABLED, "Disabled — this forecast is not published.", serving)

    if publication.status == status.BLOCKED:
        return Now(
            BLOCKED,
            f"Blocked: {publication.blocked_because or publication.blocked_reason() or ''}".strip(),
            serving,
            fix=_fix(publication),
        )

    if publication.status == status.BUILDING:
        return _building(publication, serving)

    can_republish = publication.blocked_reason() is None
    if publication.status == status.FAILED:
        last = _last_attempt(publication)
        failed_at = (last.finished_at if last else None) or publication.modified
        error = publication.error or (last.error if last else "") or "no message"
        retry = (
            f"next retry at {_when(publication.retry_after)}"
            if publication.retry_after and publication.retry_after > timezone.now()
            else "next retry within a few minutes"
        )
        return Now(
            FAILED,
            f"Last attempt failed at {_when(failed_at)}: {error} — {retry}.",
            serving,
            since=failed_at,
            retry_after=publication.retry_after,
            can_republish=can_republish,
        )

    if publication.status == status.NO_DATA:
        last = _last_attempt(publication)
        why = last.error if last and last.error else "no forecast run has data for every variable yet."
        return Now(
            NO_DATA,
            f"Waiting for data: {why} Published again when the next run closes.",
            serving,
            can_republish=can_republish,
        )

    if publication.status == status.READY:
        return Now(
            READY,
            f"Up to date — last published {_when(publication.built_at)}.",
            serving,
            since=publication.built_at,
            can_republish=can_republish,
        )

    # PENDING or STALE: the next sweep claims it.
    return Now(
        WAITING,
        "Waiting to be published — the next publish starts within a few minutes.",
        serving,
        can_republish=can_republish,
    )


def _building(publication, serving: str) -> Now:
    """Queued, running, or held under a claim nobody answers for."""
    claim = publication.locked_by
    if not publication.lock_is_live:
        return Now(
            ABANDONED,
            f"The publish claimed at {_when(publication.locked_at)} stopped answering. "
            f"It is tried again within a few minutes, or Republish now.",
            serving,
            since=publication.locked_at,
            claim=claim,
            can_republish=publication.blocked_reason() is None,
        )
    if publication.is_started_claim(claim):
        attempt = publication.running_attempt()
        since = attempt.started_at if attempt else publication.locked_at
        return Now(RUNNING, f"Publishing since {_when(since)}.", serving, since=since, claim=claim, attempt=attempt)
    return Now(
        QUEUED,
        f"Queued since {_when(publication.locked_at)}, waiting for a worker.",
        serving,
        since=publication.locked_at,
        claim=claim,
    )


def _serving(publication) -> str:
    """What the database says was last published — not a read of the serving
    plane, which this page does not make; the listing's Resident column does."""
    if publication.published_version is None:
        return NOTHING_PUBLISHED
    run = f" of the {stamp(publication.published_reference_time)} run" if publication.published_reference_time else ""
    return f"Published version {publication.published_version}{run}."


def _last_attempt(publication):
    log = publication.build_logs.model
    return publication.build_logs.filter(kind=log.Kind.BUILD).exclude(outcome=log.Outcome.RUNNING).first()


def _fix(publication) -> Fix | None:
    """The page that changes what blocks it, from the first blocking finding.

    A catalog and a collection have no edit form: each is changed one settings
    tab at a time (GeoRiva ADR 0059), so the fix is the tab holding the setting.
    Whether a collection is a forecast is fixed when it is created, so that one
    leads to the Collection page, where it is read.
    """
    from georiva.core.views.catalog_settings import catalog_settings
    from georiva.core.views.collection_settings import collection_settings

    from . import planner, readiness

    blockers = readiness.blockers(publication)
    if not blockers:
        return None
    key = blockers[0].key
    where = _FIXED_ON.get(key, _VARIABLES)
    collection = publication.collection
    if key == "active" and collection.is_active and planner.switched_off(collection):
        where = _CATALOG
    if where == _VARIABLES:
        return Fix("Edit variables", reverse("forti_publication_mapping", args=[publication.pk]))
    if where == _CATALOG:
        return Fix("Catalog settings", catalog_settings.tab_url(collection.catalog, "describe"))
    if key == "forecast":
        return Fix("Open collection", reverse("collection_items_list", args=[collection.pk]))
    return Fix("Collection settings", collection_settings.tab_url(collection, "publishing"))


def _when(moment) -> str:
    if moment is None:
        return "an unknown time"
    return date_format(timezone.localtime(moment), "j M Y H:i")
