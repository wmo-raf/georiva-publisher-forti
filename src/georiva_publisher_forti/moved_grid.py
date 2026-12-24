"""A grid that moved: what it moved to, why, and whether it still has.

A publish refuses a point list that is not the one pinned on the publication
(:class:`~.publisher.GridMoved`). This module is everything around that refusal
that has to outlive the attempt that met it:

- **What the new grid is.** Recorded on the publication (``moved_grid``) when the
  refusal is made, so the page that asks an operator to accept it can show the
  pinned grid and the new one side by side without reading a raster.
- **Whether it still stands.** The refusal parks the publication BLOCKED (core
  ADR 0054), and the sweep asks :func:`still_moved` — through the readiness
  findings — on every pass while it is. It stands while the file the refusal was
  made on is still one a publish would read, on the same grid. A new run, the same
  run re-ingested on another grid, or another variable mapped in its place lifts
  it for one publish to look again; that publish either pins nothing new and
  succeeds, or meets the move and blocks again. One build per new geometry, never
  one per sweep.
- **Why it moved, when the catalog can say.** A catalog that clips its data to a
  boundary decides the raster a publication cuts its area from, so a clip set or
  changed after the first publish is the usual cause, and the message names it.
"""

from dataclasses import dataclass

from georiva.core.models import Asset

#: Below this, an area's edge is on the boundary's edge rather than past it.
EDGE = 1e-9


@dataclass(frozen=True)
class Clip:
    """A catalog's clipping, as a publication's area meets it."""

    catalog: str
    boundary: str
    mode: str
    bbox: tuple[float, float, float, float]

    def describe(self) -> str:
        return f"The catalog {self.catalog} clips its data to {self.boundary} ({self.mode})"


def catalog_clip(catalog) -> Clip | None:
    """The catalog's clip, or None when it stores its data unclipped.

    Read as core's ingestion reads it: a boundary, and a ``clip_mode`` other
    than ``none``. Every mode that clips crops to the boundary's bounding box
    first, so the box is what decides which cells exist.
    """
    boundary = getattr(catalog, "boundary", None)
    if boundary is None or catalog.clip_mode == "none":
        return None
    return Clip(
        catalog=catalog.slug,
        boundary=str(boundary),
        mode=catalog.get_clip_mode_display(),
        bbox=tuple(float(v) for v in boundary.bbox),
    )


def reaches_past(area, bbox) -> bool:
    """Whether ``area`` (west, south, east, north) has any part outside ``bbox``.

    The cells a clip keeps are the ones its box covers, so an area inside the box
    keeps every cell it had; one past it loses the cells beyond.
    """
    return bool(edges_past(area, bbox))


def edges_past(area, bbox) -> dict:
    """``{edge: the box's edge}`` for every edge of ``area`` past ``bbox``."""
    names = ("west", "south", "east", "north")
    past = (
        area[0] < bbox[0] - EDGE,
        area[1] < bbox[1] - EDGE,
        area[2] > bbox[2] + EDGE,
        area[3] > bbox[3] + EDGE,
    )
    return {name: bbox[i] for i, name in enumerate(names) if past[i]}


def past_the_clip(publication) -> Clip | None:
    """The catalog's clip, when this publication's area reaches past it."""
    if not publication.collection_id:
        return None
    clip = catalog_clip(publication.collection.catalog)
    if clip is None or None in publication.bbox or not reaches_past(publication.bbox, clip.bbox):
        return None
    return clip


def unpinnable(clip) -> str:
    """Why an area past its catalog's clip is not pinned."""
    return (
        f"{clip.describe()}, and this area reaches past that boundary's box. A grid pinned there is "
        "cut again whenever the clip changes. Edit the area to sit inside the box — choose "
        "“Catalog boundary” to use it exactly."
    )


def cause(publication) -> str:
    """Why the grid moved, as far as the catalog can say."""
    clip = catalog_clip(publication.collection.catalog)
    if clip is None:
        return "The source raster's geometry moved."
    if reaches_past(publication.bbox, clip.bbox):
        return f"{clip.describe()}, and this area reaches past that boundary's box, so the clip cuts it."
    return f"{clip.describe()}. A clip set or changed since the first publish moves the grid."


def geometry_of(asset) -> list:
    """Where ``asset``'s cells are: its bounds and size.

    The asset's, not its item's: an item can hold files on several grids, and
    then has no size and covers them all (georiva#1074). A Remote or Store asset
    records no grid here, so what its item says stands in for it.
    """
    source = asset.grid or asset.item
    bounds = [round(float(v), 9) for v in source.bounds] if source.bounds else None
    return [bounds, source.width, source.height]


def record(publication, grid, asset, reference_time) -> dict:
    """Write what the grid moved to onto the publication, and return it.

    ``asset`` is the one ``grid`` was read from (:func:`~.planner.geometry_asset`)."""
    from .models import FortiPublication

    moved = {
        "grid_id": grid.identifier,
        "point_count": grid.point_count,
        "rows": grid.rows,
        "cols": grid.cols,
        "extent": [
            float(grid.longitude.min()),
            float(grid.latitude.min()),
            float(grid.longitude.max()),
            float(grid.latitude.max()),
        ],
        "reference_time": reference_time.isoformat(),
        "asset": asset.pk,
        "geometry": geometry_of(asset),
    }
    FortiPublication.objects.filter(pk=publication.pk).update(moved_grid=moved)
    publication.moved_grid = moved
    return moved


def still_moved(publication, run) -> bool:
    """Whether the recorded move still stands for the run a publish would read.

    A move recorded before the asset was named with it does not: one publish looks again."""
    moved = publication.moved_grid
    if not moved or not publication.grid_id or run is None:
        return False
    if moved.get("grid_id") == publication.grid_id:
        return False
    mapped = {variable.pk for variable in publication.mapped_variables().values() if variable is not None}
    asset = (
        Asset.objects.filter(
            pk=moved.get("asset"),
            item__collection=publication.collection_id,
            item__reference_time=run.reference_time,
            variable__in=mapped,
        )
        .select_related("item")
        .first()
    )
    return asset is not None and geometry_of(asset) == moved.get("geometry")


def summary(publication) -> str:
    """The move in one sentence: pinned against new."""
    moved = publication.moved_grid
    return (
        f"The grid first published had {publication.point_count:,} points; the latest run gives "
        f"{moved['point_count']:,} ({moved['rows']} × {moved['cols']})."
    )
