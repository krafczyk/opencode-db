# OpenCode Database Cleanup Tool

## Environment

`opencode-db` is an independent Python 3.11+ child repository in the MkChad
development workspace. It inherits the parent workspace policy in
`../AGENTS.md`. Its development short name is `opencode-db-v1`; disposable
build products, test artifacts, downloaded development tools, and temporary
files belong beneath `/tmp/opencode-db-v1`.

Use only the Python standard library at runtime. Keep the package in `src/`,
run focused standard-library tests from this child, and do not install
undeclared dependencies merely to make an optional build gate available.

## Protected State And Actors

Protected state includes operator-selected OpenCode SQLite databases, every
standard database sidecar, retained source snapshots, candidates, reports,
installation intent logs, target catalogs, credentials, prompts, session data,
and unrelated worktree contents. The operator and explicitly invoked local
tooling are trusted. Other agents sharing the worktree are cooperative but can
change files concurrently. Other local users, remote services, package
registries, external input, and data returned by OpenCode are untrusted.

The tool accepts an explicit absolute database path or the documented bounded
XDG/HOME default. It must not discover a target through OpenCode, inspect
processes, request a shutdown confirmation, or automatically run at OpenCode
startup or shutdown. Explicit values remain absolute and non-memory; default
selection does not probe paths before command-specific validation.

## Filesystem And Concurrency Assumptions

Supported hosts are Linux HPC systems, including NFS, Lustre, and GPFS. Mount
semantics, inode identity, ownership presentation, and atomicity can differ
from local ext4. Treat active databases, retained artifacts, and local scratch
as separate trust boundaries. The operator arranges service shutdown and
concurrent-use safety; this repository neither verifies nor coordinates them.
Commands must fail closed on malformed input, unknown persisted schemas,
ambiguous selection, unavailable prerequisites, and source changes at a
mutation boundary. Do not create or open a replacement empty or in-memory
database as fallback.

## Scope And Exclusions

In scope are explicit target selection, bounded diagnostics, private artifact
handling, normal SQLite recovery on copies, validation, explicit installation,
bounded recovery, exact retained-backup pruning, and explicit active-database
session pruning as those units are implemented. General SQLite salvage,
OpenCode runtime changes, journal-policy changes, process inspection, cross-node
leases, automatic cleanup, automatic rollback, and retention expiry are
excluded.

Do not inspect live MkChad state, user credentials, OpenCode session data, or
private database fixtures unless the current task explicitly authorizes it.

## Staged Prune Profile

Opt-in staged pruning permits concurrent normal same-machine OpenCode SQL
writes during a read-only consistent WAL snapshot and timestamp catch-up. It
never installs tracking tables/triggers in the source or changes the source
journal policy.
The operator still arranges shutdown/concurrency safety for explicit cutover;
the tool must not inspect processes or verify/coordinate service shutdown.

The user accepts that timestamp-only catch-up can miss changes not reflected in
the logical session's authoritative activity stamp (`session_v2.time_updated`
when present, otherwise `session.time_updated`). Persist and display that limitation honestly. Source
generation checks for this profile bind schema, session IDs/activity stamps and
non-session metadata; do not claim byte-for-byte source equivalence. Preserve
the entire original file set at cutover. Existing cleanup provenance and native
in-place prune guarantees are not weakened by this opt-in profile.

Staged SQLite images and sync metadata are tool-owned local work files. Their
rollback-journal transaction policy may be selected explicitly for atomic
attached-database commits; this exception does not authorize source journal
changes. Job state, recovery intent and exact artifact paths must be private,
versioned, target/host-bound and fail closed when changed or ambiguous.

## Session Schema Ownership

`src/opencode_db/session_schema.py` owns supported pruning layouts and the
native-first logical session catalog. Read README's **Supported database layouts**
before extending it. Same-ID legacy/native rows count once but both physical
families participate in size/deletion. Never infer ownership merely from a
`session_id` column: automations and external blob-catalog rows are independent;
database-stored shared blobs require reference accounting across retained
projections, instruction state and durable history before deletion. File-backed
blob catalogs and external files are separate assets: selecting a copied database
does not authorize deleting its original external files. `prune disk-blobs`
requires an explicitly selected exclusive directory and its offline runtime
database; account for every external-catalog row regardless of session labels.
Never use a missing catalog as an empty reference authority. Do not traverse
subdirectories or remove symlinks, temporary uploads or unknown disk entries.
Native export/import and project moves are not
supported by the pruning-layout resolver. Unknown session-linked state still
refuses; do not bypass it by creating placeholder tables or weakening checks.

## Verification And Git

Run `python3 -m unittest discover -s tests -v` and compile checks for changes
to this repository. Run one resource-intensive suite at a time. This child has
independent Git history; inspect its status before any commit and do not modify
the parent gitlink until the coordinating agent directs that integration.
