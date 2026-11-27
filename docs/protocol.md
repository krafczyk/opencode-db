# Retained Protocol

This document specifies the version-1 local protocol used by `opencode-db`.
It is intentionally a fail-closed retained-evidence protocol, not an OpenCode
database schema specification. The command never discovers targets through
OpenCode, starts OpenCode, inspects processes, or coordinates database users.

## Project and session inspection

Read-only family support, current-v2 authority/counts, event versions, baseline
and watermark semantics, shared dependency estimates and explicit mutation
refusals are specified in [Schema support](schema-support.md). The legacy fields
and grammar below remain supported; current-v2 never renders retained legacy
messages a second time. All inspection reads share one read-only transaction.

The human-only read-only inspection grammar is:

```text
opencode-db list-projects [--db ABSOLUTE_DB] [--estimate-project-size]
opencode-db show-project [--db ABSOLUTE_DB] --project-id ID [--estimate-project-size]
opencode-db show-session [--db ABSOLUTE_DB] --session-id ID [--estimate-session-size]
opencode-db list-sessions [--db ABSOLUTE_DB] [--estimate-session-size] [--project-id ID]
```

No inspection command accepts `--json`. An omitted `--db` selects
`$XDG_DATA_HOME/opencode/opencode.db`; when `XDG_DATA_HOME` is absent or not an
absolute path it falls back to `$HOME/.local/share/opencode/opencode.db`. If
neither base is absolute, or the selected file is absent or not regular, the
command refuses. Successful output starts with the selected canonical database
path. The database is opened only through SQLite `mode=ro`; inspection never
prompts, mutates, checkpoints, migrates, invokes OpenCode, or inspects
processes. Failed SQLite integrity or foreign-key checks are safety refusals.

`list-projects` emits one deterministic block per exact `project.id`. It prints
available safe project metadata and all supported registered structure:
worktree, decoded absolute sandboxes, `project_directory` directory/type/strategy
records, workspace directory/count summaries, and session directory/count
summaries. It never reads arbitrary message or event data.

`show-project` requires exactly one matching project row. It prints the same
project structure followed by deterministic session summaries. Every session
summary starts with `session_id` and provides available safe metadata plus
separate `v2_turns`, `legacy_turns`, and `pending_inputs` counts. Turn counts
include only visible user/assistant rows. It never prints transcript text.
`visible_user_messages` and `completed_assistant_messages` give separate counts;
current-v2 also separates pending synthetic inputs and controls, and its
`v2_turns` excludes incomplete assistants.

`show-session` requires exactly one matching session row and its one project
row. It prints session metadata, project metadata, then separate turn/input
counts. Current V2 rows are rendered only in `session_message` `seq` order;
legacy rows are rendered separately in `message` `time_created,id` order with
their `part` children in OpenCode's deterministic `id` order. User, assistant,
and system text is shown. Reasoning, tools, shell activity, compaction, and
other non-text records are concise labels only: tool inputs/results, shell
commands/output, and hidden context snapshots are never dumped.
Unpromoted `session_input` prompts are a separate pending section; promoted
inputs are never duplicated. `session_context_epoch.baseline` and snapshots are
never read or printed. If both transcript systems exist they remain separate,
not a synthesized chronology. Unsupported required columns or malformed JSON
are bounded safety refusals rather than guessed or silently omitted output.
Transcript output is intentionally private; operators must protect stdout and
must not redirect it to shared logs.

`list-sessions` prints no transcript sections. It lists all matching sessions in
`time_updated` descending, ID ascending order with safe metadata and optional
per-session logical-size estimates, never row counts or transcript bodies. Its
project filter requires one exact existing project. The optional session estimate
flags and project estimate flags use logical payload bytes: the sum of each
non-NULL value's UTF-8/blob representation in a session row and all current
known owned child rows. SQLite record headers, pages, indexes, freelist, WAL,
and schema bytes are excluded. Legacy project estimates sum sessions. Estimate commands
require the supported family's complete session ownership and reject unknown
session-linked tables and triggers instead of silently omitting persisted state.
Current-v2 project/session estimates include deduplicated ancestor/blob/placement
dependencies as specified in `schema-support.md`; they need not be additive.

## Active session pruning

Direct pruning and vacuum-only support the existing legacy mutation family and
known current-v2 layouts. This admission is separate from staged pruning,
placement-preserving transfer, metadata-only move, and copy-first cleanup.

The human-only active pruning grammar is:

```text
opencode-db prune [--db ABSOLUTE_DB] ([--project-id ID] (--oldest N|TIME | --keep-newest N|TIME | --target-size SIZE) [--estimate-size] [--vacuum] | --vacuum-only) [--timeout-seconds SECONDS] [--yes]
```

Exactly one selector is required unless `--vacuum-only` is used. `N` is a positive base-10 session count.
`TIME` is a positive integer followed by `d`, `m`, or `y`, representing 24-hour
days, 30-day months, or 365-day years in OpenCode epoch milliseconds. Count
selection ranks `time_updated` descending with ID ascending tie-breaks.
`--oldest N` deletes from the tail of that canonical ranking; `--oldest TIME` deletes the
inclusive window from the oldest timestamp through that timestamp plus its
duration. `--keep-newest N` deletes every candidate after the newest N; its TIME
form deletes candidates older than now minus the duration. `SIZE` is strictly
`N[B|KiB|MiB|GiB|TiB]`, positive and bounded to signed-64-bit bytes. It retains
the newest contiguous prefix whose complete known session logical estimates fit;
when the newest session alone is over target it and all older candidates are
deleted.
On current v2 the prefix budget is a union of complete supported closures, with
shared dependencies counted once, rather than a sum of overlapping session sizes.
`session_v2` is authoritative for identity, Project scope and timestamps even when
matching retained legacy rows disagree. A survivor dependency on any selected
parent/fork refuses instead of widening selection or rewriting history.

The command first opens only its existing selected database through SQLite
`mode=ro` and calculates, writes, and flushes this canonical aggregate preview
before checking terminal capability, reading input, or opening SQLite writable:

```text
opencode-db: prune preview
sessions_to_prune: N
sessions_to_keep: N
oldest_surviving_session_updated: LOCAL_ISO8601_WITH_NUMERIC_OFFSET | none
projected_logical_bytes_deleted: N
projected_logical_database_bytes_after_prune: N
```

The final two fields appear only with `--estimate-size`; a rendered surviving
time always includes its numeric UTC offset. Counts and the oldest survivor are
limited to the selected project when `--project-id` is supplied;
otherwise they cover the complete candidate scope. Preview output never includes
session IDs, titles, transcript content, payloads, or per-session deletion lines.
Read-only planning and writer-side revalidation each cap the scoped candidate
set at 250,000 sessions, each persisted session ID at 16 KiB, and captured
candidate evidence at 64 MiB. Each phase has its own 300-second execution
deadline by default. `--timeout-seconds` accepts finite positive seconds through
86,400 and gives planning, application, and requested vacuum separate full
windows; preview review and confirmation time consumes none of those windows.
Exceeding a count, byte, or time bound refuses with a phase-specific diagnostic
before authorization or deletion. Large-database timeout selection must allow
planning for one health scan and application for two scans plus deletion.
Current-v2 also bounds global known inventory/schema observations to 250,000 rows
and 64 MiB before reference materialization. A private digest binds schema,
Session-owned/retained legacy rows, referenced and unreferenced blobs, placement,
recognized reset/binding/migration KV and migration rows. It omits credential and
arbitrary global KV values. Under-lock capture compares the digest as well as IDs
and displayed statistics, so unrelated known dependency changes can stale a plan.
Dependency/cascade scans add work beyond health scans within the same finite
phase budget; a large inventory can refuse a small scoped selection.

Without `--yes`, both stdin and stdout must be terminals after preview. Only
exact lowercase `y` authorizes a remaining mutation; other input, EOF,
interruption, or detached streams refuse without opening SQLite writable.
`--yes` bypasses only this prompt. A zero-selection request without `--vacuum`
prints the preview and compatible zero result without terminal probing or a
writable SQLite connection. A zero-selection request with `--vacuum` still
requires authorization and writer-side revalidation before compaction. The
interactive prompt names the remaining operation: `Prune matching sessions? [y/N] `,
`Prune matching sessions and vacuum database? [y/N] `, or `Vacuum database? [y/N] `.

The optional exact project scope is verified before selection. After
authorization, the command opens its selected database using SQLite `mode=rw`,
sets a bounded busy timeout and foreign keys, runs SQLite `quick_check` and
foreign-key validation, revalidates the preview, then
performs known-child and session deletion in one immediate transaction. Any
changed selection or displayed statistic refuses without mutation and instructs
the operator to rerun. It validates again before commit and rolls back
uncommitted work on failure. Incomplete known schemas, unknown session-linked
tables, triggers on known session tables, and retained session-parent dependencies
are refusals. Non-unique session IDs and known-table foreign keys crossing
selected and retained session ownership are also refusals. SQLite `quick_check`
validates table and page structure but omits the full index/table consistency
work of `integrity_check`; suspected index corruption requires a full offline
SQLite integrity check before pruning.

Current-v2 deletion owns only selected current Session rows/children, matching
retained legacy rows, Session aggregate events/watermarks, exact reset-cutoff KV,
and referenced instruction blobs whose entire known holder set is selected.
Initial/current maps and retained update/fork hashes are inspected across all
Projects, including history belonging to confirmed deleted aggregates. Unknown
aggregate owners/versions, missing closure/blob/parent/boundary dependencies and
duplicate-key reference JSON refuse. Retained legacy parent links and actual
inbound FK relationships (including metadata tables) must not cascade outside the
reviewed ownership set. Selection never expands, survivor references never change.
Inline entries and arbitrary JSON strings do not create hash references. Project,
workspace, worktree, directory binding, global configuration/credential rows,
unreferenced blobs and dormant legacy-only Sessions remain intact. Surviving
projection baselines, sequence reservations/owners and optional tails are retained
without prefix synthesis or replay. Historical dependency validation is
conservative: a deleted aggregate's fork still requires its recorded parent and
boundary when admitting pruning.

`--estimate-size` prints projected deleted logical bytes and projected total
logical database bytes after prune in the preview, then committed logical values
after success. Ordinary deletion frees reusable SQLite space but normally does
not reduce physical file size. `--vacuum` is allowed with every selector and,
only after a successful revalidated deletion transaction or revalidated
zero-selection request, compacts the physical database and prints its resulting
file bytes. Its selection remains based on logical estimates. If deletion commits
but post-commit vacuum fails, the command reports the committed aggregate outcome,
returns an operational failure, warns that the destructive selector must not be
repeated, and directs recovery through `prune --vacuum-only`. Vacuum-only mode
accepts no selector, project scope, estimate, or `--vacuum`; it emits a dedicated
preview, requires the normal authorization, revalidates without selecting or
deleting sessions, and bounds compaction with its own timeout window.
Post-commit vacuum interruption follows the same committed-outcome/operational
failure contract. Before-commit interruption rolls back and propagates. V2 deleted
logical bytes describe actual removed row payload, excluding surviving shared
dependencies; database totals count every non-system table's payload. They exclude
SQLite physical overhead and are not physical/reclaimable-byte predictions.

### Prune operational failure detail

Operational error messages retain the original tool-owned classification first,
including every post-commit retry warning. Stderr then includes fixed phase/step
identifiers, the resolved database and configured temporary directory, configured
timeout when available, and a safe cause/hint. Known deletion table names may be
shown; SQL and persisted values are never shown. The diagnostic is capped at
8192 characters. Exit codes and success output do not change.

Numeric `sqlite_errorcode` values are resolved through standard-library primary
and extended SQLite constants. Numeric OS errno values are resolved through
standard-library errno names. Wrapped explicit causes are traversed with a fixed
bound and cycle detection. Raw exception messages, `sqlite_errorname` strings,
OS exception filenames and raw integrity/foreign-key messages are not rendered.
Tool-owned health/schema/bounds reasons are accepted only from an exact allowlist.
An unavailable structured cause is explicitly reported, not inferred from text.

Capacity is observed with statvfs for full-storage and filesystem/access errors
at the actual resolved database's parent and selected temporary directory.
Observed bytes/inodes and quota uncertainty supplement numeric error categories;
positive current counts do not prove why an earlier I/O failure occurred, nor
does SQLite necessarily identify the failing file. Output delivery failures
instead direct attention to the output pipe/log/terminal.

The configured writer busy wait remains 10000 ms, independent of the application
timeout that begins after `BEGIN IMMEDIATE`. COMMIT installs the remaining
application budget as a whole-millisecond busy timeout. A numeric SQLITE_BUSY
from that COMMIT is classified as application timeout even if millisecond
rounding allows it to arrive slightly before the float deadline. Prune still
rolls back uncommitted work; reporting never changes the deletion boundary.
Secondary cleanup errors retain their numeric detail without replacing primary
vacuum failures or an already committed outcome.

## Staged prune timestamp profile

This profile remains legacy-only. New current-v2 jobs refuse before allocation;
resumed source-schema admission also refuses current-v2 indicators. Direct pruning
admission does not authorize legacy timestamp selection, catch-up or cutover for
current v2. Existing v1 timestamp residual and operator-owned quiescence below
remain unchanged; staged-v2 parity is not claimed. Copy-first cleanup has separate
current-v2 admission below.

The opt-in human-only grammar is:

```text
prune [native selector/vacuum options] --staged --work-dir ABSOLUTE_PRIVATE_LOCAL_PATH [--progress]
prune update [--db ABSOLUTE_DB] --work-dir ABSOLUTE_PRIVATE_LOCAL_PATH --operation PRUNE_ID [--timeout-seconds N] [--progress] [--yes] [--install]
prune status [--db ABSOLUTE_DB] --work-dir ABSOLUTE_PRIVATE_LOCAL_PATH --operation PRUNE_ID
prune rollback [--db ABSOLUTE_DB] --work-dir ABSOLUTE_PRIVATE_LOCAL_PATH --operation PRUNE_ID [--timeout-seconds N] [--progress]
prune discard [--db ABSOLUTE_DB] --work-dir ABSOLUTE_PRIVATE_LOCAL_PATH --operation PRUNE_ID
```

Staged phases default to 86400 seconds; explicit positive finite overrides obey
the existing prune maximum. Source selection remains explicit or the bounded
XDG/HOME default, without process/service discovery. A staged source must already
be WAL. SQLite read-only transactions and backup provide consistent views while
normal source writers continue. No source tracking table, trigger, runtime
change or journal-policy change is introduced. Source reads close before long
local planning/pruning and release their read snapshot before local update
validation; copying can nevertheless retain WAL frames and consume source I/O.

Private work-root storage is
`<work-dir>/.opencode-db/<target-id>/staged-prunes/<prune-id>/`. `job.json` is
canonical mode-0600 schema version 1 with exact fields `schema_version`,
`operation_id`, `target`, `target_id`, `host`, `policy`, `detection`. The detection
value is `session_last_activity_only`; policy carries only the existing retention
fields. IDs, canonical source and host must match. The JSON size cap is 64 KiB.
`candidate.sqlite`, `state.sqlite` and `.lock` remain private under mode-0700
directories. No staging tables are installed into the candidate/source schema.

`state.sqlite` records meta, source versions/retention, frozen selected IDs and
native non-session event markers. Its closed meta mapping holds phase, schema
identity, logical source digest, candidate SHA-256, captured policy clock,
generation, bounded result counts and job/cursor checksums. The cursor checksum
binds IDs, stamps, retention bits and selection/marker rows with typed framing;
the job checksum binds immutable policy/target metadata. Future or changed state
refuses. Preparation phases are snapshot, planning, pruning, pruned, vacuum,
sealing, ready. Interrupted pruning recognizes the exact committed selected set
instead of deleting another count-based batch. Snapshot/scan/vacuum work inside
an unfinished individual phase may repeat.

Update compares all source IDs and `time_updated` against the prior synchronized
snapshot; new IDs or unequal stamps copy complete known session-owned families.
Changed pruned sessions and necessary existing ancestors are restored. Unchanged
pruned sessions remain absent. Source session deletions propagate. Retention is
not reevaluated and update does not vacuum. Non-session tables are refreshed from
the same read snapshot. Native event-sequence row identities select changed
non-session immutable event aggregates rather than scanning historical payloads.
Unknown tables linked to session state, triggers and virtual tables refuse.

This profile explicitly accepts missed child/metadata edits without a changed
parent activity stamp. It does not claim full source-byte preservation or full
content comparison. Source generation binds schema SQL, application/user version,
known migration rows, session ID/stamp pairs and non-session metadata/sequence
markers. Schema/migration changes refuse rather than recording a new migration
receipt against old unchanged-stamp payloads. Existing cleanup completeness and
source-byte contracts do not change.

Candidate and state use rollback journaling on admitted local storage. Update
uses one attached-database transaction with source rows from one read snapshot;
private foreign-key enforcement is temporarily disabled to replace global
parent tables without cascades, then candidate quick integrity and foreign-key
checks gate commit. Candidate rows and cursor metadata commit atomically.
Sealing after commit revalidates/hashes bytes; a killed unsealed commit resumes
sealing rather than acknowledging nonexistent data or repeating retention.

Per-job locks serialize mutations. A stable source-scoped advisory lock permits
concurrent staged readers but excludes cutover/rollback across jobs. It neither
coordinates native OpenCode nor introduces cross-node leases. Cutover requires
operator-arranged stopped clients and an explicit `update --install`.

Same-filesystem installation staging is adjacent under the source target's
`staged-prunes/<id>/cutover/`; the intent remains in the work-root job. The closed
mode-0600 `cutover.json` schema binds job/target IDs, source generation, candidate
digest, phase/index and up to four standard original file names with size/mtime
evidence. Paths are derived only; arbitrary persisted paths are never accepted.
Originals move to private storage without a full-size extra original copy. A
retained source generation is rechecked before promotion, and all active original
paths/sidecars must be absent. Captured original SHM is separate from a disposable
retained-source read cache. Renames and intent replacements sync both directories.

Phases retaining/promoting/installed and rolling_back/rolled_back reconcile
durable before/after paths. Only exact sealed candidate bytes can be retired for
rollback, and changed active state or new sidecars refuse. Ambiguous source-file
metadata/paths refuse with files preserved. Rollback preflights the whole file
set before restoring the main database, so an unexpected sidecar cannot be
paired with it even temporarily. Explicit discard retires only exact
listed artifacts after terminal cutover/rollback; no automatic rollback or expiry
is added. Status reads private metadata without opening the active source through
SQLite and may recover private state journals. Source/session metadata, migration
identity and globals have fixed bounds documented in README.

## Session transfer

Top-level transfer commands have separate, human-only output from the closed
cleanup result schema and accept no `--json` option:

```text
opencode-db export [--db ABSOLUTE_DB] --project-dir ABSOLUTE_PROJECT_DIR --export-dir ABSOLUTE_EXPORT_DIR
opencode-db import --target-project-dir ABSOLUTE_TARGET_PROJECT_DIR [--db ABSOLUTE_DB] --import ABSOLUTE_IMPORT_FILE
```

An explicit `--db` value must name an absolute non-memory path. An omitted
`--db` uses the bounded XDG/HOME selection defined below. Both resulting
transfer targets must be existing regular SQLite files and are opened with
SQLite `mode=rw`; the tool never creates a replacement, empty, or in-memory
database. Project directories must be existing absolute directories. Export
resolves one project ID from canonical equality with
`project.worktree`, `project_directory.directory`, or `session.directory`.
Multiple IDs or no ID are refusals. A global project resolves only from an exact
session-directory match. Global session rows are selected only when
their directory canonically matches the source project directory, preventing
unrelated global state from crossing projects.

### Legacy archive version 1

An export creates the requested directory with mode `0700`, then atomically
publishes exactly one mode-`0600` SQLite archive. Its closed schema contains the
version, canonical export directory, and source project ID in metadata plus these current
session-owned tables: `session`, `message`, `part`, `todo`, `session_message`,
`session_input`, `session_context_epoch`, `session_share`, `event_sequence`,
and `event`. It retains every table column and SQLite scalar or blob value. The
human result reports the canonical export directory, source project ID, archive
path, and session count only; it never reports session contents.

Import validates the closed archive schema before changing the target database.
It requires target table column and foreign-key layouts to match the archive,
refuses unknown tables that carry `session_id` or reference a session-owned
table, and refuses integrity or foreign-key failures. In one deferred-
foreign-key transaction it deletes only rows owned by imported session IDs,
replaces their `session` and child-table state, maps `session.project_id` to the
resolved target project, sets `session.directory` to the absolute target,
updates `session.path` relative to target `project.worktree` when present, and
clears `workspace_id` when present.
Before deletion, an existing imported ID must already belong to the target
project or be a global session whose canonical directory is the target; another
project's ID is refused without mutation. Export and import also require every
foreign key between archived session-owned tables to have its parent in the
transfer scope; `session.project_id` is intentionally outside that scope.
Session IDs and parent relationships are retained. A failed insert, check, or
commit rolls back the entire import; repeating a successful archive import is
idempotent and does not alter unrelated project state.

### Current-v2 archive version 2

The same CLI/public `export_sessions` and `import_sessions` APIs dispatch current
`session_v2` state to a separate closed archive format. A legacy version-1 archive
explicitly denotes the existing legacy transfer table family; it is never guessed
to be v2 or converted across families. Legacy admission and target remapping stay
unchanged, including refusal of outside-scope legacy parents.

Version 2 metadata has exactly one row with columns `schema_version` (integer 2),
`export_dir`, `source_project_id`, `source_directory` (canonical absolute paths),
`source_family` (`v2`), `source_versions` (canonical sorted JSON migration-ID list),
and `state_mode` (`projection-watermark-optional-tail`). Unknown metadata, schema,
version or event-family values refuse. Runtime `Bus.persist` is not a database
field and is neither inferred nor set by transfer.

Selection resolves against `session_v2`, never retained legacy placement, with the
same canonical Project/global-directory rules as legacy selection. The archive
contains every direct current/retained-legacy row owned by its finite dependency
closure. Current parents/forks and retained created/forked parents extend the
closure only toward ancestors, deduplicating cycles. Recorded fork boundaries
must resolve. Missing current/baseline/history-only instruction blobs, workspace,
binding Project/root worktree registration, parent, fork boundary or required
sequence watermark refuse. Unbound current-session locations need no worktree
registration.
Retained legacy parent/FK dependencies must also fit inside the archive; dormant
legacy-only ancestors are explicitly refused rather than silently pulled in.

Closed archive tables are the recognized schema's present session-owned tables
plus `instruction_blob`, `workspace`, `kv`, `worktree`, `migration`, a minimal
`project(id,worktree)` table and the metadata table. Only referenced blobs,
workspaces, exact-location directory bindings, session reset cutoffs, the
completed migration marker and relevant worktree registrations are copied.
Session/Project event aggregates include exact `event_sequence` rows and all
supported retained events, preserving `owner_id`, scalar payloads and gaps.
Required Project records cover current/retained-legacy ownership, directory
binding ownership and Project event aggregates. No unrelated Project rows,
credential/account tables, Project commands, global configuration or arbitrary
KV are allowed. An extra out-of-closure archive row refuses. Explicit views,
triggers and indexes are not archive objects (automatic PK indexes are allowed).

Import is placement-preserving. Its target directory must equal the recorded
source directory and resolve the same Project. All dependency Project IDs must
already exist with the same worktrees; their metadata is never changed. Session
and shared-table column/FK signatures and migration-ID sets must match exactly.
Nonempty retained legacy payload requires the target's own completed migration
marker; transfer does not mint migration completion. Different placement and
mixed-family conversion refuse. Structured move/repair-move has separate admission
and is documented below; transfer never acquires relocation authority.

Archive validation runs in one consistent read transaction. The target uses one
`BEGIN IMMEDIATE` transaction from validation through replacement, with deferred
FKs. Before persistent writes, existing authoritative Session IDs must match
their archived Project/directory/workspace. An ID owned by another Project
refuses. A retained legacy duplicate does not override an existing current
identity; a legacy-only target ID cannot be taken from a different owner.
Shared blob/workspace/location-binding/worktree keys and Project event state
must be absent or identical as stored; differing payloads refuse before writes.
For every archived current Session's exact `(directory, workspace_id)` location,
a binding absent from the archive must also be absent in the target. A
destination-only binding refuses; shared destination bindings are never deleted.
Before replacement, the legacy part/message ownership invariant is checked:
each part must reference an existing message with the same `session_id`. This
prevents FK cascades from deleting unrelated-session parts. This narrow preflight
does not require the entire destination closure before archive dependencies are
inserted.
Session reset cutoff KV is replaced, including removal when absent in the source.
Global migration/configuration, credential and Project rows are never mutated.
Import replaces only closure-owned session/event/legacy rows, inserts absent
shared dependencies, checks SQL integrity/FKs and non-FK closure, then commits.
Any failure or interruption before commit rolls back. Repeating the same archive
is idempotent; unrelated sessions and credential sentinels remain untouched.

No event is replayed on export/import. Projection baselines, reserved watermarks
and optional retained tails remain distinct; a complete retained prefix is not
required. A subsequent event starts after the preserved watermark, and the native
sequence fence prevents reprojecting duplicates under its configured archival
mode. Source-backed additive-projector/SQLite transfer fixtures exercise both
archival modes; they are not actual Bun migration or native runtime acceptance.
See [schema support](schema-support.md) for API selectors and source provenance.

## Sibling project move

The human-only metadata move grammar is:

```text
opencode-db mv --project-id ID --target-project-dir ABSOLUTE_TARGET_PROJECT_DIR [--db ABSOLUTE_DB] [--method sibling] [--application-timeout-seconds SECONDS] [--yes] [--progress]
```

`--project-id` and `--target-project-dir` are required. `--method` defaults to
and accepts only `sibling`; `--json`, relative paths, duplicate options, unknown
options, and unsupported methods are usage errors before SQLite or Git access.
An explicit `--db` is absolute and non-memory. An omitted `--db` uses the same
bounded XDG/HOME default described in Target and identities.

The operator owns filesystem placement: copy the complete flat sibling checkout
family first, invoke `mv` to change metadata, verify the result, then separately
remove old directories if desired. The command never copies, moves, creates,
repairs, renames, or removes source or target project checkout entries, nor does
it change their contents. SQLite may perform normal writes to the selected
database and its SQLite-managed standard sidecars. The command validates every
supported structured project location, compares each source/target Git checkout
locally, then writes a deterministic complete mapping preview to stdout. Paths
are single-line ASCII-escaped and quoted; each mapping reports the affected
structured category counts.

Without `--yes`, both stdin and stdout must be terminals. The command refuses
without reading stdin when either is detached. With both terminals, only exact
lowercase `y` after line-ending removal authorizes application; `n`, any other
input, EOF, and interruption cancel. `--yes` bypasses only the prompt, never
the preview, eligibility, Git, schema, or freshness checks. After authorization,
the command revalidates and atomically updates only supported structured
worktree, sandbox, project-directory, session-directory, and non-null
workspace-directory fields. Historical messages, prompts, tools, output, and
other free-form content are not rewritten.

Current-v2 move has separate schema/field admission from transfer. Its exact
supported/refused mapping is defined in
[Structured move and repair-move](schema-support.md#structured-move-and-repair-move-u36).
It updates authoritative `session_v2` placement, Project location fields,
project-directory/worktree registrations, exact-location directory bindings and
only source-defined structured baseline/pending/event locations. Retained legacy
rows, relative subpaths, history text, opaque metadata values and instruction
blob keys/payloads remain unchanged. Non-null provider-owned workspace bindings
and ambiguous cross-Project facts refuse. It never executes a live direct-control
action or resets instructions. Projections/watermarks/optional event tails retain
their identities and sequence reservations; no event prefix or replay is invented.

Application uses a 10-second writer transaction deadline by default.
`--application-timeout-seconds` accepts finite positive seconds up to 86,400
and overrides only that post-confirmation deadline. SQLite writer-lock
acquisition and individual Git probes keep their independent fixed bounds.

`--progress` is opt-in. It writes only fixed phase labels and aggregate counts to
stderr: bounded collection, Git-pair validation, revalidation, and update
groups. Terminal stderr may redraw one ASCII bar and finishes with a newline;
redirected stderr receives capped newline-delimited records without carriage
returns. Progress contains no IDs, paths, remotes, or database content and does
not alter stdout, prompting, validation, or transaction behavior.

## Sibling move repair

The human-only metadata repair grammar is:

```text
opencode-db repair-move --project-id ID --source-project-dir ABSOLUTE_SOURCE_PROJECT_DIR --target-project-dir ABSOLUTE_TARGET_PROJECT_DIR [--db ABSOLUTE_DB] [--application-timeout-seconds SECONDS] [--yes]
```

The command repairs a completed sibling move after OpenCode has re-registered
locations from the retained source family. The selected primary worktree must
already equal the explicit target main path. Source and target main basenames
must match, their parents must differ, and every selected structured location
must be an immediate sibling in one of those two families. A third, nested, or
external location refuses the complete repair. Both members of every mapped
source/target pair must be existing Git roots with the same normalized project
identity. Checkout state, branch, and HEAD are freshness evidence but need not
match because the target may legitimately advance after the original move.

Planning opens SQLite read-only and emits deterministic source/target lines to
stdout. Each line groups exact structured category counts under `drop` or
`rebase`. A source sandbox is dropped only when its target is the primary or is
already represented in the target sandbox array. A source project-directory row
is dropped only when a target row with the same type and strategy exists; a
conflicting target refuses. Every other source sandbox, project-directory,
session-directory, or non-null workspace-directory owner is rebased to its
target sibling. A null workspace remains null. No source location means the
repair refuses without mutation.

Without `--yes`, both stdin and stdout must be terminals and only exact lowercase
`y` after line-ending removal authorizes application. The complete preview is
flushed before confirmation or `--yes` application; detached streams,
cancellation, short writes, and flush failures cannot authorize mutation. The
application revalidates the complete selected schema, rows, paths, and Git
evidence under a bounded writer transaction, applies every reviewed action,
checks the exact expected result plus SQLite integrity and foreign keys, then
commits atomically. The writer deadline defaults to 10 seconds and accepts the
same finite `--application-timeout-seconds` override as `mv`.

The operator must stop OpenCode and owns concurrent-use safety. `repair-move`
never copies, moves, removes, or changes source or target project checkout
entries or contents. It leaves timestamps, free-form history, and unrelated
projects unchanged. Accessing the retained source family after repair can
register it again.

For current v2, compatible source `worktree` twins require matching strategy;
source exact-location binding twins require the same Project/root after both
explicit root mappings. Compatible source twins drop and retain the target row,
rebasing only its root if contaminated and preserving timestamps; otherwise the
repair refuses. V2 freshness also binds the
selected non-FK baseline/tail/blob/ancestor dependencies. Preflight checks all
targets before persistent DML. All structured updates/drops and final reference
checks share the writer transaction and rollback on interruption or late failure.
Both v2 move and repair capture bounded foreign current-session `move` controls
from `session_inbox`/`session_pending` as freshness observations. A declared
payload destination naming the selected Project refuses before persistent DML,
even without a retained enqueue event, including when inserted after preview.
Foreign rows are never rewritten; other control types and opaque strings do not
authorize destination mapping. Operator-arranged quiescence remains required.

## Target and identities

Every database-accepting command accepts an explicit absolute database option or
an omitted bounded default. The default is
`$XDG_DATA_HOME/opencode/opencode.db` when `XDG_DATA_HOME` is absolute;
otherwise it is `$HOME/.local/share/opencode/opencode.db` when `HOME` is
absolute. An absolute XDG base wins regardless of selected-file existence; the
tool does not search HOME based on the file. Neither usable base is a bounded
refusal. Default selection only constructs a string and never stats, opens, or
canonicalizes it. Explicit paths remain non-memory and absolute. Preview,
install, export, import, prune, and inspection require a present regular file through
their existing validators. Status, abort, resume, rollback, and `prune-backup`
can resolve a recorded target while an incomplete installation has moved the
active main file. Relative paths, `:memory:`, missing preview targets, paths
used as IDs, prefixes, and globs are refused.

The control store is `<database-parent>/.opencode-db/<target-id>/` by default,
or `<work-dir>/.opencode-db/<target-id>/` with explicit `--work-dir`. The
`target-id` is derived from the canonical absolute target path and is used to
bind every retained record to one target. The catalog maps that target to exact
opaque IDs; IDs are sortable UTC timestamps with random hexadecimal bytes and
are not filesystem paths.

| Identity | Binds | Use |
| --- | --- | --- |
| target | canonical absolute active database path and target ID | command and catalog scope |
| snapshot | source manifest and immutable copied main/WAL/SHM/journal set | recovery and rollback authority |
| candidate | target-scoped clean candidate bytes | explicit installation selection |
| report | candidate, snapshot, validation, preview, and report SHA-256 | completeness decision and uncertain approval |
| install operation | target-scoped durable intent log | status, resume, and rollback selection |

Snapshot and candidate IDs must resolve through the selected target catalog.
Cross-target replay is refused before mutation.

### Work-root selection and storage diagnostics

Every CLI command accepts `--work-dir ABSOLUTE_PATH`. It must name an existing
mode-0700 directory; relative, absent, symlink, non-directory and non-private
roots refuse without falling back. Cleanup uses that root for retained
snapshots, candidates, reports, catalogs and intent logs. Every later cleanup
selection must supply the same root, including read-only status and recovery
while the active main file is absent. Generated next actions shell-quote and
preserve the work root; preview's install action also preserves explicit scratch.
The tool never searches or migrates other retained stores.

Cleanup scratch defaults to `<work-dir>/scratch` with a work root, otherwise
`$TMPDIR/opencode-db` (falling back to `/tmp/opencode-db`). Preview/install's
`--scratch-dir` overrides only scratch. Scratch must pass existing local mount
admission; the retained work root may be remote when separate local scratch is
selected. Final install staging, quarantine and rollback staging remain in the
target-adjacent `.opencode-db/<target-id>/snapshots/<snapshot-id>/` namespace so
active-path moves remain same-filesystem. The selected retained snapshot and
intent log may reside on another filesystem. State readers validate the exact
selected snapshot/log path and constrain all move paths to the adjacent mutation
namespace. Terminal backup pruning validates and removes the exact known files
in both namespaces; it never recursively removes an unlisted tree.

Other commands use `--work-dir` as SQLite's local temporary directory and apply
the same private/local admission before execution. The CLI sets SQLITE_TMPDIR
and TMPDIR before SQLite's first temporary allocation and restores the environment
when returning. This per-process setting does not relocate active databases,
WAL/journals, or export archives. Python API callers own their SQLite temporary
environment. A work root cannot remove the free-space requirement of final
same-filesystem candidate installation, rollback copies, or active SQLite writes.

Capacity refusal codes remain `storage_capacity` and `scratch_capacity` for
compatibility. Their human/JSON diagnostic messages name the checked path, disk
space versus inodes (or both), and required/available counts. A probe failure
explicitly reports that capacity could not be measured. Runtime ENOSPC, EDQUOT
and SQLite FULL errors are identified by numeric error codes through wrapped
causes, never by parsing or publishing raw OS/SQLite text. Current capacity at
known work locations is included. Positive current counts do not prove which
resource caused a previous failure; those cases are explicitly undetermined.

## Source snapshots and candidates

Capture manifests the `main`, `wal`, `shm`, and `journal` names before copying,
then streams every present standard file into a private snapshot and records
post-copy identities. A manifest records schema/tool versions, canonical target
and target ID, presence, byte size, and SHA-256 for all four names. A changed
presence, size, or digest means the source changed and cannot become an
installable candidate.

Snapshots, candidates, reports, target catalogs, and installation state are
private retained evidence. Directories are created `0700`, files `0600`, and
sensitive writes use process umask `077`. They persist until exact eligible
`prune-backup`; there is no automatic retention expiry.

Cleanup opens only an admitted-local scratch copy in SQLite `mode=rw`.
It preserves captured SHM as evidence but does not reuse it as SQLite's scratch
SHM. Normal recovery obtains passive and truncate checkpoint evidence, backs up
the recovered view into a fresh candidate, closes it, reopens it, and checks
that candidate sidecars are absent. The active database and retained source
snapshot are never writable SQLite inputs.

Legacy generic SQLite cleanup remains supported. Current-v2 indicators require
separate cleanup admission: pinned schema/version recognition plus complete known
current/historical reference ownership. Unknown/incomplete schemas, migration
state, event versions, aggregate owners or missing non-FK dependencies refuse as
`cleanup_schema_unsupported`, with no candidate offered. The shared read-only
inventory supplies constraints, not authority for other mutations. See
[Copy-first cleanup](schema-support.md#copy-first-cleanup-and-installation-u27).
Backup preserves every table/value, including baseline projections, reserved
watermarks, optional/gapped event tails, current/history-only/unreferenced blobs,
inline instructions, placement, globals/credentials, legacy rows and unrelated
data. It never prunes sessions, rewrites history, synthesizes a prefix or replays
events. SQLite recovery/layout changes do not change retained source bytes.

The validation object has exactly these fields, each `pass`, `fail`, or
`not_run`: `integrity`, `foreign_keys`, `checkpoint`, `clean_reopen`, and
`sidecars_absent`. Reports also record SQLite/library versions, checkpoint
counts, file metadata, source/candidate/report identities, and the bounded
preview. They exclude user-table SQL, arbitrary row values, message bodies,
prompts, tokens, credentials, environment dumps, and unbounded exception text.

`complete` means normal SQLite handling and validation prove preservation of
the captured source set. `uncertain` means a valid candidate exists but captured
sidecar evidence, such as stale SHM without WAL or a trailing WAL fragment,
prevents that proof. `invalid` means unsupported journal evidence, malformed
WAL/checkpoint evidence, integrity failure, foreign-key failure, or another
normal-recovery failure. Neither result claims historical completeness before
capture; reports explicitly use `completeness_scope: captured_source_set` and
`historical_completeness: not_proven`.

The optional preview contains only `projects`, `recent_sessions`,
`table_issue_counts`, and `database_issue_count`. Projects expose `id`, `name`,
`worktree`, and optional credential-redacted `origin`; sessions expose `id`,
`title`, `project_id`, and `time_updated`, limited to the four most recently
updated non-archived sessions. Current v2 reads these identities from `session_v2`,
never stale retained legacy duplicates. Its nullable title becomes `""` in the
preview only, keeping the existing string-only session fields and newest-four
ordering. Other malformed fields are still omitted; legacy behavior is unchanged.
Missing legacy OpenCode tables/columns make the affected
domain summary `unavailable`, not a generic cleanup failure.

## Durable preview checkpoints

`cleanup resume --operation operation-…` resumes preview work;
`cleanup resume --operation install-…` retains the installation protocol below.
The same target/store selection is required. Preview/resume accept `--progress`:
stage names and elapsed time go only to stderr. Human terminal sessions enable
these updates automatically; JSON sessions enable them only with `--progress`.
Operation/snapshot IDs are announced after catalog registration and before source
copying. Successful and paused JSON preview results carry `operation_id`.

Source capture remains an indivisible acceptance boundary. Only a complete
pre/copy/post hash match can be reused; incomplete/diagnostic captures refuse
resume. Once accepted, resumption never recaptures active source bytes. Legacy
accepted snapshots, including an old preview marked invalid after timeout, can
be reused even without checkpoint metadata. This does not recover deleted old
scratch and does not bypass installation's current-source comparison.

The existing catalog records the creating host and exact scratch path. Resume
uses that path rather than a new default scratch selection, refuses another
host, and validates the private operation marker before reading or changing
scratch. Missing scratch can be recreated from the accepted source; changed,
foreign, or malformed markers/checkpoints refuse without deleting saved work.

The private scratch file `.opencode-db-preview.json` uses closed schema version
1 with fields `schema_version`, `snapshot_id`, `operation_id`, `target_id`,
`manifest_sha256`, `stage`, `candidate_id`, `files`, `passive_checkpoint`,
`truncate_checkpoint`, and `preview`. It binds exact IDs and the canonical
source-manifest digest. File identities are fixed local filenames with size and
SHA-256; arbitrary paths are forbidden. Only bounded approved preview fields
are stored. Unknown versions, invalid stage/file combinations, or changed file
hashes refuse. Saved data is rehashed before any prior validation gate is reused.

Durable stage order is `captured`, `copied`, `recovering`, `recovered`,
`candidate`, `integrity`, `foreign_keys`, `validated`, `published`.
`captured` and `recovering` have no reusable mutable scratch input. `copied`
binds main and optional WAL; `recovered` binds the closed checkpointed main;
later stages bind the standalone candidate. A `recovering` intent is synced
before SQLite can modify scratch input, so an interrupted recovery restages
that input. Candidate backup subsequently reads the fully checkpointed source
through read-only immutable SQLite access, never through the retained snapshot.
Candidate/recovered files and atomic metadata replacements are fsynced before
a completed stage can be reused. Passed integrity and foreign-key scans are
saved separately; incomplete scans or backups restart their individual stage.

Deadline expiry, Ctrl-C, recoverable I/O failures and abrupt process death leave
completed scratch work available. Handled operational interruptions return exit
5, `status: operational_failure`, the operation ID, bounded diagnostics, and a
copyable resume action. Every resume has a fresh finite budget. Preview and
preview-resume default to 14400 seconds; other cleanup execution defaults remain
1800 seconds. Explicit deadlines remain whole seconds in [1, 86400]. A resumed
hash verification, scan or backup still must fit within that attempt's budget.

The target-scoped `.preview.lock` is a private stable empty file. A nonblocking
advisory lock serializes preview/resume and abort for the operation and is
released by process death; no PID probing or cross-node lease is introduced.
Status reads checkpoint metadata without SQLite or full-file hashing and reports
the last saved stage. It does not assert whether the operation is still running.

Publication uses the checkpoint's stable candidate ID. A registered receipt is
rehashed and returned idempotently, including after death between publication
and scratch cleanup, provided its current-v2 recent-session summary still matches
the admitted candidate. The same comparison applies before reusing an unpublished
validated checkpoint. Only `recent_sessions` is recomputed for comparison, from
the hash-verified standalone candidate under the attempt's existing deadline;
expensive completed validation gates are not repeated. A mismatch returns an
invalid, non-installable, non-resumable API outcome with
`preview_checkpoint_invalid`; the CLI maps it to `precondition_refused`, exit 4,
with no preview or follow-up action. It preserves checkpoint/scratch and retained candidate/report bytes,
including any unregistered partial report; nothing is republished or refreshed
in place. A fresh `cleanup preview` is required for a current summary, and explicit
abort remains available for the exact unpublished operation. This preview-reuse
refusal neither revokes existing published receipts nor changes independent
selection, uncertainty approval or installation provenance checks.
Exact unpublished partial candidate/report paths can otherwise be
replaced on retry. Resumable report publication uses an exact checkpoint-bound
temporary name; abort can remove those unpublished paths before dropping scratch.
Registered candidate/report evidence is preserved. Completed previews remove
their scratch. Explicit abort discards paused work; exact eligible backup pruning
also recognizes the empty preview lock file.

## Installation and recovery

Installation selects one exact candidate. The catalog rechecks target binding,
source manifest, candidate hash, report schema, and report hash. An uncertain
candidate also requires `--approve-uncertain-report` equal to its exact report
SHA-256. Installation rechecks source identities immediately before intent and
active moves; a changed source refuses replacement.
Current-v2 schema/reference admission is independently repeated before mutation,
including for preexisting generic candidate receipts, and during scratch/active
validation. This does not change the closed report or durable recovery formats.

The database set cannot be swapped atomically. Before each same-filesystem
active-path move, the installation log persists the sequence, source and
destination paths, expected before/after presence and hashes, and next intended
mutation. The intent log is phase authority; observed filesystem paths only
reconcile against it. Each durable transition is synced before the move it
authorizes.

Phases are `prepared`, `quarantining`, `promoting`, `validating`, `installed`,
`install_incomplete`, `rolling_back`, `rolled_back`, and
`manual_recovery_required`. A fresh process may resume only recorded
before/after states. An ambiguous, changed, or missing artifact is retained and
reported as manual recovery required. `rollback` is explicit, stages immutable
snapshot copies, and restores only bytes matching the source manifest.
Restoration succeeds only after all four standard names, including recorded
absence, match that manifest. Restoring the main while sidecars remain pending is
`install_incomplete`, never successful main-only recovery. No automatic rollback
or native OpenCode startup is performed.

Successful installation validates the active database with non-migrating SQLite
open/checks and leaves the immutable snapshot retained as rollback evidence.
It does not start or validate through OpenCode; the operator starts OpenCode
separately afterward.

Scratch state records operation ID, creating host, and scratch path in the
catalog before sensitive work. Completed previews remove their own scratch;
interrupted resumable previews retain their stage checkpoints.
`abort` removes only an exact operation's same-host scratch; a different host is
reported as `scratch_cleanup_required` and is not removed remotely.

## Result and exits

Cleanup commands with `--json` emit exactly one UTF-8, ASCII-safe,
newline-terminated object on stdout, capped at 64 KiB. Top-level transfer and
inspection commands instead use their documented human-only output. `mv` and
`repair-move` are also human-only and have no JSON result. The cleanup result has
no unknown version-1 fields:

```text
schema_version, command, ok, status, exit_code, target, snapshot_id,
candidate_id, operation_id, report_sha256, completeness, validation, preview,
next_actions, diagnostics
```

`schema_version` is integer `1`. `diagnostics` is a bounded list of closed
`{code, message}` records. Machine-mode syntax failures use the same result
shape. Human output is rendered from the same result to stderr. Future result,
catalog, manifest, report, or install schemas and unknown enum values are
read-only compatibility failures: readers do not migrate them in place or
mutate active files.

| Exit | Class | Examples |
| --- | --- | --- |
| 0 | terminal success | complete preview, installed, rolled back, status, backup pruned |
| 2 | syntax/input shape | malformed command, relative path, incomplete ID |
| 3 | decision required | validated uncertain preview or missing exact uncertain approval |
| 4 | safety precondition refusal | changed source, unsupported journal, invalid target, mismatched evidence, malformed transfer archive, ambiguous project, incompatible schema, move or move-repair validation refusal, cancellation, or detached-stream refusal |
| 5 | operational/validation failure | invalid candidate, deadline, bounded I/O or validation failure, transfer filesystem/SQLite/integrity/publication failure, bounded move or move-repair SQLite or Git execution failure |
| 6 | manual recovery required | unreconcilable active installation or cross-host scratch cleanup |

Stable status values are `complete`, `uncertain`, `source_changed`, `invalid`,
`installed`, `install_incomplete`, `manual_recovery_required`, `rolled_back`,
`backup_pruned`, `status_ok`, `aborted`, `scratch_cleanup_required`,
`target_invalid`, `precondition_refused`, `syntax_error`, and
`operational_failure`.

Preview and preview-resume have a default 14400-second deadline; installation
and installation recovery default to 1800 seconds. Deadlines accept finite whole
seconds from 1 to 86400. Retained storage, scratch, staging, and rollback need
free-byte/inode preflight. Local scratch admission is limited to documented
Linux local filesystems; remote or unclassified scratch fails closed.

## Exact backup pruning

`cleanup prune-backup [--database ABSOLUTE_PATH] --snapshot ID` resolves one
complete snapshot ID through the target catalog. It refuses foreign/unknown IDs,
path-shaped IDs, prefixes, globs, changed or unexpected group members, and a
snapshot referenced by a nonterminal installation. Otherwise it removes only
manifest-bound files in that exact group and then its catalog record. An
interrupted prune has no journal or tombstone: retry the same exact ID to remove
the remaining eligible files. It never opens or mutates the active database.

`cleanup prune-backup` remains limited to retained recovery evidence and never
opens the active database. Top-level `prune` is the separate active-database
retention command specified above; neither command performs automatic cleanup,
automatic rollback, or general SQLite salvage.
