# Changelog

## Unreleased

### The mapping page shows what fits

- Each row lists only the variables whose unit it can use, and says how many it
  left out. What a row already holds is always listed.
- "Wind is given as" shows the two rows of the way chosen: speed and direction,
  or u and v. The other two are cleared on save. A publication holding some of
  each shows all four until one is chosen.

### The area saved is the one on screen

- On the Area panel, going back to Country or Collection item writes the choice
  still shown there. It kept the area another way had set since, so the page
  named one country and saved a different area.
- Changing the collection while "Catalog boundary" is chosen no longer leaves the
  old catalog's box behind the country shown.

### The lists offer what can be published

- An internal collection is not listed: it was refused on save.
- "Public" is not listed for a private collection. What a publication already has
  is always listed.

### The model list says which data a model is made from

`GET /api/forecast/` gives each model's `catalog` and `collection`, by slug. A
model is still listed only to a caller who may see its collection.

## 0.7.2

The compose file states the plugin's version again. In 0.7.1 it still said 0.7.0,
so the plugin reported a mismatch that downloading the file again did not clear.
Use this in place of 0.7.1.

## 0.7.1

### A change made during a publish is not lost, and a lost publish says nothing

With a core that has the georiva#1081 fixes:

- a run reopened, or a mapping edited, while a publish is running is published
  again by the next sweep, rather than waiting for the next run;
- a publish that was taken for dead and replaced no longer records itself as
  written or failed, nor refreshes the serving config.

With any core, a mapping edited during a publish keeps its raised republish
counter, so the correction goes out under a version the reader will load. A
publish no longer fails because its old versions could not be listed or deleted
afterwards; the daily pass removes them. `cleanup_forti_orphans` stops with a
message when the bucket cannot be listed.

### A moved grid is watched on its file, not its item

An item can now hold files on several grids (core #1074), and then says no size
and covers them all. A publication blocked by a moved grid compared the item, so
putting back the file that moved could leave it blocked until the next run. It
now compares the file the publish read, and mapping another variable in that
file's place lifts the block too. A publication already blocked is tried once
more after the upgrade, and blocks again if its grid is still another.

Needs core with a grid per asset (#1090).

### The Forti containers follow an external S3 login

The sidecar and `rawdataforecaster` always logged in to the storage as
`MINIO_ROOT_USER`. They now use `AWS_ACCESS_KEY_ID` with `AWS_SECRET_ACCESS_KEY`
from `.env`, as core does (core #1085). A key left there without its secret is
still ignored. Servers using the bundled storage need no change. Others download
`docker-compose.forti.yml` again (README, "Installing").

## 0.7.0

### The publications listing is a card listing

Publications are now listed as core's card listing, like the Feeds listing
(core #961), instead of Wagtail's table. Each card shows:

- the publication's status (Ready, Failed, Blocked and so on, or Disabled when
  switched off);
- its collection, visibility and residency;
- when it was last built and what it published;
- why it failed, while that is still its status.

Status and visibility chips with counts replace the filter drawer, and a sort
(Status, Name, Last built) replaces the column headers. The ⋯ menu holds Edit,
Republish and Delete. Variables is the card's button. The bulk-action checkboxes
are gone.

Needs core with the card listing (#961).

## 0.6.0

### A moved grid blocks until somebody accepts it

A publish that reads a point list other than the one pinned (`GridMoved`) used
to fail and retry every hour, with no way through but editing the database. It
now blocks (core ADR 0054, #62, ADR 0010). The publish records what the grid
moved to, and the inspect page's new "Grid points unchanged" row shows it next
to the pinned grid. When the catalog clips to a boundary, the message names that
clip as the likely cause. A new run, or a re-ingest onto another grid, lifts the
block for one publish to look again, so it costs one build per new geometry.

**Accept the new grid**, on the publication's page, clears the pinned grid and
unlocks the area. It also raises the generation and records `GridAccepted` under
the operator. The next publish pins whatever it reads. Accepting readdresses
every stored value, and the reader keeps the old grid's index, so the
confirmation page shows both grids first.

### An area stays inside the box its catalog clips to

An area past the boundary's box is the part a clip change cuts. The form
refuses one while no grid is pinned and names each edge that is past the box,
and the first publish refuses it too. A pinned area gets a warning on its Area
panel. The area picker has a new **Catalog boundary** choice that uses the box
exactly, without rounding.

**Migration 0017** adds `FortiPublication.moved_grid` and the `GridAccepted`
event table.

**Use with a core that has wmo-raf/georiva#875**. Before that fix, a catalog
that clips dropped the east and south edge cells, so a pinned grid moved as soon
as the catalog started to clip.

## 0.5.1

### A run that starts after its reference time reads ready

The inspect page's "Steps ready to publish" counted precipitation's supplied
zero at the run's start (ADR 0051) as a step of its own. For a model whose
output starts after its run — no instant variable at the reference time — every
complete run read "66 of 67", naming every instant variable as behind, though
the publish carried the whole run. A step is now a time some variable has data
at: the zero fills precipitation's gap there and adds nothing, so such a run
reads ready. A list of variables behind now says "have", not "has".

## 0.5.0

### Watch a publish while it runs

Every publish has a build page from the moment it starts (georiva#837, core ADR
0055), opened from its line in the publish history, from the "Now" line while
it runs (#56) and from its events on the Timeline. While it runs the page polls
a small JSON view every few seconds and shows the phase it is in — plan, read,
transpose, write, markers, config — with its counters: steps read, the points
the read covers, parameters transposed and objects written. Afterwards it shows
the outcome, the figures, the warnings and errors logged during the publish and
a failure's traceback, and links to the run's Timeline. A publish whose worker
died is shown failed, "worker lost", with the phase it stopped in.

A publish with nothing to publish yet is "waiting for data", not failed.

### Blocked, not failed

A publication that cannot publish until somebody changes something — a blank
slot, units that cannot convert, a collection that is not a forecast, not
public or switched off — is BLOCKED (core ADR 0054, #55): the sweep stops
retrying it and asks again each pass, the inspect page's new "Now" line says
why and links to the page that fixes it, and saving the publication or its
variables tries again at once. A failed publish is retried with backoff.

### The read phase says how much it fetched

A publish from a harvested store shows, on its read phase, how much its store
reads fetched and how many reads it took: "1.2 MB fetched · 412 reads"
(georiva#838). A read of COGs fetches nothing the session counts, and says
nothing.

### Failed and blocked publishes are on the Timeline

`PublicationFailed` (on the Failures page) and `PublicationBlocked` (written once,
when the publication enters BLOCKED) join `PublicationWritten` in the run's chain
(georiva#845, georiva#847), including a publish task that failed before its
build started. Every publish event names its attempt and links to its build
page.

**Migrations 0009–0016** add the attempt's running state, phases, captured
lines, traceback, claim and Correlation to the build log, core's blocked status
and backoff to the publication, the two event tables, and the attempt to
`PublicationWritten`.

**Needs a core with `georiva.core.build_discipline.hooks`, `BuildNoData` and
the watchable `build_attempt`** (wmo-raf/georiva#837), **and whose values
session counts its store reads** (wmo-raf/georiva#838).

## 0.4.0

### The run's-start zero comes from the Variable's time statistic

Which slot is zero at the run's reference time is no longer a hardcoded list
(`ACCUMULATED_FROM_RUN_START = ("tp",)`, removed): a Variable that declares
itself a running total since its run started (core ADR 0051:
`time_statistic = sum`, `statistic_window = run_start`) gets the supplied zero,
whatever slot it fills. Core writes no lead-0 step for such a Variable, so the
zero is how its first window is published. A `tp` Variable still declared
`instant` gets no zero: its lead-0 step is read where it exists, and its
absence drops the first window as any slot's would. The window is fixed from
any slot whose first step is an asset.

**Needs a core with `Variable.zero_at_run_start`** (wmo-raf/georiva#818).

### Publish from a harvested store

A collection a store harvest made (core ADR 0044) publishes like an ingested
one (#48). The planner asks core which assets have values —
`georiva.core.values.readable`, a COG local or Remote, or a Store asset — instead
of filtering on COGs, and readiness asks the same question, so its step count is
the build's. A texture is never read as a slot's values. The "no timestep has a
COG" refusal now says "has data".

### Wind from u and v

Wind can be mapped as speed and direction, as before, or as the 10 m `u` and
`v` components (#49): a store harvest maps one array to one Variable and runs no
vector extraction, so its collection holds the components only. Two new slots,
`10u` and `10v` (m/s), feed `wind_speed_10m` and `wind_from_direction_10m`,
which are then derived after the transpose — speed as the vector magnitude,
direction by core's `georiva.geoprocessing.wind_from_direction`, the formula
core's ingestion uses, so both routes publish the same number (calm included).

A mapping must give wind exactly one complete way. Neither, half of one, or a
slot of each is refused at the publish, reported by readiness, and shown on the
mapping page with the same sentence; saving it is still allowed, like a blank
slot. Auto-match fills the components only when neither speed nor direction is
found, and never beside a way already held.

**Migration 0008** adds the two slots to the field's choices and gives every
existing publication a row for each: blank, unless the publication has no wind
slot set and its collection holds `10u` and `10v` and neither speed nor
direction. Generations are left alone.

### Zero precipitation at the run's start

`tp` is accumulated from the run's start, so it is zero at the run's reference
time by definition (#50). A store that holds no step there (AIFS) used to lose
the first window and the weather symbols built on it; the planner now supplies
a zero field there, at the reference time only — a step missing anywhere else
is still missing, never zero rain — and readiness counts it the same way.

**Needs a core with `georiva.core.values.readable`, `georiva.harvest.testing.LocalStore`
(tests) and `georiva.geoprocessing.wind_from_direction`** (wmo-raf/georiva#761).

### Values are read through core, converted to each parameter's unit

The publisher reads every input through core's read module
(`georiva.core.values`, core ADR 0046): one reading session per publish, each
slot read as a windowed range read over the publication's bbox, in the unit its
Forti parameter publishes. The point list is built from the window core returns.

**Units are converted, not refused.** A slot used to be refused unless its
variable's unit was the slot's. It now accepts any variable whose **source
unit** core can convert to the slot's unit — a temperature stored in kelvin is
published in degrees Celsius — and refuses, with core's reason, one it cannot
(another dimension, `kg m-2` into `mm` for a variable not flagged as water). The
served unit plays no part. The Readiness row is now "Units convert", and the
declared-range warning compares the range converted into the slot's unit.

A raster not in EPSG:4326 is refused at the read: Forti's points are longitude
and latitude.

**Needs a core with `georiva.core.values`** (ADR 0046, core `main` after
v0.4.0-586).

## 0.3.0

### A model's forecast, told for its towns

`GET /api/forecast/<model>/places/` joins core's town gazetteer onto the point
forecasts: the instance-wide towns plus the owning organisation's own, inside
the publication's bbox. With no `time` it returns the latest run as arrays,
every town by every time; with `?time=` it returns one GeoJSON
FeatureCollection. Each town carries the weather symbol and precipitation for
the finest window the model publishes (1 h for an hourly model, 6 h for IFS;
`?window=` picks another it has), with the temperature and wind at the window's
start. Both forms carry the publication's `bbox`.

The towns × times matrix is built on the first request after a publish, once
the reader holds the new run, and cached until the next; until then the route
answers 503 with `Retry-After`. Public answers are shared for 60 s, with an
ETag.

**Needs a core with the town gazetteer** (core `main` after 0.5.0) and towns
imported: `georiva import_towns KE …`. On an older core everything else in the
plugin works and `places/` alone fails.

Two new settings, both optional: `GEORIVA_FORTI_PLACES_CONCURRENCY` (8) and
`GEORIVA_FORTI_PLACES_WAIT` (5 s). Re-apply the compose overlay from this tag
to pass them through.

### The compose overlay reports its version again

`FORTI_COMPOSE_VERSION` said 0.2.0 through 0.2.1. It now matches the plugin.

## 0.2.1

### ECMWF runs publish again

Every ECMWF IFS publish failed with "Precipitation is not accumulating: it falls
by 0.122 mm between consecutive steps". The data was fine. ECMWF open data packs
`tp` into 12 bits, rounding each step to a quantum of 0.122 mm, or 0.244 mm once
the wettest point on the globe passes ~500 mm. Rounded step by step, a point can
dip by one quantum between steps, and the old 0.01 mm tolerance treated that
dip as a field that is not an accumulation.

The tolerance is now 0.5 mm. The check still runs on the raw series, so a
per-step or bucketed field is still refused. Precipitation windows are then
taken over a running maximum, so a window spanning a dip reads as what fell
and never as negative rain.

No configuration change. The overlay is unchanged from 0.2.0. The sweep
retries the failed run on its own once the plugin is upgraded.

## 0.2.0

### Settings can be set from the environment

Every `GEORIVA_FORTI_*` setting can now be set in core's `.env`. Before, they
could only be set as Django settings, and core ships none of them, so on an
image-only server they were out of reach. The order is a Django setting if one
exists, then the environment, then the plugin's default. An empty value means
"use the default". In the environment, `off` turns a throttle off, as `None`
does as a Django setting. A malformed value stops the app at startup, naming
the variable.

`deploy/compose.yml` passes the variables into `georiva`,
`georiva-celery-default-worker` and `georiva-celery-processing-worker`, so
**re-fetch the overlay at `0.2.0`** when you upgrade. On the 0.1.0 overlay the
plugin runs on its defaults and the serving status page reports the compose
file as out of date.

`GEORIVA_FORTI_MAXIMUM_GRIDPOINT_DISTANCE` (metres, default 50000) is now
documented. Changing it needs a restart of `forti-rawdataforecaster`.

### The README is about installing

The README covers installing and running the plugin. The design notes, the
publication workflow, the serving details and the verification panel moved,
unchanged, to `docs/`.

## 0.1.0

First installable release. Needs GeoRiva core 0.5.0 or later, and the Forti
serving pair from `wmo-raf/forti` at `v0.8.1-wmo.1` (see `deploy/compose.yml`).

### The serving pair is pulled from ghcr

`deploy/compose.yml` now defaults to
`ghcr.io/wmo-raf/forti/rawdataforecaster:v0.8.1-wmo.1` and
`ghcr.io/wmo-raf/forti/jsonfrontend:v0.8.1-wmo.1`, rather than local image names
that only existed on the machine that built them, so an image-only server can
start the pair.

### Installing the serving pair on an image-only server

The README now says how: save `deploy/compose.yml` at your pinned tag as
`docker-compose.forti.yml` next to core's `docker-compose.yml` and list it in
`COMPOSE_FILE` in `.env`. The overlay's `FORTI_COMPOSE_VERSION` is now `0.1.0`,
matching the plugin, so the verification panel does not report a correct install
as out of date.

### Signed-in callers get a larger rate limit

`GET /api/forecast/` and `GET /api/forecast/{model}/` now throttle anonymous
callers at 60/min (per IP, per organisation) and signed-in callers — a session
or a `grv_…` API key — at 600/min (per user, per organisation). The second tier
is `GEORIVA_FORTI_FORECAST_THROTTLE_RATE_AUTHENTICATED`; set either to `None` to
turn that tier off. A throttled response is a 429 with `Retry-After`. An NMHS
website should hold a key rather than have the anonymous rate raised.

### The Try it map uses core's basemap

The "Try it" map on the publication inspect page now draws core's shared
basemap — Light, with borders, coastline and labels — in place of an Esri
street-map raster. The style is core's, loaded from its static files, so it
needs the core release that ships `js/georiva-basemap.js` and
`basemap/georiva-basemap.json` (see README, "Which core it needs"). On an older
core the map is not drawn; the rest of the page is unaffected.

### The published version jumps by two orders of magnitude, once

The published version is now `run.version × 100 + generation`
([ADR 0003](docs/adr/0003-the-published-version-learns-about-configuration.md)),
so a configuration change — today, a variable remap — reaches the reader under a
strictly greater stamp instead of being ignored.

**What an operator will see after upgrading:** the first publish of every
publication rewrites its bytes at a new, much larger version — for example from
`178 000 000 000` to `17 800 000 000 000`. **The output is identical; only the
stamp moves.** Each reader reloads once and carries on. This is expected and is
not a sign that anything went wrong.

The step is one-way and safe: every new-scheme stamp exceeds every old-scheme
stamp reachable this century, so no older version can ever outrank a newer one,
and no published bytes need migrating. Stamps stay below JavaScript's
safe-integer limit through 2100.

### Retention counts runs, not versions

Retention keeps the newest **5 runs** per area, with every generation of each,
instead of the newest 5 versions
([ADR 0009](docs/adr/0009-retention-counts-runs-not-versions.md)). Remapping a
run no longer spends a retention slot, so repeated remaps cannot evict the
previous run — the one a bad run is rolled back to. The version `latest/<area>`
names is still never pruned.

### Also in this release

- The collection chooser offers only forecast collections, and the model
  refuses any other (#8).
- An editable mapping of the eight source slots to the collection's variables,
  pre-filled by slug, with a hard unit check and acknowledged warnings
  (#12, #13, #22).
- Readiness beside the publication form, telling "not ready yet" from "will
  never work" (#14).
- The publications index shows the version each reader actually has resident,
  and the detail page shows the publish and retention history (#10, #11).
