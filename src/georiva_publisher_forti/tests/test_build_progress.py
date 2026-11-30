"""Watching a publish move through its phases (georiva#843, core ADR 0055 §2–§4).

The publisher names six phases — plan, read, transpose, write, markers, config —
and counts what it can count itself. These publishes are real ones run through
the task, against the on-disk fixtures, so the phases are the ones a worker
records. The page shows them, and while the attempt runs it polls a small JSON
view of the row, scoped like the page.
"""

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from georiva.core.build_discipline import BuildFacts, build_attempt
from georiva_publisher_forti import history, publisher
from georiva_publisher_forti.models import FortiPublicationBuildLog
from georiva_publisher_forti.publisher import publish

from .factories import make_collection, make_publication
from .test_build_page import BuildPageTestCase

PHASES = ["plan", "read", "transpose", "write", "markers", "config"]
PROGRESS_URL = "forti_publication_build_progress"


class PublishPhaseTests(BuildPageTestCase):
    def phases(self):
        return {phase["name"]: phase for phase in FortiPublicationBuildLog.objects.get().phases}

    def test_a_publish_records_all_six_phases_in_order_with_durations(self):
        self.publish_from_a_close()

        phases = FortiPublicationBuildLog.objects.get().phases
        self.assertEqual([phase["name"] for phase in phases], PHASES)
        self.assertEqual({phase["status"] for phase in phases}, {"done"})
        for phase in phases:
            self.assertIsNotNone(phase["duration"], phase["name"])

    def test_the_read_counts_every_step_of_every_slot(self):
        self.publish_from_a_close()

        read = self.phases()["read"]
        self.assertEqual(read["position"], read["total"])
        # 9 steps, one per asset, for each slot the plan reads.
        self.assertEqual(read["total"] % 9, 0)
        self.assertGreater(read["total"], 0)

    def test_the_transpose_counts_parameters_and_the_write_counts_objects(self):
        self.publish_from_a_close()

        attempt = FortiPublicationBuildLog.objects.get()
        phases = self.phases()
        self.assertEqual(phases["transpose"]["position"], attempt.parameter_count)
        self.assertEqual(phases["transpose"]["total"], attempt.parameter_count)
        self.assertEqual(phases["write"]["position"], attempt.objects_written)

    def test_the_read_counts_the_points_it_covers(self):
        self.publish_from_a_close()

        read = self.phases()["read"]
        self.assertEqual(read["counts"], {"points": FortiPublicationBuildLog.objects.get().point_count})

    def test_the_write_counts_each_object_against_how_many_there_are(self):
        """Advanced per object, so a slow bucket shows which object it is on."""
        self.publish_from_a_close()

        write = self.phases()["write"]
        attempt = FortiPublicationBuildLog.objects.get()
        self.assertEqual(write["total"], attempt.objects_written)
        self.assertEqual(write["position"], attempt.objects_written)
        self.assertEqual(write["label"], "meta.json")

    def test_a_failure_part_way_marks_the_phase_it_failed_in_and_keeps_the_earlier_ones_done(self):
        capture = self.dispatching()
        self.reopen_and_close()
        with patch.object(publisher, "stage_version", side_effect=RuntimeError("the bucket said no")):
            capture.run_all()

        phases = self.phases()
        self.assertEqual([phases[name]["status"] for name in PHASES[:3]], ["done"] * 3)
        self.assertEqual(phases["write"]["status"], "failed")
        self.assertEqual([phases[name]["status"] for name in PHASES[4:]], ["pending"] * 2)

    def test_a_publish_called_directly_tracks_its_phases_without_an_attempt(self):
        facts = BuildFacts()

        publish(self.publication, facts)

        self.assertEqual([phase["status"] for phase in facts.phases], ["done"] * 5 + ["running"])
        self.assertFalse(FortiPublicationBuildLog.objects.exists())


class BuildPagePhaseTests(BuildPageTestCase):
    def progress(self, attempt, publication=None):
        publication = publication or self.publication
        return self.client.get(reverse(PROGRESS_URL, args=[publication.pk, attempt.pk]))

    def test_the_page_lists_the_phases_with_their_counters(self):
        self.publish_from_a_close()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.page(attempt)

        self.assertContains(response, "transpose")
        self.assertContains(response, f"{attempt.parameter_count} / {attempt.parameter_count}")

    def test_a_running_build_s_page_polls_its_progress(self):
        self.sign_in()

        with build_attempt(FortiPublicationBuildLog, self.publication) as facts:
            facts.phase("read", total=9)
            attempt = FortiPublicationBuildLog.objects.get()
            response = self.page(attempt)

        self.assertContains(response, reverse(PROGRESS_URL, args=[self.publication.pk, attempt.pk]))

    def test_a_finished_build_s_page_does_not_poll(self):
        self.publish_from_a_close()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        response = self.page(attempt)

        self.assertNotContains(response, reverse(PROGRESS_URL, args=[self.publication.pk, attempt.pk]))

    def test_the_progress_of_a_running_build_says_it_is_running_and_where_it_is(self):
        self.sign_in()

        with build_attempt(FortiPublicationBuildLog, self.publication) as facts:
            facts.expect("plan", "read")
            facts.phase("plan")
            facts.phase("read", total=9)
            facts.advance(label="2t")
            attempt = FortiPublicationBuildLog.objects.get()
            response = self.progress(attempt)

        body = response.json()
        self.assertTrue(body["running"])
        self.assertEqual([phase["name"] for phase in body["phases"]], ["plan", "read"])
        self.assertEqual(body["phases"][1]["status"], "running")
        self.assertEqual(body["phases"][1]["counter"], "0 / 9")

    def test_the_progress_of_a_finished_build_says_it_is_no_longer_running(self):
        self.publish_from_a_close()
        attempt = FortiPublicationBuildLog.objects.get()
        self.sign_in()

        body = self.progress(attempt).json()

        self.assertFalse(body["running"])
        self.assertEqual(body["badge"], "published")

    def test_another_organisation_s_progress_is_not_found(self):
        theirs = make_publication(make_collection(slug="gfs-surface", org_slug="other-org"), slug="gfs")
        with build_attempt(FortiPublicationBuildLog, theirs):
            pass
        attempt = FortiPublicationBuildLog.objects.get(publication=theirs)
        self.sign_in()

        self.assertEqual(self.progress(attempt, theirs).status_code, 404)
        self.assertEqual(self.progress(attempt).status_code, 404)


class PhaseReadingTests(BuildPageTestCase):
    def row(self, phases, outcome=FortiPublicationBuildLog.Outcome.RUNNING):
        attempt = FortiPublicationBuildLog.objects.create(
            publication=self.publication,
            kind=FortiPublicationBuildLog.Kind.BUILD,
            outcome=outcome,
            started_at=timezone.now(),
            phases=phases,
        )
        return history.build(attempt).phases

    def phase(self, name, status, **fields):
        return {
            "name": name,
            "status": status,
            "started_at": None,
            "duration": None,
            "position": 0,
            "total": None,
            "label": "",
        } | fields

    def test_a_finished_phase_says_how_long_it_took(self):
        (plan,) = self.row([self.phase("plan", "done", started_at=timezone.now().isoformat(), duration=75.2)])

        self.assertEqual(plan.duration, "1 min 15 s")

    def test_a_running_phase_says_how_long_it_has_been_going(self):
        started = timezone.now() - timedelta(seconds=12)
        (read,) = self.row([self.phase("read", "running", started_at=started.isoformat(), total=9, position=4)])

        self.assertEqual(read.duration, "12 s so far")
        self.assertEqual(read.counter, "4 / 9")

    def test_a_pending_phase_has_no_duration_and_no_counter(self):
        (write,) = self.row([self.phase("write", "pending")])

        self.assertEqual(write.duration, "")
        self.assertEqual(write.counter, "")

    def test_a_count_with_no_total_is_just_the_count_and_its_label_follows(self):
        (write,) = self.row([self.phase("write", "done", duration=1.0, position=40, label="meta.json")])

        self.assertEqual(write.counter, "40")
        self.assertEqual(write.label, "meta.json")
