"""The publication form: what it offers, what it refuses, and what it admits.

Two subjects, and they are the same subject seen twice.

**The chooser** is narrowed and the queryset behind it is not, so the two halves
of the forecast rule stay distinct: the dropdown is the hint an operator meets
before choosing, and :meth:`FortiPublication.clean` is the refusal they read if
they choose anyway. A form field that rejects a value excludes it from model
validation, so narrowing the queryset would have replaced that refusal with
"Select a valid choice" and left the model's sentence unreachable from here.

The organisation rule is the opposite shape and is asserted beside it. A foreign
collection *is* narrowed out of the queryset, and has to be turned away as absent
rather than explained — a caller must not learn from a refusal that the row
exists and is a perfectly good forecast belonging to somebody else.

**The mapping page** is the same distinction drawn three ways instead of two,
because the eight slots admit of three answers rather than two. A unit that
disagrees is **refused**, and the refusal names the parameters that would have
carried the wrong number. A mapping that is merely suspicious — one variable in
two slots, a declared range that cannot reach the slot's — **warns**, and is
saved once the warning is acknowledged. And everything else is **admitted**: the
form states, on the page, that it has not checked whether a variable is the
quantity its slot names, because nothing can.

That last one is the reason this module is worth its length. An operator who
reads a saved mapping as a verified mapping has been misled by the surface, and
a test suite that asserted the two checks while letting the page imply a third
would be holding the feature to the wrong claim.
"""

import json

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse

from georiva.core.models import Collection, Unit, Variable
from georiva.organisations.testing import dial_org
from georiva_publisher_forti import forms, readiness
from georiva_publisher_forti import parameters as params
from georiva_publisher_forti.models import NOT_A_FORECAST, FortiPublication

from .factories import add_wind_components, make_collection, make_publication, make_user, restate_source_unit

ADD_URL = "wagtailsnippets_georiva_publisher_forti_fortipublication:add"
EDIT_URL = "wagtailsnippets_georiva_publisher_forti_fortipublication:edit"
INSPECT_URL = "wagtailsnippets_georiva_publisher_forti_fortipublication:inspect"
MAPPING_URL = "forti_publication_mapping"

EXTENT = {"west": 32.0, "south": 4.0, "east": 33.25, "north": 5.25}


def publication_payload(collection, slug="posted", **overrides):
    """The whole publication form, as a browser posts it.

    One place rather than three, so a field the form grows is added here once
    and every test that posts the form keeps posting a whole one.
    """
    return {
        "collection": getattr(collection, "pk", collection),
        "slug": slug,
        "visibility": "public",
        "is_enabled": "on",
        "generation": 0,
        **EXTENT,
        **overrides,
    }


class CollectionChooserTests(TestCase):
    def setUp(self):
        dial_org(self.client)
        self.client.force_login(make_user("org-admin", superuser=True))

    def offered(self):
        """The collections the dropdown actually renders, by primary key."""
        response = self.client.get(reverse(ADD_URL))
        self.assertEqual(response.status_code, 200)
        field = response.context["form"].fields["collection"]
        return [value.value for value, _label in field.choices if value]

    def test_a_non_forecast_collection_is_not_offered(self):
        forecast = make_collection(slug="ifs-surface")
        rainfall = make_collection(slug="rainfall", is_forecast=False)

        offered = self.offered()

        self.assertIn(forecast.pk, offered)
        self.assertNotIn(rainfall.pk, offered)

    def test_an_internal_collection_is_not_offered(self):
        working = make_collection(slug="working", visibility=Collection.Visibility.INTERNAL)

        self.assertNotIn(working.pk, self.offered())

    def test_a_publications_own_collection_stays_offered_whatever_became_of_it(self):
        collection = make_collection()
        publication = make_publication(collection)
        for became in ({"is_forecast": False}, {"visibility": Collection.Visibility.INTERNAL}):
            with self.subTest(became):
                Collection.objects.filter(pk=collection.pk).update(
                    **{"is_forecast": True, "visibility": Collection.Visibility.PUBLIC, **became}
                )

                form = self.client.get(reverse(EDIT_URL, args=[publication.pk])).context["form"]

                self.assertIn(collection.pk, [value.value for value, _ in form.fields["collection"].choices if value])

    def test_public_is_listed_only_for_a_public_collection(self):
        public = make_collection(slug="open")
        private = make_collection(slug="closed", visibility=Collection.Visibility.PRIVATE)
        theirs = make_collection(slug="theirs", org_slug="other-org")

        self.assertEqual(self.public_is_listed_for(reverse(ADD_URL)), {"", str(public.pk)})

        # One that is Public already keeps it listed; another private one does not have it.
        publication = make_publication(public)
        Collection.objects.filter(pk=public.pk).update(visibility=Collection.Visibility.PRIVATE)
        listed = self.public_is_listed_for(reverse(EDIT_URL, args=[publication.pk]))
        self.assertEqual(listed, {"", str(public.pk)})
        self.assertFalse(listed & {str(private.pk), str(theirs.pk)})

    def public_is_listed_for(self, url):
        page = BeautifulSoup(self.client.get(url).content, "html.parser")
        option = page.select_one('select[name="visibility"] option[value="public"]')
        self.assertEqual(option["data-w-rules-target"], "show")
        self.assertIsNotNone(option.find_parent(attrs={"data-controller": "w-rules"}).select_one("#id_collection"))
        return set(json.loads(option["data-w-rules"])["collection"])

    def test_another_organisations_forecast_collection_is_not_offered(self):
        """The forecast filter narrows the organisation's collections — it does
        not stand in for the organisation filter, which is applied to the same
        field after this one and rebuilds the choices through it."""
        theirs = make_collection(slug="ifs-surface", org_slug="other-org")

        self.assertNotIn(theirs.pk, self.offered())


class PostedCollectionTests(TestCase):
    """The half a dropdown cannot cover: an id that never came from it."""

    def setUp(self):
        dial_org(self.client)
        self.client.force_login(make_user("poster", superuser=True))

    def post(self, collection):
        return self.client.post(reverse(ADD_URL), publication_payload(collection))

    def test_a_posted_non_forecast_id_is_refused_in_terms_of_the_setting(self):
        response = self.post(make_collection(slug="rainfall", is_forecast=False))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(FortiPublication.objects.exists())
        (message,) = response.context["form"].errors["collection"]
        self.assertEqual(message, NOT_A_FORECAST)

    def test_a_posted_foreign_id_is_refused_without_being_explained(self):
        """It is a forecast collection, so the forecast sentence would be a lie —
        and one that confirms the row exists to somebody who may not see it."""
        response = self.post(make_collection(slug="ifs-surface", org_slug="other-org"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(FortiPublication.objects.exists())
        (message,) = response.context["form"].errors["collection"]
        self.assertNotEqual(message, NOT_A_FORECAST)


class MappingEditorMixin:
    """One publication, already seeded by auto-match, and a way to re-post it.

    Every test below posts to the mapping page of a publication that exists,
    because the mapping is only editable once there is a collection to draw
    variables from — which is the whole reason the page is its own.
    """

    def setUp(self):
        dial_org(self.client)
        self.client.force_login(make_user("mapper", superuser=True))
        self.collection = make_collection()
        self.publication = make_publication(self.collection)
        self.url = reverse(MAPPING_URL, args=[self.publication.pk])

    def variable(self, slug):
        return self.collection.variables.get(slug=slug)

    def payload(self, acknowledge=False, **overrides):
        """The whole mapping as it currently stands.

        Whole rather than partial because that is what a browser posts, and the
        thing most easily got wrong here — a generation raised eight times by a
        submit that changed nothing — is only visible when every row is present.
        """
        mapped = self.publication.mapped_variables()
        body = {}
        for key, variable in mapped.items():
            body[forms.field_name(key)] = variable.pk if variable else ""
        if acknowledge:
            body[forms.ACKNOWLEDGE_FIELD] = "on"
        for key, value in overrides.items():
            body[key] = value
        return body

    def post(self, **kwargs):
        return self.client.post(self.url, self.payload(**kwargs))

    def remap(self, slot, variable, **kwargs):
        return self.post(**{forms.field_name(slot): variable.pk if variable else "", **kwargs})

    def stored(self, slot):
        return self.publication.mapped_variables()[slot]


class MappingRenderTests(MappingEditorMixin, TestCase):
    def test_the_form_renders_the_eight_fixed_slots(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        for key in params.SLOT_KEYS:
            self.assertIn(forms.field_name(key), response.context["form"].fields)

    def test_it_renders_those_eight_and_no_more(self):
        """Fixed, not a list an operator adds to: an add-and-remove inline panel
        would offer a shape the mapping cannot take."""
        response = self.client.get(self.url)
        mapping_fields = [name for name in response.context["form"].fields if name.startswith(forms.SLOT_FIELD_PREFIX)]

        self.assertEqual(len(mapping_fields), len(params.SLOT_KEYS))

    def test_each_slot_is_prefilled_by_slug_auto_match(self):
        """The common case asks for no decisions, so editing is purely an
        override rather than eight choices nobody wanted to make."""
        form = self.client.get(self.url).context["form"]

        self.assertEqual(form.initial[forms.field_name("2t")], self.variable("2t").pk)

    def test_only_the_collections_own_variables_are_offered(self):
        elsewhere = make_collection(slug="other-surface")

        form = self.client.get(self.url).context["form"]
        offered = set(form.fields[forms.field_name("2t")].queryset)

        self.assertIn(self.variable("2t"), offered)
        self.assertNotIn(elsewhere.variables.get(slug="2t"), offered)

    def test_a_blank_slot_is_shown_as_incomplete(self):
        self.publication.variable_mappings.filter(slot="tcc").update(variable=None)

        response = self.client.get(self.url)

        self.assertContains(response, forms.INCOMPLETE_LABEL)

    def test_a_blank_wind_gust_is_not_shown_as_incomplete(self):
        self.publication.variable_mappings.filter(slot="10fg").update(variable=None)

        response = self.client.get(self.url)

        self.assertNotContains(response, 'class="fm-incomplete"')
        self.assertContains(response, "optional")

    def test_an_incomplete_wind_is_said_as_readiness_says_it(self):
        """The mapping page and the readiness row name the same gap in the same words."""
        self.publication.variable_mappings.filter(slot="wind_dir_10m").update(variable=None)

        response = self.client.get(self.url)

        slots = next(finding for finding in readiness.report(self.publication).findings if finding.key == "slots")
        (gap,) = response.context["form"].mapping_gaps()
        self.assertIn(gap.message, slots.detail)
        self.assertContains(response, gap.message)

    def test_a_posted_mix_is_said_on_the_page_it_was_posted_from(self):
        add_wind_components(self.collection)

        response = self.remap("10u", self.variable("10u"), **{forms.field_name("wind_dir_10m"): ""})

        self.assertEqual(response.status_code, 302)
        response = self.client.get(self.url)
        (gap,) = response.context["form"].mapping_gaps()
        self.assertIn("mixes", gap.message)

    def test_the_missing_half_of_a_wind_pair_is_shown_as_incomplete(self):
        self.publication.variable_mappings.filter(slot="wind_dir_10m").update(variable=None)

        rows = {row.slot.key: row for row in self.client.get(self.url).context["rows"]}

        self.assertTrue(rows["wind_dir_10m"].incomplete)
        self.assertFalse(rows["10u"].incomplete)

    def test_the_unused_way_of_giving_wind_is_not_shown_as_incomplete(self):
        rows = {row.slot.key: row for row in self.client.get(self.url).context["rows"]}

        self.assertFalse(rows["10u"].incomplete)
        self.assertFalse(rows["10v"].incomplete)

    def test_a_fully_mapped_publication_is_not_shown_as_incomplete(self):
        self.assertNotContains(self.client.get(self.url), forms.INCOMPLETE_LABEL)

    def test_the_publication_form_has_no_mapping(self):
        """Neither on add — there is no collection yet — nor on edit, where the
        eight slots would be a diagnosis in the way of a bbox correction. The
        mapping is a page of its own, and the form is the decisions."""
        for url in (reverse(ADD_URL), reverse(EDIT_URL, args=[self.publication.pk])):
            form = self.client.get(url).context["form"]

            self.assertEqual([name for name in form.fields if name.startswith(forms.SLOT_FIELD_PREFIX)], [])

    def test_saving_the_mapping_returns_to_the_inspect_page(self):
        """Every path into this page ends with the same question — is it ready
        now? — and the inspect page's readiness is the answer."""
        response = self.post()

        self.assertRedirects(
            response,
            reverse(INSPECT_URL, args=[self.publication.pk]),
            fetch_redirect_response=False,
        )

    def test_another_organisations_mapping_is_not_reachable(self):
        theirs = make_publication(make_collection(slug="gfs-surface", org_slug="other-org"), slug="gfs")

        self.assertEqual(self.client.get(reverse(MAPPING_URL, args=[theirs.pk])).status_code, 404)


class WhatTheFormAdmitsTests(MappingEditorMixin, TestCase):
    """The claim the page makes about itself, which is the feature's honesty.

    Asserted as its own subject rather than folded into a render test, because
    it is the one thing here that would go unnoticed if it quietly stopped being
    rendered: the checks would still work, and the page would still look right.
    """

    def test_the_page_states_what_it_checked(self):
        response = self.client.get(self.url)

        for sentence in forms.CHECKS_MADE:
            self.assertContains(response, sentence)

    def test_the_page_states_what_it_did_not_check(self):
        response = self.client.get(self.url)

        for sentence in forms.CHECKS_NOT_MADE:
            self.assertContains(response, sentence)

    def test_it_names_the_confusion_no_check_can_catch(self):
        """Dew point in the air-temperature slot, by name. A page that said only
        "some checks are not made" would be true and useless."""
        self.assertContains(self.client.get(self.url), "Dew point in the")


class UnitRefusalTests(MappingEditorMixin, TestCase):
    """The one hard refusal, met through the form rather than through save().

    Forti copies units out of ``meta.json`` without interpreting them, so every
    slot is read in its parameter's unit, converted from the variable's source
    unit. A source unit that cannot be converted to it is refused.
    """

    def setUp(self):
        super().setUp()
        # A ninth variable rather than a retuned one of the eight. Retuning a
        # variable that already fills a slot refuses *that* slot too, which is
        # correct and would hide whether the refusal lands where it was aimed.
        hectopascal, _ = Unit.objects.get_or_create(symbol="hPa", defaults={"name": "Hectopascal"})
        self.pressure_variable = Variable.objects.create(
            collection=self.collection,
            slug="msl-pressure",
            name="msl-pressure",
            unit=hectopascal,
            source_unit=hectopascal,
            value_min=-100,
            value_max=2000,
        )

    def test_a_unit_that_cannot_be_converted_to_its_slot_cannot_be_saved(self):
        response = self.remap("2t", self.pressure_variable)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stored("2t"), self.variable("2t"))

    def test_the_refusal_says_what_would_have_been_published(self):
        """Not "invalid unit" — the parameters that would have carried it, which
        is what an operator would otherwise have found out from a consumer."""
        response = self.remap("2t", self.pressure_variable)
        (message,) = response.context["form"].errors[forms.field_name("2t")]

        self.assertIn("air_temperature_2m", message)
        self.assertIn("degC", message)

    def test_the_refusal_lands_on_the_slot_it_is_about(self):
        response = self.remap("2t", self.pressure_variable)

        self.assertNotIn(forms.field_name("2d"), response.context["form"].errors)

    def test_a_unit_spelled_differently_is_the_same_unit(self):
        """``°C`` and ``degC`` are one unit, which is why the comparison goes
        through pint rather than through string equality."""
        variable = restate_source_unit(self.variable("2t"), "°C")

        response = self.remap("2d", variable, acknowledge=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2d"), variable)


class WhatEachRowOffersTests(MappingEditorMixin, TestCase):
    """A row lists the variables its unit can be read from, and owns up to the rest."""

    def offered(self, form, slot):
        return {value for value, _label in form.fields[forms.field_name(slot)].choices if value}

    def rows(self):
        return {row.slot.key: row for row in self.client.get(self.url).context["rows"]}

    def test_only_variables_the_unit_can_be_read_from_are_listed(self):
        form = self.client.get(self.url).context["form"]

        self.assertEqual(self.offered(form, "2t"), {self.variable("2t").pk, self.variable("2d").pk})
        self.assertEqual(self.offered(form, "msl"), {self.variable("msl").pk})

    def test_a_row_says_how_many_it_left_out(self):
        self.assertEqual(self.rows()["2t"].left_out, "6 variables left out: their units cannot be read as degC.")
        self.assertContains(self.client.get(self.url), "7 variables left out: their units cannot be read as hPa.")

    def test_one_left_out_is_said_in_the_singular(self):
        self.assertIn("1 variable left out: its unit", forms.left_out_message(1, "hPa"))
        self.assertEqual(forms.left_out_message(0, "hPa"), "")

    def test_what_a_row_holds_is_listed_whatever_its_unit(self):
        """Its unit was corrected after it was mapped: the row still says what it holds."""
        restate_source_unit(self.variable("2t"), "hPa")

        form = self.client.get(self.url).context["form"]

        self.assertIn(self.variable("2t").pk, self.offered(form, "2t"))
        self.assertNotIn(self.variable("2t").pk, self.offered(form, "2d"))

    def test_a_refused_choice_is_still_shown_on_the_page_refusing_it(self):
        form = self.remap("2t", self.variable("msl")).context["form"]

        self.assertIn(self.variable("msl").pk, self.offered(form, "2t"))


class WindWayTests(MappingEditorMixin, TestCase):
    """Wind is given one way, and only that way's rows are asked for."""

    SPEED, COMPONENTS = "0", "1"
    WAY = forms.way_field_name(params.WIND)

    def way(self):
        return self.client.get(self.url).context["form"][self.WAY].value()

    def fill(self, **slots):
        for slot, variable in slots.items():
            self.publication.variable_mappings.filter(slot=slot).update(variable=variable)

    def give_components(self):
        """Wind as u and v, in place of speed and direction."""
        add_wind_components(self.collection)
        self.fill(
            wind_speed_10m=None,
            wind_dir_10m=None,
            **{"10u": self.variable("10u"), "10v": self.variable("10v")},
        )

    def only_components(self):
        """A collection holding wind as u and v alone, with no wind row filled."""
        self.fill(wind_speed_10m=None, wind_dir_10m=None)
        add_wind_components(self.collection, drop_speed_and_direction=True)

    def test_the_page_opens_on_the_way_already_filled(self):
        self.assertEqual(self.way(), self.SPEED)
        self.give_components()
        self.assertEqual(self.way(), self.COMPONENTS)

    def test_with_neither_filled_it_opens_on_speed_and_direction(self):
        self.fill(wind_speed_10m=None, wind_dir_10m=None)
        self.collection.variables.filter(slug__in=("wind_speed_10m", "wind_dir_10m")).delete()
        self.assertEqual(self.way(), self.SPEED)

    def test_with_neither_filled_it_opens_on_the_way_the_match_offers(self):
        """The offer names 10u and 10v: those are the rows that have to be in view."""
        self.only_components()
        self.assertEqual(self.way(), self.COMPONENTS)

    def test_a_mix_opens_on_neither_so_every_row_shows(self):
        add_wind_components(self.collection)
        self.fill(**{"10u": self.variable("10u")})
        self.assertIsNone(self.way())

    def test_each_wind_row_shows_for_its_own_way_or_for_none(self):
        rows = {row.slot.key: row for row in self.client.get(self.url).context["rows"]}

        self.assertEqual(json.loads(rows["10v"].shown_when), [["", "any"], [self.WAY, ["1"]], [self.WAY, []]])
        self.assertEqual(rows["2t"].shown_when, "")
        self.assertEqual([key for key, row in rows.items() if row.way is not None], ["wind_speed_10m"])

    def test_the_way_not_chosen_is_cleared(self):
        add_wind_components(self.collection)

        response = self.post(
            **{
                self.WAY: self.COMPONENTS,
                forms.field_name("10u"): self.variable("10u").pk,
                forms.field_name("10v"): self.variable("10v").pk,
            }
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("10u"), self.variable("10u"))
        self.assertIsNone(self.stored("wind_speed_10m"))
        self.assertIsNone(self.stored("wind_dir_10m"))

    def test_a_fault_in_a_row_out_of_sight_does_not_stop_the_save(self):
        response = self.post(**{self.WAY: self.SPEED, forms.field_name("10u"): self.variable("msl").pk})

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.stored("10u"))

    def test_a_refused_save_keeps_what_was_posted_out_of_sight(self):
        """So that choosing the other way again, before anything is saved, loses nothing."""
        response = self.remap("2t", self.variable("msl"), **{self.WAY: self.COMPONENTS})

        form = response.context["form"]
        self.assertEqual(str(form[forms.field_name("wind_speed_10m")].value()), str(self.variable("wind_speed_10m").pk))
        self.assertEqual(self.stored("wind_speed_10m"), self.variable("wind_speed_10m"))

    def test_taking_the_offer_brings_its_way_with_it(self):
        self.only_components()

        response = self.post(**{self.WAY: self.SPEED, forms.TAKE_OFFER_FIELD: "1"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("10u"), self.variable("10u"))
        self.assertEqual(self.stored("10v"), self.variable("10v"))

    def test_taking_the_offer_leaves_a_way_filled_on_the_page_alone(self):
        self.only_components()
        gust = self.variable("10fg")

        self.post(
            acknowledge=True,
            **{self.WAY: self.SPEED, forms.field_name("wind_speed_10m"): gust.pk, forms.TAKE_OFFER_FIELD: "1"},
        )

        self.assertEqual(self.stored("wind_speed_10m"), gust)
        self.assertIsNone(self.stored("10u"))


class WarningTests(MappingEditorMixin, TestCase):
    """The two suspicions, which block nothing and are not therefore silent.

    Both are legal mappings. What makes them worth raising is that each is also
    what a particular mistake looks like — and what makes them warnings rather
    than refusals is that neither is evidence enough to overrule an operator who
    means it.
    """

    def test_a_variable_filling_two_slots_is_not_saved_unacknowledged(self):
        response = self.remap("2d", self.variable("2t"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stored("2d"), self.variable("2d"))

    def test_the_warning_is_shown_rather_than_a_field_refusal(self):
        """On the acknowledgement, not on the slot: a refusal on the slot would
        say the mapping is wrong, and it is not — it is unusual."""
        response = self.remap("2d", self.variable("2t"))
        form = response.context["form"]

        self.assertNotIn(forms.field_name("2d"), form.errors)
        self.assertIn(forms.ACKNOWLEDGE_FIELD, form.errors)

    def test_the_warning_names_both_slots_and_what_they_would_publish(self):
        response = self.remap("2d", self.variable("2t"))

        self.assertContains(response, "dew_point_temperature_2m")

    def test_an_acknowledged_shared_variable_saves(self):
        response = self.remap("2d", self.variable("2t"), acknowledge=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2d"), self.variable("2t"))

    def kelvin_numbers_in_celsius(self):
        """A variable whose unit row says degC over a range only kelvin reaches.

        The unit check agrees with it, because the unit row is what the unit
        check reads. The declared range is the only thing left that disagrees,
        and core calls that a styling hint — which is exactly why this warns.
        """
        return Variable.objects.create(
            collection=self.collection,
            slug="t2m-restated",
            name="t2m-restated",
            unit=self.variable("2t").unit,
            source_unit=self.variable("2t").unit,
            value_min=200.0,
            value_max=320.0,
        )

    def test_a_declared_range_that_cannot_reach_the_slot_warns(self):
        response = self.remap("2t", self.kelvin_numbers_in_celsius())

        self.assertEqual(response.status_code, 200)
        self.assertIn(forms.ACKNOWLEDGE_FIELD, response.context["form"].errors)
        self.assertEqual(self.stored("2t"), self.variable("2t"))

    def test_an_acknowledged_odd_range_saves(self):
        odd = self.kelvin_numbers_in_celsius()

        response = self.remap("2t", odd, acknowledge=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2t"), odd)

    def test_a_range_retuned_under_a_saved_mapping_warns_without_blocking(self):
        """The mapping did not move — somebody restyled the variable it names.
        The page has to say so, and has no business stopping a submit that
        changed nothing over a change the operator being stopped did not make."""
        variable = self.variable("2t")
        variable.value_min, variable.value_max = 200.0, 320.0
        variable.save(update_fields=["value_min", "value_max"])

        self.assertEqual(self.post().status_code, 302)
        self.assertContains(self.client.get(self.url), "different unit")

    def test_an_ordinary_mapping_needs_no_acknowledgement(self):
        """The acknowledgement is not a box on every save — a page that asked
        for one unconditionally would be ticked without being read."""
        self.assertEqual(self.post().status_code, 302)

    def test_living_with_a_warning_is_not_re_asked_at_every_save(self):
        """A publication that has been deliberately mapped into a warned state
        is re-submitted unchanged afterwards — the page opened, read, saved.
        Asking again at each of those is how a rare box becomes furniture."""
        self.remap("2d", self.variable("2t"), acknowledge=True)

        response = self.post()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2d"), self.variable("2t"))

    def test_the_warning_is_still_shown_on_that_save(self):
        """Shown either way; what is conditional is being stopped by it. A
        warning that disappeared once acknowledged would leave the page claiming
        a mapping nobody had any remaining doubt about."""
        self.remap("2d", self.variable("2t"), acknowledge=True)

        response = self.client.get(self.url)

        self.assertContains(response, "dew_point_temperature_2m")
        self.assertIsNone(response.context["form"].acknowledgement)

    def test_moving_any_slot_asks_again(self):
        """Touching the mapping at all is reason enough: the warnings are about
        the mapping as a whole, and an operator editing one row is reading the
        rows around it."""
        self.remap("2d", self.variable("2t"), acknowledge=True)

        response = self.remap("tcc", None)

        self.assertEqual(response.status_code, 200)
        self.assertIn(forms.ACKNOWLEDGE_FIELD, response.context["form"].errors)

    def test_a_blank_slot_saves_and_asks_for_nothing(self):
        """A publication may be configured while its collection is still
        declaring its variables; that is incomplete, not suspicious."""
        response = self.remap("tcc", None)

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.stored("tcc"))


class GenerationTests(MappingEditorMixin, TestCase):
    """What the editor costs the publication's version, which has a ceiling.

    The generation is the low two digits of the published version and refuses to
    publish at ninety-nine. The editor posts all eight rows at every submit, so
    a form that counted submits rather than changes would spend the budget on
    doing nothing.
    """

    def test_a_submit_that_changed_no_mapping_raises_nothing(self):
        self.post()
        self.publication.refresh_from_db()

        self.assertEqual(self.publication.generation, 0)

    def test_a_remap_raises_the_generation_once(self):
        self.remap("tcc", None)
        self.publication.refresh_from_db()

        self.assertEqual(self.publication.generation, 1)

    def test_a_remap_asks_for_a_republish(self):
        """A raised generation nothing rebuilds is a correction that never
        reaches the bucket."""
        FortiPublication.objects.filter(pk=self.publication.pk).update(
            status=FortiPublication.Status.READY,
            published_version=1,
        )

        self.remap("tcc", None)
        self.publication.refresh_from_db()

        self.assertEqual(self.publication.status, FortiPublication.Status.STALE)


class MatchOfferTests(MappingEditorMixin, TestCase):
    """The slug match, offered on a blank slot and applied only when asked.

    A publication configured before its collection declared its variables keeps
    its blank rows: ADR 0004 re-matches nothing, because a blank row is an edit
    like any other. When the variables arrive conventionally named, the page
    offers the match instead — naming the rows it would fill — and applying it is
    an ordinary save, with every refusal and warning an ordinary save has.
    """

    def setUp(self):
        super().setUp()
        # Blanked by update rather than through the form: this is the state a
        # publication seeded ahead of its variables is in, and reaching it
        # through the form would raise the generation the tests below count.
        self.publication.variable_mappings.filter(slot__in=["2t", "tcc"]).update(variable=None)

    def apply(self, **kwargs):
        return self.post(**{forms.TAKE_OFFER_FIELD: "1", **kwargs})

    def offer(self):
        return self.client.get(self.url).context["form"].offer

    def variable_like(self, slug, like):
        """A ninth variable in the unit of one of the eight, and not named after
        any slot — so nothing offers it, and only a hand can put it in a row."""
        return Variable.objects.create(
            collection=self.collection,
            slug=slug,
            name=slug,
            unit=self.variable(like).unit,
            source_unit=self.variable(like).unit,
            value_min=-100,
            value_max=2000,
        )

    def rename_both_matches(self):
        """The collection names its variables its own way after all."""
        Variable.objects.filter(pk=self.variable("2t").pk).update(slug="temperature-2m")
        Variable.objects.filter(pk=self.variable("tcc").pk).update(slug="cloud-cover")

    def in_the_wrong_unit(self, slug):
        """Bytes in hectopascals, which no slot ``2t`` or ``tcc`` can read."""
        restate_source_unit(self.variable(slug), "hPa")

    def test_the_offer_names_the_blank_slots_it_would_fill(self):
        response = self.client.get(self.url)
        offer = response.context["form"].offer

        self.assertEqual(offer.slots, ("2t", "tcc"))
        self.assertIn("2t and tcc", offer.sentence)
        self.assertContains(response, offer.sentence)
        self.assertContains(response, forms.TAKE_OFFER_FIELD)

    def test_there_is_no_offer_when_every_slot_is_filled(self):
        self.publication.variable_mappings.filter(slot="2t").update(variable=self.variable("2t"))
        self.publication.variable_mappings.filter(slot="tcc").update(variable=self.variable("tcc"))

        response = self.client.get(self.url)

        self.assertIsNone(response.context["form"].offer)
        self.assertNotContains(response, forms.TAKE_OFFER_FIELD)

    def test_there_is_no_offer_when_no_blank_slot_has_a_match(self):
        """A collection naming its variables its own way is exactly what the
        match cannot help with, and a button that fills nothing reads as broken."""
        self.rename_both_matches()

        response = self.client.get(self.url)

        self.assertIsNone(response.context["form"].offer)
        self.assertNotContains(response, forms.TAKE_OFFER_FIELD)

    def test_a_match_in_the_wrong_unit_is_not_offered(self):
        """Offered, it could only be refused — and a refusal on applying refuses
        the whole save, the rows that would have been fine with it. An offer
        that cannot succeed as offered is a button that reads as broken."""
        self.in_the_wrong_unit("2t")

        self.assertEqual(self.offer().slots, ("tcc",))

    def test_there_is_no_offer_when_every_match_is_in_the_wrong_unit(self):
        self.in_the_wrong_unit("2t")
        Variable.objects.filter(pk=self.variable("tcc").pk).update(slug="cloud-cover")

        self.assertIsNone(self.offer())

    def test_applying_it_leaves_a_wrong_unit_match_blank(self):
        self.in_the_wrong_unit("2t")

        self.assertEqual(self.apply().status_code, 302)

        self.assertIsNone(self.stored("2t"))
        self.assertEqual(self.stored("tcc"), self.variable("tcc"))

    def test_applying_it_fills_the_blank_slots(self):
        response = self.apply()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2t"), self.variable("2t"))
        self.assertEqual(self.stored("tcc"), self.variable("tcc"))

    def test_applying_it_never_overwrites_a_filled_slot(self):
        """Filled with a variable whose slug is not the slot's — the case a
        re-match would most plausibly "correct", and the one it must not."""
        dewpoint = self.variable_like("dewpoint", like="2d")
        self.publication.variable_mappings.filter(slot="2d").update(variable=dewpoint)

        self.assertEqual(self.offer().slots, ("2t", "tcc"))
        self.assertEqual(self.apply().status_code, 302)
        self.assertEqual(self.stored("2d"), dewpoint)

    def test_a_slot_chosen_on_the_page_is_not_overwritten_by_applying(self):
        """Blank when the page was rendered, chosen before the button was
        pressed: the choice is the newer decision."""
        chosen = self.variable_like("air-temperature", like="2t")

        self.apply(**{forms.field_name("2t"): chosen.pk})

        self.assertEqual(self.stored("2t"), chosen)
        self.assertEqual(self.stored("tcc"), self.variable("tcc"))

    def test_a_slot_with_no_match_stays_blank_and_incomplete(self):
        Variable.objects.filter(pk=self.variable("tcc").pk).update(slug="cloud-cover")

        self.assertEqual(self.apply().status_code, 302)

        self.assertEqual(self.stored("2t"), self.variable("2t"))
        self.assertIsNone(self.stored("tcc"))
        self.assertContains(self.client.get(self.url), forms.INCOMPLETE_LABEL)

    def test_applying_it_raises_the_generation_once_per_slot_it_moved(self):
        self.apply()
        self.publication.refresh_from_db()

        self.assertEqual(self.publication.generation, 2)

    def test_applying_it_with_nothing_to_fill_raises_nothing(self):
        self.rename_both_matches()

        self.assertEqual(self.apply().status_code, 302)
        self.publication.refresh_from_db()

        self.assertEqual(self.publication.generation, 0)

    def test_the_unit_refusal_still_applies(self):
        """To the rows chosen by hand on the same submit: taking the offer is a
        save, and a save refuses a wrong unit wherever it came from."""
        by_hand = self.variable_like("t2m-pressure", like="2t")
        self.in_the_wrong_unit("t2m-pressure")

        response = self.apply(**{forms.field_name("2t"): by_hand.pk})

        self.assertEqual(response.status_code, 200)
        self.assertIn(forms.field_name("2t"), response.context["form"].errors)
        self.assertIsNone(self.stored("2t"))
        self.assertIsNone(self.stored("tcc"))

    def test_the_warnings_and_the_acknowledgement_still_apply(self):
        Variable.objects.filter(pk=self.variable("2t").pk).update(value_min=200.0, value_max=320.0)

        response = self.apply()

        self.assertEqual(response.status_code, 200)
        self.assertIn(forms.ACKNOWLEDGE_FIELD, response.context["form"].errors)
        self.assertIsNone(self.stored("2t"))

        response = self.apply(acknowledge=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored("2t"), self.variable("2t"))

    def test_a_refused_application_shows_the_rows_it_filled(self):
        """So the acknowledgement is given for the mapping on the page, and the
        plain Save that follows it posts what was offered."""
        Variable.objects.filter(pk=self.variable("2t").pk).update(value_min=200.0, value_max=320.0)

        form = self.apply().context["form"]

        self.assertEqual(str(form[forms.field_name("2t")].value()), str(self.variable("2t").pk))

    def test_an_ordinary_save_re_matches_nothing(self):
        """ADR 0004: a blank row left blank stays blank. Only the button fills."""
        self.assertEqual(self.post().status_code, 302)

        self.assertIsNone(self.stored("2t"))
        self.assertIsNone(self.stored("tcc"))


class CollectionChangeTests(MappingEditorMixin, TestCase):
    """A filled mapping is the collection's, and cannot follow it elsewhere.

    The eight rows name variables of one collection and the model refuses a
    variable from another, so a publication re-pointed at a second collection
    holds eight rows that cannot be saved and cannot be published — a state
    reachable before the mapping was editable and invisible until the next run.

    This is the publication form's rule, not the mapping page's: only the form
    has both facts in hand — the collection being chosen and the slots already
    filled from the one it has.
    """

    def post(self, **overrides):
        collection = overrides.pop("collection", self.collection)
        body = publication_payload(collection, slug=self.publication.slug, **overrides)
        return self.client.post(reverse(EDIT_URL, args=[self.publication.pk]), body)

    def test_repointing_a_filled_publication_is_refused(self):
        elsewhere = make_collection(slug="other-surface")

        response = self.post(collection=elsewhere.pk)

        self.assertEqual(response.status_code, 200)
        self.assertIn("collection", response.context["form"].errors)
        self.publication.refresh_from_db()
        self.assertEqual(self.publication.collection, self.collection)

    def test_repointing_an_unmapped_publication_is_allowed(self):
        """Configured ahead of the data and pointed at the wrong collection is
        an ordinary mistake with nothing yet to strand."""
        elsewhere = make_collection(slug="other-surface")
        self.publication.variable_mappings.update(variable=None)

        response = self.post(collection=elsewhere.pk)

        self.assertEqual(response.status_code, 302)
        self.publication.refresh_from_db()
        self.assertEqual(self.publication.collection, elsewhere)


class WhereASaveLandsTests(TestCase):
    """Three saves, three destinations, one rule: the operator is taken to the
    page that shows the consequence of what they just did.

    A creation has just seeded eight rows by auto-match, and whether it found
    eight or five is a thing only the operator can judge — so it lands on the
    mapping page. An edit and a mapping save both land on the inspect page,
    whose readiness is the answer to the question every save ends with.
    """

    def setUp(self):
        dial_org(self.client)
        self.client.force_login(make_user("saver", superuser=True))
        self.collection = make_collection()

    def test_creating_a_publication_lands_on_its_mapping_page(self):
        response = self.client.post(reverse(ADD_URL), publication_payload(self.collection, slug="kenya"))

        publication = FortiPublication.objects.get(slug="kenya")
        self.assertRedirects(response, reverse(MAPPING_URL, args=[publication.pk]), fetch_redirect_response=False)

    def test_editing_a_publication_lands_on_its_inspect_page(self):
        publication = make_publication(self.collection)

        response = self.client.post(
            reverse(EDIT_URL, args=[publication.pk]),
            publication_payload(self.collection, slug=publication.slug, north=6.0),
        )

        self.assertRedirects(response, reverse(INSPECT_URL, args=[publication.pk]), fetch_redirect_response=False)


class MenuTests(TestCase):
    """Reached from core's Publications group, and from nowhere else.

    Core strips the Snippets menu, so a snippet with no menu hook of its own is
    a page nothing links to — which is what this publication was. The entry is
    "Forti", under a heading already called Publications; the page keeps the
    longer name, which it carries without a parent.
    """

    def _request(self):
        from django.test import RequestFactory

        request = RequestFactory().get("/admin/")
        request.user = make_user("menu-reader", superuser=True)
        return request

    def test_forti_is_registered_into_the_publications_group(self):
        from wagtail import hooks

        from georiva.core.menus import PUBLICATIONS_MENU_HOOK

        items = [fn() for fn in hooks.get_hooks(PUBLICATIONS_MENU_HOOK)]
        forti = next((item for item in items if str(item.label) == "Forti"), None)

        self.assertIsNotNone(forti)
        self.assertEqual(forti.url, reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:list"))

    def test_the_child_is_forti_and_not_the_page_heading(self):
        """The group's presence and place are core's tests; what is this
        plugin's is the one word it puts there."""
        from georiva.core.menus import publications_menu

        children = [str(i.label) for i in publications_menu.menu_items_for_request(self._request())]

        self.assertIn("Forti", children)
        self.assertNotIn("Forti publications", children)


class ServingStatusMenuTests(TestCase):
    """Forecast serving status is how the instance is deployed: Settings › Instance, for superusers."""

    def _request(self, superuser):
        from django.test import RequestFactory

        request = RequestFactory().get("/admin/")
        request.user = make_user(f"reader-{superuser}", superuser=superuser)
        return request

    def _labels(self, menu, request):
        return [str(item.label) for item in menu.menu_items_for_request(request)]

    def test_it_sits_in_the_instance_group_not_loose_in_settings(self):
        from wagtail.admin.menu import settings_menu

        from georiva.core.menus import instance_menu

        request = self._request(superuser=True)
        self.assertIn("Forecast serving status", self._labels(instance_menu, request))
        self.assertNotIn("Forecast serving status", self._labels(settings_menu, request))

    def test_it_comes_after_cores_own_instance_entries(self):
        from georiva.core.menus import instance_menu

        request = self._request(superuser=True)
        items = sorted(instance_menu.menu_items_for_request(request), key=lambda item: item.order)
        self.assertEqual(str(items[-1].label), "Forecast serving status")

    def test_a_non_superuser_does_not_see_it(self):
        from georiva.core.menus import instance_menu

        self.assertNotIn("Forecast serving status", self._labels(instance_menu, self._request(superuser=False)))
