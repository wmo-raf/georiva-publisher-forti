"""A publish that lost its claim, and inputs that change while one runs (georiva#1081).

A worker quiet for too long is taken for dead and its publication handed to a
replacement. If it was only slow, it finishes anyway, and must then say nothing:
the publication is the replacement's to settle and to announce. And a run
reopened, or a mapping edited, while a publish runs is not lost with it.

Each publish is driven the way production runs it, and what happens meanwhile
is slipped in as its bytes are written.
"""

from unittest import skipUnless
from unittest.mock import patch

from georiva_publisher_forti import config, publisher, tasks
from georiva_publisher_forti.models import FortiPublication, PublicationFailed, PublicationWritten

from .test_events import ChainTestCase

REPLACEMENT = "celery-replacement"

#: Core settles a build only under its own claim, and notes what arrives during
#: one, from georiva#1081 on. An older core does neither.
needs_claimed_settling = skipUnless(
    hasattr(FortiPublication, "_arrived_during_build"),
    "needs a core whose builds settle only the claim they hold (georiva#1081)",
)


class DuringPublishTestCase(ChainTestCase):
    def publish_while(self, meanwhile, error=None):
        """Close the run and run the publish it dispatches, calling ``meanwhile`` once its bytes are written."""
        capture = self.dispatching()
        stage_version = publisher.stage_version

        def staging(*args, **kwargs):
            staged = stage_version(*args, **kwargs)
            meanwhile()
            if error is not None:
                raise error
            return staged

        self.reopen_and_close()
        with patch.object(publisher, "stage_version", side_effect=staging):
            capture.run_all()
        capture.dispatched.clear()
        return capture

    def sweep(self, capture):
        tasks.sweep_forti_publications.apply().get()
        capture.run_all()


@needs_claimed_settling
class LostClaimTests(DuringPublishTestCase):
    def replaced(self):
        FortiPublication.objects.filter(pk=self.publication.pk).update(locked_by=REPLACEMENT)

    def assert_still_the_replacements(self):
        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.BUILDING)
        self.assertEqual(publication.locked_by, REPLACEMENT)

    def test_a_publish_that_lost_its_claim_announces_nothing(self):
        with patch.object(config, "refresh") as refresh:
            self.publish_while(self.replaced)

        self.assert_still_the_replacements()
        self.assertFalse(PublicationWritten.objects.exists())
        refresh.assert_not_called()

    def test_a_failure_after_losing_the_claim_is_not_the_publication_s(self):
        self.publish_while(self.replaced, error=RuntimeError("the bucket said no"))

        self.assert_still_the_replacements()
        self.assertFalse(PublicationFailed.objects.exists())


class ChangedDuringPublishTests(DuringPublishTestCase):
    def remap(self):
        row = self.reread().variable_mappings.get(slot="2d")
        row.variable = self.collection.variables.get(slug="2t")
        row.save()

    @needs_claimed_settling
    def test_a_run_reopened_during_a_publish_is_republished_by_the_sweep(self):
        """It closes again before the publish ends, too: that close found the
        publication in flight and dispatched nothing."""
        capture = self.publish_while(self.reopen_and_close)
        first = self.reread()
        self.assertEqual(first.status, FortiPublication.Status.STALE)

        self.sweep(capture)

        self.assertEqual(self.reread().status, FortiPublication.Status.READY)
        self.assertGreater(self.reread().published_version, first.published_version)

    @needs_claimed_settling
    def test_a_mapping_edited_during_a_publish_is_republished_at_a_greater_stamp(self):
        """The reader reloads only on a strictly greater version, so the same
        stamp again would leave the correction written and never read."""
        capture = self.publish_while(self.remap)
        first = self.reread().published_version

        self.sweep(capture)

        self.assertEqual(self.reread().status, FortiPublication.Status.READY)
        self.assertGreater(self.reread().published_version, first)

    def test_a_publish_keeps_the_generation_an_edit_raised_meanwhile(self):
        self.publish_while(self.remap)

        publication = self.reread()
        self.assertEqual(publication.published_version % 100, 0)
        self.assertEqual(publication.generation, 1)
