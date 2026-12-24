"""A moved grid blocks until somebody accepts it or puts back what moved it (#62).

The grid is pinned at the first publish, and a later one that reads another
grid is refused. Before #62 that refusal was a failure, retried every hour for
as long as nobody looked, with no way through it short of editing the database.
"""

from unittest.mock import patch

from adminboundarymanager.models import AdminBoundary
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase
from django.urls import reverse

from georiva.core.models import Asset, Catalog, Item, Variable
from georiva.events.context import new_context
from georiva.events.tasks import context_to_headers
from georiva.organisations.testing import dial_org
from georiva_publisher_forti import moved_grid, readiness, tasks
from georiva_publisher_forti.models import FortiPublication, GridAccepted
from georiva_publisher_forti.planner import ConfigurationRefused, plan
from georiva_publisher_forti.publisher import GridMoved, accept_moved_grid, publish

from .factories import BBOX, REFERENCE_TIME, make_collection, make_publication, make_run, make_user
from .test_admin import EDIT_URL, INSPECT_URL, publication_payload
from .test_blocked import messages_of
from .test_publisher import PublishTestCase

ACCEPT_URL = "forti_publication_accept_grid"

#: Holds the test area (32.0, 4.0, 33.25, 5.25) with room to spare.
AROUND_THE_AREA = (31.0, 3.0, 34.0, 6.0)

#: Ends half a degree inside the area's west edge.
CUTTING_THE_AREA = (32.5, 3.0, 34.0, 6.0)


def clip_catalog(catalog, bbox, mode=Catalog.ClipMode.DISPLAY):
    boundary = AdminBoundary.objects.create(
        name_0="Testland", gid_0="TST", level=0, geom=MultiPolygon(Polygon.from_bbox(bbox))
    )
    Catalog.objects.filter(pk=catalog.pk).update(boundary=boundary, clip_mode=mode)
    catalog.refresh_from_db()
    return boundary


def move_the_grid(publication):
    """What a raster moving under a pinned area looks like to a publish: another
    point list. Written past the lock, as nothing an operator does can."""
    FortiPublication.objects.filter(pk=publication.pk).update(east=publication.east + 0.5)


def reingest_onto_another_grid(collection):
    """The run's items, re-ingested: same rows, another footprint."""
    Item.objects.filter(collection=collection).update(bounds=[30.0, 0.0, 40.0, 10.0], width=40, height=40)


def on_several_grids(collection):
    """The run's items as core leaves them when their files differ: the area of
    them all and no size, each file saying its own grid."""
    Item.objects.filter(collection=collection).update(bounds=[0.0, -40.0, 60.0, 40.0], width=None, height=None)
    Asset.objects.filter(item__collection=collection).update(
        raster_bounds=[30.0, 0.0, 40.0, 10.0], crs="EPSG:4326", width=40, height=40
    )


class MovedGridTestCase(PublishTestCase):
    def publish_then_move(self):
        publish(self.publication)
        move_the_grid(self.publication)
        self.publication.mark_stale()
        with self.assertRaises(GridMoved) as refused:
            publish(self.reread())
        return refused.exception


class RefusalTests(MovedGridTestCase):
    def test_a_moved_grid_is_a_blocking_refusal(self):
        """Nobody's retry fixes it, so it is core's blocking refusal, not a failure."""
        self.assertIsInstance(self.publish_then_move(), ConfigurationRefused)

    def test_what_it_moved_to_is_recorded(self):
        pinned = self.reread().grid_id

        self.publish_then_move()

        moved = self.reread().moved_grid
        self.assertNotEqual(moved["grid_id"], pinned)
        self.assertEqual((moved["rows"], moved["cols"], moved["point_count"]), (5, 7, 35))
        self.assertEqual(moved["reference_time"], REFERENCE_TIME.isoformat())

    def test_the_message_gives_both_counts_and_the_way_through(self):
        message = str(self.publish_then_move())

        self.assertIn("(25 points), now", message)
        self.assertIn("(35 points)", message)
        self.assertIn("accept it on the publication's page", message)

    def test_with_no_clip_the_message_blames_the_source(self):
        self.assertIn("The source raster's geometry moved.", str(self.publish_then_move()))

    def test_a_clip_around_the_area_is_named_as_the_likely_cause(self):
        clip_catalog(self.collection.catalog, (31.0, 3.0, 40.0, 6.0))

        message = str(self.publish_then_move())

        self.assertIn("clips its data to Testland", message)
        self.assertIn("A clip set or changed since the first publish moves the grid.", message)

    def test_a_clip_that_cuts_the_area_is_named_as_the_cause(self):
        publish(self.publication)
        clip_catalog(self.collection.catalog, CUTTING_THE_AREA)
        move_the_grid(self.publication)
        self.publication.mark_stale()

        with self.assertRaises(GridMoved) as refused:
            publish(self.reread())

        self.assertIn("this area reaches past that boundary's box, so the clip cuts it", str(refused.exception))

    def test_a_publish_that_finds_the_pinned_grid_empties_the_record(self):
        self.publish_then_move()
        FortiPublication.objects.filter(pk=self.publication.pk).update(east=BBOX[2])
        run = self.collection.run_ingestions.get()
        run.revision += 1
        run.save(update_fields=["revision"])

        publish(self.reread())

        self.assertEqual(self.reread().moved_grid, {})


class BlockTests(MovedGridTestCase):
    def read_by_a_publish(self):
        """The file a publish takes its grid from."""
        return plan(self.reread()).geometry_asset

    def test_it_blocks_while_the_run_has_the_geometry_it_was_refused_on(self):
        self.publish_then_move()

        reason = self.reread().blocked_reason()

        self.assertIn("The grid first published had 25 points; the latest run gives 35 (5 × 7).", reason)
        self.assertIn("Accept the new grid on this page", reason)

    def test_a_new_run_lifts_it_for_one_publish_to_look_again(self):
        self.publish_then_move()
        make_run(self.collection, reference_time=REFERENCE_TIME.replace(hour=18))
        Item.objects.create(
            collection=self.collection,
            time=REFERENCE_TIME.replace(hour=18),
            reference_time=REFERENCE_TIME.replace(hour=18),
        )

        self.assertIsNone(self.reread().blocked_reason())

    def test_a_reingest_onto_another_grid_lifts_it(self):
        self.publish_then_move()
        reingest_onto_another_grid(self.collection)

        self.assertIsNone(self.reread().blocked_reason())

    def test_a_file_reingested_onto_another_grid_lifts_it_where_its_item_holds_several(self):
        """Such an Item has no size of its own, and covers all its files: neither
        changes with one of them (georiva#1074)."""
        on_several_grids(self.collection)
        self.publish_then_move()
        self.assertIsNotNone(self.reread().blocked_reason())

        Asset.objects.filter(pk=self.read_by_a_publish().pk).update(
            raster_bounds=[31.0, 1.0, 39.0, 9.0], width=32, height=32
        )

        self.assertIsNone(self.reread().blocked_reason())

    def test_another_files_grid_does_not_lift_it(self):
        on_several_grids(self.collection)
        self.publish_then_move()

        Asset.objects.exclude(pk=self.read_by_a_publish().pk).update(
            raster_bounds=[31.0, 1.0, 39.0, 9.0], width=32, height=32
        )

        self.assertIsNotNone(self.reread().blocked_reason())

    def test_mapping_another_variable_in_its_place_lifts_it(self):
        """What a publish now reads was not refused, and may be on the pinned grid."""
        self.publish_then_move()
        refused = self.read_by_a_publish().variable
        other = Variable.objects.get(pk=refused.pk)
        other.pk, other.slug = None, "another"
        other._state.adding = True
        other.save()

        self.publication.variable_mappings.filter(variable=refused).update(variable=other)

        self.assertIsNone(self.reread().blocked_reason())

    def test_a_move_recorded_before_the_file_was_named_is_looked_at_again(self):
        self.publish_then_move()
        moved = self.reread().moved_grid
        moved.pop("asset", None)
        FortiPublication.objects.filter(pk=self.publication.pk).update(moved_grid=moved)

        self.assertIsNone(self.reread().blocked_reason())

    def test_the_readiness_row_says_moved(self):
        self.publish_then_move()

        grid = next(finding for finding in readiness.report(self.reread()).findings if finding.key == "grid")

        self.assertEqual((grid.state, grid.answer), (readiness.BLOCKED, "moved"))


class TaskTests(PublishTestCase):
    def test_the_task_parks_it_blocked_not_failed(self):
        publish(self.publication)
        move_the_grid(self.publication)
        self.reread().mark_stale()
        with patch.object(tasks.publish_forti_area, "delay") as delay:
            self.assertTrue(tasks.dispatch_publish(self.publication.pk))
        (pk, claim), _ = delay.call_args

        tasks.publish_forti_area.apply(
            args=(pk, claim), headers=context_to_headers(new_context(actor="system:test")), throw=False
        )

        publication = self.reread()
        self.assertEqual(publication.status, FortiPublication.Status.BLOCKED)
        self.assertEqual(publication.attempts, 0)
        self.assertIsNone(publication.retry_after)
        self.assertIn("the point list changed", publication.blocked_because)


class AcceptTests(MovedGridTestCase):
    def test_accepting_lets_go_of_the_pinned_grid(self):
        self.publish_then_move()
        publication = self.reread()
        generation = publication.generation

        self.assertTrue(accept_moved_grid(publication))

        publication = self.reread()
        self.assertEqual((publication.grid_id, publication.moved_grid), ("", {}))
        self.assertEqual(publication.generation, generation + 1)
        self.assertIsNone(publication.blocked_reason())

    def test_it_is_recorded_with_both_grids(self):
        self.publish_then_move()
        publication = self.reread()
        pinned, moved = publication.grid_id, publication.moved_grid["grid_id"]

        accept_moved_grid(publication)

        event = GridAccepted.objects.get()
        self.assertEqual((event.replaced_grid_id, event.replaced_point_count), (pinned, 25))
        self.assertEqual((event.accepted_grid_id, event.accepted_point_count), (moved, 35))

    def test_the_next_publish_pins_the_new_grid(self):
        self.publish_then_move()
        moved = self.reread().moved_grid["grid_id"]
        accept_moved_grid(self.reread())

        publish(self.reread())

        self.assertEqual(self.reread().grid_id, moved)
        self.assertEqual(self.reread().point_count, 35)

    def test_there_is_nothing_to_accept_without_a_recorded_move(self):
        publish(self.publication)

        self.assertFalse(accept_moved_grid(self.reread()))
        self.assertTrue(self.reread().grid_id)

    def test_a_second_acceptance_of_the_same_move_records_nothing(self):
        self.publish_then_move()
        stale = self.reread()
        accept_moved_grid(self.reread())

        self.assertFalse(accept_moved_grid(stale))
        self.assertEqual(GridAccepted.objects.count(), 1)


class AcceptPageTests(MovedGridTestCase):
    def setUp(self):
        super().setUp()
        dial_org(self.client)
        self.user = make_user("operator", superuser=True)
        self.client.force_login(self.user)

    def test_the_page_shows_both_grids(self):
        self.publish_then_move()
        publication = self.reread()

        response = self.client.get(reverse(ACCEPT_URL, args=[publication.pk]))

        self.assertContains(response, publication.grid_id)
        self.assertContains(response, publication.moved_grid["grid_id"])
        self.assertContains(response, "5 × 7")

    def test_the_inspect_page_offers_it_only_while_a_move_is_recorded(self):
        publish(self.publication)
        url = reverse(ACCEPT_URL, args=[self.publication.pk])
        self.assertNotContains(self.client.get(reverse(INSPECT_URL, args=[self.publication.pk])), url)

        move_the_grid(self.publication)
        self.publication.mark_stale()
        with self.assertRaises(GridMoved):
            publish(self.reread())

        self.assertContains(self.client.get(reverse(INSPECT_URL, args=[self.publication.pk])), url)

    def test_posting_accepts_under_the_operator(self):
        self.publish_then_move()

        response = self.client.post(reverse(ACCEPT_URL, args=[self.publication.pk]))

        self.assertRedirects(response, reverse(INSPECT_URL, args=[self.publication.pk]), fetch_redirect_response=False)
        self.assertEqual(self.reread().grid_id, "")
        self.assertEqual(GridAccepted.objects.get().actor, f"user:{self.user.pk}")
        self.assertIn("is accepted", messages_of(response))

    def test_with_nothing_to_accept_it_goes_back(self):
        publish(self.publication)

        response = self.client.post(reverse(ACCEPT_URL, args=[self.publication.pk]))

        self.assertRedirects(response, reverse(INSPECT_URL, args=[self.publication.pk]), fetch_redirect_response=False)
        self.assertTrue(self.reread().grid_id)
        self.assertFalse(GridAccepted.objects.exists())


class AreaPastTheClipTests(TestCase):
    """An area the catalog's clip cuts is refused while it can still move."""

    def setUp(self):
        dial_org(self.client)
        self.client.force_login(make_user("operator", superuser=True))
        self.collection = make_collection()
        self.publication = make_publication(self.collection)

    def post(self, **overrides):
        body = publication_payload(self.collection, slug=self.publication.slug, **overrides)
        return self.client.post(reverse(EDIT_URL, args=[self.publication.pk]), body)

    def test_an_area_past_the_boundary_is_refused_on_the_form(self):
        clip_catalog(self.collection.catalog, CUTTING_THE_AREA)

        response = self.post()

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertIn("reaches past that boundary's box", " ".join(form.non_field_errors()))
        self.assertIn("west", form.errors)
        self.assertNotIn("east", form.errors)

    def test_an_area_inside_the_boundary_saves(self):
        clip_catalog(self.collection.catalog, AROUND_THE_AREA)

        self.assertEqual(self.post().status_code, 302)

    def test_an_unclipped_catalog_takes_any_area(self):
        clip_catalog(self.collection.catalog, CUTTING_THE_AREA, mode=Catalog.ClipMode.NONE)

        self.assertEqual(self.post().status_code, 302)

    def test_a_pinned_area_is_not_refused_but_the_panel_says_it_will_move(self):
        FortiPublication.objects.filter(pk=self.publication.pk).update(grid_id="d" * 32, point_count=25)
        clip_catalog(self.collection.catalog, CUTTING_THE_AREA)

        self.assertEqual(self.post().status_code, 302)
        response = self.client.get(reverse(EDIT_URL, args=[self.publication.pk]))
        self.assertContains(response, "The next publish will find the grid moved")

    def test_an_unpinned_area_past_the_boundary_blocks_the_first_publish(self):
        clip_catalog(self.collection.catalog, CUTTING_THE_AREA)

        reason = FortiPublication.objects.get(pk=self.publication.pk).blocked_reason()

        self.assertIn("reaches past that boundary's box", reason)
        self.assertIn("Catalog boundary", reason)

    def test_the_picker_is_offered_the_catalogs_box_exactly(self):
        clip_catalog(self.collection.catalog, AROUND_THE_AREA)

        body = self.client.get(reverse("forti_area_items"), {"collection": self.collection.pk}).json()

        self.assertEqual(body["boundary"]["bbox"], list(AROUND_THE_AREA))
        self.assertIn("Testland", body["boundary"]["label"])

    def test_an_unclipped_catalog_offers_no_box(self):
        body = self.client.get(reverse("forti_area_items"), {"collection": self.collection.pk}).json()

        self.assertIsNone(body["boundary"])


class ReachesPastTests(TestCase):
    def test_an_area_on_the_boundary_is_inside_it(self):
        self.assertFalse(moved_grid.reaches_past(AROUND_THE_AREA, AROUND_THE_AREA))

    def test_each_edge_past_the_box_is_named(self):
        self.assertEqual(
            moved_grid.edges_past((30.0, 2.0, 35.0, 5.0), AROUND_THE_AREA),
            {"west": 31.0, "south": 3.0, "east": 34.0},
        )
