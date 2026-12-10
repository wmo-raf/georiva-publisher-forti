"""Whether this publication would publish, asked before anybody publishes it.

Everything below was already decided somewhere — by
:func:`~.planner.plan`, at the moment of the first publish, into a build log
nothing renders. An operator who had configured a publication correctly and one
who had configured it a day early read the same page, and both of them found out
by waiting.

What this module adds is not a new rule. It is the reading of rules that already
exist, made before the fact rather than after it, and organised around the one
distinction an operator actually needs:

**"Not ready yet" is not "will never work".** A collection configured the
afternoon before its first ingestion has nothing wrong with it — a run closing
is what fixes it, and the operator's correct action is to wait. A publication
with a blank slot is the opposite: no amount of waiting fixes it, and every hour
spent waiting is an hour the model is not served. Those two states are one word
apart on the page and are opposite instructions, which is why they are separate
constants here and why the tests are organised around them rather than around
the findings.

**A module returning data, not logic in a template.** The same arrangement
:mod:`~.verification` and :mod:`~.history` already use, for the same reason: a
distinction drawn inside ``{% if %}`` is a distinction nobody tests, and the
distinctions *are* the feature.

## What it asks, and why one more than the ticket named

Six findings. Five are the ones an operator meets in order — whether the
collection is a forecast, how many closed runs it has and when the latest was,
whether every slot resolves, whether the units convert, and how many steps the
latest run would actually publish.

The sixth is the collection's **visibility**, and it is here because
:func:`~.planner._refuse_unpublishable_collection` refuses a collection that is
not public. A readiness page that omitted it would report "ready" about a
publication the very next build refuses — which is precisely the fault this
module exists to repair, recreated one refusal further down.

## One finding can silence another

The step count is the only finding that describes a publish rather than a fact,
and it says nothing at all while anything above it is blocked. ``plan`` refuses
at the collection, the mapping or the units *before* it reaches the step
intersection, so a count rendered beside such a row would promise a publish that
is not going to happen — and a green row beside a red one reads as the part that
is fine.

## Where the rules come from

Every rule here is the planner's, reached through the planner:
:func:`~.planner.readable_without_credentials`, :func:`~.planner.readable_assets`,
:func:`~.planner.shared_times`, :func:`~.planner.spans_a_period`, and
:data:`~.models.NOT_A_FORECAST` and :data:`~.planner.NOT_PUBLIC` for the two
sentences a refusal and a finding have to say identically. What is written here
is the *prose a form needs* — "this resolves itself", "fill the blank rows in
below" — which an exception raised into a build log has no use for. Rules
shared, wording per audience: the reverse arrangement is the one where the form
promises a number the build disagrees with.

## What it does not ask

It reads the database and nothing else: no bucket, no status document, no
raster. Whether the bytes are *right* is not a readiness question and no
machine here can answer it — dew point in the air-temperature slot passes every
finding below. :data:`~.forms.CHECKS_NOT_MADE` says so on the same page, and
this module does not say it a second time in different words.
"""

from dataclasses import dataclass

from georiva.core.build_discipline import hooks
from georiva.ingestion.models import RunIngestion

from . import moved_grid, planner, units
from . import parameters as params
from .models import NOT_A_FORECAST, FortiPublication
from .prose import listed, stamp
from .reader import ZERO
from .windows import publishable

#: Nothing is in the way of this one.
READY = "ready"

#: Nothing is in the way, and the answer will get better on its own. Only the
#: step count reaches this: a run still ingesting publishes fewer steps now than
#: it will when its stragglers land, and that is a fact worth a number rather
#: than a state worth waiting for.
PARTIAL = "partial"

#: In the way now, gone by itself later. The operator's correct action is to
#: wait, and a surface that told them to change something would be wrong.
WAITING = "waiting"

#: In the way, and only somebody changing something moves it. The operator's
#: correct action is to act, and a surface that told them to wait would cost
#: them the wait.
BLOCKED = "blocked"

#: Not answerable until one of the findings above it is. Distinct from
#: :data:`BLOCKED` on purpose: the step count of a publication with a blank slot
#: is not a second fault, it is the same fault seen from downstream, and two
#: red rows for one cause reads as two things to fix.
UNANSWERABLE = "unanswerable"

#: Worst first. :attr:`Readiness.state` is the first of these any finding holds,
#: which is what makes the page's one-word verdict the same word as its worst
#: row rather than a separate judgment that could disagree with it.
SEVERITY = (BLOCKED, WAITING, UNANSWERABLE, PARTIAL, READY)

#: What each state says out loud. Deliberately not the constant: "not ready yet"
#: and "needs a change" are the two sentences an operator acts on, and the
#: vocabulary above is for the code that compares them.
STATE_LABELS = {
    READY: "ready",
    PARTIAL: "still arriving",
    WAITING: "not ready yet",
    BLOCKED: "needs a change",
    UNANSWERABLE: "cannot say yet",
}

#: The colour each state is emphasised in, in Wagtail's own utility classes and
#: beside its own ``w-status`` pill — the answer :mod:`~.history` and
#: :class:`~.wagtail_hooks.FortiPublicationIndexView` already reached, and for its reason:
#: a plugin has no business shipping admin CSS for what the admin already has.
#: The word carries the state and the colour only finds it, so a state with no
#: rule here renders in the table's ordinary text rather than in another's colour.
STATE_CLASSES = {
    READY: "w-text-positive-100",
    # Warning rather than positive, which is how :mod:`~.verification` already
    # colours a state that is neither good nor bad: "still ingesting" publishes,
    # and an operator who reads it as "ready" has been told the run is finished.
    PARTIAL: "w-text-warning-100",
    WAITING: "w-text-grey-400",
    BLOCKED: "w-text-critical-200",
    UNANSWERABLE: "w-text-grey-400",
}

#: The one sentence at the top, per state. The verdict is the worst finding's
#: state and says what to *do* about it, because "not ready yet" and "needs a
#: change" are read as the same bad news by somebody who has not yet found the
#: row that differs.
VERDICTS = {
    READY: "The latest forecast run is ready to publish.",
    PARTIAL: "Ready to publish. The latest run is still arriving, so more steps will follow.",
    WAITING: "Nothing needs changing. Waiting for the next forecast run to arrive.",
    BLOCKED: "Something below needs a change before this can publish. Waiting will not fix it.",
    UNANSWERABLE: "Cannot say yet — see the rows above.",
}


#: The questions, in the order an operator meets them: the key a caller names
#: a finding by, and the words the page heads its row with. One table rather than
#: a pair of arguments at each construction, so that the key a test asks for and
#: the subject a reader sees cannot come apart.
SUBJECTS = {
    "forecast": "Is a forecast collection",
    "active": "Collection is switched on",
    "visibility": "Collection is public",
    "runs": "Forecast runs received",
    "slots": "Variables set",
    "units": "Units convert",
    "grid": "Grid points unchanged",
    "steps": "Steps ready to publish",
}


class _Stated:
    """The two words a state is rendered as, for whatever holds one.

    On a mixin rather than written on both dataclasses below, which is the
    duplication it replaces: a finding's state and the section's state are the
    same vocabulary, and a rule added to one and not the other would colour a row
    differently from the summary that is derived from it.
    """

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)

    @property
    def state_class(self) -> str:
        return STATE_CLASSES.get(self.state, "")


@dataclass(frozen=True)
class Finding(_Stated):
    """One question about this publication, answered."""

    key: str
    state: str
    #: The answer in as few words as it takes — a count, a date, "agree". Read
    #: down the column; :attr:`detail` is read when one of them is surprising.
    answer: str
    detail: str = ""

    @property
    def subject(self) -> str:
        return SUBJECTS[self.key]


@dataclass(frozen=True)
class Readiness(_Stated):
    """Every finding, and the one word they add up to."""

    findings: tuple[Finding, ...] = ()

    @property
    def state(self) -> str:
        """The worst state any finding holds, which is the whole verdict.

        Derived rather than stored so that the summary and the rows cannot
        disagree: a page saying "ready" over a blocked row is worse than one
        saying nothing at all.
        """
        states = {finding.state for finding in self.findings}
        return next((state for state in SEVERITY if state in states), READY)

    @property
    def verdict(self) -> str:
        return VERDICTS.get(self.state, "")


def report(publication) -> Readiness:
    """What a publish of this publication would meet, in the order it meets it.

    Every figure is read from the database. The publication must have a
    collection — the inspect page that renders this only exists for a saved
    publication, which always has one.
    """
    collection = publication.collection
    run = RunIngestion.latest_closed(collection)
    mapped = publication.mapped_variables()
    above = _above(publication, run, mapped)
    return Readiness(findings=(*above, _steps(collection, run, mapped, refused=_any_blocked(above))))


def blockers(publication) -> tuple[Finding, ...]:
    """The findings only somebody changing something moves — the ones that block.

    What :func:`blocked_reason` is read from, so the
    publication's status and the Readiness section cannot disagree about
    whether it is blocked. Without the step count, which is never
    :data:`BLOCKED` and is the one finding that reads assets.
    """
    run = RunIngestion.latest_closed(publication.collection)
    above = _above(publication, run, publication.mapped_variables())
    return tuple(finding for finding in above if finding.state == BLOCKED)


@hooks.blocked_reason_for(FortiPublication)
def blocked_reason(publication) -> str | None:
    """Why this cannot publish until somebody changes something, or None.

    Registered with core, which asks it — as ``publication.blocked_reason()`` —
    before every claim and on every sweep while the publication is BLOCKED (ADR
    0054). Read from :func:`blockers`, the findings the inspect page renders, so
    the status and the Readiness section say the same thing: a blank slot,
    units that cannot convert, a collection that is not a forecast, not public
    or switched off. Waiting for a run is not a reason — it resolves itself.
    """
    details = [finding.detail for finding in blockers(publication)]
    return " ".join(details) or None


def _above(publication, run, mapped) -> tuple[Finding, ...]:
    """Every finding above the step count, in the order the page shows them."""
    collection = publication.collection
    blank, foreign = _unresolved_slots(collection, publication, mapped)
    gaps = publication.unresolved_alternatives(mapped)
    return (
        _forecast(collection),
        _active(collection),
        _visibility(collection),
        _runs(collection, run),
        _slots(collection, mapped, blank, foreign, gaps),
        _units(mapped),
        _grid(publication, run),
    )


def _grid(publication, run) -> Finding:
    """Whether the run a publish would read gives the grid pinned at the first one.

    Only a publish knows the grid — it is cut from the raster — so this reads
    what the last refusal recorded (:mod:`~.moved_grid`), not the raster. It
    blocks while that refusal still stands, and is what keeps a publication
    BLOCKED by a moved grid rather than retried every pass (#62).
    """
    if not publication.grid_id:
        clip = moved_grid.past_the_clip(publication)
        if clip is not None:
            return Finding(
                key="grid", state=BLOCKED, answer="area past the boundary", detail=moved_grid.unpinnable(clip)
            )
        return Finding(key="grid", state=READY, answer="fixed at the first publish")
    if not moved_grid.still_moved(publication, run):
        return Finding(key="grid", state=READY, answer=f"{publication.point_count:,} points")
    return Finding(
        key="grid",
        state=BLOCKED,
        answer="moved",
        detail=(
            f"{moved_grid.summary(publication)} {moved_grid.cause(publication)} "
            "Accept the new grid on this page if it is right; otherwise put back what moved it."
        ),
    )


def _any_blocked(findings) -> bool:
    """Whether a publish would be refused before it counted a single step.

    Every :data:`BLOCKED` finding above the step count is one ``planner.plan``
    raises on *before* it reaches the intersection — the collection, the
    mapping, the units — so a step count rendered beside one would be a promise
    about a publish that is not going to happen. Asked of the findings rather
    than by re-testing their conditions, which is what keeps the two from
    disagreeing when a finding is added.
    """
    return any(finding.state == BLOCKED for finding in findings)


def _forecast(collection) -> Finding:
    """Whether the collection is a forecast at all.

    The chooser offers forecast collections and
    :meth:`~.models.FortiPublication.clean` refuses the rest, so a publication
    arrives here only when the collection was changed *under* it — a tick-box on
    a page in another part of the admin. Nothing downstream says so: the planner
    refuses at the run, which reads as a run that has not closed, and an
    operator would go looking at their ingestion.

    The sentence is the model's own, for the reason the form's unit refusal is
    the model's: there is one explanation of this rule, and a second would be
    free to drift from it.
    """
    if collection.is_forecast:
        return Finding(key="forecast", state=READY, answer="yes")
    return Finding(
        key="forecast",
        state=BLOCKED,
        answer="no",
        detail=NOT_A_FORECAST,
    )


def _active(collection) -> Finding:
    """Whether the collection and its catalog are switched on.

    The planner refuses either switched off (:func:`~.planner.switched_off`),
    and nothing else on this page would say why.
    """
    what = planner.switched_off(collection)
    if what is None:
        return Finding(key="active", state=READY, answer="yes")
    return Finding(
        key="active",
        state=BLOCKED,
        answer="no",
        detail=planner.SWITCHED_OFF.format(slug=collection.slug, what=what),
    )


def _visibility(collection) -> Finding:
    """Whether a reader presenting no credential may read this collection.

    The sixth finding, and the one the ticket did not name. It is here because
    the planner refuses a collection that is not public, and a readiness page
    that reported "ready" over that refusal would have recreated the fault this
    module exists to repair — a publish refused into a build log nothing
    renders — one refusal further down.

    It is not the *publication's* visibility, which is inherited from this and
    may only be narrower. What decides the refusal is the collection's, so that
    is what this row reads.
    """
    if planner.readable_without_credentials(collection):
        return Finding(key="visibility", state=READY, answer="public")
    return Finding(
        key="visibility",
        state=BLOCKED,
        answer=collection.visibility,
        detail=planner.NOT_PUBLIC.format(slug=collection.slug, visibility=collection.visibility),
    )


def _runs(collection, run) -> Finding:
    """How many closed runs there are, and when the latest was.

    Closed rather than all, because a closed run is what
    :func:`~.planner.plan` reaches for: an open run is still ingesting and has
    no complete forecast to transpose. A collection with open runs and no closed
    one is therefore *waiting*, and saying "1 run" about it would be a true
    sentence answering a question nobody asked.
    """
    closed = RunIngestion.objects.filter(collection=collection, status=RunIngestion.Status.CLOSED).count()
    if run is None:
        return Finding(
            key="runs",
            state=WAITING,
            answer="none yet",
            detail=f"No complete forecast run of {collection.slug} has arrived yet. This resolves itself.",
        )
    return Finding(
        key="runs",
        state=READY,
        answer=f"{closed}, latest {stamp(run.reference_time)}",
        detail="",
    )


def _unresolved_slots(collection, publication, mapped: dict) -> tuple[list, list]:
    """The slots that do not resolve, in the two ways one can fail to.

    Worked out once and read twice — by the finding that reports it and by the
    step count, which cannot be counted without it — rather than by two
    comprehensions that would have to be kept saying the same thing.

    **Blank** is asked of the publication, which already answers it. **Foreign**
    is the planner's other refusal: a variable of another collection has no
    asset at any timestep of this one's runs.
    """
    blank = publication.unmapped_slots(mapped)
    foreign = [
        f"{key} ← {variable.slug}"
        for key, variable in mapped.items()
        if variable is not None and variable.collection_id != collection.pk
    ]
    return blank, foreign


def _slots(collection, mapped: dict, blank: list, foreign: list, gaps=()) -> Finding:
    """Whether every slot resolves to a variable this publication can read.

    Both ways of failing are one finding rather than two, because they are one
    question — *does this slot resolve?* — and an operator reads the answer as
    one row.

    Both are :data:`BLOCKED`. Neither is fixed by any run closing, which is the
    whole of what separates this row from the one above it.
    """
    # Out of the slots this mapping needs: wind counts as the pair it is
    # closest to giving, so either way of giving it reads "7 of 7" complete.
    filled = {key for key, variable in mapped.items() if variable is not None}
    required = params.required_for(filled)
    answer = f"{sum(key in filled for key in required)} of {len(required)}"
    if blank or foreign or gaps:
        return Finding(key="slots", state=BLOCKED, answer=answer, detail=_slot_detail(collection, blank, foreign, gaps))
    left_out = [key for key, variable in mapped.items() if variable is None and params.BY_SLOT[key].optional]
    if left_out:
        return Finding(
            key="slots",
            state=READY,
            answer=answer,
            detail=f"{', '.join(left_out)} is optional and not set, so it is left out of what is published.",
        )
    return Finding(key="slots", state=READY, answer=answer)


def _units(mapped: dict) -> Finding:
    """Whether each filled slot's values can be read in the unit that slot publishes.

    Asked through :func:`~.units.refusal`, which is what the mapping and the
    planner both ask, so kelvin converts to celsius here exactly as it does
    there and a pressure in a temperature slot is refused in all three places.

    Only the **filled** slots. A blank slot has no unit to disagree, and calling
    that a unit fault would report one cause as two — the row above already says
    the slot is blank.
    """
    filled = {key: variable for key, variable in mapped.items() if variable is not None}
    if not filled:
        return Finding(
            key="units",
            state=UNANSWERABLE,
            answer="nothing to compare",
            detail="No variables are set yet.",
        )

    wrong = []
    for key, variable in filled.items():
        want = params.BY_SLOT[key].units
        reason = units.refusal(variable, want)
        if reason is not None:
            wrong.append(
                f"{variable.slug} is stored in {units.source_symbol(variable)}, which cannot be read "
                f"as {want} for {key} ({reason})"
            )

    if wrong:
        return Finding(
            key="units",
            state=BLOCKED,
            answer=f"{len(wrong)} cannot be converted",
            detail="Each value is converted to the unit its Forti parameter publishes, and these cannot be: "
            + "; ".join(wrong)
            + ".",
        )
    return Finding(key="units", state=READY, answer=f"{len(filled)} convert")


def _steps(collection, run, mapped: dict, refused: bool) -> Finding:
    """How many steps the latest closed run would actually publish.

    The **intersection** across every slot, which is what
    :func:`~.planner.plan` publishes and for its reason: variables of one run
    ingest independently and finish at different step counts, and a step some
    slots have and others do not is a partial forecast Forti cannot express.
    The count is read through the planner's own functions rather than a second
    query and a second rule shaped like them, so the number on this page and the
    number the build writes cannot become two numbers.

    **It answers nothing while anything above is blocked.** A publish refused at
    the collection, the mapping or the units never reaches the intersection, so a
    count rendered beside such a row would be a promise about a publish that is
    not going to happen — and a green row beside a red one reads as the part that
    is fine. Unanswerable rather than blocked, because there is nothing wrong
    *here*: the row above already says what is.
    """
    if refused:
        return Finding(
            key="steps",
            state=UNANSWERABLE,
            answer="not until the rows above",
            detail="Fix the rows above first.",
        )
    if run is None:
        return Finding(
            key="steps",
            state=UNANSWERABLE,
            answer="no run to count",
            detail="No forecast run has arrived yet.",
        )

    filled = {key: variable for key, variable in mapped.items() if variable is not None}
    assets = planner.readable_assets(collection, run.reference_time, filled)
    shared = planner.shared_times(assets)
    when = stamp(run.reference_time)

    if not shared:
        return Finding(
            key="steps",
            state=WAITING,
            answer="none yet",
            detail=f"No step of the {when} run has data for every variable yet. This resolves itself as data arrives.",
        )

    if not planner.spans_a_period(publishable(shared, params.parameters_for(filled))):
        return Finding(
            key="steps",
            state=WAITING,
            answer=f"{len(shared)}, too close together",
            detail=(
                f"The {when} run has {len(shared)} step(s) so far, too close together to cover a "
                f"period — there would be no rainfall and no weather symbols yet. More steps will fix it."
            ),
        )

    # The run's steps are the times some slot has data at. The zero a running
    # total is given at its run's start (ADR 0051) fills that slot's own gap
    # there; it is not a step of its own. A model whose output starts after its
    # run has no other slot at that time, the intersection drops it, and the run
    # is complete without it — not one step short for ever.
    with_data = {time for times in assets.values() for time, asset in times.items() if asset is not ZERO}
    reached = len(with_data | set(shared))
    behind = [slot for slot, times in assets.items() if not with_data <= times.keys()]
    if behind:
        verb = "has" if len(behind) == 1 else "have"
        return Finding(
            key="steps",
            state=PARTIAL,
            answer=f"{len(shared)} of {reached}",
            detail=(
                f"{listed(behind)} {verb} fewer steps of the {when} run than the other variables, so "
                f"a publish now would carry {len(shared)} of {reached} steps. Nothing needs doing."
            ),
        )

    return Finding(key="steps", state=READY, answer=f"{len(shared)} steps")


def _slot_detail(collection, blank: list, foreign: list, gaps=()) -> str:
    said = []
    if blank:
        said.append(
            f"{listed(blank)} is not set. Every required Forti parameter needs a variable — "
            f"set it on the Variables page."
        )
    # The gap's own sentence, which the mapping page and the planner's refusal
    # say too — one rule, worded once.
    said.extend(gap.message for gap in gaps)
    if foreign:
        said.append(f"{listed(foreign)} uses a variable from a different collection than {collection.slug}.")
    return " ".join(said)
