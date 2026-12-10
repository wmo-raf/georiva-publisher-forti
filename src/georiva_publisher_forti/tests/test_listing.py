"""The publications listing as a card listing: what a card says, its chips, sort and search.

What the residency on each card says, and that one status read serves the page, is in
test_panel.py with the panel it narrows; how the chips, sort and paging behave for any
card listing is core's (core/tests/test_card_listing.py).
"""

from datetime import timedelta

from bs4 import BeautifulSoup
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from georiva.organisations.testing import dial_org
from georiva_publisher_forti.models import FortiPublication

from .factories import make_collection, make_org_admin, make_publication, make_user
from .sink_isolation import TemporarySinkMixin

LIST_URL = "wagtailsnippets_georiva_publisher_forti_fortipublication:list"
Status = FortiPublication.Status


def _set(publication, **fields):
    FortiPublication.objects.filter(pk=publication.pk).update(**fields)


class ListingTests(TemporarySinkMixin, TestCase):
    def setUp(self):
        self.isolate_sink()
        dial_org(self.client)
        self.client.force_login(make_org_admin("org-admin"))
        self.url = reverse(LIST_URL)
        self.ready = make_publication(make_collection(slug="ifs-surface"), slug="ifs")
        self.failed = make_publication(make_collection(slug="gfs-surface"), slug="gfs")
        _set(self.ready, status=Status.READY, built_at=timezone.now() - timedelta(hours=3), published_version=12345678)
        _set(self.failed, status=Status.FAILED, error="The grid moved under the area.", visibility="private")

    def get(self, **params):
        return self.client.get(self.url, params)

    def names(self, **params):
        return [row.name for row in self.get(**params).context["rows"]]

    def card(self, response, slug):
        soup = BeautifulSoup(response.content, "html.parser")
        return soup.find("a", class_="gr-cards-card__link", string=slug).find_parent("li", class_="gr-cards-card")

    def test_what_needs_a_person_is_listed_first(self):
        self.assertEqual(self.names(), ["gfs", "ifs"])

    def test_a_card_opens_the_publications_inspect_page(self):
        card = self.card(self.get(), "ifs")
        inspect = reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:inspect", args=[self.ready.pk])
        self.assertEqual(card.find("a", class_="gr-cards-card__link")["href"], inspect)

    def test_a_failed_card_says_why_and_a_ready_one_does_not(self):
        response = self.get()
        self.assertEqual(
            self.card(response, "gfs").find(class_="gr-cards-card__reason").get_text(strip=True),
            "The grid moved under the area.",
        )
        self.assertIsNone(self.card(response, "ifs").find(class_="gr-cards-card__reason"))

    def test_a_card_says_what_it_last_built_and_published(self):
        response = self.get()
        built = " ".join(self.card(response, "ifs").find(class_="forti-card__build").get_text(" ", strip=True).split())
        self.assertIn("Built 3", built)
        # An identifier, never localised.
        self.assertIn("version 12345678", built)
        never = self.card(response, "gfs").find(class_="forti-card__build").get_text(" ", strip=True)
        self.assertIn("Never built", never)
        self.assertIn("not published yet", never)

    def test_a_card_names_its_collection_and_visibility(self):
        badges = self.card(self.get(), "gfs").select(".gr-badge")
        self.assertEqual([badge.get_text(strip=True) for badge in badges], ["Surface", "Private"])

    def test_a_disabled_publication_is_set_aside_and_listed_last(self):
        _set(self.failed, is_enabled=False)
        response = self.get()
        self.assertEqual([row.name for row in response.context["rows"]], ["ifs", "gfs"])
        card = self.card(response, "gfs")
        self.assertIn("gr-cards-card--inactive", card["class"])
        self.assertEqual(card.find(class_="gr-badge--dashed").get_text(strip=True), "Disabled")
        # Its last error is not its status any more.
        self.assertIsNone(card.find(class_="gr-cards-card__reason"))

    def test_status_chips_count_and_filter(self):
        _set(self.failed, is_enabled=False)
        response = self.get(status="disabled")
        status = response.context["chip_groups_by_param"]["status"]
        self.assertEqual({chip["key"]: chip["count"] for chip in status["chips"]}, {"ready": 1, "disabled": 1})
        self.assertEqual([row.name for row in response.context["rows"]], ["gfs"])

    def test_visibility_chips_count_within_the_status(self):
        response = self.get(status="failed")
        visibility = response.context["chip_groups_by_param"]["visibility"]
        self.assertEqual(visibility["all_count"], 1)
        self.assertEqual({chip["key"]: chip["count"] for chip in visibility["chips"]}, {"private": 1})

    def test_sorted_by_name_or_last_built(self):
        self.assertEqual(self.names(sort="name"), ["gfs", "ifs"])
        self.assertEqual(self.names(sort="last_built"), ["ifs", "gfs"])

    def test_search_reads_the_collection_too(self):
        self.assertEqual(self.names(q="gfs-surf"), ["gfs"])

    def test_an_operator_who_may_change_it_is_offered_variables_and_the_menu(self):
        card = self.card(self.get(), "ifs")
        hrefs = [a["href"] for a in card.find(class_="gr-cards-card__actions").find_all("a")]
        self.assertIn(reverse("forti_publication_mapping", args=[self.ready.pk]), hrefs)
        self.assertIn(
            reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:edit", args=[self.ready.pk]), hrefs
        )
        self.assertIn(
            reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:delete", args=[self.ready.pk]), hrefs
        )
        republish = card.find("form")
        self.assertEqual(republish["method"], "post")
        self.assertEqual(republish["action"], reverse("forti_publication_queue_rebuild", args=[self.ready.pk]))

    def test_an_operator_who_may_only_look_is_offered_nothing_to_change(self):
        viewer = make_user("viewer", superuser=False)
        group = Group.objects.create(name="viewers")
        group.permissions.add(
            Permission.objects.get(codename="access_admin", content_type__app_label="wagtailadmin"),
            Permission.objects.get(
                codename="view_fortipublication", content_type=ContentType.objects.get_for_model(FortiPublication)
            ),
        )
        viewer.groups.add(group)
        self.client.force_login(viewer)

        response = self.get()

        self.assertEqual(response.status_code, 200)
        actions = self.card(response, "ifs").find(class_="gr-cards-card__actions")
        self.assertEqual(actions.find_all(["a", "form", "button"]), [])

    def test_nothing_at_all_offers_to_add_one(self):
        FortiPublication.objects.all().delete()
        response = self.get()
        self.assertContains(response, "No publications yet.")
        self.assertContains(response, "Add your first publication")
