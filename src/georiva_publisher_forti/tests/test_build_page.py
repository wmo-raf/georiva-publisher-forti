"""One publish attempt, on a page of its own (core #842, ADR 0055 §1, §6).

The attempt row exists from the moment the build starts, so the page can be
opened while a publish runs, after it succeeded and after it failed — the three
states asserted below. The publishes are real ones, run through the task on the
far side of the queue hop against the on-disk fixtures, because what the page
links to — the run's Timeline — is only right if the Correlation survived that
hop onto the row.
"""

from unittest.mock import patch

from django.urls import reverse

from georiva.core.build_discipline import build_attempt
from georiva.events.testing import event_context
from georiva.organisations.testing import dial_org
from georiva_publisher_forti import publisher
from georiva_publisher_forti.models import FortiPublication, FortiPublicationBuildLog

from .factories import make_collection, make_org_admin, make_publication, make_user
from .test_events import ChainTestCase

BUILD_URL = "forti_publication_build"


class BuildPageTestCase(ChainTestCase):
    def setUp(self):
        super().setUp()
        dial_org(self.client, self.organisation.slug)

    def publish_from_a_close(self):
        capture = self.dispatching()
        closed = self.reopen_and_close()
        capture.run_all()
        return closed

    def page(self, attempt, publication=None):
        publication = publication or self.publication
        return self.client.get(reverse(BUILD_URL, args=[publication.pk, attempt.pk]))

    def sign_in(self, user=None):
        self.client.force_login(user or make_org_admin("amina"))


class AttemptRecordingTests(BuildPageTestCase):
    def test_a_publish_is_one_attempt_in_the_chain_of_the_run_that_closed(self):
        closed = self.publish_from_a_close()

        attempt = FortiPublicationBuildLog.objects.get()
        self.assertEqual(attempt.outcome, FortiPublicationBuildLog.Outcome.SUCCESS)
        self.assertEqual(attempt.correlation_id, closed.correlation_id)
        self.assertIsNotNone(attempt.finished_at)


class BuildPageTests(BuildPageTestCase):
    def test_a_successful_publish_shows_what_it_did_and_links_to_its_timeline(self):
        closed = self.publish_from_a_close()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.page(attempt)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, ">published</span>")
        self.assertContains(response, "objects written")
        self.assertContains(response, str(attempt.version))
        self.assertContains(response, reverse("events_timeline", args=[closed.correlation_id]))

    def test_a_failed_publish_shows_its_error(self):
        capture = self.dispatching()
        self.reopen_and_close()
        with patch.object(publisher, "publish", side_effect=RuntimeError("the bucket said no")):
            capture.run_all()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.page(attempt)

        self.assertEqual(self.reread().status, FortiPublication.Status.FAILED)
        self.assertContains(response, ">failed</span>")
        self.assertContains(response, "the bucket said no")

    def test_a_publish_in_progress_is_shown_as_running(self):
        self.sign_in()

        with event_context(organisation_id=self.organisation.pk) as context:
            with build_attempt(FortiPublicationBuildLog, self.publication):
                attempt = FortiPublicationBuildLog.objects.get()
                response = self.page(attempt)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, ">running</span>")
        self.assertContains(response, reverse("events_timeline", args=[context.correlation_id]))

    def test_an_attempt_outside_any_chain_offers_no_timeline(self):
        with build_attempt(FortiPublicationBuildLog, self.publication):
            pass
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.page(attempt)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "/events/timeline/")

    def test_the_publish_history_links_to_the_page(self):
        self.publish_from_a_close()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.client.get(
            reverse("wagtailsnippets_georiva_publisher_forti_fortipublication:inspect", args=[self.publication.pk])
        )

        self.assertContains(response, reverse(BUILD_URL, args=[self.publication.pk, attempt.pk]))


class ScopeTests(BuildPageTestCase):
    def theirs(self):
        publication = make_publication(make_collection(slug="gfs-surface", org_slug="other-org"), slug="gfs")
        with build_attempt(FortiPublicationBuildLog, publication):
            pass
        return publication, FortiPublicationBuildLog.objects.get(publication=publication)

    def test_another_organisation_s_build_is_not_found(self):
        publication, attempt = self.theirs()
        self.sign_in()

        self.assertEqual(self.page(attempt, publication).status_code, 404)

    def test_a_build_is_not_reachable_under_another_publication(self):
        """The attempt's pk alone is not the address: under a publication it is
        not an attempt of, it is not found even inside the organisation."""
        _, attempt = self.theirs()
        self.sign_in()

        self.assertEqual(self.page(attempt, self.publication).status_code, 404)

    def test_the_instance_admin_can_open_it(self):
        publication, attempt = self.theirs()
        self.sign_in(make_user("root", superuser=True, org_slug="other-org"))
        dial_org(self.client, "other-org")

        self.assertEqual(self.page(attempt, publication).status_code, 200)
