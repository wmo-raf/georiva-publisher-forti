"""``PublicationFailed``: a publish that failed is on the run's Timeline (georiva#845).

Driven the way production runs it: the run closes, the receiver dispatches, and
the task runs on the far side of the queue with only what its headers carried —
so the failed event is proven to land in the chain of the run it was publishing,
not in one the test happened to be standing in.
"""

from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

from georiva.events.tasks import context_to_headers
from georiva_publisher_forti import publisher, tasks
from georiva_publisher_forti.models import ACTOR, FortiPublication, PublicationFailed, PublicationWritten

from .test_events import ChainTestCase

ERROR = "the bucket said no"


class FailedPublishTestCase(ChainTestCase):
    def fail_from_a_close(self, error=None):
        """The run closes and its publish fails writing to the bucket."""
        capture = self.dispatching()
        closed = self.reopen_and_close()
        with patch.object(publisher, "stage_version", side_effect=error or RuntimeError(ERROR)):
            capture.run_all()
        return closed

    def attempt(self):
        return self.reread().build_logs.get(kind="build")


class RecordedTests(FailedPublishTestCase):
    def test_a_failed_publish_writes_one_failed_event_in_the_run_s_chain(self):
        closed = self.fail_from_a_close()

        self.assertEqual(self.reread().status, FortiPublication.Status.FAILED)
        failed = PublicationFailed.objects.get()
        self.assertEqual(failed.correlation_id, closed.correlation_id)
        self.assertEqual(failed.organisation_id, self.organisation.pk)
        self.assertEqual(failed.outcome_class, "failed")
        self.assertEqual(failed.error, ERROR)
        self.assertFalse(PublicationWritten.objects.exists())

    def test_it_names_the_publication_and_the_attempt(self):
        self.fail_from_a_close()

        failed = PublicationFailed.objects.get()
        publication = self.reread()
        self.assertEqual(failed.publication_id, publication.pk)
        self.assertEqual(failed.publication_slug, publication.slug)
        self.assertEqual(failed.area_key, publication.area_key)
        self.assertEqual(failed.collection_slug, self.collection.slug)
        self.assertEqual(failed.catalog_slug, self.collection.catalog.slug)
        self.assertEqual(failed.build_attempt_id, self.attempt().pk)

    def test_a_successful_publish_writes_only_publication_written(self):
        capture = self.dispatching()
        self.reopen_and_close()
        capture.run_all()

        self.assertEqual(PublicationWritten.objects.count(), 1)
        self.assertFalse(PublicationFailed.objects.exists())

    def test_a_publish_with_no_data_is_not_a_failure(self):
        """NO_DATA waits for a run to close; nobody has anything to fix."""
        from georiva_publisher_forti.planner import NothingToPublish

        self.fail_from_a_close(error=NothingToPublish("no closed run"))

        self.assertEqual(self.reread().status, FortiPublication.Status.NO_DATA)
        self.assertFalse(PublicationFailed.objects.exists())

    def test_a_blocked_publish_is_not_a_failure(self):
        """Blocked by its configuration (ADR 0054): a sibling event's, not this one's."""
        from georiva.core.build_discipline import BuildBlocked

        self.fail_from_a_close(error=BuildBlocked("the collection is internal"))

        self.assertEqual(self.reread().status, FortiPublication.Status.BLOCKED)
        self.assertFalse(PublicationFailed.objects.exists())

    def test_a_publish_run_by_hand_records_its_failure_in_a_chain_of_its_own(self):
        """No context on the far side (a shell, a test): the failure is still a fact."""
        with patch.object(publisher, "stage_version", side_effect=RuntimeError(ERROR)):
            tasks.publish_forti_area.run(self.publication.pk)

        failed = PublicationFailed.objects.get()
        self.assertEqual(failed.actor, ACTOR)
        self.assertEqual(failed.organisation_id, self.organisation.pk)

    def test_deleting_the_attempt_leaves_the_event_without_a_link(self):
        self.fail_from_a_close()
        self.attempt().delete()

        failed = PublicationFailed.objects.get()
        self.assertIsNone(failed.subject_url())


@override_settings(GEORIVA_TASK_CONTEXT_MODE="strict")
class FailedBeforeItStartedTests(FailedPublishTestCase):
    """A publish task that raised before its build started: core's task base
    released the claim and logged the attempt, and the failure is still on the
    run's Timeline (georiva#845)."""

    def fail_before_starting(self, with_headers=True):
        capture = self.dispatching()
        closed = self.reopen_and_close()
        [(args, context)] = capture.dispatched
        headers = context_to_headers(context) if with_headers else {}
        with patch.object(tasks, "stand_down", side_effect=RuntimeError("the database went away")):
            tasks.publish_forti_area.apply(args=args, headers=headers)
        return closed

    def test_it_writes_a_failed_event_in_the_run_s_chain_naming_the_attempt(self):
        closed = self.fail_before_starting()

        self.assertEqual(self.reread().status, FortiPublication.Status.FAILED)
        failed = PublicationFailed.objects.get()
        self.assertEqual(failed.correlation_id, closed.correlation_id)
        self.assertIn("the database went away", failed.error)
        self.assertEqual(failed.build_attempt_id, self.attempt().pk)

    def test_its_attempt_carries_the_correlation_of_the_run_s_chain(self):
        closed = self.fail_before_starting()

        self.assertEqual(self.attempt().correlation_id, closed.correlation_id)

    def test_a_task_refused_for_want_of_context_still_writes_a_failed_event(self):
        self.fail_before_starting(with_headers=False)

        failed = PublicationFailed.objects.get()
        self.assertIn("MissingTaskContext", failed.error)
        self.assertEqual(failed.organisation_id, self.organisation.pk)
        self.assertEqual(failed.build_attempt_id, self.attempt().pk)
        self.assertIsNone(self.attempt().correlation_id)


class SeenTests(FailedPublishTestCase):
    def sign_in(self, username="amina", org_slug=None):
        from georiva.organisations.testing import dial_org

        from .factories import make_org_admin

        org_slug = org_slug or self.organisation.slug
        self.client.force_login(make_org_admin(username, org_slug=org_slug))
        dial_org(self.client, org_slug)

    def test_it_is_on_the_run_s_timeline_linking_to_the_build_page(self):
        closed = self.fail_from_a_close()
        self.sign_in()

        response = self.client.get(reverse("events_timeline", args=[closed.correlation_id]))

        rows = [
            row.entry
            for row in response.context["layout"].rows
            if row.entry.event_type == PublicationFailed._meta.label_lower
        ]
        self.assertEqual(len(rows), 1)
        build_page = reverse("forti_publication_build", args=[self.publication.pk, self.attempt().pk])
        self.assertEqual(rows[0].row.subject_url, build_page)
        self.assertContains(response, build_page)
        self.assertContains(response, ERROR)

    def test_the_build_page_it_links_to_opens(self):
        self.fail_from_a_close()
        self.sign_in()

        response = self.client.get(PublicationFailed.objects.get().subject_url())

        self.assertEqual(response.status_code, 200)

    def test_it_is_on_the_failures_page_grouped_under_its_publication(self):
        self.fail_from_a_close()
        self.sign_in()

        response = self.client.get(reverse("events_failures"))

        (row,) = response.context["rows"]
        self.assertEqual(row.event.pk, PublicationFailed.objects.get().pk)
        self.assertContains(response, ERROR)
        group = row.event.failure_group()
        self.assertEqual(group.label, self.publication.slug)

    def test_another_organisation_does_not_see_it(self):
        from .factories import make_collection

        closed = self.fail_from_a_close()
        make_collection(org_slug="other-org")
        self.sign_in("outsider", org_slug="other-org")

        self.assertEqual(
            self.client.get(reverse("events_timeline", args=[closed.correlation_id])).status_code,
            404,
        )
        self.assertEqual(list(self.client.get(reverse("events_failures")).context["rows"]), [])
