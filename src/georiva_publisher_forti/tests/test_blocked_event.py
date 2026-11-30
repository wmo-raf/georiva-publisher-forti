"""``PublicationBlocked``: a publication becoming blocked is on the run's Timeline (georiva#847).

Written on the change into BLOCKED only — core's ``on_blocked`` — whether the
change is made before a claim (the sweep, a dispatch, the operator's re-queue)
or by a refusal met during the build. A week of sweeps finding it still blocked
writes nothing more; leaving BLOCKED and entering it again writes a new one.
"""

from unittest.mock import patch

from django.urls import reverse

from georiva.events.context import new_context
from georiva.events.tasks import context_to_headers
from georiva.ingestion.models import RunIngestionClosed
from georiva.organisations.testing import dial_org
from georiva_publisher_forti import tasks
from georiva_publisher_forti.models import ACTOR, FortiPublication, PublicationBlocked

from .factories import make_collection, make_org_admin, make_publication
from .test_blocked import blank
from .test_events import SWEEP_ACTOR, ChainTestCase


class BlockedEventTestCase(ChainTestCase):
    def make_stale(self):
        FortiPublication.objects.filter(pk=self.publication.pk).update(
            status=FortiPublication.Status.STALE, locked_by="", locked_at=None
        )

    def sweep(self):
        with patch.object(tasks.publish_forti_area, "delay"):
            tasks.sweep_forti_publications()

    def latest_close(self):
        return RunIngestionClosed.objects.filter(run=self.run).order_by("-occurred_at").first()

    def block_during_the_build(self):
        """The run closes, and the mapping is emptied between the claim and the build."""
        capture = self.dispatching()
        closed = self.reopen_and_close()
        blank(self.publication, "msl")
        capture.run_all()
        return closed

    def attempt(self):
        return self.reread().build_logs.get(kind="build")

    def sign_in(self, username="amina", org_slug=None):
        org_slug = org_slug or self.organisation.slug
        user = make_org_admin(username, org_slug=org_slug)
        self.client.force_login(user)
        dial_org(self.client, org_slug)
        return user


class WrittenOnTheChangeTests(BlockedEventTestCase):
    def test_a_sweep_that_blocks_writes_one_event_in_the_run_s_chain(self):
        self.make_stale()
        blank(self.publication, "2t")

        self.sweep()

        self.assertEqual(self.reread().status, FortiPublication.Status.BLOCKED)
        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.correlation_id, self.latest_close().correlation_id)
        self.assertEqual(blocked.organisation_id, self.organisation.pk)
        self.assertEqual(blocked.actor, SWEEP_ACTOR)
        self.assertIn("2t is not set", blocked.error)
        self.assertEqual(blocked.publication_id, self.publication.pk)
        self.assertEqual(blocked.area_key, self.publication.area_key)
        self.assertEqual(blocked.outcome_class, "refused")

    def test_later_sweeps_that_find_it_still_blocked_write_none(self):
        self.make_stale()
        blank(self.publication, "2t")

        for _ in range(3):
            self.sweep()

        self.assertEqual(PublicationBlocked.objects.count(), 1)

    def test_leaving_blocked_and_entering_it_again_writes_a_new_event(self):
        self.make_stale()
        mapped = self.publication.variable_mappings.get(slot="2t").variable
        blank(self.publication, "2t")
        self.sweep()
        self.publication.variable_mappings.filter(slot="2t").update(variable=mapped)
        self.sweep()  # unblocked, and claimed
        self.assertEqual(self.reread().status, FortiPublication.Status.BUILDING)
        self.make_stale()
        blank(self.publication, "msl")

        self.sweep()

        reasons = list(PublicationBlocked.objects.order_by("occurred_at").values_list("error", flat=True))
        self.assertEqual(len(reasons), 2)
        self.assertIn("2t", reasons[0])
        self.assertIn("msl", reasons[1])

    def test_a_close_whose_dispatch_blocks_writes_it_in_the_close_s_chain(self):
        self.dispatching()
        blank(self.publication, "2t")
        self.make_stale()

        closed = self.reopen_and_close()

        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.correlation_id, closed.correlation_id)
        self.assertEqual(blocked.caused_by_id, closed.pk)
        self.assertIsNone(blocked.build_attempt_id)

    def test_a_publication_with_no_closed_run_starts_a_chain_in_its_own_organisation(self):
        other = make_publication(make_collection(org_slug="other-org"))
        blank(other, "2t")

        self.sweep()

        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.publication_id, other.pk)
        self.assertEqual(blocked.organisation_id, other.organisation.pk)
        self.assertEqual(blocked.actor, SWEEP_ACTOR)


class RefusedDuringTheBuildTests(BlockedEventTestCase):
    def test_it_writes_one_event_in_the_chain_the_build_ran_in_naming_the_attempt(self):
        closed = self.block_during_the_build()

        self.assertEqual(self.reread().status, FortiPublication.Status.BLOCKED)
        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.correlation_id, closed.correlation_id)
        self.assertEqual(blocked.actor, ACTOR)
        self.assertIn("msl", blocked.error)
        self.assertEqual(blocked.build_attempt_id, self.attempt().pk)

    def test_it_links_to_the_build_page(self):
        self.block_during_the_build()

        self.assertEqual(
            PublicationBlocked.objects.get().subject_url(),
            reverse("forti_publication_build", args=[self.publication.pk, self.attempt().pk]),
        )

    def test_a_block_found_before_a_claim_links_to_no_build_page(self):
        self.make_stale()
        blank(self.publication, "2t")

        self.sweep()

        self.assertIsNone(PublicationBlocked.objects.get().subject_url())

    def test_a_build_run_by_hand_records_it_in_the_run_s_chain(self):
        """No context on the far side of the queue (a shell): still the run's story."""
        FortiPublication.objects.filter(pk=self.publication.pk).update(status=FortiPublication.Status.BUILDING)
        blank(self.publication, "msl")

        tasks.publish_forti_area.apply(
            args=(self.publication.pk,), headers=context_to_headers(new_context(actor="system:test"))
        ).get()

        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.correlation_id, self.latest_close().correlation_id)
        self.assertEqual(blocked.actor, "system:test")


class OperatorRequeueTests(BlockedEventTestCase):
    def test_a_requeue_that_blocks_files_it_in_the_run_s_chain_as_the_operator(self):
        blank(self.publication, "2t")
        operator = self.sign_in()

        self.client.post(reverse("forti_publication_queue_rebuild", args=[self.publication.pk]))

        blocked = PublicationBlocked.objects.get()
        self.assertEqual(blocked.correlation_id, self.latest_close().correlation_id)
        self.assertEqual(blocked.actor, f"user:{operator.pk}")
        self.assertEqual(blocked.organisation_id, self.organisation.pk)

    def test_a_second_requeue_of_a_blocked_publication_writes_none(self):
        blank(self.publication, "2t")
        self.sign_in()
        url = reverse("forti_publication_queue_rebuild", args=[self.publication.pk])

        self.client.post(url)
        self.client.post(url)

        self.assertEqual(PublicationBlocked.objects.count(), 1)


class SeenTests(BlockedEventTestCase):
    def test_it_is_on_the_run_s_timeline_linking_to_the_build_page(self):
        closed = self.block_during_the_build()
        self.sign_in()

        response = self.client.get(reverse("events_timeline", args=[closed.correlation_id]))

        rows = [
            row.entry
            for row in response.context["layout"].rows
            if row.entry.event_type == PublicationBlocked._meta.label_lower
        ]
        self.assertEqual(len(rows), 1)
        build_page = reverse("forti_publication_build", args=[self.publication.pk, self.attempt().pk])
        self.assertEqual(rows[0].row.subject_url, build_page)
        self.assertContains(response, "msl")

    def test_it_is_on_the_failures_page_under_its_publication(self):
        self.block_during_the_build()
        self.sign_in()

        response = self.client.get(reverse("events_failures"))

        (row,) = response.context["rows"]
        self.assertEqual(row.event.pk, PublicationBlocked.objects.get().pk)
        self.assertEqual(row.event.failure_group().label, self.publication.slug)

    def test_the_build_page_says_blocked_and_why(self):
        self.block_during_the_build()
        self.sign_in()

        response = self.client.get(PublicationBlocked.objects.get().subject_url())

        self.assertEqual(response.status_code, 200)
        entry = response.context["build"].entry
        self.assertEqual(entry.badge_label, "blocked")
        self.assertIn("msl", entry.error)
        self.assertContains(response, "blocked")
        self.assertContains(response, "msl")

    def test_another_organisation_does_not_see_it(self):
        closed = self.block_during_the_build()
        make_collection(org_slug="other-org")
        self.sign_in("outsider", org_slug="other-org")

        self.assertEqual(
            self.client.get(reverse("events_timeline", args=[closed.correlation_id])).status_code,
            404,
        )
