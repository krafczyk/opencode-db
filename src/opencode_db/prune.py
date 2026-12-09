"""Prune complete known session state from one explicitly selected SQLite database.

The public operation resolves supported physical layouts through
``session_schema``. It estimates logical payload bytes without rendering row content,
refuses incomplete or unknown session-linked schemas, and changes only the
selected existing database in one immediate transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import math
import re
import sqlite3
import sys
import time

from .transfer import (
    CHILD_SESSION_TABLES,
    TransferError,
    TransferOperationalError,
    _columns,
    _existing_regular_path,
    _open_rw,
    _quote,
)
from .session_schema import SessionLayout, resolve_layout, schema_identity, session_relation
from .blob_gc import BlobInventory, BlobState, BlobSummary, delete_scheduled

_MAX_VALUE = (1 << 63) - 1
_MAX_NUMERIC_DIGITS = len(str(_MAX_VALUE))
_BUSY_TIMEOUT_MS = 10_000
_SELECTION_TABLE = "_opencode_db_prune_selection"
_SELECTION_BATCH_SIZE = 1_000
_PRUNE_PROGRESS_OPCODES = 1_000
_MAX_PRUNE_CANDIDATES = 250_000
_MAX_PRUNE_SESSION_ID_BYTES = 16 * 1024
_MAX_PRUNE_EVIDENCE_BYTES = 64 * 1024 * 1024
_TIME_PATTERN = re.compile(r"([1-9][0-9]*)([dmy])\Z")
_SIZE_PATTERN = re.compile(r"([1-9][0-9]*)(B|KiB|MiB|GiB|TiB)\Z")
_SIZE_MULTIPLIERS = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40}
_TIME_MULTIPLIERS_MS = {"d": 86_400_000, "m": 30 * 86_400_000, "y": 365 * 86_400_000}

PRUNE_TIMEOUT_SECONDS = 300.0
"""Default wall-clock limit for each prune planning or application phase."""

MAX_PRUNE_TIMEOUT_SECONDS = 86_400.0
"""Largest caller-selected prune phase timeout in seconds."""


class PruneError(RuntimeError):
    """Report a bounded active-database pruning refusal without row contents.

    Parameters: ``message`` is a fixed public classification for invalid paths,
    schema, selectors, or ownership. Raising the exception does not commit a
    database mutation and never includes persisted session values.
    """

    def __init__(self, message: str) -> None:
        """Store one bounded, content-free diagnostic."""
        super().__init__(message[:256])


class PruneOperationalError(PruneError):
    """Report a bounded SQLite or filesystem failure during an active prune.

    This subtype distinguishes an unavailable writer, validation failure, or
    vacuum failure from a schema or selector safety refusal. A successful delete
    commit is instead reported by :class:`PruneCommittedError` if later work fails.
    ``phase`` and ``step`` are tool-generated diagnostic identifiers;
    ``timeout_seconds`` records the configured phase budget. ``cleanup_error``
    optionally retains an additional cleanup failure without masking the primary
    cause. ``database_path`` is the canonical selected path once resolved.
    These attributes never contain database rows or SQL text.
    """

    def __init__(self, message: str, *, phase: str | None = None, step: str | None = None) -> None:
        """Store bounded public text and optional fixed phase/step identifiers.

        ``message`` is a tool-owned classification, not a raw SQLite/OS message.
        The operation boundary fills ``timeout_seconds`` when applicable. Raising
        this error performs no I/O and does not itself commit or roll back data.
        """
        super().__init__(message)
        self.phase = phase
        self.step = step
        self.timeout_seconds: float | None = None
        self.cleanup_error: BaseException | None = None
        self.database_path: str | None = None


class PruneCommittedError(PruneOperationalError):
    """Report failed post-commit work while preserving the prune outcome.

    ``outcome`` records the deletion that committed before physical compaction
    or connection cleanup failed. Callers must report that committed state so an
    operator does not repeat a destructive selector while retrying later work.
    """

    def __init__(self, message: str, outcome: "PruneOutcome") -> None:
        """Store a bounded diagnostic and the already committed prune outcome."""
        super().__init__(message)
        self.outcome = outcome


@dataclass(frozen=True)
class PruneRequest:
    """Represent one grammar-validated active session pruning request.

    ``database`` is an absolute selected path, only one selector is populated,
    and optional flags control reporting, physical compaction, or explicit
    confirmation bypass. ``vacuum_only`` selects compaction without a retention
    selector or deletion. ``timeout_seconds`` independently bounds planning,
    application, and vacuum. ``work_dir`` selects CLI SQLite temporary storage.
    ``staged``/``progress`` select the separate staged CLI workflow; native
    planning/application refuse staged requests rather than touching the source.
    ``keep_latest_per_project`` optionally protects the latest activity-ranked
    session in each scoped project during target-size selection, even when that
    floor cannot fit the logical session/blob budget. ``gc_blobs`` defaults true
    and collects zero-reference database blobs after accounting for retained
    state/history; false preserves the older staged-job policy. Neither value
    authorizes external-file or external-catalog deletion. Vacuum-only skips GC.
    The value has no SQLite or filesystem side effects.
    """

    database: str
    project_id: str | None = field(default=None, repr=False)
    oldest: str | None = None
    keep_newest: str | None = None
    target_size: str | None = None
    estimate_size: bool = False
    vacuum: bool = False
    yes: bool = False
    command: str = "prune"
    timeout_seconds: float = PRUNE_TIMEOUT_SECONDS
    vacuum_only: bool = False
    work_dir: str | None = None
    staged: bool = False
    progress: bool = False
    keep_latest_per_project: bool = False
    gc_blobs: bool = True


@dataclass(frozen=True)
class PruneSelector:
    """Represent the normalized selection policy used for one reviewed operation.

    ``name`` identifies the supplied selector, while ``kind`` and ``value`` are
    its grammar-validated form. Vacuum-only mode uses a selector-free sentinel.
    The value is immutable planning input with no SQLite or filesystem side
    effects and preserves semantics across planning and writer-side revalidation.
    """

    name: str
    kind: str
    value: int


@dataclass(frozen=True)
class PrunePreview:
    """Describe aggregate impact that an operator can authorize without row data.

    ``sessions_to_prune`` and ``sessions_to_keep`` are scoped counts;
    ``oldest_surviving_session_updated`` is the retained scoped minimum or
    ``None``.  Projected logical fields are populated only when size estimates
    were requested.  Constructing the value performs no I/O or mutation.
    ``target_size_reached`` reports whether the protected size selection fits
    its logical session/blob budget; it is ``None`` for other requests.
    ``blobs`` reports content-free reference/deletion accounting per storage type.
    """

    sessions_to_prune: int
    sessions_to_keep: int
    oldest_surviving_session_updated: int | None
    projected_logical_bytes_deleted: int | None
    projected_logical_database_bytes_after_prune: int | None
    target_size_reached: bool | None = None
    blobs: tuple[BlobSummary, ...] = ()


@dataclass(frozen=True)
class PruneEvidence:
    """Capture immutable private selection and displayed evidence from one snapshot.

    ``selected_session_ids`` is retained only for exact writer-side freshness
    comparison and is intentionally omitted from representations. ``now_ms`` is
    the sole clock captured for time-based ``keep_newest`` planning and is
    otherwise ``None``. The value neither authorizes nor performs a mutation.
    ``schema_identity`` privately binds the inspected SQLite object definitions
    so a changed storage layout cannot reuse an older reviewed selection.
    ``selected_blobs`` privately binds exact scheduled rows; ``blob_fingerprint``
    binds blob sizes and the reference graph for writer-side revalidation.
    """

    now_ms: int | None
    selected_session_ids: tuple[str, ...] = field(repr=False)
    preview: PrunePreview
    schema_identity: str | None = field(default=None, repr=False)
    selected_blobs: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    blob_fingerprint: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ReviewedPrunePlan:
    """Bind a normalized request and immutable snapshot evidence for review.

    ``request`` identifies the existing selected database, ``selector`` keeps
    the normalized operation policy, and ``evidence`` records private selected
    IDs plus displayed aggregate evidence.  Callers must pass this value to
    :func:`apply_prune_plan` after authorization; constructing it makes no
    database mutation.
    """

    request: PruneRequest
    selector: PruneSelector
    evidence: PruneEvidence

    @property
    def preview(self) -> PrunePreview:
        """Return the aggregate impact preview without exposing selected IDs."""
        return self.evidence.preview


@dataclass(frozen=True)
class PruneOutcome:
    """Describe one committed session prune without exposing any row content.

    ``deleted_sessions`` is the exact selected session count;
    ``deleted_logical_bytes`` and ``logical_database_bytes`` use the documented
    logical payload estimate when requested and are otherwise ``None``.
    ``physical_database_bytes`` is present only after a requested successful
    vacuum. Constructing the result has no side effects.
    ``target_size_reached`` preserves the reviewed protected-size outcome, even
    when that retention floor exceeds the target; other requests return ``None``.
    ``blobs`` preserves the reviewed per-storage reference/deletion accounting.
    """

    deleted_sessions: int
    deleted_logical_bytes: int | None
    logical_database_bytes: int | None
    physical_database_bytes: int | None = None
    target_size_reached: bool | None = None
    blobs: tuple[BlobSummary, ...] = ()


def parse_selector(value: str) -> tuple[str, int]:
    """Parse one positive count or OpenCode session duration selector.

    Parameters: ``value`` is either a positive base-10 count or a positive
    integer followed by ``d``, ``m``, or ``y``. Returns ``("count", count)`` or
    ``("time", milliseconds)``. Raises :class:`PruneError` for zero, negative,
    malformed, or out-of-range values; no state is accessed.
    """
    if len(value) <= _MAX_NUMERIC_DIGITS and re.fullmatch(r"[1-9][0-9]*", value):
        numeric = int(value)
        if numeric <= _MAX_VALUE:
            return "count", numeric
    match = _TIME_PATTERN.fullmatch(value)
    if match is not None and len(match.group(1)) <= _MAX_NUMERIC_DIGITS:
        numeric = int(match.group(1))
        multiplier = _TIME_MULTIPLIERS_MS[match.group(2)]
        if numeric <= _MAX_VALUE // multiplier:
            return "time", numeric * multiplier
    raise PruneError("retention selector must be a positive count or duration")


def parse_target_size(value: str) -> int:
    """Parse a positive bounded byte size using the ``N[B|KiB|MiB|GiB|TiB]`` grammar.

    Parameters: ``value`` is an explicit base-10 quantity with an IEC byte unit.
    Returns its byte count up to signed 64-bit SQLite bounds. Raises
    :class:`PruneError` for ambiguous, zero, negative, malformed, or oversized
    values. Parsing has no filesystem or SQLite side effects.
    """
    match = _SIZE_PATTERN.fullmatch(value)
    if match is None:
        raise PruneError("target size must use N[B|KiB|MiB|GiB|TiB]")
    if len(match.group(1)) > _MAX_NUMERIC_DIGITS:
        raise PruneError("target size is outside supported bounds")
    numeric = int(match.group(1))
    multiplier = _SIZE_MULTIPLIERS[match.group(2)]
    if numeric > _MAX_VALUE // multiplier:
        raise PruneError("target size is outside supported bounds")
    return numeric * multiplier


def parse_prune_timeout(value: str | int | float) -> float:
    """Validate one finite positive prune phase timeout.

    Parameters: ``value`` is a numeric value or base-10 string in seconds.
    Returns a finite float greater than zero and no greater than 86,400.
    Raises :class:`PruneError` for booleans, malformed values, non-finite values,
    zero, negatives, or values above the supported bound. Parsing performs no I/O.
    """
    if isinstance(value, bool):
        raise PruneError("prune timeout seconds are outside supported finite bounds")
    try:
        timeout_seconds = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise PruneError(
            "prune timeout seconds require a finite positive number"
        ) from error
    if (
        not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= MAX_PRUNE_TIMEOUT_SECONDS
    ):
        raise PruneError("prune timeout seconds are outside supported finite bounds")
    return timeout_seconds


def session_logical_bytes(connection: sqlite3.Connection, session_id: str) -> int:
    """Estimate one complete session's known owned-row payload bytes.

    Parameters: ``connection`` has passed :func:`validate_session_schema` and
    ``session_id`` is an exact session identifier. Returns the sum of byte lengths
    of every non-NULL column value in the session row and all known child rows;
    SQLite record headers, pages, indexes, freelist, and WAL bytes are excluded.
    Matching legacy/native IDs are one logical session whose estimate includes
    both stored families. Shared blobs and independently labeled records remain
    global and are not attributed to individual sessions. Prune target selection
    accounts for shared database blobs separately, once per reachable hash.
    Raises :class:`PruneError` for malformed schema metadata. It reads only
    aggregate byte lengths and does not render persisted values.
    """
    sizes = session_logical_sizes(connection, session_id=session_id)
    return sizes.get(session_id, 0)


def session_logical_sizes(
    connection: sqlite3.Connection,
    *,
    project_id: str | None = None,
    session_id: str | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Estimate known owned-row payload bytes for matching sessions in batches.

    Parameters: ``connection`` has passed :func:`validate_session_schema`, and
    optional exact project/session IDs restrict the selected session rows, and
    ``deadline`` optionally bounds internal aggregate loops. Returns every
    matching session ID mapped to its complete known logical byte estimate. Each
    owned table is aggregated once, so listing many estimates does not issue one
    query per session. Raises :class:`PruneError` for malformed ownership data
    or :class:`PruneOperationalError` when the supplied deadline expires; it
    does not mutate or render persisted values.
    Native metadata determines project scope for same-ID legacy mirrors, while
    estimates include all of that ID's physical owned rows. Shared blobs and
    independent labeled records are excluded.
    """
    filters: list[str] = []
    parameters: list[object] = []
    if project_id is not None:
        filters.append("session.project_id = ?")
        parameters.append(project_id)
    if session_id is not None:
        filters.append("session.id = ?")
        parameters.append(session_id)
    where = "WHERE " + " AND ".join(filters) if filters else ""
    layout = _layout(connection)
    catalog = session_relation(connection, ("id", "project_id"))
    session_rows = connection.execute(
        f"SELECT session.id, 0 FROM {catalog} AS session "
        f"{where} ORDER BY session.id",
        tuple(parameters),
    ).fetchall()
    if any(
        len(row) != 2
        or not isinstance(row[0], str)
        or not row[0]
        or type(row[1]) is not int
        or row[1] < 0
        for row in session_rows
    ):
        raise PruneError("database session data is malformed")
    session_ids = [row[0] for row in session_rows]
    if len(session_ids) != len(set(session_ids)):
        raise PruneError("database session data is malformed")
    sizes = {row[0]: row[1] for row in session_rows}
    for table, selector in layout.owned:
        _check_prune_deadline(deadline)
        columns = _table_columns(connection, table)
        expression = _payload_expression(columns, "owned")
        records = connection.execute(
            f"SELECT owned.{_quote(selector)}, COALESCE(SUM({expression}), 0) "
            f"FROM {_quote(table)} AS owned JOIN {catalog} AS session "
            f"ON session.id = owned.{_quote(selector)} {where} "
            f"GROUP BY owned.{_quote(selector)}",
            tuple(parameters),
        ).fetchall()
        for owned_session_id, logical_bytes in records:
            _check_prune_deadline(deadline)
            if (
                owned_session_id not in sizes
                or type(logical_bytes) is not int
                or logical_bytes < 0
            ):
                raise PruneError("database logical size estimate is invalid")
            sizes[owned_session_id] += logical_bytes
    return sizes


def project_logical_bytes(connection: sqlite3.Connection, project_id: str) -> int:
    """Estimate the sum of complete known session state owned by one project.

    Parameters: ``connection`` has passed :func:`validate_session_schema` and
    ``project_id`` is exact. Returns the sum of :func:`session_logical_bytes` for
    matching session rows. It reads aggregate lengths and session identifiers but
    does not output row content or mutate the database.
    Mixed-family IDs use native project ownership and include both stored families;
    shared blobs and independent metadata remain outside this estimate.
    """
    return sum(session_logical_sizes(connection, project_id=project_id).values())


def project_logical_sizes(connection: sqlite3.Connection) -> dict[str, int]:
    """Estimate complete known session payload bytes grouped by project.

    Parameters: ``connection`` has passed :func:`validate_session_schema`.
    Returns all exact project IDs mapped to the sum of their session estimates,
    including zero for projects without sessions. Raises :class:`PruneError` for
    malformed or ambiguous ownership and performs no mutation.
    Native metadata determines each logical ID's project; same-ID legacy storage
    contributes bytes to that project without counting the ID a second time.
    """
    project_rows = connection.execute("SELECT id FROM project ORDER BY id").fetchall()
    if any(
        len(row) != 1 or not isinstance(row[0], str) or not row[0]
        for row in project_rows
    ):
        raise PruneError("database project data is malformed")
    project_ids = [row[0] for row in project_rows]
    if len(project_ids) != len(set(project_ids)):
        raise PruneError("database project data is malformed")
    sizes = dict.fromkeys(project_ids, 0)
    catalog = session_relation(connection, ("id", "project_id"))
    for table, selector in _layout(connection).owned:
        columns = _table_columns(connection, table)
        expression = _payload_expression(columns, "owned")
        records = connection.execute(
            f"SELECT session.project_id, COALESCE(SUM({expression}), 0) "
            f"FROM {_quote(table)} AS owned JOIN {catalog} AS session "
            f"ON session.id = owned.{_quote(selector)} "
            "GROUP BY session.project_id"
        ).fetchall()
        for project_id, logical_bytes in records:
            if (
                project_id not in sizes
                or type(logical_bytes) is not int
                or logical_bytes < 0
            ):
                raise PruneError("database logical size estimate is invalid")
            sizes[project_id] += logical_bytes
    return sizes


def validate_session_schema(connection: sqlite3.Connection) -> None:
    """Require the complete known session schema needed for safe estimates/deletes.

    Parameters: ``connection`` is an open selected SQLite database. Returns
    ``None`` after recognizing a supported combined/native V2 layout, rejecting
    unknown session-linked tables or triggers, and requiring session timestamps. Raises
    :class:`PruneError` for unsupported schema; it does not mutate the database.
    """
    try:
        layout = resolve_layout(connection)
        columns = _columns(connection, layout.roots[0])
    except TransferError as error:
        raise PruneError(str(error)) from error
    if not {"id", "project_id", "time_updated"} <= set(columns):
        raise PruneError("database session schema is incomplete")
    _require_project_table(connection)


def _layout(connection: sqlite3.Connection) -> SessionLayout:
    """Resolve metadata using the pruning error vocabulary, without mutation."""
    try:
        return resolve_layout(connection)
    except TransferError as error:
        raise PruneError(str(error)) from error


def prune_sessions(
    database: str | Path,
    *,
    project_id: str | None = None,
    oldest: str | None = None,
    keep_newest: str | None = None,
    target_size: str | None = None,
    keep_latest_per_project: bool = False,
    gc_blobs: bool = True,
    estimate_size: bool = False,
    vacuum: bool = False,
    now_ms: int | None = None,
    timeout_seconds: float = PRUNE_TIMEOUT_SECONDS,
    vacuum_only: bool = False,
) -> PruneOutcome:
    """Atomically prune selected sessions from one existing SQLite database.

    Parameters: ``database`` is an existing absolute regular file; ``project_id``
    optionally scopes candidates to one exact existing project; exactly one
    selector is supplied unless ``vacuum_only`` is set;
    ``keep_latest_per_project`` protects one latest session per scoped project
    with ``target_size`` and reports an unattainable target without deleting the
    floor; ``gc_blobs`` collects zero-reference database payloads by default,
    without retaining sessions for external catalog labels or touching disk blobs;
    ``estimate_size``
    enables human reporting; ``vacuum`` requests post-commit physical
    compaction; ``vacuum_only`` requests physical
    compaction without a selector or deletion; ``now_ms`` optionally fixes the
    time selector clock; and ``timeout_seconds`` independently bounds planning,
    application, and vacuum. Returns committed counts and requested logical
    estimates. Raises
    :class:`PruneError` for selector, path, schema, project, or ownership
    refusals, :class:`PruneOperationalError` for bounded SQLite/filesystem
    failures, and :class:`PruneCommittedError` with the committed outcome when a
    requested post-commit vacuum fails. The function first plans through SQLite
    ``mode=ro`` and then revalidates under one immediate writer transaction;
    an empty non-vacuum request returns from read evidence without opening rw.
    It enables foreign keys, validates integrity before and after deletion,
    deletes known child rows and session rows atomically, and rolls back all
    uncommitted changes. Vacuum, when requested, runs only after that commit.
    """
    reviewed = plan_prune(
        PruneRequest(
            str(database),
            project_id=project_id,
            oldest=oldest,
            keep_newest=keep_newest,
            target_size=target_size,
            keep_latest_per_project=keep_latest_per_project,
            gc_blobs=gc_blobs,
            estimate_size=estimate_size,
            vacuum=vacuum,
            timeout_seconds=timeout_seconds,
            vacuum_only=vacuum_only,
        ),
        now_ms=now_ms,
    )
    return apply_prune_plan(reviewed)


def plan_prune(request: PruneRequest, *, now_ms: int | None = None) -> ReviewedPrunePlan:
    """Capture one bounded read-only prune decision from a SQLite snapshot.

    Parameters: ``request`` identifies an existing selected database, optional
    project scope, one retention selector or vacuum-only mode, size/vacuum
    options, database-blob reference accounting, and an optional latest-per-project
    floor for target-size selection;
    ``now_ms`` optionally supplies the single clock value used by time-based
    ``keep_newest`` selection and is ignored by selectors that do not use time.
    Returns immutable :class:`ReviewedPrunePlan` evidence that authorizes no
    mutation.  Raises :class:`PruneError` for malformed request, path, schema,
    selector, ownership, or capped evidence; raises :class:`PruneOperationalError`
    for read-only SQLite, deadline, or cleanup failures.  The function opens the
    existing database in SQLite ``mode=ro`` for one explicit snapshot and does
    not change rows, main/WAL content, or journal policy.
    """
    if not isinstance(request, PruneRequest):
        raise PruneError("prune request is malformed")
    timeout_seconds = parse_prune_timeout(request.timeout_seconds)
    selector = _normalize_selector(request)
    captured_now_ms = _captured_now_ms(selector, now_ms)
    path = _prune_database_path(request.database)
    connection: sqlite3.Connection | None = None
    deadline: float | None = None
    phase = "planning_open"
    try:
        connection = _open_prune_read_connection(path)
        deadline = time.monotonic() + timeout_seconds
        _install_prune_deadline(connection, deadline)
        connection.execute("BEGIN")
        phase = "planning"
        evidence = _evaluate_prune(
            connection, request, selector, captured_now_ms, deadline
        )
        return ReviewedPrunePlan(request, selector, evidence)
    except PruneError as error:
        if (
            isinstance(error, PruneOperationalError)
            and deadline is not None
            and time.monotonic() >= deadline
        ):
            raise PruneOperationalError("prune planning timed out") from error
        raise
    except TransferOperationalError as error:
        raise PruneOperationalError(str(error)) from error
    except TransferError as error:
        raise PruneError(str(error)) from error
    except (sqlite3.Error, OSError, ValueError, OverflowError) as error:
        if deadline is not None and time.monotonic() >= deadline:
            raise PruneOperationalError("prune planning timed out") from error
        raise PruneOperationalError("prune planning could not read the database") from error
    finally:
        original = sys.exception()
        _failure_context(original, phase, timeout_seconds, database_path=path)
        try:
            _cleanup_prune_connection(connection, "planning", original)
        except PruneOperationalError as error:
            _failure_context(error, "planning_cleanup", timeout_seconds, database_path=path)
            raise


def apply_prune_plan(reviewed: ReviewedPrunePlan) -> PruneOutcome:
    """Revalidate and atomically apply one previously reviewed prune plan.

    Parameters: ``reviewed`` is an immutable :class:`ReviewedPrunePlan` returned
    by :func:`plan_prune`.  Returns the committed :class:`PruneOutcome`, including
    requested logical estimates, optional protected-size target status and
    successful vacuum geometry. Raises
    :class:`PruneError` when current selection or displayed evidence differs and
    instructs the caller to rerun before any deletion; raises
    :class:`PruneOperationalError` for bounded writer, SQLite, deadline, or
    cleanup failures; and raises :class:`PruneCommittedError` if post-commit
    work fails. It opens SQLite ``mode=rw`` and acquires a writer transaction
    only after review. A normal request deletes known selected state after exact
    revalidation, including exact blob selection and its private reference graph;
    vacuum-only mode revalidates without selecting or deleting rows.
    Every uncommitted change is rolled back.
    """
    if not isinstance(reviewed, ReviewedPrunePlan):
        raise PruneError("prune reviewed plan is malformed")
    if not isinstance(reviewed.request, PruneRequest) or not isinstance(reviewed.selector, PruneSelector):
        raise PruneError("prune reviewed plan is malformed")
    if not isinstance(reviewed.evidence, PruneEvidence):
        raise PruneError("prune reviewed plan is malformed")
    timeout_seconds = parse_prune_timeout(reviewed.request.timeout_seconds)
    if _normalize_selector(reviewed.request) != reviewed.selector:
        raise PruneError("prune reviewed plan is malformed")
    clock_required = reviewed.selector.name == "keep_newest" and reviewed.selector.kind == "time"
    if clock_required != (type(reviewed.evidence.now_ms) is int):
        raise PruneError("prune reviewed plan is malformed")
    if not reviewed.evidence.selected_session_ids and not reviewed.evidence.selected_blobs and not _vacuum_requested(
        reviewed.request
    ):
        return _outcome_from_evidence(reviewed.evidence)
    path = _prune_database_path(reviewed.request.database)
    connection: sqlite3.Connection | None = None
    deadline: float | None = None
    committed = False
    application_finished = False
    outcome: PruneOutcome | None = None
    phase = "application_open"
    try:
        connection = _open_prune_connection(path)
        phase = "writer_lock"
        connection.execute("BEGIN IMMEDIATE")
        deadline = time.monotonic() + timeout_seconds
        _install_prune_deadline(connection, deadline)
        connection.execute("PRAGMA defer_foreign_keys = ON")
        phase = "revalidation"
        current = _evaluate_prune(
            connection,
            reviewed.request,
            reviewed.selector,
            reviewed.evidence.now_ms,
            deadline,
        )
        if not _same_reviewed_evidence(reviewed.evidence, current):
            raise PruneError("prune preview is stale: rerun the command")
        deleted_ids = current.selected_session_ids
        if deleted_ids or current.selected_blobs:
            phase = "selection"
            _prepare_selection(connection, deleted_ids, deadline)
            _refuse_retained_session_children(connection)
            _check_prune_deadline(deadline)
            _refuse_cross_boundary_session_foreign_keys(connection)
            _check_prune_deadline(deadline)
            layout = _layout(connection)
            for table, selector in layout.children:
                phase = "deleting_children"
                _check_prune_deadline(deadline)
                connection.execute(
                    f"DELETE FROM {_quote(table)} WHERE {_quote(selector)} "
                    f"IN (SELECT id FROM temp.{_quote(_SELECTION_TABLE)})"
                )
            _check_prune_deadline(deadline)
            phase = "deleting_sessions"
            deleted_rows = 0
            for table in layout.roots:
                deleted_rows += connection.execute(
                    f"DELETE FROM {_quote(table)} WHERE id IN (SELECT id FROM temp.{_quote(_SELECTION_TABLE)})"
                ).rowcount
            if deleted_rows < len(deleted_ids) or connection.execute(
                f"SELECT 1 FROM {session_relation(connection, ('id',))} WHERE id IN "
                f"(SELECT id FROM temp.{_quote(_SELECTION_TABLE)}) LIMIT 1"
            ).fetchone() is not None:
                raise PruneError("session deletion did not match selected sessions")
            if current.selected_blobs:
                phase = "deleting_blobs"
                delete_scheduled(connection, current.selected_blobs, lambda: _check_prune_deadline(deadline))
            _check_prune_deadline(deadline)
            phase = "post_delete_validation"
            _validate_for_prune(connection)
            _check_prune_deadline(deadline)
            phase = "size_estimation"
            logical_database_bytes = (
                database_logical_bytes(connection, deadline=deadline)
                if reviewed.request.estimate_size
                else None
            )
            _check_prune_deadline(deadline)
            outcome = PruneOutcome(
                len(deleted_ids),
                current.preview.projected_logical_bytes_deleted,
                logical_database_bytes,
                None,
                current.preview.target_size_reached,
                current.preview.blobs,
            )
            remaining_commit_timeout_ms = int((deadline - time.monotonic()) * 1000)
            phase = "commit"
            if remaining_commit_timeout_ms <= 0:
                raise PruneOperationalError("prune operation timed out")
            connection.execute(f"PRAGMA busy_timeout = {remaining_commit_timeout_ms}")
            connection.commit()
            committed = True
            _check_prune_deadline(deadline)
        else:
            phase = "empty_selection"
            logical_database_bytes = current.preview.projected_logical_database_bytes_after_prune
            connection.rollback()
            outcome = PruneOutcome(
                len(deleted_ids),
                current.preview.projected_logical_bytes_deleted,
                logical_database_bytes,
                None,
                current.preview.target_size_reached,
                current.preview.blobs,
            )
        assert outcome is not None
        phase = "application_cleanup"
        connection.set_progress_handler(None, 0)
        application_finished = True
        if _vacuum_requested(reviewed.request):
            phase = "vacuum"
            vacuum_deadline = time.monotonic() + timeout_seconds
            try:
                _install_prune_deadline(connection, vacuum_deadline)
                physical_database_bytes = _vacuum(connection)
                _check_prune_deadline(vacuum_deadline)
            except (PruneError, sqlite3.Error) as error:
                timed_out = time.monotonic() >= vacuum_deadline
                if committed:
                    failure = "vacuum timed out" if timed_out else "vacuum failed"
                    raise PruneCommittedError(
                        f"{_committed_subject(outcome)} but {failure}; do not repeat the prune request; rerun with --vacuum-only",
                        outcome,
                    ) from error
                message = (
                    "database vacuum timed out"
                    if timed_out
                    else "database vacuum failed"
                )
                raise PruneOperationalError(message) from error
            outcome = replace(outcome, physical_database_bytes=physical_database_bytes)
        return outcome
    except PruneCommittedError:
        raise
    except PruneError as error:
        if committed:
            assert outcome is not None
            raise PruneCommittedError(
                f"{_committed_subject(outcome)} but post-commit work failed; do not repeat the prune request",
                outcome,
            ) from error
        if (
            isinstance(error, PruneOperationalError)
            and not application_finished
            and deadline is not None
            and time.monotonic() >= deadline
        ):
            raise PruneOperationalError("prune application timed out") from error
        raise
    except TransferOperationalError as error:
        raise PruneOperationalError(str(error)) from error
    except TransferError as error:
        raise PruneError(str(error)) from error
    except (sqlite3.Error, OSError, ValueError, OverflowError) as error:
        if committed:
            assert outcome is not None
            raise PruneCommittedError(
                f"{_committed_subject(outcome)} but post-commit work failed; do not repeat the prune request",
                outcome,
            ) from error
        sqlite_code = getattr(error, "sqlite_errorcode", None)
        # COMMIT's busy timeout is the remaining budget rounded down to whole
        # milliseconds, so exhaustion can precede the wall-clock deadline slightly.
        commit_wait_expired = phase == "commit" and type(sqlite_code) is int and sqlite_code & 255 == sqlite3.SQLITE_BUSY
        if deadline is not None and (time.monotonic() >= deadline or commit_wait_expired):
            raise PruneOperationalError("prune application timed out") from error
        raise PruneOperationalError("session prune failed") from error
    finally:
        original = sys.exception()
        _failure_context(
            original, phase, timeout_seconds,
            step=f"delete:{table}" if phase == "deleting_children" else None,
            database_path=path,
        )
        try:
            _cleanup_prune_connection(
                connection, "application", original, outcome if committed else None
            )
        except PruneOperationalError as error:
            _failure_context(error, "application_cleanup", timeout_seconds, database_path=path)
            raise


def _committed_subject(outcome: PruneOutcome) -> str:
    """Describe committed session/blob changes without claiming nonexistent session deletion."""
    return "sessions were pruned" if outcome.deleted_sessions else "database blobs were pruned"


def _failure_context(error: BaseException | None, phase: str, timeout_seconds: float, *, step: str | None = None, database_path: Path | None = None) -> None:
    """Attach fixed execution context without changing exception text or causes."""
    if isinstance(error, PruneOperationalError):
        if error.phase is None:
            error.phase = phase
        if error.timeout_seconds is None:
            error.timeout_seconds = timeout_seconds
        if error.step is None:
            error.step = step
        if error.database_path is None and database_path is not None:
            error.database_path = str(database_path)


def database_logical_bytes(
    connection: sqlite3.Connection, *, deadline: float | None = None
) -> int:
    """Estimate all non-system table payload bytes in the current database view.

    Parameters: ``connection`` is an open validated SQLite connection and
    ``deadline`` optionally bounds the table loop. Returns the sum of byte
    lengths of every non-NULL table value, excluding SQLite page, schema, index,
    freelist, and WAL overhead. Raises :class:`PruneError` for malformed table
    metadata or :class:`PruneOperationalError` on an expired supplied deadline.
    It never renders row content or changes the DB.
    """
    rows = connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    total = 0
    for (table,) in rows:
        _check_prune_deadline(deadline)
        if not isinstance(table, str):
            raise PruneError("database schema is invalid")
        total += _table_payload_bytes(connection, table)
    return total


def _one_selector(
    oldest: str | None, keep_newest: str | None, target_size: str | None
) -> tuple[str, str]:
    selections = [("oldest", oldest), ("keep_newest", keep_newest), ("target_size", target_size)]
    present = [(name, value) for name, value in selections if value is not None]
    if len(present) != 1:
        raise PruneError("exactly one prune selector is required")
    name, value = present[0]
    assert value is not None
    return name, value


def _normalize_selector(request: PruneRequest) -> PruneSelector:
    """Return the parsed selector retained in reviewed immutable evidence."""
    if type(request.keep_latest_per_project) is not bool:
        raise PruneError("keep-latest-per-project flag must be boolean")
    if type(request.gc_blobs) is not bool:
        raise PruneError("blob collection flag must be boolean")
    if request.staged:
        raise PruneError("staged requests must use the staged preparation/update workflow")
    if request.vacuum_only:
        if (
            request.vacuum
            or request.project_id is not None
            or request.estimate_size
            or request.keep_latest_per_project
            or any(
                value is not None
                for value in (request.oldest, request.keep_newest, request.target_size)
            )
        ):
            raise PruneError("vacuum-only request is malformed")
        return PruneSelector("vacuum_only", "none", 0)
    name, raw_selector = _one_selector(
        request.oldest, request.keep_newest, request.target_size
    )
    if request.keep_latest_per_project and name != "target_size":
        raise PruneError("--keep-latest-per-project requires --target-size")
    if name == "target_size":
        return PruneSelector(name, "size", parse_target_size(raw_selector))
    kind, value = parse_selector(raw_selector)
    return PruneSelector(name, kind, value)


def _captured_now_ms(selector: PruneSelector, now_ms: int | None) -> int | None:
    """Resolve and validate the one wall-clock value reused across both phases."""
    if selector.name != "keep_newest" or selector.kind != "time":
        return None
    captured = int(time.time() * 1000) if now_ms is None else now_ms
    if type(captured) is not int:
        raise PruneError("prune clock is malformed")
    return captured


def _prune_database_path(database: str | Path) -> Path:
    """Return the selected existing database using the pruning error vocabulary."""
    try:
        return _existing_regular_path(database, "database")
    except TransferOperationalError as error:
        raise PruneOperationalError(str(error), phase="path") from error
    except TransferError as error:
        raise PruneError(str(error)) from error
    except OSError as error:
        raise PruneOperationalError("database could not be inspected", phase="path") from error


def _evaluate_prune(
    connection: sqlite3.Connection,
    request: PruneRequest,
    selector: PruneSelector,
    now_ms: int | None,
    deadline: float,
) -> PruneEvidence:
    """Collect exactly the selection and preview evidence under one connection view."""
    _check_prune_deadline(deadline)
    _validate_for_prune(connection)
    _check_prune_deadline(deadline)
    if selector.name == "vacuum_only":
        return PruneEvidence(None, (), PrunePreview(0, 0, None, None, None), schema_identity(connection))
    _validate_global_session_ids(connection)
    if request.project_id is not None:
        _require_project(connection, request.project_id)
    _check_prune_deadline(deadline)
    candidates, evidence_bytes, protected_ids = _candidate_sessions(
        connection, request.project_id, deadline,
        keep_latest_per_project=request.keep_latest_per_project,
    )
    logical_sizes = (
        session_logical_sizes(
            connection, project_id=request.project_id, deadline=deadline
        )
        if selector.name == "target_size" or request.estimate_size
        else None
    )
    if logical_sizes is not None:
        _validate_logical_size_evidence(
            candidates, logical_sizes, evidence_bytes, deadline
        )
    inventory = blob_inventory(connection, deadline=deadline) if request.gc_blobs else None
    gc = inventory.state() if inventory is not None else None
    blob_budget = gc if request.project_id is None or inventory is None else inventory.state({key for key, _ in candidates})
    deleted_ids = tuple(
        _select_deleted_ids(
            candidates, selector, logical_sizes, now_ms=now_ms, deadline=deadline,
            protected_ids=protected_ids if request.keep_latest_per_project else None,
            blob_state=blob_budget,
        )
    )
    selected = set(deleted_ids)
    if gc is not None and (selector.name != "target_size" or gc is not blob_budget):
        for identifier in deleted_ids:
            gc.remove_session(identifier)
    oldest_survivor: int | None = None
    for session_id, updated in reversed(candidates):
        _check_prune_deadline(deadline)
        if session_id not in selected:
            oldest_survivor = updated
            break
    deleted_bytes: int | None = None
    database_after: int | None = None
    target_size_reached: bool | None = None
    if selector.name == "target_size" and (request.keep_latest_per_project or gc is not None):
        assert logical_sizes is not None
        target_size_reached = (
            sum(logical_sizes.values()) - sum(logical_sizes[session_id] for session_id in deleted_ids)
            + (blob_budget.remaining_bytes if blob_budget is not None else 0)
            <= selector.value
        )
        _check_prune_deadline(deadline)
    if request.estimate_size:
        assert logical_sizes is not None
        deleted_bytes = sum(logical_sizes[session_id] for session_id in deleted_ids)
        if gc is not None:
            deleted_bytes += sum(inventory.sizes[key] for key in gc.deleted)
        _check_prune_deadline(deadline)
        database_total = database_logical_bytes(connection, deadline=deadline)
        if database_total < deleted_bytes:
            raise PruneError("database logical size estimate is invalid")
        database_after = database_total - deleted_bytes
    return PruneEvidence(
        now_ms,
        deleted_ids,
        PrunePreview(
            len(deleted_ids),
            len(candidates) - len(deleted_ids),
            oldest_survivor,
            deleted_bytes,
            database_after,
            target_size_reached,
            gc.summaries() if gc is not None else (),
        ),
        schema_identity(connection),
        tuple(sorted(gc.deleted)) if gc is not None else (),
        inventory.fingerprint() if inventory is not None else None,
    )


def _validate_logical_size_evidence(
    candidates: list[tuple[str, int]],
    logical_sizes: dict[str, int],
    evidence_bytes: int,
    deadline: float,
) -> None:
    """Require complete bounded size evidence for the already bounded candidate set."""
    if len(logical_sizes) != len(candidates):
        raise PruneError("database logical size estimate is invalid")
    for session_id, _updated in candidates:
        _check_prune_deadline(deadline)
        evidence_bytes += 8
        if evidence_bytes > _MAX_PRUNE_EVIDENCE_BYTES:
            raise PruneOperationalError("prune candidate evidence exceeds supported bounds")
        if session_id not in logical_sizes:
            raise PruneError("database logical size estimate is invalid")


def _same_reviewed_evidence(expected: PruneEvidence, current: PruneEvidence) -> bool:
    """Compare only selection and preview fields that were authorized for mutation."""
    return (
        expected.selected_session_ids == current.selected_session_ids
        and expected.preview == current.preview
        and expected.schema_identity == current.schema_identity
        and expected.selected_blobs == current.selected_blobs
        and expected.blob_fingerprint == current.blob_fingerprint
    )


def _outcome_from_evidence(evidence: PruneEvidence) -> PruneOutcome:
    """Build the compatible zero-result outcome without opening a writer connection."""
    return PruneOutcome(
        0,
        evidence.preview.projected_logical_bytes_deleted,
        evidence.preview.projected_logical_database_bytes_after_prune,
        None,
        evidence.preview.target_size_reached,
        evidence.preview.blobs,
    )


def _vacuum_requested(request: PruneRequest) -> bool:
    """Return whether a reviewed request includes physical compaction."""
    return request.vacuum or request.vacuum_only


def _install_prune_deadline(connection: sqlite3.Connection, deadline: float) -> None:
    """Interrupt SQLite work after the selected planning or transaction deadline."""
    connection.set_progress_handler(
        lambda: int(time.monotonic() >= deadline), _PRUNE_PROGRESS_OPCODES
    )


def _check_prune_deadline(deadline: float | None) -> None:
    """Raise a bounded operational error when an explicit prune deadline expires."""
    if deadline is not None and time.monotonic() >= deadline:
        raise PruneOperationalError("prune operation timed out")


def _cleanup_prune_connection(
    connection: sqlite3.Connection | None,
    phase: str,
    original: BaseException | None,
    committed_outcome: PruneOutcome | None = None,
) -> None:
    """Clear deadlines, confirm rollback, and close without masking committed pruning."""
    if connection is None:
        return
    failure: sqlite3.Error | None = None
    rollback_failed = False
    try:
        connection.set_progress_handler(None, 0)
        if connection.in_transaction:
            connection.rollback()
    except sqlite3.Error as error:
        failure = error
        rollback_failed = True
    try:
        connection.close()
    except sqlite3.Error as error:
        if failure is None:
            failure = error
    if failure is None:
        return
    if isinstance(original, PruneCommittedError):
        original.cleanup_error = failure
        raise original
    message = (
        f"prune {phase} rollback could not be confirmed"
        if rollback_failed
        else f"prune {phase} cleanup could not be confirmed"
    )
    if committed_outcome is not None:
        committed = PruneCommittedError(
            f"{_committed_subject(committed_outcome)} but application cleanup failed; do not repeat the prune request",
            committed_outcome,
        )
        committed.cleanup_error = failure
        if original is not None:
            raise committed from original
        raise committed from failure
    operational = PruneOperationalError(message)
    operational.cleanup_error = failure
    if original is not None:
        raise operational from original
    raise operational from failure


def _open_prune_connection(path: Path) -> sqlite3.Connection:
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_rw(path)
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        return connection
    except (sqlite3.Error, TransferError) as error:
        if connection is not None:
            connection.close()
        raise PruneOperationalError("database could not be opened in SQLite rw mode") from error


def _open_prune_read_connection(path: Path) -> sqlite3.Connection:
    """Open the existing selected database in SQLite read-only mode for planning."""
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None
        )
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        return connection
    except sqlite3.Error as error:
        if connection is not None:
            connection.close()
        raise PruneOperationalError("database could not be opened in SQLite ro mode") from error


def _validate_for_prune(connection: sqlite3.Connection) -> None:
    try:
        validate_session_schema(connection)
    except sqlite3.Error as error:
        raise PruneOperationalError("database session schema inspection failed", step="schema_metadata") from error
    _validate_prune_database_health(connection)


def _validate_prune_database_health(connection: sqlite3.Connection) -> None:
    """Require bounded SQLite page and foreign-key checks before pruning."""
    step = "quick_check"
    try:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise PruneOperationalError("database integrity check failed", step=step)
        step = "foreign_key_check"
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise PruneOperationalError("database foreign key check failed", step=step)
    except sqlite3.Error as error:
        raise PruneOperationalError("database integrity validation failed", step=step) from error


def _require_project_table(connection: sqlite3.Connection) -> None:
    tables = connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name = 'project'"
    ).fetchall()
    try:
        columns = _columns(connection, "project")
    except TransferError as error:
        raise PruneError(str(error)) from error
    if tables != [("project",)] or "id" not in columns:
        raise PruneError("database project schema is incomplete")


def _require_project(connection: sqlite3.Connection, project_id: str) -> None:
    rows = connection.execute("SELECT id FROM project WHERE id = ?", (project_id,)).fetchall()
    if not rows:
        raise PruneError("project ID was not found")
    if len(rows) != 1:
        raise PruneError("project ID is ambiguous")


def _candidate_sessions(
    connection: sqlite3.Connection, project_id: str | None, deadline: float | None = None,
    *, keep_latest_per_project: bool = False,
) -> tuple[list[tuple[str, int]], int, set[str]]:
    """Capture bounded ranked candidates and optional latest-per-project identities."""
    where = "WHERE project_id = ?" if project_id is not None else ""
    parameters: tuple[object, ...] = (project_id,) if project_id is not None else ()
    columns = "id, time_updated, project_id" if keep_latest_per_project else "id, time_updated"
    rows = connection.execute(
        f"SELECT {columns} FROM {session_relation(connection, ('id', 'time_updated', 'project_id'))} {where} "
        f"ORDER BY time_updated DESC, id ASC LIMIT {_MAX_PRUNE_CANDIDATES + 1}",
        parameters,
    )
    candidates: list[tuple[str, int]] = []
    protected_ids: set[str] = set()
    projects: set[str] = set()
    evidence_bytes = 0
    for row in rows:
        session_id, updated = row[:2]
        _check_prune_deadline(deadline)
        if not isinstance(session_id, str) or not session_id or type(updated) is not int:
            raise PruneError("database session data is malformed")
        if len(candidates) >= _MAX_PRUNE_CANDIDATES:
            raise PruneOperationalError("prune candidate evidence exceeds supported bounds")
        identifier_bytes = len(session_id.encode("utf-8", "surrogatepass"))
        if identifier_bytes > _MAX_PRUNE_SESSION_ID_BYTES:
            raise PruneOperationalError("prune candidate evidence exceeds supported bounds")
        evidence_bytes += identifier_bytes + 8
        if keep_latest_per_project:
            project = row[2]
            if not isinstance(project, str) or not project:
                raise PruneError("database session data is malformed")
            if project not in projects:
                evidence_bytes += len(project.encode("utf-8", "surrogatepass"))
                projects.add(project)
                protected_ids.add(session_id)
        if evidence_bytes > _MAX_PRUNE_EVIDENCE_BYTES:
            raise PruneOperationalError("prune candidate evidence exceeds supported bounds")
        candidates.append((session_id, updated))
    if len(candidates) != len({session_id for session_id, _updated in candidates}):
        raise PruneError("database session data is malformed")
    return candidates, evidence_bytes, protected_ids


def _validate_global_session_ids(connection: sqlite3.Connection) -> None:
    """Refuse non-unique session IDs before any project-scoped delete selection.

    Session rows can be project-scoped while the destructive predicate is the
    globally unscoped ``session.id``. This check therefore rejects a schema/data
    combination where one selected ID could delete a row from another project.
    """
    for table in _layout(connection).roots:
        duplicate = connection.execute(
            f"SELECT 1 FROM {_quote(table)} GROUP BY id HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()
        if duplicate is not None:
            raise PruneError("session IDs are not globally unique")


def _select_deleted_ids(
    candidates: list[tuple[str, int]],
    selector: PruneSelector,
    logical_sizes: dict[str, int] | None,
    *,
    now_ms: int | None,
    deadline: float | None = None,
    protected_ids: set[str] | None = None,
    blob_state: BlobState | None = None,
) -> list[str]:
    if selector.name == "oldest":
        return _oldest_selection(candidates, selector.kind, selector.value)
    if selector.name == "keep_newest":
        return _keep_newest_selection(candidates, selector.kind, selector.value, now_ms)
    if selector.name == "target_size":
        if logical_sizes is None:
            raise AssertionError("target-size selection requires logical estimates")
        if blob_state is not None:
            retained = sum(logical_sizes.values())
            selected = []
            for session_id, _updated in reversed(candidates):
                _check_prune_deadline(deadline)
                if retained + blob_state.remaining_bytes <= selector.value:
                    break
                if protected_ids is not None and session_id in protected_ids:
                    continue
                selected.append(session_id)
                retained -= logical_sizes[session_id]
                blob_state.remove_session(session_id)
            return selected
        if protected_ids is not None:
            retained = sum(logical_sizes.values())
            selected: list[str] = []
            for session_id, _updated in reversed(candidates):
                _check_prune_deadline(deadline)
                if retained <= selector.value:
                    break
                if session_id in protected_ids:
                    continue
                selected.append(session_id)
                retained -= logical_sizes[session_id]
            return selected
        retained = 0
        for index, (session_id, _updated) in enumerate(candidates):
            _check_prune_deadline(deadline)
            estimate = logical_sizes[session_id]
            if retained + estimate > selector.value:
                selected = []
                for candidate_id, _time in candidates[index:]:
                    _check_prune_deadline(deadline)
                    selected.append(candidate_id)
                return selected
            retained += estimate
        return []
    raise AssertionError("unknown selector")


def blob_inventory(connection: sqlite3.Connection, *, deadline: float | None = None,
                   references: sqlite3.Connection | None = None, additional: sqlite3.Connection | None = None) -> BlobInventory | None:
    """Collect bounded blob references for native layouts, without deleting rows.

    ``connection`` supplies shared storage; optional ``references`` supplies a
    staged candidate's retained rows, and ``additional`` its existing blobs.
    Returns None for layouts without database blob storage. Transfer metadata
    errors become PruneError; deadline/SQLite failures propagate. No file access.
    """
    layout = _layout(connection)
    if not layout.shared:
        return None
    try:
        return BlobInventory(connection, references or connection, layout, lambda: _check_prune_deadline(deadline), additional=additional)
    except TransferError as error:
        raise PruneError(str(error)) from error


def _oldest_selection(
    candidates: list[tuple[str, int]], kind: str, value: int
) -> list[str]:
    if kind == "count":
        return [session_id for session_id, _updated in candidates[-value:]]
    oldest_first = sorted(candidates, key=lambda row: (row[1], row[0]))
    if not oldest_first:
        return []
    upper_bound = oldest_first[0][1] + value
    return [session_id for session_id, updated in oldest_first if updated <= upper_bound]


def _keep_newest_selection(
    candidates: list[tuple[str, int]], kind: str, value: int, now_ms: int | None
) -> list[str]:
    if kind == "count":
        return [session_id for session_id, _updated in candidates[value:]]
    if type(now_ms) is not int:
        raise PruneError("prune clock is malformed")
    cutoff = now_ms - value
    return [session_id for session_id, updated in candidates if updated < cutoff]


def _prepare_selection(
    connection: sqlite3.Connection, session_ids: tuple[str, ...], deadline: float | None = None
) -> None:
    connection.execute(f"CREATE TEMP TABLE {_quote(_SELECTION_TABLE)} (id TEXT PRIMARY KEY)")
    statement = f"INSERT INTO temp.{_quote(_SELECTION_TABLE)} VALUES (?)"
    for offset in range(0, len(session_ids), _SELECTION_BATCH_SIZE):
        _check_prune_deadline(deadline)
        connection.executemany(
            statement,
            ((session_id,) for session_id in session_ids[offset : offset + _SELECTION_BATCH_SIZE]),
        )


def _refuse_retained_session_children(connection: sqlite3.Connection) -> None:
    for table in _layout(connection).roots:
        columns = _columns(connection, table)
        for dependency in ("parent_id", "fork_session_id"):
            if dependency not in columns:
                continue
            retained_child = connection.execute(
                f"SELECT 1 FROM {_quote(table)} AS child JOIN temp.{_quote(_SELECTION_TABLE)} AS parent "
                f"ON parent.id = child.{_quote(dependency)} LEFT JOIN temp."
                f"{_quote(_SELECTION_TABLE)} AS child_selected ON child_selected.id = child.id "
                "WHERE child_selected.id IS NULL LIMIT 1"
            ).fetchone()
            if retained_child is not None:
                raise PruneError("retained session depends on a selected session")
    if "job" in dict(_layout(connection).owned) and "child_session_id" in _columns(connection, "job"):
        boundary = connection.execute(
            f"SELECT 1 FROM job LEFT JOIN temp.{_quote(_SELECTION_TABLE)} AS owner ON owner.id=job.session_id "
            f"LEFT JOIN temp.{_quote(_SELECTION_TABLE)} AS child ON child.id=job.child_session_id "
            f"JOIN {session_relation(connection, ('id',))} AS child_session ON child_session.id=job.child_session_id "
            "WHERE (owner.id IS NULL) != (child.id IS NULL) LIMIT 1"
        ).fetchone()
        if boundary is not None:
            raise PruneError("known session reference crosses prune selection")


def _refuse_cross_boundary_session_foreign_keys(connection: sqlite3.Connection) -> None:
    """Refuse known-table foreign keys whose child and parent owners differ.

    Every declared foreign key among known session tables is grouped by SQLite's
    key ID so composite keys are checked as one relationship. A retained child
    can otherwise be removed by a cascade from a selected parent, while a
    selected child can retain a dependency outside the selected ownership set.
    """
    selectors = dict(_layout(connection).owned)
    for child_table in selectors:
        grouped: dict[tuple[int, str], list[tuple[str, str]]] = {}
        foreign_keys = connection.execute(
            f"PRAGMA foreign_key_list({_quote(child_table)})"
        ).fetchall()
        for foreign_key in foreign_keys:
            if len(foreign_key) < 5:
                raise PruneError("database session schema is invalid")
            key_id, sequence, parent_name, child_column, parent_column = foreign_key[:5]
            if (
                type(key_id) is not int
                or type(sequence) is not int
                or not isinstance(child_column, str)
                or not child_column
            ):
                raise PruneError("database session schema is invalid")
            parent_table = parent_name.lower() if isinstance(parent_name, str) else None
            if parent_table not in selectors:
                continue
            if not isinstance(parent_column, str) or not parent_column:
                raise PruneError("database session schema is invalid")
            grouped.setdefault((key_id, parent_table), []).append(
                (child_column, parent_column)
            )
        for (_key_id, parent_table), columns in grouped.items():
            child_selector = selectors[child_table]
            parent_selector = selectors[parent_table]
            populated = " AND ".join(
                f"child.{_quote(child_column)} IS NOT NULL"
                for child_column, _parent_column in columns
            )
            equal = " AND ".join(
                f"parent.{_quote(parent_column)} = child.{_quote(child_column)}"
                for child_column, parent_column in columns
            )
            boundary = connection.execute(
                f"SELECT 1 FROM {_quote(child_table)} AS child "
                f"JOIN {_quote(parent_table)} AS parent ON {equal} "
                f"LEFT JOIN temp.{_quote(_SELECTION_TABLE)} AS selected_child "
                f"ON selected_child.id = child.{_quote(child_selector)} "
                f"LEFT JOIN temp.{_quote(_SELECTION_TABLE)} AS selected_parent "
                f"ON selected_parent.id = parent.{_quote(parent_selector)} "
                f"WHERE {populated} AND ("
                "(selected_child.id IS NULL AND selected_parent.id IS NOT NULL) OR "
                "(selected_child.id IS NOT NULL AND selected_parent.id IS NULL)"
                ") LIMIT 1"
            ).fetchone()
            if boundary is not None:
                raise PruneError("known session foreign key crosses prune selection")


def _table_payload_bytes(connection: sqlite3.Connection, table: str) -> int:
    columns = _table_columns(connection, table)
    expression = _payload_expression(columns)
    result = connection.execute(
        f"SELECT COALESCE(SUM({expression}), 0) FROM {_quote(table)}"
    ).fetchone()
    if result is None or type(result[0]) is not int or result[0] < 0:
        raise PruneError("database logical size estimate is invalid")
    return result[0]


def _table_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    """Return validated table columns using the pruning error vocabulary."""
    try:
        return _columns(connection, table)
    except TransferError as error:
        raise PruneError(str(error)) from error


def _payload_expression(columns: tuple[str, ...], alias: str | None = None) -> str:
    """Return a SQLite expression for documented logical value-byte estimates."""
    prefix = f"{alias}." if alias is not None else ""
    return " + ".join(
        f"COALESCE(length(CAST({prefix}{_quote(column)} AS BLOB)), 0)"
        for column in columns
    )


def _vacuum(connection: sqlite3.Connection) -> int:
    """Compact and revalidate the already validated database connection.

    Returns physical bytes from the connection's current page geometry. Raises
    :class:`PruneOperationalError` without reopening the target, preserving the
    post-commit boundary that produced a possible :class:`PruneCommittedError`.
    """
    step = "vacuum_rebuild"
    try:
        connection.execute("VACUUM")
        step = "vacuum_validation"
        _validate_for_prune(connection)
        step = "vacuum_geometry"
        page_count = connection.execute("PRAGMA page_count").fetchone()
        page_size = connection.execute("PRAGMA page_size").fetchone()
        if (
            page_count is None
            or page_size is None
            or type(page_count[0]) is not int
            or type(page_size[0]) is not int
            or page_count[0] < 0
            or page_size[0] <= 0
        ):
            raise PruneOperationalError("database vacuum failed")
        return page_count[0] * page_size[0]
    except (sqlite3.Error, PruneError) as error:
        raise PruneOperationalError("database vacuum failed", step=step) from error
