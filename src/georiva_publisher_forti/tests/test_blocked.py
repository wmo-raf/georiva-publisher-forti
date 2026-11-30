"""A publication that cannot publish until somebody changes something is BLOCKED.

Core's ADR 0054. A publication with a blank required slot was refused 946 times
in a week, once per sweep, each refusal a FAILED that the next sweep claimed
again. The reason is now asked *before* a claim — :meth:`blocked_reason`, read
from the same findings the Readiness section renders — and a blocked
publication costs one question per sweep, not a build and a log row.
"""

from unittest.mock import patch

from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from georiva.core.models import Collection
from georiva.events.context import new_context
from georiva.events.tasks import context_to_headers
from georiva.ingestion.models import RunIngestion
from georiva_publisher_forti import tasks
from georiva_publisher_forti.models import GENERATIONS_PER_REVISION, FortiPublication, FortiPublicationBuildLog
from georiva_publisher_forti.planner import plan

from .factories import make_collection, make_publication
from .test_admin import EDIT_URL, MappingEditorMixin, publication_payload
from .test_publisher import PublishTestCase


def blank(publication, *slots):
    publication.variable_mappings.filter(slot__in=slots).update(variable=None)


def messages_of(response) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def reread(publication):
    return FortiPublication.objects.get(pk=publication.pk)


class BlockedReasonTests(TestCase):
    def setUp(self):
        self.collection = make_collection()
        self.publication = make_publication(self.collection)

    def test_a_complete_public_publication_is_not_blocked(self):
        self.assertIsNone(self.publication.blocked_reason())

    def test_a_blank_required_slot_blocks_and_says_where_to_fix_it(self):
        blank(self.publication, "2t", "msl")

        reason = self.publication.blocked_reason()

        self.assertIn("2t and msl is not set", reason)
        self.assertIn("Variables page", reason)

    def test_a_collection_that_is_not_public_blocks(self):
        Collection.objects.filter(pk=self.collection.pk).update(visibility=Collection.Visibility.PRIVATE)

        self.assertIn("Only public collections", reread(self.publication).blocked_reason())

    def test_an_inactive_collection_blocks(self):
        Collection.objects.filter(pk=self.collection.pk).update(is_active=False)

        self.assertIn("switched off", reread(self.publication).blocked_reason())

    def test_an_inactive_catalog_blocks(self):
        catalog = self.collection.catalog
        type(catalog).objects.filter(pk=catalog.pk).update(is_active=False)

        self.assertIn("switched off", reread(self.publication).blocked_reason())

    def test_waiting_for_a_run_is_not_blocked(self):
        """No closed run resolves itself; only what a person must change blocks."""
        self.assertIsNone(self.publication.blocked_reason())


class SweepTests(TestCase):
    def setUp(self):
        self.collection = make_collection()
        self.publication = make_publication(self.collection)

    def sweep(self):
        with patch.object(tasks.publish_forti_area, "delay") as delay:
            tasks.sweep_forti_publications()
        return delay

    def test_a_blank_required_slot_is_blocked_with_no_build_and_no_log_per_sweep(self):
        blank(self.publication, "2t")

        for _ in range(3):
            delay = self.sweep()
            delay.assert_not_called()

        publication = reread(self.publication)
        self.assertEqual(publication.status, FortiPublication.Status.BLOCKED)
        self.assertIn("2t is not set", publication.blocked_because)
        self.assertEqual(publication.locked_by, "")
        self.assertFalse(FortiPublicationBuildLog.objects.exists())

    def test_making_the_collection_public_unblocks_at_the_next_sweep(self):
        """Somebody who changes the collection does not know the publication
        exists; the sweep asks again, and publishes in the same pass."""
        Collection.objects.filter(pk=self.collection.pk).update(visibility=Collection.Visibility.PRIVATE)
        self.sweep()
        self.assertEqual(reread(self.publication).status, FortiPublication.Status.BLOCKED)

        Collection.objects.filter(pk=self.collection.pk).update(visibility=Collection.Visibility.PUBLIC)
        delay = self.sweep()

        delay.assert_called_once()
        self.assertEqual(reread(self.publication).status, FortiPublication.Status.BUILDING)

    def test_a_failed_publication_waits_out_its_backoff(self):
        self.publication.mark_failed("the grid moved")

        self.sweep().assert_not_called()
        self.assertEqual(reread(self.publication).status, FortiPublication.Status.FAILED)


class PublishTaskTests(PublishTestCase):
    """The publish task, run as a worker runs it: claimed, then through the header hop."""

    def claimed(self):
        with patch.object(tasks.publish_forti_area, "delay") as delay:
            self.assertTrue(tasks.dispatch_publish(self.publication.pk))
        (pk, claim), _ = delay.call_args
        return pk, claim

    def run_task(self, pk, claim, context=True):
        headers = context_to_headers(new_context(actor="system:test")) if context else {}
        return tasks.publish_forti_area.apply(args=(pk, claim), headers=headers, throw=False)

    def test_a_refusal_met_during_the_build_blocks_rather_than_fails(self):
        """The mapping changed between the claim and the build: the planner's
        refusal is core's blocking refusal, so it is not retried every sweep."""
        pk, claim = self.claimed()
        blank(self.publication, "msl")

        self.run_task(pk, claim)

        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.BLOCKED)
        self.assertIn("msl", publication.blocked_because)
        self.assertEqual(publication.attempts, 0)
        log = FortiPublicationBuildLog.objects.get()
        self.assertEqual(log.outcome, FortiPublicationBuildLog.Outcome.BLOCKED)

    def test_a_refusal_the_readiness_does_not_name_fails_with_backoff(self):
        """The generation ceiling is lifted by the next run, not by a person, and
        the sweep's re-check could not see it — blocking would loop once a pass."""
        FortiPublication.objects.filter(pk=self.publication.pk).update(
            published_version=plan(self.publication).version, generation=GENERATIONS_PER_REVISION
        )
        pk, claim = self.claimed()

        self.run_task(pk, claim)

        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.FAILED)
        self.assertEqual(publication.attempts, 1)
        self.assertIsNotNone(publication.retry_after)

    def test_nothing_to_publish_parks_the_publication_until_data_arrives(self):
        RunIngestion.objects.filter(collection=self.collection).delete()
        pk, claim = self.claimed()

        self.run_task(pk, claim)

        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.NO_DATA)
        self.assertEqual(publication.locked_by, "")
        self.assertIn("no closed run", FortiPublicationBuildLog.objects.get().error)

    @override_settings(GEORIVA_TASK_CONTEXT_MODE="strict")
    def test_a_publish_refused_before_it_starts_releases_its_claim(self):
        """The 2026-11-30 case: dispatched with no event context, the task is
        refused before its body runs, and used to leave the row BUILDING."""
        pk, claim = self.claimed()

        result = self.run_task(pk, claim, context=False)

        self.assertTrue(result.failed())
        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.FAILED)
        self.assertEqual(publication.locked_by, "")
        self.assertIn("MissingTaskContext", publication.error)
        self.assertIn("MissingTaskContext", FortiPublicationBuildLog.objects.get().error)


class ConfigurationSaveTests(MappingEditorMixin, TestCase):
    """Saving the variables page or the publication form is the operator saying
    "try again now": it unblocks and resets the backoff (ADR 0054 §6)."""

    def test_saving_a_complete_mapping_unblocks_the_publication(self):
        variable = self.variable("2t")
        blank(self.publication, "2t")
        tasks.sweep_forti_publications()
        self.assertEqual(reread(self.publication).status, FortiPublication.Status.BLOCKED)

        response = self.remap("2t", variable)

        publication = reread(self.publication)
        self.assertEqual(publication.status, FortiPublication.Status.PENDING)
        self.assertEqual(publication.blocked_because, "")
        self.assertIn("will be published within a few minutes", messages_of(response))

    def test_saving_a_mapping_that_still_blocks_says_why(self):
        blank(self.publication, "2t")

        response = self.post()

        self.assertIn("cannot be published yet", messages_of(response))
        self.assertIn("2t is not set", messages_of(response))

    def test_saving_the_variables_page_resets_the_backoff(self):
        self.publication.mark_failed("the grid moved")
        self.publication.mark_failed("the grid moved")

        self.post()

        publication = reread(self.publication)
        self.assertEqual(publication.attempts, 0)
        self.assertIsNone(publication.retry_after)

    def test_saving_the_publication_form_resets_the_backoff(self):
        self.publication.mark_failed("the grid moved")

        response = self.client.post(
            reverse(EDIT_URL, args=[self.publication.pk]),
            publication_payload(self.collection, slug=self.publication.slug),
        )

        self.assertEqual(response.status_code, 302)
        publication = reread(self.publication)
        self.assertEqual(publication.attempts, 0)
        self.assertIsNone(publication.retry_after)
