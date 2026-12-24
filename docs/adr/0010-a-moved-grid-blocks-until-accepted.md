# A moved grid blocks until somebody accepts it

## Status

accepted

Settles #62. Adds `FortiPublication.moved_grid` and the `GridAccepted` event
(migration 0017), makes `GridMoved` a `ConfigurationRefused`, and adds a grid row
to readiness.

## Context

A publication pins the MD5 of its point list at the first publish, and a later
publish that reads another list is refused (`GridMoved`): every stored value is
addressed by its ordinal in the list, and `rawdataforecaster` caches an s2 index
per list and never frees it.

A catalog that started clipping to a boundary moved `central.kmsa-nwp`'s list by
one row and one column. Core's crop was at fault (georiva#875), but the incident
showed three things wrong on this side, whatever moves a grid:

- The refusal was a plain failure, retried hourly with no prospect of success.
- There was no way through: `grid_id` was never cleared and the area stayed
  locked, so the only fix was editing the database.
- Nothing warned when the area was chosen past the boundary that the catalog
  clips to, which is the area a clip change cuts.

## Decision

**A moved grid blocks.** `GridMoved` is core's blocking refusal (ADR 0054 in
core). The publish records what the grid moved to on the publication before
refusing, and a readiness row reads that record, so `blocked_reason` and the
build agree. The row blocks while the file the refusal was made on is still one a
publish would read, with the same bounds and size. The file, not its item: an item
can hold files on several grids, and then has no size of its own (georiva#1074). A
new run, a re-ingest onto another grid or another variable mapped in that file's
place lifts it for one publish to look again.
So it costs one build per new geometry, not one per sweep, and nothing has to
recognise a fix for the fix to be tried.

**An operator accepts the new grid, on purpose.** The publication's page offers
**Accept the new grid** while a move is recorded. Its page shows the pinned grid
beside the new one and what accepting costs. Accepting clears `grid_id`, which
unlocks the area, and empties the record. It raises the generation, since the
same run under a new grid must outrank what the reader holds, and records
`GridAccepted` under the operator. The next publish pins whatever it reads.

**An area stays inside the box the catalog clips to.** The form refuses an area
past the boundary's box while it can still move, and the first publish refuses it
too. A pinned area cannot move, so the Area panel warns instead. The picker
offers the catalog's box exactly, unrounded, as **Catalog boundary**. An area
inside the box keeps every cell it had whether the catalog clips or not, which is
what georiva#875 guarantees. One past it is cut whenever the clip changes.

## Alternatives considered

**Re-pin automatically when the cause is a catalog clip change.** Rejected: a
moved grid leaks an index in the reader and readdresses every value. Someone
should decide that where they can see both grids, not have it done because a
cause was recognised.

**Tell a moved grid from the item's metadata alone, without the recorded
refusal.** Rejected: the grid is what a values read returns for the area, and
recomputing that from item rows is a second copy of the rule. If the copy ever
disagreed with the read, the publication would be unblocked into a refusal once
per sweep, or kept blocked over a grid that has not moved.

**Warn, not refuse, an area past the boundary.** Rejected for an area that can
still move: there is no data past the box, and pinning there is exactly what a
clip change later cuts. A warning is all a pinned area can be given.

## Consequences

- A publication blocked by a moved grid shows the reason and the accept button
  on its page. Its earlier `GridMoved` failures were not recorded, so it is
  blocked at its next retry.
- `seed_extent_from_catalog`'s half-degree margin is past the boundary by
  construction. Nothing calls it.
