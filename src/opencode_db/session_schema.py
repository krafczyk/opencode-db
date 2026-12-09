"""Resolve supported session storage layouts without reading session contents.

Pruning and inspection use a logical session catalog: V2 metadata wins for IDs
also retained in legacy storage. Physical rows in both families still belong to
that logical ID. Shared instruction/attachment blobs are not session-owned and
must never be deleted merely because one referring session is pruned.
"""

from dataclasses import dataclass
import hashlib
import json
import sqlite3

from .transfer import (
    TransferError, CHILD_SESSION_TABLES, SESSION_SELECTOR_COLUMNS, _columns, _quote, _table_names,
    _validate_session_schema,
)


@dataclass(frozen=True)
class SessionLayout:
    """Describe one metadata-validated layout, with no connection or mutable state.

    ``name`` identifies the supported family. ``roots`` orders authoritative
    session tables first. ``owned`` lists physical table/owner-column pairs in
    child-before-parent deletion order. ``shared`` contains retained global blob
    tables subject to separate reference accounting; ``independent`` contains mutable records whose session_id is a label,
    not ownership (automations and the external blob catalog). Construction
    performs no I/O; use :func:`resolve_layout` to validate.
    """

    name: str
    roots: tuple[str, ...]
    owned: tuple[tuple[str, str], ...]
    shared: tuple[str, ...] = ()
    independent: tuple[str, ...] = ()

    @property
    def children(self) -> tuple[tuple[str, str], ...]:
        """Return owned non-root tables in safe deletion order, without I/O."""
        return tuple(item for item in self.owned if item[0] not in self.roots)


_LEGACY = ("session", "message", "part", "todo", "session_share")
_V2_REQUIRED = ("session_v2", "session_message", "session_inbox", "instruction_entry", "instruction_state", "instruction_blob", "event", "event_sequence")
_V2_OPTIONAL = ("session_pending", "session_part", "blob_ref", "job", "schedule")
_V2_INDEPENDENT = ("automation", "blob_v2")
_NULLABLE_OWNERS = frozenset({"schedule"})
KNOWN_OWNED_TABLES = tuple(name for name in dict.fromkeys((*SESSION_SELECTOR_COLUMNS, *_V2_REQUIRED, *_V2_OPTIONAL)) if name != "instruction_blob")
"""Fixed recognized table names for bounded operation diagnostics, not discovery."""


def session_roots(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Return present session catalogs in native-first order, reading metadata only.

    This lightweight inspection helper does not certify a database for mutation.
    Raises TransferError if neither catalog exists or metadata is malformed.
    """
    tables = _table_names(connection)
    roots = tuple(name for name in ("session_v2", "session") if name in tables)
    if not roots:
        raise TransferError("database session schema is incomplete: missing session catalog")
    return roots


def session_columns(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Return the ordered union of catalog columns for read-only logical views.

    V2 columns precede any additional legacy columns. Missing optional fields in
    either family become NULL in :func:`session_relation`. Raises TransferError
    for malformed metadata and performs no writes or session-content reads.
    """
    return tuple(dict.fromkeys(column for table in session_roots(connection) for column in _columns(connection, table)))


def session_relation(connection: sqlite3.Connection, columns: tuple[str, ...] | None = None) -> str:
    """Return a quoted SQL relation yielding each logical session ID exactly once.

    ``columns`` selects metadata fields, or defaults to their ordered union.
    V2 rows replace legacy metadata for matching IDs, even if the legacy activity
    timestamp is greater. This builds SQL from inspected/fixed identifiers only;
    callers bind values separately. Raises TransferError for malformed catalogs.
    The function reads metadata, never rows, and creates no tables or views.
    """
    roots = session_roots(connection)
    selected = session_columns(connection) if columns is None else columns
    queries = []
    for index, table in enumerate(roots):
        available = _columns(connection, table)
        if "id" not in available:
            raise TransferError("database session schema is incomplete: missing session ID column")
        fields = ",".join(f"{_quote(column) if column in available else 'NULL'} AS {_quote(column)}" for column in selected)
        where = ""
        if index:
            where = f" WHERE NOT EXISTS (SELECT 1 FROM {_quote(roots[0])} AS authoritative WHERE authoritative.id=stored.id)"
        queries.append(f"SELECT {fields} FROM {_quote(table)} AS stored{where}")
    return "(" + " UNION ALL ".join(queries) + ")"


def resolve_layout(connection: sqlite3.Connection) -> SessionLayout:
    """Recognize and validate historical combined or native V2 session schemas.

    Reads table/column/foreign-key/trigger definitions and known migration markers,
    never session contents. Native V2 supports
    legacy coexistence, instruction state, inboxes and known optional later owned
    tables. A partial recognized family, unknown session-linked table, trigger,
    or incompatible ownership raises a bounded TransferError before mutation.
    Shared blobs are not session-owned; blob_gc resolves their references before
    pruning schedules any deletion. This resolver performs no GC or migration.
    """
    tables = _table_names(connection)
    if "session_v2" not in tables:
        _validate_session_schema(connection, archive=False)
        return SessionLayout("combined", ("session",), tuple(
            (table, SESSION_SELECTOR_COLUMNS[table]) for table in (*CHILD_SESSION_TABLES, "session")
        ))
    required = set(_V2_REQUIRED)
    if any(name in tables for name in _LEGACY):
        required.update(_LEGACY)
    missing = required - tables.keys()
    if missing:
        raise TransferError("database session schema is incomplete: missing table " + sorted(missing)[0])
    if "migration" in tables and {"id", "time_completed"} <= set(_columns(connection, "migration")):
        for migration, migrated_tables in (
            ("20261029002625_session_part", {"session_part"}),
            ("20261025123711_blob", {"blob", "blob_ref"}),
        ):
            if connection.execute("SELECT 1 FROM migration WHERE id=? LIMIT 1", (migration,)).fetchone() is not None:
                absent = migrated_tables - tables.keys()
                if absent:
                    raise TransferError("database session schema is incomplete: missing migrated table " + sorted(absent)[0])
    owned = {name: "session_id" for name in (*_V2_REQUIRED, *_V2_OPTIONAL, *_LEGACY) if name in tables}
    owned.pop("instruction_blob")
    for root in ("session", "session_v2"):
        if root in owned:
            owned[root] = "id"
    owned.update(event="aggregate_id", event_sequence="aggregate_id")
    shared = tuple(name for name in ("instruction_blob", "blob") if name in tables)
    independent = tuple(name for name in _V2_INDEPENDENT if name in tables)
    if ("blob_ref" in tables) != ("blob" in tables):
        raise TransferError("database session schema is incomplete: blob/blob_ref pair required")
    requirements = {
        "session": {"id", "project_id", "directory", "time_updated"},
        "session_v2": {"id", "project_id", "directory", "time_updated"},
        "session_message": {"id", "session_id", "type", "seq", "data"},
        "session_inbox": {"id", "session_id", "type", "payload", "enqueued_seq"},
        "instruction_entry": {"session_id", "key", "value"},
        "instruction_state": {"session_id", "initial_values", "current_values"},
        "instruction_blob": {"hash", "value"},
        "blob": {"hash", "data"},
        "blob_ref": {"session_id", "hash"},
        "automation": {"id", "session_id", "action"},
        "blob_v2": {"id", "session_id", "hash"},
    }
    for name in set(owned) | set(shared) | set(independent):
        columns = _columns(connection, name)
        expected = requirements[name] if name in requirements else {owned[name]}
        absent = expected - set(columns)
        if absent:
            raise TransferError("database session schema is incomplete: missing column " + name + "." + sorted(absent)[0])
        if tables[name] is None or "VIRTUAL TABLE" in tables[name].upper():
            raise TransferError("database session schema is incompatible")
    known = set(owned) | set(shared) | set(independent)
    for name in known:
        for foreign_key in connection.execute(f"PRAGMA foreign_key_list({_quote(name)})"):
            if foreign_key[2].lower() in shared and (
                name, foreign_key[2].lower(), foreign_key[3].lower(), foreign_key[4]
            ) != ("blob_ref", "blob", "hash", "hash"):
                raise TransferError("database session schema is incompatible: unsupported shared-blob foreign key")
    for name in (*independent, *shared):
        if any(row[2].lower() in owned for row in connection.execute(f"PRAGMA foreign_key_list({_quote(name)})")):
            raise TransferError("database session schema is incompatible: non-owned table has session foreign key")
    for name, owner in owned.items():
        if name in {"session", "session_v2", "event_sequence"}:
            continue
        parent = "event_sequence" if name == "event" else "session" if name in {"message", "part", "todo", "session_share"} else "session_v2"
        parent_column = "aggregate_id" if name == "event" else "id"
        for foreign_key in connection.execute(f"PRAGMA foreign_key_list({_quote(name)})"):
            if foreign_key[3].lower() == owner and (foreign_key[2].lower() != parent or foreign_key[4] != parent_column):
                raise TransferError("database session schema is incompatible: ownership foreign key mismatch")
    for name in tables.keys() - known:
        if "session_id" in {column.lower() for column in _columns(connection, name)}:
            raise TransferError("unknown session-linked table")
        if any(row[2].lower() in known for row in connection.execute(f"PRAGMA foreign_key_list({_quote(name)})")):
            raise TransferError("unknown session-linked table")
    for (name,) in connection.execute("SELECT tbl_name FROM sqlite_schema WHERE type='trigger'"):
        if name.lower() in known:
            raise TransferError("database session schema is incompatible: trigger on owned/shared table")
    # Fixed dependency order covers legacy parts, projected parts and event FKs.
    order = ("session_part", "blob_ref", "part", "message", "todo", "session_share", "session_inbox",
             "session_pending", "instruction_entry", "instruction_state", "job", "schedule",
             "session_message", "event", "event_sequence", "session_v2", "session")
    return SessionLayout("event-v2", session_roots(connection), tuple((name, owned[name]) for name in order if name in owned), shared, independent)


def schema_identity(connection: sqlite3.Connection) -> str:
    """Hash SQLite object definitions for private reviewed-plan revalidation.

    Returns a deterministic SHA-256 digest without reading rows or changing any
    database state. A schema change between preview and application invalidates
    the selection even if its session IDs and displayed counts remain equal.
    SQLite metadata errors propagate to the caller's operation-specific handler.
    """
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=True).encode()).hexdigest()


def nullable_owner(table: str) -> bool:
    """Return whether a known owned table also permits global NULL-owner rows.

    Used by staged synchronization to preserve those global rows rather than
    treating them as orphaned sessions. Unknown tables return False; recognition
    and column validation still belong to :func:`resolve_layout`.
    """
    return table in _NULLABLE_OWNERS
