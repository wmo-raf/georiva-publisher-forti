"""The two forms a publication is configured through.

:class:`FortiPublicationForm` is the snippet's own: which collection, what the
model is called, who may ask for it, how far it reaches. :class:`VariableMappingForm`
is the slots, on a page of their own. They were one form once, and the split
is the reason there are two: the slots choose between the variables of *this
publication's* collection, and a form that is also choosing the collection is
asking a question it cannot yet answer. On its own page the collection is already
known, so the page is the mapping and nothing else.

The mapping has been data since #12 and editable only from a shell. The form is
the surface, and the surface is where the feature's one real difficulty lives:
**three answers, not two.**

A unit that cannot be converted to its slot's is **refused**. Forti copies units
out of ``meta.json`` without interpreting them, so each slot is read in the unit
its parameter publishes, converted from the variable's source unit; a variable
whose source unit cannot reach it has nothing right to publish.

A mapping that is merely suspicious — one variable in two slots, a declared
range that cannot reach the slot's — **warns**, and saves once the warning is
acknowledged. Refusing either would be a lie: both are things an operator may
legitimately mean, and neither is evidence enough to overrule them.

And everything else is **admitted**, in as many words, on the page. Dew point
mapped into the air-temperature slot is degrees celsius into degrees celsius:
the unit check passes, both warnings stay silent, every layer downstream agrees,
and the forecast is wrong. An operator who reads a saved mapping as a verified
one has been misled by the surface — which is worse than not warning at all, and
is the reason :data:`CHECKS_NOT_MADE` is rendered rather than merely true.

## Why the fields are built rather than written out

A ``ModelChoiceField`` per slot typed into a class body would be the slot vocabulary
restated in a second place, and ``parameters.py`` goes to some trouble to derive
that vocabulary from the parameter map precisely so there is no second place. A
slot key is also not a Python identifier — ``2t`` — so the names have to be
derived anyway. :func:`field_name` is that derivation, and the class is assembled
with the fields it produces.

## Why creating a publication asks for no mapping

:meth:`~.models.FortiPublication.seed_mapping` fills every row by slug
auto-match at creation, and the operator is taken to the mapping page to read
what it found. So the common case still asks for no decisions at all, and the
case auto-match cannot answer is answered on the page that knows which
collection it is asking about.
"""

import json
from dataclasses import dataclass

from django import forms
from django.core.exceptions import ValidationError
from wagtail.admin.forms import WagtailAdminModelForm

from georiva.core.models import Variable

from . import mapping, moved_grid, units
from . import parameters as params
from .area import AREA_FIELDS, locked_extent_error
from .models import FortiVariableMapping
from .prose import listed

#: Prefix distinguishing a slot's field from every other field on the form. Not
#: cosmetic: it is what lets the page, the tests and :func:`field_name` agree on
#: which fields are the mapping without enumerating them.
SLOT_FIELD_PREFIX = "slot_"

#: Prefix of the fields saying which way a quantity is given (:class:`~.parameters.Alternative`).
WAY_FIELD_PREFIX = "way_"

#: The tick-box that turns a warning into a decision. Not a model field and not
#: stored: what is acknowledged is *these* warnings at *this* submit, and a
#: stored flag would go on claiming an acknowledgement after the mapping it was
#: given for had been edited away.
ACKNOWLEDGE_FIELD = "acknowledge_mapping_concerns"

#: What a slot nothing fills says beside its chooser. A blank slot is legal —
#: a publication may be configured while its collection is still declaring its
#: variables — so this reads as unfinished rather than as broken, which is also
#: how the planner treats it.
INCOMPLETE_LABEL = "not set"

#: What the chooser's own blank option says. Explicit rather than Django's row
#: of dashes, because leaving a slot blank is a thing an operator may mean.
EMPTY_LABEL = "— none —"

#: The name of the button that takes the offer. A button rather than a field:
#: what it posts is "this submit, with the offer taken", and a value stored
#: nowhere — the rows it fills are saved like any other row, and nothing
#: remembers how they got their value.
TAKE_OFFER_FIELD = "take_offer"

TAKE_OFFER_LABEL = "Fill these rows and save"

#: What the offer says, naming every row it would fill so that it is not a black
#: box. One sentence for one row and one for several, because "2t are not set"
#: reads as a mistake on a page whose job is to be believed.
OFFER_ONE = "{slots} is not set, and the collection has a variable with the same name."
OFFER_MANY = "{slots} are not set, and the collection has variables with the same names."

ACKNOWLEDGEMENT_LABEL = "I have read the warnings above and want to save this anyway."

ACKNOWLEDGEMENT_REQUIRED = "There are warnings above. Tick the box to save anyway, or change the variables."

COLLECTION_IS_MAPPED = (
    "This publication already has {filled} of {total} variables set from {collection!r}. "
    "Clear them first, or create a new publication for the other collection."
)

#: What the form is entitled to say it did. Rendered on the page rather than
#: merely being true of the code, because the page is where somebody decides
#: how much the saved mapping is worth.
CHECKS_MADE = (
    "The values of the variable can be converted to the unit of the Forti parameter.",
    "No variable is used twice.",
    "The value range of the variable looks plausible for the parameter.",
)

#: What it did not, which is the more important half. Ordered as an argument
#: rather than as a list: the specific gap, then its scope, then what follows
#: for the operator reading a saved mapping.
CHECKS_NOT_MADE = (
    "Whether the variable really is the quantity the Forti parameter expects. Dew point in the "
    "temperature field passes every check above and publishes a wrong forecast.",
    "Please check each row yourself.",
)


def field_name(slot_key: str) -> str:
    """The form field a slot is edited through.

    Derived rather than declared because a slot key is not a Python identifier:
    ``2t`` cannot be a keyword argument, and a hand-written mapping from key to
    field name would be the vocabulary restated a third time.
    """
    return f"{SLOT_FIELD_PREFIX}{slot_key}"


def way_field_name(alternative: params.Alternative) -> str:
    """The form field saying which way an alternative is given. Its value is the way's position."""
    return f"{WAY_FIELD_PREFIX}{alternative.name}"


def left_out_message(count: int, unit: str) -> str:
    """How many variables a row does not offer, and why, or nothing when it offers them all."""
    if not count:
        return ""
    if count == 1:
        return f"1 variable left out: its unit cannot be read as {unit}."
    return f"{count} variables left out: their units cannot be read as {unit}."


class SlotChoiceField(forms.ModelChoiceField):
    """A chooser over one collection's variables, named the way a slot is.

    ``Variable.__str__`` is ``collection:slug``, which is right everywhere a
    variable can come from any collection and is noise in a dropdown per slot that
    all offer the same one. What an operator is matching against is the slug —
    it is what auto-match tried and what the slot is named after — so the slug
    leads, and the variable's own name follows it when it says anything the slug
    does not.
    """

    def label_from_instance(self, obj):
        return obj.slug if obj.name == obj.slug else f"{obj.slug} — {obj.name}"


@dataclass(frozen=True)
class Row:
    """One Forti parameter as the mapping page renders it: the role, the
    chooser, and the doubts."""

    slot: params.Slot
    field: forms.BoundField
    concerns: tuple[mapping.Concern, ...]
    #: Whether a gap in the quantity this slot is one way of giving (wind)
    #: names this row as not set.
    named_by_a_gap: bool = False
    #: How many of the collection's variables the chooser leaves out, in words.
    left_out: str = ""
    #: The choice of way, on the first row of a quantity given one way out of several.
    way: forms.BoundField | None = None
    #: When this row shows, as rules for Wagtail's ``w-rules`` controller. Blank: always.
    shown_when: str = ""

    @property
    def incomplete(self) -> bool:
        # A required slot is incomplete blank. Any other is incomplete only when
        # a gap names it: an optional slot left blank is a choice, and the
        # unused way of giving wind is blank on purpose.
        if self.slot.required:
            return not self.field.value()
        return self.named_by_a_gap


@dataclass(frozen=True)
class Offer:
    """The slug match, offered for the blank rows it can actually fill.

    ``variables`` is ``{slot key: variable}`` in vocabulary order, and never
    empty: a form with nothing to offer has no offer rather than an empty one,
    the way it has no acknowledgement when there is nothing to acknowledge.
    """

    variables: dict

    field_name = TAKE_OFFER_FIELD
    label = TAKE_OFFER_LABEL

    @property
    def slots(self) -> tuple[str, ...]:
        return tuple(self.variables)

    @property
    def sentence(self) -> str:
        """The offer in words, naming every row it would fill."""
        template = OFFER_ONE if len(self.variables) == 1 else OFFER_MANY
        return template.format(slots=listed(self.slots))


@dataclass(frozen=True)
class Summary:
    """One Forti parameter as the inspect page reads it: the role and what
    fills it, with no chooser and no doubts — those are the mapping page's."""

    slot: params.Slot
    variable: object

    @property
    def feeds(self) -> str:
        return ", ".join(self.slot.feeds)


def mapping_summary(publication) -> tuple[Summary, ...]:
    """Every Forti parameter and what fills it, for reading rather than changing.

    The read-only twin of :meth:`VariableMappingFormBase.mapping_rows`, kept
    beside it so the two surfaces cannot drift in what they call a row.
    """
    mapped = publication.mapped_variables()
    return tuple(Summary(slot=slot, variable=mapped.get(slot.key)) for slot in params.SLOTS)


class FortiPublicationForm(WagtailAdminModelForm):
    """The snippet's own form: the decisions, and one refusal about them.

    Nothing about the mapping is on it any more except the one rule that only
    this form can enforce, because only this form has both facts in hand at
    once: which collection the publication is being pointed at, and how many
    slots are already filled from the one it has.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Read-only is the page's half of the lock; ``clean()`` is the half that
        # a request not made from the page meets. ``readonly`` and not
        # ``disabled``, so the stored value still posts and still validates.
        if self.instance and self.instance.pk and self.instance.grid_id:
            for name in AREA_FIELDS:
                self.fields[name].widget.attrs["readonly"] = True

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            self._refuse_stranding_the_mapping(cleaned)
            self._refuse_moving_the_area(cleaned)
        self._refuse_an_area_past_the_clip(cleaned)
        return cleaned

    def _refuse_an_area_past_the_clip(self, cleaned) -> None:
        """An area the catalog's clip would cut is refused while it can still move.

        A catalog that clips its data keeps the cells its boundary's box covers
        and no others, so the part of an area past that box has no data — and an
        area pinned past it is cut the day its catalog starts to clip, which
        moves its grid (#62). Refused here, where the operator is choosing the
        area. Once a grid is pinned the area cannot move, so the Area panel says
        it instead.
        """
        if self.instance and self.instance.grid_id:
            return
        collection = cleaned.get("collection")
        area = tuple(cleaned.get(name) for name in AREA_FIELDS)
        if collection is None or None in area:
            return
        clip = moved_grid.catalog_clip(collection.catalog)
        if clip is None or not moved_grid.reaches_past(area, clip.bbox):
            return
        west, south, east, north = clip.bbox
        self.add_error(
            None,
            f"{clip.describe()}, and this area reaches past that boundary's box (west {west:g}, "
            f"south {south:g}, east {east:g}, north {north:g}). There is no data there. Keep the area "
            f"inside the box, or choose “Catalog boundary” to use it exactly.",
        )
        # On the edges too, so the Area panel opens on the numbers to change.
        for name, value in moved_grid.edges_past(area, clip.bbox).items():
            self.add_error(name, f"Past the boundary's box, which ends at {value:g}.")

    def _refuse_moving_the_area(self, cleaned) -> None:
        """The area does not move once a grid is pinned.

        The grid is fingerprinted at the first build and a moved one is refused
        there — at the next run, where nobody is looking. Refused here instead,
        where the operator is. The Area panel renders read-only in this state,
        so this is the half that a crafted request meets.
        """
        for name, message in locked_extent_error(self.instance, cleaned).items():
            self.add_error(name, message)

    def _refuse_stranding_the_mapping(self, cleaned) -> None:
        """A filled mapping does not follow its publication to another collection.

        The rows name variables of the collection they were filled from, and the
        model refuses a variable belonging to another — so a re-pointed
        publication holds rows that cannot be saved and cannot publish. It
        was reachable before this form existed and invisible until the next run;
        it is refused here because this is the first surface that has both facts
        in hand at once.

        Only when something is actually filled. A publication configured ahead
        of its data, pointed at the wrong collection, is an ordinary mistake with
        nothing yet to strand.
        """
        collection = cleaned.get("collection")
        if collection is None or collection.pk == self.instance.collection_id:
            return

        # Asked through the publication's own reading of its mapping rather than
        # by querying its rows from here: "how many slots are filled" is the
        # publication's question and it already answers the other half of it.
        filled = sum(variable is not None for variable in self.instance.mapped_variables().values())
        if filled:
            self.add_error(
                "collection",
                COLLECTION_IS_MAPPED.format(
                    filled=filled,
                    total=len(params.SLOT_KEYS),
                    collection=self.instance.collection.slug,
                ),
            )


class VariableMappingFormBase(forms.Form):
    """The slots of one publication, and nothing else.

    A plain form over a publication rather than a model form: what it writes
    is the related rows, and the publication itself is only read. On a form
    rather than in a formset because the slot set is *fixed* — there is nothing
    to add and nothing to remove, and a formset would offer both. The fields
    themselves are attached by :func:`_mapping_fields` at the bottom of this
    module, where the vocabulary can be read.
    """

    def __init__(self, publication, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.publication = publication
        self._concerns = None
        self._gaps = None
        #: Whether this submit moves a slot. False until :meth:`clean` says
        #: otherwise, which is also the right answer for a form nobody has
        #: submitted: reading a warned mapping is not changing it.
        self._remapping = False

        variables = publication.collection.variables.select_related("source_unit").order_by("slug")
        #: How many variables each slot's chooser leaves out.
        self._left_out = {}
        stored = publication.mapped_variables()
        for slot in params.SLOTS:
            field = self.fields[field_name(slot.key)]
            # The collection's own variables and no others, which is also the
            # model's refusal: a publication reads the assets of its own
            # collection, so a variable from another has no asset at any step.
            field.queryset = variables
            # Rendered by the page as the row's "Published as" cell, under the
            # id Django's ``aria-describedby`` points at. Set here rather than
            # written into the template so the description a screen reader is
            # given and the one the page shows cannot become two different
            # sentences.
            field.help_text = ", ".join(slot.feeds)
            variable = stored.get(slot.key)
            self.initial[field_name(slot.key)] = variable.pk if variable else None
            self._offer_what_fits(slot, field, variables)

        #: The blank rows the slug match can fill, as stored, or ``None``.
        self.offer = self._offer(stored, variables)
        if self.offer is not None and self.is_bound and TAKE_OFFER_FIELD in self.data:
            self.data = self._with_offer_taken(self.data)
        for alternative in params.ALTERNATIVES:
            self.initial[way_field_name(alternative)] = self._way_in_use(alternative, stored)

    def _offer_what_fits(self, slot, field, variables) -> None:
        """List only the variables whose values can be read in the slot's unit.

        The *list* and not the queryset, which still validates against the whole
        collection: a variable posted anyway is refused by the model, in the
        sentence that says what is wrong with it, rather than as an invalid
        choice. What the row holds is listed whatever its unit, or the page
        would show a filled row as blank.
        """
        name = field_name(slot.key)
        held = {str(self.initial[name] or "")}
        if self.is_bound:
            held.add(self.data.get(name, ""))
        listed_here = [
            variable
            for variable in variables
            if str(variable.pk) in held or units.refusal(variable, slot.units) is None
        ]
        self._left_out[slot.key] = len(variables) - len(listed_here)
        field.choices = [("", EMPTY_LABEL)] + [
            (variable.pk, field.label_from_instance(variable)) for variable in listed_here
        ]

    def _way_in_use(self, alternative, stored: dict) -> str | None:
        """The way the page opens on: the one filled, else the one on offer, else the first.

        ``None`` for a mix of two ways. No way is chosen then, so every row
        shows, and nothing is cleared until somebody says which way is meant.
        """
        filled = {key for key, variable in stored.items() if variable is not None}
        offered = set(self.offer.variables) if self.offer else set()
        for keys in (filled, offered):
            touched = [index for index, way in enumerate(alternative.ways) if keys.intersection(way.keys)]
            if touched:
                return str(touched[0]) if len(touched) == 1 else None
        return "0"

    def _offer(self, stored: dict, variables):
        """The slug match, less any match the save would refuse.

        A match is by slug, and a slug says nothing about a unit. A match in the
        wrong unit offered would be refused on applying — and that refusal
        refuses the whole save, the rows that would have been fine with it — so
        the offer could never succeed as offered. It is left out, by asking the
        model the same question the save will, and its row stays blank and
        incomplete like any row nothing matches.
        """
        offered = {
            key: variable
            for key, variable in mapping.fillable(stored, variables).items()
            if self._refusal(key, variable) is None
        }
        return Offer(variables=offered) if offered else None

    def _with_offer_taken(self, data):
        """The posted mapping with the offered variables in its blank rows.

        Applied to the *data*, before anything is cleaned, so that taking the
        offer is an ordinary save and nothing more: the unit refusal, the
        warnings and the acknowledgement all see it as if the operator had
        chosen each variable by hand, and the page re-rendered after a refusal
        shows the rows filled, so what is acknowledged is what is on it.

        Only rows that were offered *and* are still blank in what was posted. A
        row chosen on the page before the button was pressed is the newer
        decision, and a row filled before the page was rendered was never
        offered at all.
        """
        data = data.copy()
        offered = dict(self.offer.variables)
        for alternative in params.ALTERNATIVES:
            self._settle_offered_way(alternative, offered, data)
        for key, variable in offered.items():
            name = field_name(key)
            if not data.get(name):
                data[name] = str(variable.pk)
        return data

    @staticmethod
    def _settle_offered_way(alternative, offered: dict, data) -> None:
        """Make the posted way and the offer agree about one quantity.

        The way posted wins if any of its rows is filled, being the newer
        decision, and the offer's rows of the other way are dropped. Otherwise
        the offer brings its own way with it, or what it fills would be cleared
        as belonging to the way not chosen.
        """
        name = way_field_name(alternative)
        posted = data.get(name)
        ways = {str(index): way for index, way in enumerate(alternative.ways)}
        offering = next((index for index, way in ways.items() if any(key in offered for key in way.keys)), None)
        if posted not in ways or offering is None or offering == posted:
            return
        if any(data.get(field_name(key)) for key in ways[posted].keys):
            for key in ways[offering].keys:
                offered.pop(key, None)
        else:
            data[name] = offering

    # -- what the page reads -------------------------------------------------

    @staticmethod
    def mapping_field_names() -> list[str]:
        ways = [way_field_name(alternative) for alternative in params.ALTERNATIVES]
        return [field_name(slot.key) for slot in params.SLOTS] + ways + [ACKNOWLEDGE_FIELD]

    def mapping_rows(self) -> tuple[Row, ...]:
        """Every slot, in vocabulary order, with whatever is said about it.

        Assembled here rather than in the template for the reason every other
        surface in this plugin gives: a distinction drawn inside ``{% if %}`` is
        a distinction nobody tests.
        """
        raised = self.mapping_concerns()
        missing = {key for gap in self.mapping_gaps() for key in gap.missing}
        return tuple(
            Row(
                slot=slot,
                field=self[field_name(slot.key)],
                concerns=tuple(concern for concern in raised if concern.slot == slot.key),
                named_by_a_gap=slot.key in missing,
                left_out=left_out_message(self._left_out[slot.key], slot.units),
                **self._way_of(slot.key),
            )
            for slot in params.SLOTS
        )

    def _way_of(self, slot_key: str) -> dict:
        """What :class:`Row` says about a slot belonging to one way out of several."""
        for alternative in params.ALTERNATIVES:
            name = way_field_name(alternative)
            for index, way in enumerate(alternative.ways):
                if slot_key in way.keys:
                    return {
                        "way": self[name] if slot_key == alternative.keys[0] else None,
                        # This way chosen, or none: an empty list matches a field that posts nothing.
                        "shown_when": json.dumps([["", "any"], [name, [str(index)]], [name, []]]),
                    }
        return {}

    def mapping_gaps(self) -> tuple[params.Gap, ...]:
        """What stops wind resolving, as the mapping currently stands.

        The same :class:`~.parameters.Gap` the readiness row and the planner's
        refusal say, so the three cannot word one gap three ways. Shown, not
        enforced: like a blank slot, an incomplete wind is legal to save and
        reads as not ready. On a bound form it is the *posted* mapping, as
        :meth:`mapping_concerns` is.
        """
        if self._gaps is None:
            self._gaps = self.publication.unresolved_alternatives()
        return self._gaps

    def mapping_concerns(self) -> tuple[mapping.Concern, ...]:
        """The warnings about the mapping as it currently stands.

        On a bound form that is the *posted* mapping, worked out during
        :meth:`clean` and kept — so the page an operator reads back warns about
        what they submitted rather than about what is still stored.
        """
        if self._concerns is None:
            self._concerns = mapping.concerns(self.publication.mapped_variables())
        return self._concerns

    @property
    def acknowledgement(self):
        """The tick-box, when there is something to tick it for.

        Two conditions, and the second is what keeps the first worth reading.
        There must be a warning — and this submit must be *making* the mapping
        it warns about. A page opened to read a standing warning is not a page
        changing it, and demanding the box on every visit turns it into
        furniture, ticked without being read, which is the whole of what it was
        supposed not to be.

        The warning itself is shown either way. What is conditional is being
        stopped by it.
        """
        if not self.mapping_concerns() or not self._remapping:
            return None
        return self[ACKNOWLEDGE_FIELD]

    # -- validation ----------------------------------------------------------

    def clean(self):
        cleaned = super().clean()
        self._clear_ways_not_chosen(cleaned)

        posted = {}
        for slot in params.SLOTS:
            name = field_name(slot.key)
            variable = cleaned.get(name)
            if variable is not None and not self._slot_accepts(slot.key, variable, name):
                variable = None
            posted[slot.key] = variable

        self._concerns = mapping.concerns(posted)
        self._gaps = self.publication.unresolved_alternatives(posted)
        self._remapping = self._moves_a_slot(posted)
        if self.acknowledgement is not None and not cleaned.get(ACKNOWLEDGE_FIELD):
            self.add_error(ACKNOWLEDGE_FIELD, ACKNOWLEDGEMENT_REQUIRED)

        return cleaned

    def _clear_ways_not_chosen(self, cleaned: dict) -> None:
        """Blank the slots of every way but the chosen one, and forget what was wrong with them.

        Their rows are out of sight, so a value left there would make a mix, and
        a refusal would be about a field nobody can see. Only what is *cleaned*
        changes: a page shown again after a refusal still holds what was posted.
        """
        for alternative in params.ALTERNATIVES:
            chosen = cleaned.get(way_field_name(alternative))
            if not chosen:
                continue
            for index, way in enumerate(alternative.ways):
                if str(index) == chosen:
                    continue
                for key in way.keys:
                    cleaned[field_name(key)] = None
                    self._errors.pop(field_name(key), None)

    def _moves_a_slot(self, posted: dict) -> bool:
        """Whether this submit changes what fills any slot.

        Compared against what the publication currently holds rather than
        against the form's ``initial``, which is the same thing on the first
        render and is stale by exactly one edit after a concurrent one.
        """
        stored = self.publication.mapped_variables()
        return any(_pk(posted.get(key)) != _pk(stored.get(key)) for key in params.SLOT_KEYS)

    def _slot_accepts(self, slot_key: str, variable, name: str) -> bool:
        """Whether the model would take this variable in this slot.

        Asked *of the model*, by building the row and cleaning it, rather than
        by repeating its two conditions here. There is one unit refusal in this
        plugin and one sentence explaining it, and a form that composed its own
        would be the second — free to drift from the one the shell, the planner
        and any later API all still read.
        """
        refusal = self._refusal(slot_key, variable)
        if refusal is not None:
            self.add_error(name, refusal.messages)
            return False
        return True

    def _refusal(self, slot_key: str, variable) -> ValidationError | None:
        """The model's refusal of this variable in this slot, if it has one —
        asked of the model for the reason :meth:`_slot_accepts` gives."""
        row = FortiVariableMapping(publication=self.publication, slot=slot_key, variable=variable)
        try:
            row.clean()
        except ValidationError as refusal:
            return refusal
        return None

    # -- writing -------------------------------------------------------------

    def save(self) -> None:
        """Write every row; the model decides which of them changed.

        It reads what the row held from the database rather than from memory,
        so it is the only thing here in a position to know; a comparison in
        this method would be the same rule in a second place, differing from
        the first exactly when a concurrent writer made it matter.
        """
        rows = {row.slot: row for row in self.publication.variable_mappings.all()}
        for slot in params.SLOTS:
            row = rows.get(slot.key) or FortiVariableMapping(publication=self.publication, slot=slot.key)
            row.variable = self.cleaned_data.get(field_name(slot.key))
            row.save()


def _pk(variable):
    return variable.pk if variable else None


def _mapping_fields() -> dict:
    """A chooser per slot and the tick-box, keyed by field name.

    Built from :data:`~.parameters.SLOTS` so that a parameter added with a new
    source becomes an editable slot in the same commit that adds it — the same
    reason the vocabulary itself is derived rather than typed out.

    The queryset is ``none()`` here and narrowed per form: the class is built
    once for the life of the process and a queryset on it would be one
    publication's collection serving every publication after it.
    """
    fields = {
        field_name(slot.key): SlotChoiceField(
            queryset=Variable.objects.none(),
            required=False,
            label=slot.key,
            empty_label=EMPTY_LABEL,
        )
        for slot in params.SLOTS
    }
    for alternative in params.ALTERNATIVES:
        fields[way_field_name(alternative)] = forms.ChoiceField(
            choices=[(str(index), way.label.capitalize()) for index, way in enumerate(alternative.ways)],
            required=False,
            label=f"{alternative.name.capitalize()} is given as",
            widget=forms.RadioSelect,
        )
    fields[ACKNOWLEDGE_FIELD] = forms.BooleanField(required=False, label=ACKNOWLEDGEMENT_LABEL)
    return fields


#: Assembled rather than written as a class body, because the fields are the
#: vocabulary and the vocabulary is derived. The metaclass collects them from the
#: namespace exactly as it would from a class body, so what comes out is an
#: ordinary ``Form`` subclass.
VariableMappingForm = type("VariableMappingForm", (VariableMappingFormBase,), _mapping_fields())
