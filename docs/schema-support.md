# Schema, dependency inventory, transfer, move, prune and cleanup support (U25–U27, U36–U37)

This is the standalone tool's R18–R19 schema boundary. It does not change native
OpenCode validation or constitute actual-binary migration/adoption evidence.

## Families and authority

`opencode_db.schema.detect_schema(connection)` returns immutable family/table
metadata. Its caller owns the connection and read transaction. Inspection opens
only the selected existing file with `mode=ro`, begins one consistent transaction,
and performs integrity/FK checks. No migration, checkpoint, journal-policy change,
process inspection, provider work or OpenCode startup occurs.

| Family | Identity / placement | Visible and pending history |
| --- | --- | --- |
| `v1` | `session` and `project` | Legacy `message`/`part`, optionally with `event`/`event_sequence`; absent transitional tables are not invented |
| `transitional` | Pre-split `session` | Known `session_message`, `session_input` (both `seq` and `admitted_seq` input orderings), and opaque inline `session_context_epoch`; separate legacy history remains visible |
| `v2` | `session_v2` and `project`, even when legacy tables/IDs persist | Only current `session_message` projections are visible; consume-only `session_inbox` plus retained predecessor `session_pending` are pending, not visible messages |

Without `session_v2`, the presence of any known `session_message`, `session_input`,
or `session_context_epoch` table distinguishes `transitional` from `v1`.
Event tables alone do not: native migration `20260323234822_events` predates
session projections. Their session-owned rows still contribute to legacy estimates.

Current v2 requires the pinned column and FK ownership layouts for the session,
instruction, inbox/pending, event, KV, workspace and worktree tables. Known native
migration IDs are recognized through `20261007190000_azure_cli_external_credential`
(49 current IDs, plus historical pre-split marker
`20260730195856_optional_session_title`). A journal is not proof that native
migration actually ran. With retained nonempty legacy sessions, the KV marker
`migration.v1-v2` must be `{"phase":"completed"}`. A fresh bootstrap with no legacy
sessions need not have that marker. In-progress/unknown markers refuse.

Unknown current columns, event/message types or versions, mixed old input/epoch
tables with `session_v2`, unknown session-linked tables (selector columns or FKs),
linked triggers, and unavailable required ownership dependencies refuse. Advanced
pre-split instruction-table layouts are explicitly unsupported, not guessed to be
current v2. Legacy inspection retains column-based compatibility; legacy mutation
schema admission is unchanged and remains stricter than minimal inspection.

Visible user rows and **completed** assistant rows (`data.time.completed`) are
reported separately from pending user inputs. Current-v2 pending synthetic items
and compaction/move controls have separate counts. Retained legacy rows are not
counted again as visible current-v2 history. Duplicate pending IDs or IDs already
visible are refused. Only `show-session` prints selected transcript/pending-user
text; project/list views omit message bodies, instruction values, session metadata,
permissions, model/provider metadata, workspace bindings and all credential rows.

## Estimates and non-FK ownership

Public read-only primitives are `session_logical_sizes(connection, project_id=...,
session_id=...)`, `project_logical_sizes(connection)`, and
`project_logical_bytes(connection, project_id)`. They return integer byte counts
and raise `SchemaError` for unsupported/incomplete ownership; SQLite read failures
remain SQLite errors. They perform no SQL writes and require a caller-owned
consistent read transaction. Inspection maps refusals to `InspectionError`.

`schema.session_logical_sizes` additionally accepts keyword-only
`check_deadline: Callable[[], None] | None = None`. This zero-argument cooperative
callback is checked within session inventory, sequence/reference scans,
per-session estimates, ancestor traversal and closure byte/reference aggregation.
Callback exceptions propagate unchanged; omission retains existing read-only
results and refusal ordering. Callers own SQLite progress handling; the callback
does not preempt individual SQL statements or JSON decoding. The prune-module
`session_logical_sizes(..., deadline=...)` forwards its existing absolute
`time.monotonic()` deadline check and raises `PruneOperationalError` on expiry
within those Python loops, rather than waiting for all closures to finish.

Bytes are SQLite's `length(CAST(value AS BLOB))` for every non-NULL stored value.
This includes numeric textual representations, not SQLite record/page storage.
Indexes, schema, freelist, WAL/SHM/journals, external snapshots/files and physical
overhead are excluded. These are session-state logical estimates, not total DB
size, export sizes, removable bytes or a prune preview for current v2.

- V1 requires the legacy session/message/part/todo/share family for estimates;
  present event tables and transitional projection/input/epoch tables are also included.
  Every column is charged; context baselines/snapshots remain opaque inline bytes.
- V2 directly owns `session_v2`, `session_message`, `session_inbox`,
  `session_pending`, `instruction_entry`, `instruction_state`, and the matching
  session `event_sequence`/`event` rows. Matching retained legacy
  `session`/`message`/`part`/`todo`/`session_share` rows are charged under the
  **current** session's Project, not their stale legacy Project.
- Message IDs inside same-session events/revert state refer to projections or
  historical facts already charged to that aggregate, not additional row owners.
  They are not generically required to survive in current projections: revert
  can remove projected messages while retaining events. External snapshot/file
  IDs do not authorize filesystem traversal or an external-file size claim.
- Current `parent_id` and `fork_session_id`, and retained created/forked event
  parents, extend a session's closure to the ancestor's complete supported
  session state. Fork boundaries use native `before`/`through` plus `messageID`
  and must resolve to the recorded parent's projection. Closure is finite and
  deduplicated, including repeated/cyclic ancestor links; it never pulls children.
  A deleted parent or a parent revert that removed the recorded fork boundary
  therefore refuses a complete closure estimate; metadata inspection remains
  available when declared integrity/FKs are valid.
- `instruction_state.initial_values` and `current_values` are source-key → hash
  maps. Retained `session.instructions.updated.2` deltas also retain blobs
  (`removed` is a tombstone, not a hash), as do `session.forked.2.instructions`.
  All referenced `instruction_blob` rows must exist, even when referenced **only
  by history**. `instruction_entry.value` is inline JSON, not a hash reference.
- Current workspace rows, the exact-location `mkchad.directory:[directory,workspace]`
  KV binding, and `mkchad.instructions-reset:SESSION` KV cutoff are dependencies.
  Each binding requires exactly one worktree registration for its
  `(projectID, root)`; unbound current-session locations need no registration. Registration
  bytes remain excluded from logical session sizes. Bindings never override
  authoritative session Project/placement. Project
  resolution event aggregates (`worktree.resolved.1`) are shared placement-replay
  dependencies. Only their stored bytes are included; no replay is performed.
- Blobs, workspace/binding and project-event dependencies are charged once per
  closure. A project's estimate unions its sessions' closures, so it is **not**
  the sum of overlapping current-v2 session estimates. Projects can overlap when
  ancestors belong elsewhere. Projects without authoritative sessions report 0.
- Unreferenced blobs, dormant legacy-only sessions and confirmed deleted-session
  event aggregates are not payload owned by an extant current session. A retained
  Session event aggregate with neither a current session nor a retained
  `session.deleted.2` fact has unknown ownership and refuses estimates. Project records,
  worktree registrations, global configuration/KV and credential/account tables
  are not session payload. Arbitrary JSON metadata, files and snapshot IDs are
  opaque values, not a generic reference-discovery interface.

Non-FK dependency failures explicitly refuse estimates; basic metadata inspection
does not claim dependency completeness. Declared FK/integrity failures always
refuse inspection. A selected transcript does not parse another session's body.

## Baseline, watermark, retained tail

Native `v1-migration.bun.ts` writes transformed messages as a **projection
baseline**, reserves their highest sequence in `event_sequence`, and does not
manufacture corresponding v2 events. A fork similarly copies settled projections
and reserves their sequence range. Native Bus advances watermarks even with
event persistence disabled (the default); retained events are optional and may
begin after an imported baseline or have gaps. The tool neither demands a complete
event prefix nor treats a high watermark as evidence of retained event rows.
Stored message/input/instruction/event sequences must fit their aggregate's
reserved watermark; absent/behind/malformed watermarks refuse estimates.

The retained `event.type` encoding is `TYPE.VERSION`, **not** a JSON envelope or
an `@VERSION` suffix. Supported current Session durable events use version 1,
except `deleted`, `forked`, `instructions.updated`, `tool.success`, and
`tool.failed`, which use version 2. The MkChad internal `instructions.reset.1`
and replay-only `message.content.updated.1` are included; live stream deltas are
not durable events. `worktree.resolved.1` uses Project aggregate ownership.
Unknown retained event types/versions refuse rather than claiming full estimates.

## Transfer selectors and admission (U26)

`session_dependencies(connection, frozenset(session_ids))` returns immutable
`SessionDependencies` with `session_ids`, `blob_hashes`, `workspace_ids`, `kv_keys`
and `project_aggregates` frozensets. It reuses the same read-only inventory and
ancestor closure as estimates, returning only keys. The caller owns a consistent
read snapshot and SQL integrity checks. Another family, missing selected ID,
unknown layout/version or missing non-FK dependency raises `SchemaError`; SQLite
errors propagate. It never writes SQL. Estimate bytes and selectors are metadata,
not automatic mutation authority. Typed dependency categories keep a blob hash
distinct from a workspace, KV or Project aggregate key.

`validate_legacy_part_ownership(connection)` is a narrow read-only invariant used
by inventory and v2 destination preflight. On a caller-owned snapshot, it returns
`None` when legacy parts are absent or reference messages with the same session
owner; mismatches or a missing message table raise `SchemaError`. SQLite read
errors propagate. It neither writes SQL nor validates the entire v2 closure,
which may legitimately depend on shared rows about to be imported.

`directory_binding_key(directory, workspace_id)` is pure exact-location key
encoding for stored string directory/workspace IDs (or `None` for no workspace),
with compact JSON, Unicode preserved and null workspace identity. It performs no
normalization or I/O; serialization errors for unsupported types propagate.

Public `transfer.export_sessions(database, project_dir, export_dir)` writes a
private mode-0600 version-2 current-v2 SQLite archive, atomically published inside
the mode-0700 output directory. Public
`transfer.import_sessions(target_project_dir, database, import_file)` validates
the archive and destination, preflights shared key conflicts before persistent
writes and commits one atomic session-closure replacement. Paths are existing
absolute selections except the created export directory; database opens use
non-creating `mode=rw`, archive reads use `mode=ro`. Both APIs raise bounded
`TransferError` refusals or `TransferOperationalError` for operational/SQLite
failures, without row contents. Outcomes report Project IDs, artifact paths and
closure session counts, never bodies. No OpenCode/process/provider action occurs.

Version-2 archives declare the v2 family, exact recognized migration-ID set and
`projection-watermark-optional-tail` mode. Baselines, watermarks (including replay
owner IDs) and optional tails copy verbatim. Neither a full event prefix nor
runtime archival mode is inferred. Ancestors may cross Projects but never pull
unrelated sibling/child sessions; retained legacy parent/FKs outside this current
closure refuse. Referenced shared state and minimal necessary Project identities
are included; credentials, arbitrary global KV/config and Project commands are
excluded. Only current-session/exact-binding-root worktree registrations are
included, not dormant registrations for the entire Project.

Current-v2 import **preserves original placement**. Target Project records and
worktrees must already agree, target directory must be the recorded source
directory, table/FK signatures and migration-ID sets must match, and shared rows
must be absent or identical as stored. Shared conflicts include blobs referenced
only by history. Target global migration completion must already permit any
retained legacy rows; it is never imported as new authority. Existing current IDs
outrank legacy duplicates for collision decisions. A different Project/location
or mixed-family conversion refuses. V1 version-1 archive/remapping behavior is
unchanged. Legacy part/message ownership mismatches refuse before cascading
deletes. An exact location with no archived binding must have no destination
binding either; destination-only bindings refuse without deleting shared state.
V1 retains its stricter legacy transfer schema admission. Exact closed
archive, collision and replacement rules are in [the protocol](protocol.md#session-transfer).

## Structured move and repair-move (U36)

The public `move.plan_sibling_move(MoveRequest)` and
`move_repair.plan_move_repair(MoveRepairRequest)` APIs return immutable reviewed
plans from one consistent read-only SQLite transaction. They retain the existing
lexical flat-sibling topology, local bounded Git probes, dirty-tree acceptance,
complete human previews and confirmation policy. A move requires matching origin
identity (or root-commit fallback), attached/detached state, branch and HEAD;
repair requires identity and captures branch/HEAD as freshness evidence, allowing
an advanced target. Neither operation writes checkout bytes or contacts remotes.

The public `apply_sibling_move(reviewed, progress=...,
application_timeout_seconds=...)` and `apply_move_repair(reviewed,
application_timeout_seconds=...)` return `None` after one atomic commit. Existing
finite writer-lock, application deadline, schema/Git freshness, integrity/FK and
rollback contracts remain. They raise bounded `MoveError` refusals or
`MoveOperationalError` for local execution failures; SQLite/Git row contents and
credentials are never diagnostics. Interruptions roll back and propagate after
connection cleanup. No service/process/provider action occurs.

The internal v2 adapter uses shared **read-only** schema/dependency selectors for
closure validation, with independent move admission and target preflight. Known
current v2 is required, including native Project/registration column layouts,
permitted mutation constraints and no unknown linked state. Before writes, it
re-captures schema, exact selected structured rows and a bounded digest of retained
session/ancestor baseline, watermarks, optional tail, referenced current/history
blobs, workspace/binding/reset and migration dependencies. Capture uses existing
250,000-row / 64-MiB aggregate limits, 16-KiB location/ID bounds and 16-MiB structured
JSON bounds; repeated dependency observations are conservatively charged. The
shared global dependency inventory is size/row-bounded before materialization,
so a database over those known-inventory bounds can refuse even for a small
selected Project. Global event/binding and foreign current-session move-control
observations participate in freshness; unrelated changes to those observations
may also require a new preview. Unknown
or missing non-FK references refuse, including root registration and history-only
hashes. Read-only recognition/estimates never independently authorize mutation.

### Exact writable current-v2 fields

| Owner | Supported mapping |
| --- | --- |
| `project` selected ID | `worktree` and each `sandboxes` element |
| `project_directory` selected Project | `directory` key; payload preserved |
| `worktree` selected Project | `directory` key; strategy/timestamp preserved |
| `session_v2` selected Project | `directory` only; workspace ID and relative `path` preserved |
| `kv` `mkchad.directory:[directory,workspace]` belonging to selected Project | Exact key directory and JSON `root`; `projectID`, workspace identity and timestamps preserved; root requires its worktree row |
| `session_message` `location-switched`, selected current sessions | `data.location.directory` and optional `data.previous.location.directory` |
| `session_inbox` `move` / retained `session_pending` `move`, selected current sessions | `payload.location.directory` / `data.location.directory` |
| `event` `session.created.1` / `session.moved.1`, selected current sessions | `data.location.directory`; moved control's optional `directoryControl.expectedSource.directory` and `directoryControl.root` |
| `event` `session.inbox.enqueued.1` move item, selected current sessions | `data.item.payload.location.directory` |
| `event` `worktree.resolved.1`, selected Project aggregate | `data.directory` |

All locations must fit the same supported sibling family (or the explicit two
families in repair). Cross-Project placement facts or other Project resolution
facts adopting the selected Project refuse rather than authorizing foreign
history edits. Null-bound workspace rows may be referenced and are never changed;
provider-owned non-null bindings have no generic relocation contract and refuse.
Extra location-reference/control/binding fields or duplicate structured JSON keys
refuse rather than being silently discarded. Arbitrary JSON paths are not scanned
for strings or interpreted as location authority. A JSON scalar containing an
allowed changed field may be reserialized, preserving its other semantic values.

Move requires vacant registration/binding target keys and no other Project's
target placement. A source binding also used by another Project's current session
refuses, as does foreign placement history referencing the selected Project.
Both move and repair inspect bounded declared `move` payloads in `session_inbox`
and `session_pending` belonging to other Projects' current sessions. A payload
whose `projectID` names the selected Project refuses before DML regardless of
optional archived enqueue events. These foreign rows are never rewritten;
their observations enter the same freshness digest and under-lock recapture,
so insertion after preview requires a new preview or refuses the inbound move.
Other control types and arbitrary strings are not destination authority.
Repair drops source sandbox duplicates as before, and compatible
registration twins (`project_directory`: type/strategy; `worktree`: strategy).
An exact-location binding twin drops only when its selected Project/root agrees
after both roots receive their reviewed mappings. The target row is retained;
its root alone is rebased if it was also contaminated, preserving other values.
All other source fields rebase. Conflicts refuse before DML. Current IDs/Project
ownership never change; retained legacy rows, even duplicate current IDs with
stale legacy placement, remain historical state and are not rewritten.

Prompt, assistant, instruction, tool, arbitrary metadata and provider-binding
content are opaque. **Every instruction blob key/payload remains unchanged**,
including history-only and unreferenced blobs. Initial/current instruction maps,
inline instruction entries, reset cutoffs, IDs, parent/fork boundaries, relative
subpaths, timestamps, migration state, watermarks and non-location events stay as
recorded. No direct-control event, instruction reset, prefix or baseline replay is
manufactured. Supported retained placement fields change coherently with current
placement and existing structured notices; optional tails and gaps remain valid.

`test_v2_move.py` characterizes the changed tool behavior on real SQLite with real
dirty copied Git checkouts, without native startup. Its continued-tail seam is
limited to pinned Bus sequence fencing and Moved placement/notice SQL: a retained
already-reserved event is fenced, then one deterministic later event updates
mapped placement once without re-projecting imported baseline rows, with archival
explicitly enabled/disabled. It does not execute native Bus/projectors, instruction
reset, Bun migration/reopen or claim complete event reconstruction. U28 owns
actual-binary migration acceptance. Source pin and field authority are the same
as below, additionally `session-inbox.ts`, `session-message.ts`, `worktree.ts`,
`workspace/driver.ts` and `session/message-updater.ts`.

## Direct pruning and vacuum (U37)

Public `prune.plan_prune(PruneRequest, now_ms=...)` returns an immutable reviewed
plan from a bounded `mode=ro` snapshot. `apply_prune_plan(plan)` re-captures under
`BEGIN IMMEDIATE`, refuses stale IDs/statistics or v2 dependency evidence, and
commits only authorized ownership. `prune_sessions(database, ...)` composes those
APIs for already-authorized callers. They return `PruneOutcome` aggregate counts
and requested logical/physical estimates; they raise bounded `PruneError` refusals
or `PruneOperationalError` failures. `PruneCommittedError.outcome` records deletion
already committed before later failure/interruption. These APIs do not start
OpenCode, discover processes, run migration/replay or coordinate shutdown.

The internal `prune_v2` adapter reuses this module's ownership/ancestor/estimate
inventory but owns **separate prune admission**. Legacy transfer's validator and
cleanup/install have their own admission. Current-v2 identity, Project scope and
timestamps come only from `session_v2`; stale legacy duplicates are historical.
Count and time semantics, confirmation, candidate/ID bounds, per-phase deadlines,
foreign-key enforcement, under-lock freshness, atomic rollback and independent
post-commit vacuum-only retry retain the existing public protocol.

Size targets retain a newest prefix by **union closure** bytes, including shared
blobs/placement/ancestors once. They are not sums of overlapping session estimates.
The public prune-module estimate wrappers also delegate current-v2 estimates to
the shared read-only schema primitives. Prune preview/outcome deleted bytes instead
count only actually removable row payload: selected directly-owned state plus
selected reset rows and exclusive referenced blobs, each once. Project/workspace/
binding dependencies are retained and excluded from that delta. Database logical
totals include all non-system table payload; physical page/index/freelist/WAL and
record overhead remain excluded. No logical value predicts disk recovery.

Deletion removes selected `session_v2` and direct children, matching retained
legacy Session/message/part/todo/share rows, selected Session events/watermarks and
exact reset cutoffs. Parent/fork dependencies from unselected current or legacy
Sessions and retained created/forked facts—including deleted aggregate histories—
refuse before persistent DML. Actual inbound FKs cannot cascade into an unselected
owner or metadata row. The tool does not expand selection or rewrite references.

Blob holders include all current initial/current maps and **all** supported
retained instruction-update/fork facts across Projects, even if their aggregate is
confirmed deleted. A selected-used hash is deleted only with no surviving holder;
unreferenced blobs remain. Missing hashes, unknown aggregate ownership/event or
schema versions, duplicate-key reference JSON and incomplete closure refuse even
for zero selection. Deleted-aggregate fork facts conservatively require the parent
and recorded boundary too. `removed` is a delta tombstone; inline instruction
entries, arbitrary JSON/opaque strings and external files are not reference APIs.

Projects, workspace/worktree/binding rows, migration state, dormant legacy-only
Sessions and global credentials/configuration never enter deletion ownership.
Survivor baselines, reserved watermark/owner and optional/gapped tails stay exact;
no event prefix or replay is invented. Global known inventory/schema capture is
capped at 250,000 observations / 64 MiB before materializing reference JSON. Its
private digest includes known Session/legacy, blob, placement, recognized KV and
migration observations, so unrelated changes can stale a scoped preview and large
global state can refuse small selections. Global credential/arbitrary KV values
are not captured. Current-v2 dependency/cascade scans share the public phase
budgets in addition to health scans.

`test_v2_prune.py` and the public CLI process test in `test_cli.py` use synthetic
real SQLite. They cover selection/union/removable-byte boundaries, all known
survivor/history hash holders, preserved global/legacy state, ownership/reference
refusals, freshness, interruption/late rollback and post-commit vacuum recovery.
The vacuum failure test executes real SQLite `VACUUM` with its internal ATTACH
denied by a fixture authorizer, then retries only vacuum and checks surviving rows.
This establishes the changed tool boundary, not native startup/replay/migration
or private-data acceptance. Authoritative installed-wheel acceptance is recorded
below separately from these source fixtures.

## Copy-first cleanup and installation (U27)

`cleanup.clean_snapshot(snapshot_dir, scratch_dir=..., deadline_seconds=...,
environment=..., hooks=..., progress=...)` now supports recognized current-v2
snapshots as well as the existing legacy/generic SQLite path. It returns the
existing `CleanupOutcome` classes and finite-budget resumable outcomes. Unknown
or incomplete v2 schema/reference ownership returns a non-installable outcome
with `cleanup_schema_unsupported`. It never opens captured active/retained source
paths through SQLite: all recovery, checkpoint, backup and validation occur on
admitted scratch, with captured SHM retained only as evidence. Registered
standalone candidate receipts may be read immutably when returning a published
preview. Main/WAL/SHM/journal capture, recorded absences, report schema and
byte-evidence checkpoint/recovery formats are unchanged.

`cleanup_schema.validate_cleanup_schema(connection, check_deadline=...)` is
operation-specific read-only admission, not permission derived from detection.
The caller owns a scratch/candidate connection, SQLite progress handler and finite
budget callback. It returns `session` for legacy generic compatibility or
`session_v2` after current-v2 checks; `SchemaError` refuses unsupported ownership,
while SQLite/deadline failures propagate to the owning cleanup/install classifier.
It reuses pinned schema detection and the shared reference inventory without
calculating overlapping per-session size estimates. Complete known current and
retained historical references are required, including history-only hashes for
deleted aggregates, parent/fork boundaries, placement bindings/registrations,
sequence watermarks and recognized aggregate owners. Duplicate-key instruction
maps/event JSON refuse ambiguity. No complete event prefix is required.

Every table and SQLite value is preserved by backup, including global credential
and configuration rows, dormant legacy-only rows, unreferenced blobs and unrelated
tables. Nothing is selected for deletion or rewritten, and no event is replayed
or synthesized. The bounded session preview uses only authoritative `session_v2`
rows; private bodies, blobs, metadata and global values do not enter reports.
Absent v2 titles normalize to empty strings in the preview, without changing
candidate values or the closed string-only preview schema. Before reusing a
published receipt or validated checkpoint, cleanup compares its saved
`recent_sessions` to that admitted candidate's current-v2 summary. A mismatch
(including a pre-U25 legacy-derived summary) returns non-installable,
non-resumable `preview_checkpoint_invalid` with no preview. Saved work and all
retained report bytes/hashes remain unchanged; obtain a current summary through
a fresh preview, optionally explicitly aborting the old unpublished operation.
Matching summaries still reuse completed gates and published candidate identities.
Existing published receipt selection and exact report approval remain independent.
Source/retained files remain exact bytes; SQLite's recovered candidate need only
preserve their committed semantic state, not physical page layout or unfinished
transactions. `complete` still applies only to the captured source set.

`install.install_candidate(...)` independently repeats cleanup admission before
active mutation, then validates a scratch candidate copy and the installed file.
The existing public selection/install/status/resume/rollback APIs, exact report
approval, final source-set freshness checks, private durable per-file move intents
and complete-set restore checks apply to v2. A preexisting generic receipt alone
cannot authorize incomplete v2 ownership. Recovery continues to accept only logged
exact before/after bytes; it does not infer missing state or open original retained
files in SQLite. An interrupted restore with only the main restored is incomplete
until every recorded sidecar/absence matches. Exact backup pruning retains all
nonterminal installation material. Quiescence and restart remain operator-owned.

`test_v2_cleanup.py` exercises real WAL-only commits, full-table/source-set
preservation, privacy, refusal/uncertainty, existing deterministic checkpoint and
validation hooks, hard exits between renames, full-set rollback and fresh-process
CLI preview resume/install on both families. Preview regressions cover real
legacy-derived published receipts (complete/uncertain), validated checkpoints
with/without an unregistered partial report, unchanged report/approval evidence,
and nullable-title newest-four ordering and matching-summary resume.
Existing generic/v1 cleanup, capture,
install, preview-resume and CLI suites remain regression coverage. These are
synthetic SQLite proofs, not actual Bun migration or private-data acceptance.

## Other mutation boundary

Schema recognition does not grant mutation admission. Current-v2 indicators
still explicitly refuse staged prune/timestamp catch-up. New v2 staged jobs refuse before allocation and
resumed source-schema checks refuse before legacy selection/cutover. Existing v1
staged behavior, timestamp-only residual and operator-owned quiescence remain;
v2 staged parity is not claimed. These operations provide a bounded v2-not-supported
refusal. Cleanup/install/recovery support is scoped separately above. U26
transfer remains placement-preserving and refuses relocation/mixed-family conversion.

## Fixture/source provenance and verification

Source reviewed at native commit `795e88fba7b7bb51755873af52672a8281ceeca8`, based
on upstream `4617210822bdbb31e5749751afbfb4584ccedac8` (manifest 2.0.26):

- Core `session/{sql,instruction-state,projector,history}.ts` and
  `session/mkchad-directory-state.ts` define current ownership and placement.
- Core `database/{schema.gen,migration.gen,migration,v1-migration.bun}.ts`,
  migrations `20260127222353`, `20260323234822`, `20260603040000`, `20260604172448`,
  `20260605003541`, `20260622142730`, `20260804233008`, `20260812181746`, and
  current project/worktree/workspace/KV/event SQL define the persisted families.
- Core `bus.ts` and Schema `event.ts`, `session-event.ts`, `session-message.ts`,
  `session-fork.ts` define event suffixes, versions, optional archival and bounds.

`tests/v2_schema.sql` transcribes native current column order/types/defaults and
PK/FK ownership, plus the initial legacy DDL and its retained session-column
additions from the pinned migration chain. It keeps
the ownership/ordering indexes, not every performance index or global account
table. Fixture values are synthetic. `sqlite_fixtures.create_legacy_database`
uses the retained legacy DDL and the named pre-split projection/input/epoch
migrations. Its `events=True` non-transitional case uses the original
`20260323234822_events` DDL (before `owner_id`/`created` additions) and synthetic
session-owned event rows; `create_v2_database` models a completed migration with changed v2
Project/placement, legacy duplicates, optional retained tail and history-only
blobs. These fixtures are source-backed layouts, **not** native migration output.
Actual Bun migration is U28's gate.

Focused checks: `python3 -B -m unittest discover -s tests -p test_v2_schema.py -v`,
then `test_inspect.py`, `test_target.py`, and affected mutation suites. The child
boundary remains `python3 -B -m unittest discover -s tests -v`, external-bytecode
compile checks and isolated installed-package smoke. Use the environment's
isolating supervisor for executable checks; never substitute live DB defaults.

The U25 authoritative final run passed all **270 tests** with default warnings,
and all **43 Python modules** compiled with bytecode outside the checkout.
Source-transcribed current/legacy DDL, migration IDs and event versions matched
the pinned native sources. Nine review lenses and independent validation found
one historical family-classification defect; the source-backed regression failed
before the fix and passed afterward. Narrow coverage suggestions remain recorded
as testing gaps rather than demonstrated defects.

An actual isolated wheel build and install also passed v1/v2 inspection, estimates,
privacy, source preservation, help and unported-v2 prune refusal. The build used
the declared backend with task-local `setuptools==80.9.0`; no runtime dependency
or system installation was added. Measured wheel
`opencode_db-0.1.0-py3-none-any.whl` has SHA-256
`f0feb91fb5ecb9645d08b2362042a5faa3a989db937ae36cc2a9e825032e4539`.
Receipts are under `/tmp/opencode-db-v1/u25/runs/host-full-final`, `host-compile`,
`host-source-ddl` and `host-wheel`. Earlier fixture/warning/build-prerequisite
limitations remain in the task handbacks; they are not relabeled as passes.
This package proof does not establish actual Bun migration or private-data
acceptance. The port uses the separately authorized `mkchad-v1-2` worktree;
concurrent uncommitted v1 help changes were not included.

U26 adds real SQLite public API/CLI transfer fixtures in `test_v2_transfer.py`
and `test_cli.py`, preserving existing v1 transfer tests. The continued-event
fixture characterizes native `Bus.commitDurableEvent`'s sequence fence
(`bus.ts:342–434`) and additive `SessionProjector.applyUsage`/`UsageRecorded`
(`session/projector.ts:61–75,661`) at the same source pin. It checks unchanged
imported projections/tails and one application of a deterministic later event
under both explicit archival settings. This narrow SQLite seam proves the
transfer contract; it does not execute native Bus/projectors or migration, and
is not an OpenCode-native conformance gate. U28 owns actual Bun migration proof.

U26 authoritative acceptance passed **285 tests** with default warnings and
compiled **45 Python files** outside the checkout. Default-policy SQLite
`ResourceWarning` output remains recorded; this is not a warning-free result.
Nine review lenses plus independent validation identified three ownership gaps:
an outside-closure legacy cascade, missing binding-root registrations, and
destination-only bindings. Public SQLite regressions failed before the repairs
and now verify refusal before persistent DML with unchanged destination state.
Narrow test-coverage suggestions remain separate from demonstrated defects.

The actual isolated wheel build/install passed legacy and v2 CLI round trips,
repeat-import idempotence, archive privacy, blob-conflict source preservation,
baseline/watermark retention and still-unported prune refusal. The existing
task-local declared setuptools backend was reused offline; no backend download
or runtime dependency was added. Measured wheel
`opencode_db-0.1.0-py3-none-any.whl` has SHA-256
`7efb0ebc641bb1eab1daf9ca431f689a5472b2a96211a8bc682c8b0909bab220`.
Final receipts are under `/tmp/opencode-db-v1/u26/runs/hc26full01`,
`hc26compile01` and `hc26wheel01`; failed iterations remain in the unit handbacks.
These source/installed transfer observations do not establish native migration,
private-data acceptance, release qualification or live adoption.

U36 authoritative acceptance passed **303 tests** with default warnings and
compiled **47 Python files** outside the checkout. SQLite `ResourceWarning`
output remains recorded. Nine review lenses and independent validation found
one cross-Project pending-move gap when archived enqueue events are absent;
proof-first move/repair regressions now establish refusal before persistent DML,
including controls introduced after preview. A capture-local KV index removes
repeated binding-twin scans without changing capture or repair semantics.

Actual offline wheel installation passed v1/v2 CLI move and repair with real
dirty copied Git fixtures, confirmation refusal, safe output and checkout-byte
preservation. Measured wheel `opencode_db-0.1.0-py3-none-any.whl` has SHA-256
`26765cafa9a6cfbcbb97758a1ddfa5e35b3f9662c11184239eab9d48de12c5f4`.
Receipts are under `/tmp/opencode-db-v1/u36/runs/hc36full01`, `hc36compile01`
and `hc36wheel01`. Source-backed optional-tail characterization remains distinct
from actual native replay/migration; later cleanup, pruning and adoption gates
are not established by these move observations.

U37 authoritative acceptance passed **322 tests** with default warnings and
compiled **49 Python files** outside the checkout. SQLite `ResourceWarning`
output remains recorded. Nine review lenses and independent validation identified
one deadline gap in the public v2 session estimator. A controlled-clock ancestor
regression failed before the fix; cooperative inventory/closure checks now stop
with the existing operational error, while callers omitting the optional callback
retain their prior read-only behavior. Review coverage suggestions remain distinct
from demonstrated defects. A simplification pass reuses the existing single-Project
closure estimator and removes an unused import without changing deletion admission.

Actual offline wheel installation passed both v1/v2 CLI pruning, confirmation and
zero-selection preservation, real SQLite vacuum failure after committed deletion,
vacuum-only recovery, preserved metadata/credentials and explicit v2 staged refusal.
The initial installed-smoke fixture assumed a v2-only workspace table existed in
v1; its table comparison was corrected and the failed receipt retained. Measured
wheel `opencode_db-0.1.0-py3-none-any.whl` has SHA-256
`9a7d811bd8d97796347c83376948c3e44587f7fdc37208461bb0272fa9989f37`.
Final receipts are under `/tmp/opencode-db-v1/u37/runs/hc37resume-full`,
`hc37resume-compile` and `hc37resume-wheel-final`. These results do not establish
native migration, private-data acceptance or later release/adoption gates.

U27 authoritative acceptance passed **337 tests** with default warnings and
compiled **51 Python files** outside the checkout. Existing SQLite
`ResourceWarning` output remains recorded. Nine review lenses and independent
validation identified two preview defects: omitted untitled current sessions and
legacy-derived summaries reused from earlier generic receipts/checkpoints. Real
SQLite regressions failed before the fixes and now verify authoritative ordering,
explicit stale-summary refusal and immutable retained evidence. A proposed stronger
queued-workspace validator was rejected against native supported behavior and was
not added. A reuse pass retains exact callback ordering through the shared checked
iterator; broader cold-path refactors were left outside this unit.

Actual offline wheel installation passed v1/v2 WAL cleanup/install, all-row and
captured-file preservation, interrupted v2 installation with explicit full-set
rollback, privacy and exact terminal backup pruning. The initial smoke expected
success from deliberately incomplete installation status; its expected exit was
corrected to the existing exit 5 and the failed receipt retained. Measured wheel
`opencode_db-0.1.0-py3-none-any.whl` has SHA-256
`3131b22e8dd4db4600594226bab854e2077ce06e7a30f4d4f7df0b80616d4288`.
Receipts are under `/tmp/opencode-db-v1/u27/runs/hc27-full`, `hc27-compile` and
`hc27-installed-final`. Actual compiled-Bun migration and coherent v1 restore
remain U28 evidence; no private-data or live-adoption acceptance is implied.
