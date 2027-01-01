# PandoLab library

GitHub Releases holds library data, original GIS sources and reports. Git holds
non-Viewer authoring/administration tools. Pando owns the Viewer, product Core,
its runtime generators and application validation. Map Toolkit owns analysis,
training and the private plugin. Do not copy their implementations here.

## Working safely

Use D:/dev/PandoLab-library as the single local source checkout, with scoped working caches and dependencies. Read data editions by explicit revision; do not check out data branches in the tool source tree or create linked data worktrees. Before changes inspect Git status,
worktrees, processes, library locks and the exact consumer/data pin. Preserve
unfinished work. Never automatically stash, reset, clean, prune worktrees,
force-push or rewrite history. History administration tools are opt-in; moving
or testing them does not authorize a real repository rewrite.

Code lives in tools/, scripts/, config/, tests/ and .github/. Keep it materialized in the shared root. Existing linked data worktrees are transitional and must remain untouched while they have active writers, consumers or uncommitted work. Retire them only after references, pins and originals are preserved and consumers are moved. Do not compact source code or hydrate all archive blobs. Serialize source edits, commits and publication in this checkout; read-only inspection may run concurrently.
Runtime data pins and report-owner revisions are independent of tool-code pins.

Concurrent map reviews use the existing workbench journal. Keep the full
revision for provenance, reproduction, publication and recovery. Bind editing
approval to the affected coordinates, shared paths, junctions, dated owners
and references. Carry independent edits forward onto the current work data,
keep shared sides atomic and hold only conflicting changes for review. Keep
write locks limited to recording a change or advancing refs. Source checkout
edits and release operations still follow the serialization rules above.

## Tools and focused checks

Use the existing map review workbench in
`tools/gis/borders/common/history_review.py` and `workbench/` as the default
GIS review and repair entry point. Follow the paired Pando checkout's
`docs/policies/gis.md` common production and review workflow. Reuse its
callable operations and batch processing for agent work, restore verified
source and geometry results by content identity, and extend existing tools
when supported operations are missing. Scope preparation and review to the
changed geometry and actual shared dependencies. Use Map Toolkit's existing
source analysis, registration and tracing tools for applicable raster maps.
Preserve independent historical evidence, fixed display coordinates and the
existing save and publication contracts.

For early nineteenth-century and older research, search regional historical
reconstructions, atlases and historical GIS before tracing individual lines.
Compare adjacent dates in the workbench and reuse signed boundaries. Record
sourceType (reconstruction, historical-gis, historical-atlas or contemporary),
sourceFamily (shared original), depictedYear or validFrom/validTo, publicationYear,
bbox, provenance and rights in the source record. Search priority is not
approval. Verify ownership and dates independently under the paired GIS policy.

For scripted review use `workbench/client.py` in the same directory. Pass
JSON on stdin to its `sources`, `review`, `recommend`, `preview` and `save`
commands. Batch targets use object IDs and real dates; keep the returned
revision and preview stamp with the current work item. The client calls the
existing local workbench server and uses its scoped result cache and save
contract. For an already reviewed Map Toolkit export, use
`toolkit-export`, `toolkit-prepare` and `toolkit-preview` with the existing
export directory. The preparation command uses the established spline tool
and its GIS runtime dependencies. Confirm the selected line, endpoints and
display candidate before using the existing preview and save steps.
For a new raster-boundary work item use `source-plan` with a pinned object
period and directed ring range. It returns exact WGS84 endpoints, shared
junctions and scoped reusable source candidates; sources without extent
metadata require visual confirmation. Use `source-focus` with the verified
selected original, source guides, projection, distributed controls and
independent checks (or confirmed grid observations, which reserve nearby
checks before fitting). It reuses the archived original, prepares a bounded crop
if required and invokes the existing Map Toolkit focused trace when a job and
workspace are provided. After explicit source review, `toolkit-stage` can
export that job, retain exact junctions, run the existing display fitting and
prepare a compact workbench preview in one operation. Save through the
existing approval and remote-sync path. Use `--output` to pass detailed state
between these commands by file; do not repeatedly print geometry arrays.
Pass the returned preparation result as `prepared` to the preview command
to reuse it without fitting again. Keep preview results in the current work
item; the existing workbench's draft import accepts the request, including
batch repairs. Review and save through the same confirmation path.

config/pando-code.json pins immutable Pando computation/storage inputs. Set
PANDO_CONSUMER_ROOT to the paired Pando checkout and start migrated tools with
`node --import ./tools/register-consumer.mjs tools/<tool>.mjs`. Required code
inputs fail visibly if absent or different from the reviewed pin. The consumer
root supplies its branch's existing data configuration; do not treat the tool
source checkout as the runtime dataset or replace the consumer's data revision.

Run only affected tool checks with small synthetic fixtures. Inspect setup
before running a test. Data/report-only changes must not trigger tool tests,
whole-catalog validation, a full build matrix or GIS regeneration. Full-project
validation requires an explicit request. QGIS native compilation is CI-only:
use `node tests/run-application-checks.mjs --native=qgis-native-bridge`.
Historical recipe code and its small fixed source oracles use only
`node tests/run-application-checks.mjs --native=territorial-recipe`. This
selection does not prepare real sources or regenerate historical geometry.
Do not install local compilers, SDKs, GIS or training environments. Preserve
existing QGIS profiles, running clients and source-bound native artifacts.

## Exact shared-boundary source subdivision

A source-derived vertex (intersection, split, inserted intermediate point)
must use the authoritative source segment's exact endpoints and a rational
parameter, never an independently rounded longitude/latitude or inverse
screen projection. Shared runs are replaced once for all affected consumers
and dates. Verify the pinned run hash and retain the original vertices in
order; a subdivision must conserve the exact directed line. Reject a missing
or stale source reference, non-interior parameter, or mixed redraw/subdivision.
Intentional new trace coordinates are a separate, source-reviewed edit.
WKB/float-only geometry tools may produce comparison candidates, not
authoritative derived source cuts. Store non-binary-exact results as reduced
fractions; display rounding does not change source geometry. See paired GIS
policy for joint boundary validation.

## Independent GIS source rule

Do not use OpenStreetMap, Overpass or any ODbL-derived OpenStreetMap
coordinates, names, shapes, or intermediary polygons in new Pando Viewer
releases, research promotions, or Hydro package generation. Trace all
source-to-derivative and paired-geometry dependencies before retiring OSM.
The verified Hydro 0.13.4 source-neutral release must not regress to the
OSM-named 0.13.2 package. Historic original files already referenced by
archive/index.json must not be silently unlinked without an atomic index
retirement; independent replacement research and rights notices are not
OSM-derived map content merely because they describe earlier OSM work.
Keep legally required attribution visible as long as any published geometry,
name, tile, or derivative still uses OSM. Removing an attribution label is
never a substitute for replacing the underlying licensed data.

## Data, reports and cleanup

Use the paired Pando scripts/lib/workspace-storage.mjs reserveSpace function
(release in finally) or tools/gis/workspace_storage.py reserve_space for peak
additional bytes before creating work files, including one-off jobs in TEMP.
Reuse verified inputs and stream or split outputs. Keep registered caches
within 2 GiB and shared temporary reservations across volumes within 5 GiB.
New scratch growth of 1 GiB or more must leave 30 GiB on its volume.
Existing edits, recovery and transfers retain the 5 GiB large-write margin.
Use existing scoped publication tools. For standalone transfers use transferChange
with a stable job, immutable base, bounded delta, idempotent send and remote
readback. Keep pending changes until verified. Never copy an entire edition
into a new per-run recovery directory.

Use `geography/POLICY.md` for regional navigation, source identity, extensions and retention.
Group research by region and subject, keep one original for shared features and link related entities.
The reports channel and reports/ keys identify immutable release records. Never derive a local path
by concatenating a checkout with a release key. Use the existing source reader and owner-aware writer.
Keep geography indexes, private work and local originals out of Git and Viewer distribution.

Read library editions through the paired application's release reader.
Only source and policy files belong in Git. Store data in remote release
assets and verify SHA-256 before removing any working copy. A missing
unhydrated file is never a deletion. Do not mirror deleted Git data history.
Preserve active edits, report owner selections, original maps, rights notices,
labels and unique evidence. Resolve every cleanup path and check consumers.
Never follow a symlink or junction for cleanup. Publish only selected completed
scopes through the runtime or reports channel.

Delete verified unused reproducible outputs when their use ends. Keep large
outputs only for a concrete current execution, regeneration or verification
consumer. Do not create deletion inventories, cleanup reports, backups or
archive copies of approved obsolete files. Report logical bytes separately
from measured drive free-space changes in the final response.

Apply the same lifecycle to one-off GIS scripts. Use the preserved source ZIP
through `tools/gis/lsib/_world_polygons.py` (`WorldPolygons().connect()` for
SQLite or `.acquire()` for a path, both as context managers). Batch island
inputs can select `"worldPolygons":"11.4"` in place of an explicit `gpkg`.
Stream compressed review outputs and use `_review_outputs.review_outputs`
for replaceable sets. Declare all inputs and settings, check readback before
commit and reuse matching results. Keep only the current verified output
after success. Protect active consumers, resume inputs and unique evidence.

## Technical evidence and source retention (from 2026-11-20)

Keep development performance metrics, baseline/candidate comparisons, immutable code/data identities, and representative diagnostic traces under `reports/development/`. Remove completed console logs, empty logs, repeated identical screenshots and redundant per-run traces when structured results and needed exemplars remain.

Keep source-bound GIS evidence (geometry, CRS, QGIS/native operations, screenshots and diagnostics) under `reports/borders/validation/`, `reports/development/native/`, or the corresponding GIS subject. Remove expired browser/CI trace archives only when the companion structured diagnostics and distinctive failure evidence remain.

Keep original watercourse files and source-to-derivative identities under `assets/data/hydro/`, including protected source oracles referenced by `reports/hydro/`. `reports/hydro/` holds validation, hydronyms, calibration, and release evidence. Do not mix technical evidence with input research in `reports/history/catalog.json`.

Retire `archive/index.json` identity-stored entries atomically with report-file removal. Do not rewrite Git history, delete pinned data or remove required rights notices.

## Historical research records (1801+)

Read `geography/POLICY.md` for directory layout, file extensions and retention.
Historical release identifiers use `reports/history/countries/` (one JSON per
country or polity), `reports/history/decades/{YYYY-YYYY}/` (one JSON per real
effective event), and `reports/history/geography/` (spatial evidence, not
automatically an effective event). Read `reports/history/policy.json` and
`reports/history/schema.json` before writing. Do not invent dates, treat
pre-existing states as created in 1801, or copy an event into country reports.

Use the regional catalog in geography/ to discover published research. Keep references to pinned
place batches and original publication dates intact. Do not create work diaries, batch reports,
or dated folders for repeated attempts. Use .working for temporary extraction and retire it after use.
Research record edits do not approve or modify Pando runtime data.

## Canonical documentation

Keep repository Markdown only for agent instructions, current canonical policy/navigation and required upstream rights notices. Do not retain task-specific plans, execution diaries, completed-work manuals or routine code reports. Do not automatically generate Markdown summaries or use old reports as input templates. The existing structured catalogs, review ledgers and source metadata own facts and decisions. Preserve necessary source attribution, date precision, datum uncertainty, rights and source-to-derivative relationships in their existing metadata; do not copy task prose into a new archive or format merely to keep it. Original maps, datasets, ZIP members and non-document evidence remain protected.

Use the paired Pando GIS and place policies for historical selection, identities and approval. Read the actual approved source descriptor and immutable data revision before geometry work; the derived publication index is not the authority for latest editing geometry. Apply the current Pando territorial-change selection rule, fixed 1:10M WGS 84 display geometry and shared-border reuse across affected modern and historical versions. Distinguish the current data revision from the code pin and from report editions. Store and prepare only changed objects/files and their actual dependent outputs. Modern source codes and population do not establish historical sovereignty or city eligibility. Source discovery, schema validity, research completion and publication are distinct decisions. Do not infer exact dates from years or remove explicit uncertainty.

Keep source-bound recipe artifacts separate from consumer data pins. Pass the existing consumer import hook to child Node processes through task-local configuration, never global NODE_OPTIONS. Prepare only selected scopes; data/report commits do not launch recipes or full validation.

Reuse authenticated QGIS instances and profiles without taking over edit sessions. Require explicit coordinate reference systems and reject fallback transformations. Bridge-owned edits remain undoable until explicit commit or rollback; a commit writes the provider. Use a working copy when original bytes must remain exact, because even opening or rolling back a GeoPackage session may change bytes. Preserve scratch output while an unanswered native operation may still be writing.
