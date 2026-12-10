"""The "Now" line: what this publication is doing at this moment, and why.

The inspect page used to answer "is it publishing?" with a status word and an
error that cleared itself. The 2026-11-30 publication sat behind a `failed` that
retried every five minutes and, later, a `building` nobody held. The line is
built from the row's status and claim (``now.report``) and tested here state by
state; the template only prints it.
"""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from georiva.core.models import Catalog, Collection
from georiva.core.views.catalog_settings import catalog_settings
from georiva.core.views.collection_settings import collection_settings
from georiva.organisations.testing import dial_org
from georiva_publisher_forti import now
from georiva_publisher_forti.models import FortiPublication, FortiPublicationBuildLog

from .factories import make_collection, make_org_admin, make_publication

INSPECT_URL = "wagtailsnippets_georiva_publisher_forti_fortipublication:inspect"


class NowTestCase(TestCase):
    def setUp(self):
        self.collection = make_collection()
        self.publication = make_publication(self.collection)

    def set(self, **fields):
        FortiPublication.objects.filter(pk=self.publication.pk).update(**fields)
        self.publication.refresh_from_db()

    def now(self):
        return now.report(FortiPublication.objects.get(pk=self.publication.pk))


class NowLineTests(NowTestCase):
    def test_a_publication_waiting_for_the_sweep_says_so(self):
        line = self.now()

        self.assertEqual(line.state, now.WAITING)
        self.assertIn("within a few minutes", line.sentence)

    def test_a_queued_publish_says_since_when(self):
        queued_at = timezone.now() - timedelta(minutes=3)
        self.set(status=FortiPublication.Status.BUILDING, locked_by="sweep-1a2b3c4d", locked_at=queued_at)

        line = self.now()

        self.assertEqual(line.state, now.QUEUED)
        self.assertEqual(line.since, queued_at)
        self.assertIn("Queued", line.sentence)

    def test_a_running_publish_carries_its_attempt(self):
        """The running attempt is what forti#56 links the line to."""
        self.set(status=FortiPublication.Status.BUILDING, locked_by="celery-abc", locked_at=timezone.now())
        attempt = FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)

        line = self.now()

        self.assertEqual(line.state, now.RUNNING)
        self.assertEqual(line.attempt, attempt)
        self.assertEqual(line.since, attempt.started_at)
        self.assertEqual(line.claim, "celery-abc")
        self.assertIn("Publishing since", line.sentence)

    def test_a_running_publish_carries_the_attempt_of_its_own_claim(self):
        """Not a row left running by an earlier claim nobody completed."""
        self.set(status=FortiPublication.Status.BUILDING, locked_by="celery-old", locked_at=timezone.now())
        FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)
        self.set(locked_by="celery-new")
        current = FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)
        FortiPublicationBuildLog.objects.filter(pk=current.pk).update(started_at=timezone.now() - timedelta(hours=1))

        self.assertEqual(self.now().attempt, current)

    def test_a_claim_nobody_answers_for_is_not_called_running(self):
        """A worker restart left the row BUILDING under a dead claim, and the
        page said "being published right now". It was not."""
        self.set(
            status=FortiPublication.Status.BUILDING,
            locked_by="celery-abc",
            locked_at=timezone.now() - timedelta(minutes=10),
        )

        line = self.now()

        self.assertEqual(line.state, now.ABANDONED)
        self.assertIn("stopped answering", line.sentence)
        self.assertTrue(line.can_republish)

    def test_a_blocked_publication_says_why_and_where_to_fix_it(self):
        self.publication.variable_mappings.filter(slot="2t").update(variable=None)
        self.set(status=FortiPublication.Status.BLOCKED, blocked_because="2t is not set.")

        line = self.now()

        self.assertEqual(line.state, now.BLOCKED)
        self.assertIn("Blocked: 2t is not set.", line.sentence)
        self.assertEqual(line.fix.url, reverse("forti_publication_mapping", args=[self.publication.pk]))
        self.assertEqual(line.fix.label, "Edit variables")
        self.assertFalse(line.can_republish)

    def test_a_collection_that_blocks_is_fixed_on_the_collection(self):
        Collection.objects.filter(pk=self.collection.pk).update(visibility=Collection.Visibility.PRIVATE)
        self.set(status=FortiPublication.Status.BLOCKED, blocked_because="not public")

        line = self.now()

        self.assertEqual(line.fix.label, "Collection settings")
        self.assertEqual(line.fix.url, collection_settings.tab_url(self.collection, "publishing"))

    def test_a_switched_off_catalog_is_fixed_on_the_catalogs_settings(self):
        catalog = self.collection.catalog
        Catalog.objects.filter(pk=catalog.pk).update(is_active=False)
        self.set(status=FortiPublication.Status.BLOCKED, blocked_because="switched off")

        line = self.now()

        self.assertEqual(line.fix.label, "Catalog settings")
        self.assertEqual(line.fix.url, catalog_settings.tab_url(catalog, "describe"))

    def test_a_collection_that_is_not_a_forecast_leads_to_the_collection_page(self):
        # Whether a collection is a forecast is fixed when it is created: no tab changes it.
        Collection.objects.filter(pk=self.collection.pk).update(is_forecast=False)
        self.set(status=FortiPublication.Status.BLOCKED, blocked_because="not a forecast")

        line = self.now()

        self.assertEqual(line.fix.label, "Open collection")
        self.assertEqual(line.fix.url, reverse("collection_items_list", args=[self.collection.pk]))

    def test_a_failure_says_when_what_and_the_next_retry(self):
        self.publication.mark_failed("the grid moved")
        FortiPublicationBuildLog.record(
            self.publication,
            FortiPublicationBuildLog.Kind.BUILD,
            FortiPublicationBuildLog.Outcome.FAILURE,
            timezone.now(),
            error="the grid moved",
        )

        line = self.now()

        self.assertEqual(line.state, now.FAILED)
        self.assertIn("Last attempt failed at", line.sentence)
        self.assertIn("the grid moved", line.sentence)
        self.assertIn("next retry at", line.sentence)
        self.publication.refresh_from_db()
        self.assertEqual(line.retry_after, self.publication.retry_after)

    def test_a_publication_with_nothing_to_publish_says_what_it_waits_for(self):
        FortiPublicationBuildLog.record(
            self.publication,
            FortiPublicationBuildLog.Kind.BUILD,
            FortiPublicationBuildLog.Outcome.NO_DATA,
            timezone.now(),
            error="ifs-surface has no closed run.",
        )
        self.publication.mark_no_data()

        line = self.now()

        self.assertEqual(line.state, now.NO_DATA)
        self.assertIn("ifs-surface has no closed run.", line.sentence)

    def test_a_disabled_publication_says_so_whatever_its_status(self):
        self.set(is_enabled=False)

        self.assertEqual(self.now().state, now.DISABLED)


class ServingLineTests(NowTestCase):
    def test_nothing_published_yet_is_not_a_config_error(self):
        self.assertEqual(
            self.now().serving,
            "Nothing published yet — the Forti services start after the first publish.",
        )

    def test_a_published_publication_names_its_version(self):
        self.set(status=FortiPublication.Status.READY, published_version=2026113000, built_at=timezone.now())

        self.assertIn("2026113000", self.now().serving)


class InspectPageTests(NowTestCase):
    """What the inspect page shows of the line, and of Republish beside it."""

    def setUp(self):
        super().setUp()
        dial_org(self.client)
        self.client.force_login(make_org_admin("org-admin"))
        self.url = reverse(INSPECT_URL, args=[self.publication.pk])
        self.republish = reverse("forti_publication_queue_rebuild", args=[self.publication.pk])

    def test_a_blocked_publication_shows_the_reason_and_the_fix_instead_of_republish(self):
        self.publication.variable_mappings.filter(slot="2t").update(variable=None)
        self.set(status=FortiPublication.Status.BLOCKED, blocked_because="2t is not set.")

        response = self.client.get(self.url)

        self.assertContains(response, "Blocked: 2t is not set.")
        self.assertContains(response, "Edit variables")
        self.assertNotContains(response, self.republish)

    def test_a_publication_that_could_publish_offers_republish(self):
        response = self.client.get(self.url)

        self.assertContains(response, self.republish)
        self.assertContains(response, "the Forti services start after the first publish")

    def test_a_running_publish_shows_since_when_and_no_republish(self):
        self.set(status=FortiPublication.Status.BUILDING, locked_by="celery-abc", locked_at=timezone.now())
        FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)

        response = self.client.get(self.url)

        self.assertContains(response, "Publishing since")
        self.assertNotContains(response, self.republish)

    def test_a_running_publish_links_the_line_to_its_build(self):
        self.set(status=FortiPublication.Status.BUILDING, locked_by="celery-abc", locked_at=timezone.now())
        attempt = FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)
        build = reverse("forti_publication_build", args=[self.publication.pk, attempt.pk])

        line = self.line(self.client.get(self.url))

        self.assertIn(f'href="{build}"', line)
        self.assertIn("Publishing since", line)

    def test_a_queued_publish_has_no_build_link(self):
        self.set(status=FortiPublication.Status.BUILDING, locked_by="sweep-1a2b3c4d", locked_at=timezone.now())

        line = self.line(self.client.get(self.url))

        self.assertIn("Queued since", line)
        self.assertNotIn("/builds/", line)

    def test_with_nothing_running_the_line_has_no_build_link(self):
        """The history still links the finished attempt; the line does not."""
        attempt = FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD)
        attempt.complete(FortiPublicationBuildLog.Outcome.SUCCESS)
        self.set(status=FortiPublication.Status.READY, built_at=timezone.now())
        build = reverse("forti_publication_build", args=[self.publication.pk, attempt.pk])

        response = self.client.get(self.url)

        self.assertContains(response, build)
        self.assertNotIn(build, self.line(response))

    def line(self, response):
        """The "Now" block alone — the history panel links every attempt."""
        html = response.content.decode()
        start = html.index('id="fi-now"')
        return html[start : html.index("</div>", start)]


class RepublishTests(NowTestCase):
    def setUp(self):
        super().setUp()
        dial_org(self.client)
        self.client.force_login(make_org_admin("org-admin"))
        self.url = reverse("forti_publication_queue_rebuild", args=[self.publication.pk])

    def messages(self, response):
        return " ".join(str(message) for message in response.wsgi_request._messages)

    def test_republishing_a_blocked_publication_says_why_not(self):
        self.publication.variable_mappings.filter(slot="2t").update(variable=None)

        response = self.client.post(self.url)

        self.assertIn("cannot be published yet", self.messages(response))
        self.assertEqual(FortiPublication.objects.get(pk=self.publication.pk).status, FortiPublication.Status.BLOCKED)

    def test_republishing_under_a_dead_claim_queues_it(self):
        self.set(
            status=FortiPublication.Status.BUILDING,
            locked_by="celery-abc",
            locked_at=timezone.now() - timedelta(minutes=10),
        )

        response = self.client.post(self.url)

        self.assertIn("will be republished within a few minutes", self.messages(response))


class ListPageTests(TestCase):
    def test_the_status_chip_and_filter_offer_blocked(self):
        dial_org(self.client)
        self.client.force_login(make_org_admin("org-admin"))
        publication = make_publication(make_collection())
        FortiPublication.objects.filter(pk=publication.pk).update(status=FortiPublication.Status.BLOCKED)

        response = self.client.get(
            reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:list"), {"status": "blocked"}
        )

        self.assertEqual([row.name for row in response.context["rows"]], [publication.slug])
        self.assertEqual(response.context["rows"][0].status.label, "Blocked")
        status = response.context["chip_groups_by_param"]["status"]
        self.assertEqual([(chip["key"], chip["count"], chip["on"]) for chip in status["chips"]], [("blocked", 1, True)])
