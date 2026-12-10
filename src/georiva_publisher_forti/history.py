"""One publication's publish attempts and retention passes, made readable.

``FortiPublicationBuildLog`` has recorded every attempt since the plugin's first
publish and nothing has ever rendered a row of it. The publication itself holds
only the latest state — a failed build overwrites the previous error in place —
so an operator could tell that the last publish failed and could not tell a
first failure from a week of them, or see a run getting smaller until somebody
complained.

Nothing here records, reads remotely or decides anything about publishing. It is
a reading of rows that already exist, and it exists as a module rather than as
logic in the template for the reason the verification report does: the
distinctions below are the whole substance of the feature, and a distinction
drawn inside ``{% if %}`` is a distinction nobody tests.

**The zero rule.** Every figure on the log defaults to zero and is filled in as
the attempt proceeds, so ``0`` at the database means either "counted zero" or
"never got this far" — and in practice only ever the second. No publish this
plugin can complete writes zero objects, transposes zero points or publishes
zero steps: an area with no points is refused at the grid and a run with no
steps never reaches the plan. So a zero is omitted rather than printed, and
what a row shows is exactly how far the attempt got. The alternative reports an
attempt that died before it counted anything as a run that collapsed to nothing,
which is a different fault with a different cause.

**The two distinctions the columns leave implicit.** A retention pass shares
every column with a publish and fills one of them, so described in a publish's
terms it is a publish with no version, no steps and no points — which is what a
*failed* publish looks like. And a publish that found itself up to date returns
before it writes anything, recording a success holding three figures and no
objects; that is the ordinary outcome of the re-queue button on a current
publication, and reading it as a publish that wrote nothing would send somebody
looking for a fault that is not there.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone

from georiva.core.build_discipline import progress

from . import links

#: A ceiling, not an editorial decision. What bounds this page in normal
#: operation is retention: rows older than thirty days are deleted by the daily
#: pass, and thirty days of the busiest plausible cadence — four runs a day and
#: a retention pass — is under two hundred rows. So this sits above that, and
#: what it actually guards is the deployment where the daily task is *not*
#: running: rows then accumulate for as long as nobody notices, and the page an
#: operator would use to notice must not be the one that stops loading. When it
#: does bite, the page says how many rows it is not showing rather than ending
#: without explanation.
SHOWN_ROWS = 250

#: The badge a row gets, which is the state rather than the outcome column: two
#: of these are ``success``, and telling them apart is half of why this module
#: exists.
PUBLISHED = "published"
UNCHANGED = "unchanged"
PRUNED = "pruned"
FAILED = "failed"
#: Not an outcome yet: the row exists because the attempt has started (core
#: ADR 0055). Holding no figures and no finish time, it would otherwise read as
#: a failure that died at once or a publish with nothing to do.
RUNNING = "running"
#: Refused by the configuration (core ADR 0054): nothing broke, and retrying will
#: not help until somebody changes what the error names. Its own word, because
#: "failed" would send the reader to the logs and "nothing to do" would hide it.
BLOCKED = "blocked"
#: A failure nobody raised: the worker running the attempt died, and crash
#: recovery completed the row for it (core ADR 0055 §7). Told apart from
#: ``failed`` because what an operator does next differs — there is no error to
#: read, only a worker to look at.
WORKER_LOST = "worker_lost"
#: Nothing to publish yet (core ``BuildNoData``): not a failure — nobody has
#: anything to fix, and a run closing marks the publication stale. Said as the
#: "Now" line says the NO_DATA status.
NO_DATA = "no_data"

#: What each badge says out loud. "Nothing to do" rather than "unchanged"
#: because the row is an *attempt*, and what an operator wants to know is what
#: the attempt did — not what it found.
BADGE_LABELS = {
    PUBLISHED: "published",
    UNCHANGED: "nothing to do",
    PRUNED: "cleaned up",
    FAILED: "failed",
    RUNNING: "running",
    BLOCKED: "blocked",
    WORKER_LOST: "worker lost",
    NO_DATA: "waiting for data",
}

#: The colour each badge is emphasised in, in Wagtail's own utility classes and
#: beside its own ``w-status`` pill — which is how the listing
#: (:class:`~.wagtail_hooks.FortiPublicationIndexView`) already colours six words, and the
#: reason it does: a plugin has no business
#: adding admin CSS for what the admin already has. The word carries the state
#: and the colour only emphasises it, so a badge with no rule here renders in the
#: table's ordinary text rather than in somebody else's colour.
BADGE_CLASSES = {
    PUBLISHED: "w-text-positive-100",
    PRUNED: "w-text-positive-100",
    UNCHANGED: "w-text-text-meta",
    FAILED: "w-text-critical-200",
    RUNNING: "w-text-info-100",
    BLOCKED: "w-text-critical-200",
    WORKER_LOST: "w-text-critical-200",
}

#: What a failure says when the exception did not. ``build_attempt`` stores
#: ``str(exc)`` whatever it is, and ``str()`` of a bare ``ValueError()`` is the
#: empty string — so without this a failed attempt that established no figures
#: renders as an empty row, which is the one row on the page that must never be
#: silent.
NO_MESSAGE = "Failed without a message. Ask your administrator to check the logs."

#: What a worker-lost attempt says in place of an error it never raised.
WORKER_LOST_MESSAGE = (
    "The worker running this stopped before it finished — it was restarted or killed. The next sweep tries again."
)

#: What a row's error is called where it is not what broke.
ERROR_LABELS = {BLOCKED: "Why it is blocked", NO_DATA: "Why it is waiting"}

PUBLISH_LABEL = "Publish"
RETENTION_LABEL = "Clean-up"

#: Every figure a row can carry, in the order a publish establishes them, under
#: the names the plan and the bucket use rather than the column names. One
#: sequence for both kinds: a retention pass reaches only the last of them, and
#: a publish that pruned reaches it too, so splitting the list per kind would
#: put one figure in two places.
FIGURES = (
    ("version", "version"),
    ("step_count", "steps"),
    ("point_count", "points"),
    ("parameter_count", "parameters"),
    ("objects_written", "objects written"),
    ("versions_pruned", "old versions removed"),
)


@dataclass(frozen=True)
class Figure:
    """One number an attempt established, under the name an operator knows it by."""

    label: str
    value: int

    @property
    def text(self) -> str:
        """The figure as the page prints it, unlocalised for the reason
        :attr:`~.verification.Residency.figure` gives: a version is an
        identifier that happens to be spelled in digits. The counts beside it
        are too small for a separator to ever appear, so one rule covers every
        figure rather than two covering one each."""
        return str(self.value)


@dataclass(frozen=True)
class Entry:
    """One publish attempt, or one retention pass."""

    kind_label: str
    badge: str
    started_at: datetime
    duration: str
    figures: tuple[Figure, ...]
    error: str = ""
    #: The attempt's own page (:func:`~.wagtail_hooks.build_page`).
    url: str = ""

    @property
    def badge_label(self) -> str:
        return BADGE_LABELS.get(self.badge, self.badge)

    @property
    def badge_class(self) -> str:
        return BADGE_CLASSES.get(self.badge, "")

    @property
    def error_label(self) -> str:
        """What the error is called: a blocked attempt's is why, not what broke."""
        return ERROR_LABELS.get(self.badge, "Error")


@dataclass(frozen=True)
class History:
    """What one publication has done, and how much of it is being shown."""

    entries: tuple[Entry, ...] = ()
    #: Rows the publication has, not rows shown — the difference is the whole
    #: point of saying it.
    total: int = 0

    @property
    def truncated(self) -> bool:
        return self.total > len(self.entries)


#: What a phase's status says, and the colour it is emphasised in — the same
#: utility classes the badges use, for the same reason.
#: Core's phase statuses (``build_discipline.progress``); a phase not reached
#: is in the table's muted text.
PHASE_LABELS = {
    progress.PENDING: "not reached",
    progress.RUNNING: "running",
    progress.DONE: "done",
    progress.FAILED: "failed",
    progress.BLOCKED: "blocked",
}
PHASE_CLASSES = {
    progress.PENDING: "w-text-text-meta",
    progress.RUNNING: "w-text-info-100",
    progress.DONE: "w-text-positive-100",
    progress.FAILED: "w-text-critical-200",
    progress.BLOCKED: "w-text-warning-100",
}


@dataclass(frozen=True)
class Phase:
    """One phase of a publish (``publisher.PHASES``), as the build page shows it."""

    name: str
    status: str
    #: How long it took, how long it has been going, or nothing if not reached.
    duration: str
    #: How far it counted: ``position / total``, the bare position with no
    #: total, or nothing if it counted nothing.
    counter: str
    #: What it reached last — a slot, a parameter.
    label: str

    @property
    def status_label(self) -> str:
        return PHASE_LABELS.get(self.status, self.status)

    @property
    def status_class(self) -> str:
        return PHASE_CLASSES.get(self.status, "")

    def as_json(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "status_label": self.status_label,
            "status_class": self.status_class,
            "duration": self.duration,
            "counter": self.counter,
            "label": self.label,
        }


@dataclass(frozen=True)
class Line:
    """One warning or error the attempt logged while it ran (core ADR 0055 §5)."""

    at: datetime | None
    level: str
    logger: str
    message: str


@dataclass(frozen=True)
class Build:
    """One attempt as its own page shows it: the history's line, and what only
    the page has room for.

    Plain values throughout, so the same object can be rendered or sent as JSON
    to a page watching the attempt (#843).
    """

    entry: Entry
    finished_at: datetime | None
    #: The chain the attempt ran in, if it ran in one (core ADR 0055 §6).
    correlation_id: str = ""
    timeline_url: str = ""
    #: Warnings and errors logged in the attempt's context, oldest first.
    lines: tuple[Line, ...] = ()
    #: How many more were logged past the cap and not kept, said in words;
    #: empty when none were.
    dropped_note: str = ""
    #: A failure's full traceback; empty otherwise.
    traceback: str = ""
    #: How far it got, in the phases the publisher names (#843).
    phases: tuple[Phase, ...] = ()
    #: Where a page watching the attempt polls it; only while it runs.
    progress_url: str = ""
    #: The phase a worker-lost attempt was in when its worker died; empty for
    #: any other attempt, whose phases already say where it ended.
    stopped_in: str = ""

    @property
    def is_running(self) -> bool:
        return self.entry.badge == RUNNING

    def as_json(self) -> dict:
        """What a page watching the attempt needs to redraw itself."""
        return {
            "running": self.is_running,
            "badge": self.entry.badge,
            "badge_label": self.entry.badge_label,
            "badge_class": self.entry.badge_class,
            "duration": self.entry.duration,
            "phases": [phase.as_json() for phase in self.phases],
        }


def build(row) -> Build:
    """One attempt, for its page."""
    correlation = row.correlation_id
    line = entry(row)
    return Build(
        entry=line,
        finished_at=row.finished_at,
        correlation_id=str(correlation) if correlation else "",
        timeline_url=reverse("events_timeline", args=[correlation]) if correlation else "",
        lines=tuple(_line(saved) for saved in row.log_lines),
        dropped_note=_dropped_note(row.log_lines_dropped),
        traceback=row.traceback,
        phases=tuple(_phase(phase) for phase in row.phases or ()),
        progress_url=links.progress_url(row) if line.badge == RUNNING else "",
        stopped_in=_stopped_in(row) if line.badge == WORKER_LOST else "",
    )


def _stopped_in(row) -> str:
    """The phase recovery failed when it completed the row: the one it was in."""
    return next((phase.get("name", "") for phase in row.phases or () if phase.get("status") == progress.FAILED), "")


#: The count of the bytes a phase fetched from an upstream (georiva#838).
BYTES_FETCHED = "bytes fetched"

#: Counts that are a number of bytes, read as a size: "1.2 MB fetched".
SIZE_COUNTS = {BYTES_FETCHED: "fetched"}


def _count(name: str, value: int) -> str:
    if name in SIZE_COUNTS:
        return f"{filesizeformat(value)} {SIZE_COUNTS[name]}"
    return f"{value:,} {name}"


def _phase(saved: dict) -> Phase:
    """One phase as the row holds it (core ``build_discipline.progress``), made readable."""
    status = saved.get("status", "")
    if saved.get("duration") is not None:
        took = _duration(timedelta(seconds=saved["duration"]))
    elif status == progress.RUNNING and saved.get("started_at"):
        took = _so_far(datetime.fromisoformat(saved["started_at"]))
    else:
        took = ""

    position, total = saved.get("position") or 0, saved.get("total")
    if total is not None:
        counter = f"{position} / {total}"
    else:
        counter = str(position) if position else ""
    counts = [_count(name, value) for name, value in (saved.get("counts") or {}).items()]
    counter = " · ".join(part for part in (counter, *counts) if part)

    return Phase(
        name=saved.get("name", ""),
        status=status,
        duration=took,
        counter=counter if status != progress.PENDING else "",
        label=saved.get("label", ""),
    )


def _line(line: dict) -> Line:
    at = line.get("at")
    return Line(
        at=datetime.fromisoformat(at) if at else None,
        level=line.get("level", ""),
        logger=line.get("logger", ""),
        message=line.get("message", ""),
    )


def _dropped_note(dropped: int) -> str:
    if not dropped:
        return ""
    if dropped == 1:
        return "1 more line was logged and not kept."
    return f"{dropped} more lines were logged and not kept."


def report(publication) -> History:
    """One publication's history, most recent first.

    Most recent first because the question the page is opened with is "what
    happened just now", and everything else is read downwards from there.

    Two queries: the rows shown, and a count of the rest. The count is separate
    rather than ``len()`` of an unsliced queryset, because "how much am I not
    seeing" must not cost the fetching of what is not being seen.
    """
    rows = publication.build_logs.all()[:SHOWN_ROWS]
    entries = tuple(entry(row) for row in rows)
    total = publication.build_logs.count() if len(entries) == SHOWN_ROWS else len(entries)
    return History(entries=entries, total=total)


def entry(row) -> Entry:
    """One row made readable — the history's line, and the head of its build page."""
    is_retention = row.kind == row.Kind.GC
    return Entry(
        kind_label=RETENTION_LABEL if is_retention else PUBLISH_LABEL,
        badge=_badge(row, is_retention),
        started_at=row.started_at,
        duration=_took(row),
        figures=_figures(row),
        error=_error(row),
        url=links.build_url(row),
    )


def _took(row) -> str:
    """How long it took, or — while it runs — how long it has been going."""
    if row.duration is None:
        return _so_far(row.started_at)
    return _duration(row.duration)


def _so_far(started_at: datetime) -> str:
    """How long something still going has been going."""
    return f"{_duration(timezone.now() - started_at)} so far"


def _error(row) -> str:
    """What a failed row says, which is never nothing. See :data:`NO_MESSAGE`."""
    if row.outcome != row.Outcome.FAILURE:
        return row.error
    if row.worker_lost:
        return WORKER_LOST_MESSAGE
    return row.error or NO_MESSAGE


def _badge(row, is_retention: bool) -> str:
    """Eight states out of three columns, decided here and not in the template.

    ``running`` is read first: a row that has started and not finished holds no
    figures, and every later test would mistake it for an outcome. ``worker
    lost`` is a failure core's crash recovery wrote, read before ``failed``.

    A retention pass that pruned nothing is never recorded —
    ``prune_forti_publications`` writes a success row only when something went —
    so every successful pass has a figure, and ``pruned`` needs no counterpart
    to ``unchanged``.

    ``unchanged`` is **inferred**, and the invariant it rests on is one line of
    somebody else's function: ``publisher.publish`` sets
    ``facts["objects_written"]`` only after ``stage_version`` has returned, and
    returns before that whenever the fingerprint has not moved. So a success
    holding no objects is a publish that found itself up to date, and there is
    no other path to one. A future success path that wrote nothing would read as
    "nothing to do" here without saying so anywhere — which is why the coupling
    is named rather than left to be rediscovered. Recording the skip explicitly
    would settle it, and is a change to what is recorded rather than to what is
    rendered.
    """
    if row.outcome == row.Outcome.RUNNING:
        return RUNNING
    if row.outcome == row.Outcome.BLOCKED:
        return BLOCKED
    if row.outcome == row.Outcome.NO_DATA:
        return NO_DATA
    if row.worker_lost:
        return WORKER_LOST
    if row.outcome == row.Outcome.FAILURE:
        return FAILED
    if is_retention:
        return PRUNED
    return PUBLISHED if row.objects_written else UNCHANGED


def _figures(row) -> tuple[Figure, ...]:
    """The figures this attempt actually established. See the zero rule above."""
    return tuple(
        Figure(label=label, value=getattr(row, field))
        for field, label in FIGURES
        if getattr(row, field)  # 0 and None alike mean "never got this far".
    )


def _duration(elapsed: timedelta) -> str:
    """How long it took, rounded to what a trend is visible in.

    Read down a column rather than individually — a run that has grown from
    forty seconds to four minutes is the thing worth seeing — so the figure is
    coarse on purpose. Microseconds would hide that inside their own noise.
    """
    seconds = int(elapsed.total_seconds())
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"
