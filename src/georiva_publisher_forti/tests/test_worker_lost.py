"""A publish whose worker died is not left looking like it runs (georiva#846, core ADR 0055 §7).

A dead worker leaves an open attempt with the phases it saved and a started
claim nobody refreshes. Once the sweep's crash recovery takes that claim back,
core completes the attempt as a failure, "worker lost", keeping its phases. Here
the history and the build page say so, and say which phase it stopped in.
"""

from datetime import timedelta

from django.utils import timezone

from georiva.core.build_discipline import BuildFacts
from georiva_publisher_forti import history, links, publisher
from georiva_publisher_forti.models import FortiPublication, FortiPublicationBuildLog

from .test_build_page import BuildPageTestCase


class WorkerLostTestCase(BuildPageTestCase):
    def died_while_reading(self):
        """A publish that got as far as reading, then lost its worker."""
        FortiPublication.claim_for_build(self.publication.pk, "signal-1a2b3c4d")
        self.publication.refresh_build_lock("celery-f5bc7fae")
        facts = BuildFacts(FortiPublicationBuildLog.open(self.publication, FortiPublicationBuildLog.Kind.BUILD))
        facts.expect(*publisher.PHASES)
        facts.phase("plan")
        facts.phase("read", total=9)
        facts.advance(4, label="2t")
        quiet = FortiPublication.HEARTBEAT_TIMEOUT + timedelta(seconds=10)
        FortiPublication.objects.filter(pk=self.publication.pk).update(locked_at=timezone.now() - quiet)

    def recover(self):
        """What the sweep does first on every pass."""
        FortiPublication.reset_stale_locks()
        return FortiPublicationBuildLog.objects.get()


class WorkerLostHistoryTests(WorkerLostTestCase):
    def test_the_sweep_completes_the_attempt_as_worker_lost(self):
        self.died_while_reading()

        attempt = self.recover()

        self.assertTrue(attempt.worker_lost)
        self.assertEqual(self.reread().status, FortiPublication.Status.PENDING)

    def test_it_is_badged_worker_lost_not_failed(self):
        self.died_while_reading()
        self.recover()

        (entry,) = history.report(self.publication).entries

        self.assertEqual(entry.badge, history.WORKER_LOST)
        self.assertEqual(entry.badge_label, "worker lost")
        self.assertEqual(entry.error, history.WORKER_LOST_MESSAGE)

    def test_it_names_the_phase_it_stopped_in(self):
        self.died_while_reading()

        build = history.build(self.recover())

        self.assertEqual(build.stopped_in, "read")
        self.assertEqual([phase.status for phase in build.phases][:3], ["done", "failed", "pending"])
        self.assertFalse(build.is_running)

    def test_an_ordinary_failure_names_no_phase_it_stopped_in(self):
        """Its phases say where it failed; "stopped in" is for a worker that vanished."""
        row = FortiPublicationBuildLog.record(
            self.publication,
            FortiPublicationBuildLog.Kind.BUILD,
            FortiPublicationBuildLog.Outcome.FAILURE,
            timezone.now(),
            error="the bucket said no",
        )

        build = history.build(row)

        self.assertEqual(build.entry.badge, history.FAILED)
        self.assertEqual(build.stopped_in, "")


class WorkerLostPageTests(WorkerLostTestCase):
    def test_the_page_shows_worker_lost_and_the_phase_it_stopped_in(self):
        self.died_while_reading()
        attempt = self.recover()
        self.sign_in()

        response = self.page(attempt)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, ">worker lost</span>")
        self.assertContains(response, "Stopped in")
        self.assertContains(response, "<dd data-fb-stopped-in>read</dd>", html=False)
        self.assertNotContains(response, links.progress_url(attempt))
