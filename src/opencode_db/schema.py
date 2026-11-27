"""Read-only OpenCode schema families and logical session dependency estimates.

No function opens a database or writes SQL. Callers own a consistent read
transaction (and integrity checks). Recognition is independent of mutation
admission: metadata here never independently authorizes transfer, move or cleanup.
Contracts come from the pinned native SQL, migrations, projectors and Bus; see
``docs/schema-support.md`` for versions, ownership and estimate exclusions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import json
import sqlite3
from typing import TypeVar


_T = TypeVar('_T')


def _checked(values: Iterable[_T], check_deadline: Callable[[], None] | None) -> Iterator[_T]:
    if check_deadline is None:
        yield from values
    else:
        for value in values:
            check_deadline()
            yield value


class SchemaError(RuntimeError):
    """Refuse unknown schemas or incomplete dependency closure without row data.

    ``message`` is tool-owned public text. Construction has no I/O; SQLite read
    errors remain SQLite exceptions for the owning operation to classify.
    """


@dataclass(frozen=True)
class Schema:
    """Describe a recognized family without granting mutation authority.

    ``family`` is v1, transitional (pre-split session projections/input/epoch),
    or v2. Legacy event tables alone remain v1 and retain session ownership.
    ``session_table`` is authoritative for identity/placement; ``tables`` records
    available tables, and ``owned`` binds direct session rows to selector columns.
    No database values or credentials are stored in this metadata value.
    """

    family: str
    session_table: str
    tables: frozenset[str]
    owned: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SessionDependencies:
    """Immutable row selectors for a validated current-v2 session closure.

    All fields are frozensets of string keys: authoritative ``session_ids``
    include ancestors, ``blob_hashes`` include retained history, ``workspace_ids``
    and ``kv_keys`` name exact placement/reset dependencies, and
    ``project_aggregates`` name shared placement-replay event owners. This is
    read-only inventory, not mutation admission or a row-data container.
    """

    session_ids: frozenset[str]
    blob_hashes: frozenset[str]
    workspace_ids: frozenset[str]
    kv_keys: frozenset[str]
    project_aggregates: frozenset[str]


_LEGACY = {"session": "id", "message": "session_id", "part": "session_id",
           "todo": "session_id", "session_share": "session_id"}
_TRANSITIONAL = {"session_message": "session_id", "session_input": "session_id",
                 "session_context_epoch": "session_id", "event_sequence": "aggregate_id",
                 "event": "aggregate_id"}
_CURRENT = {"session_v2": "id", "session_message": "session_id",
            "session_pending": "session_id", "session_inbox": "session_id",
            "instruction_entry": "session_id", "instruction_state": "session_id",
            "event_sequence": "aggregate_id", "event": "aggregate_id"}
_V2_COLUMNS = {
    "session_v2": "id project_id workspace_id parent_id fork_session_id fork_boundary slug directory path title version share_url summary_additions summary_deletions summary_files summary_diffs metadata cost tokens_input tokens_output tokens_reasoning tokens_cache_read tokens_cache_write revert permission agent model time_created time_updated time_idle time_viewed idle_outcome time_compacting time_archived time_suspended resume_attempts",
    "session_message": "id session_id type seq time_created time_updated data",
    "session_pending": "id session_id type data delivery admitted_seq time_created",
    "session_inbox": "id session_id type payload delivery enqueued_seq time_created",
    "instruction_entry": "session_id key value removed time_created time_updated",
    "instruction_state": "session_id epoch_start through_seq initial_values current_values",
    "instruction_blob": "hash value",
    "event_sequence": "aggregate_id seq owner_id",
    "event": "id aggregate_id seq created type data",
    "kv": "key value time_created time_updated",
    "workspace": "id provider binding created_at last_used_at",
    "worktree": "project_id directory strategy time_created",
}
_MIGRATIONS = frozenset("""
20260127222353_familiar_lady_ursula 20260211171708_add_project_commands
20260213144116_wakeful_the_professor 20260225215848_workspace
20260227213759_add_session_workspace_id 20260228203230_blue_harpoon
20260303231226_add_workspace_fields 20260309230000_move_org_to_state
20260312043431_session_message_cursor 20260323234822_events
20260410174513_workspace-name 20260413175956_chief_energizer
20260423070820_add_icon_url_override 20260427172553_slow_nightmare
20260428004200_add_session_path 20260501142318_next_venus
20260504145000_add_sync_owner 20260507164347_add_workspace_time
20260510033149_session_usage 20260511000411_data_migration_state
20260511173437_session-metadata 20260601010001_normalize_storage_paths
20260601202201_amazing_prowler 20260602002951_lowly_union_jack
20260602182828_add_project_directories 20260603001617_session_message_projection_indexes
20260603040000_session_message_projection_order 20260603141458_session_input_inbox
20260603160727_jittery_ezekiel_stane 20260604172448_event_sourced_session_input
20260605003541_add_session_context_snapshot 20260605042240_add_context_epoch_agent
20260611035744_credential 20260611192811_lush_chimera
20260612174303_project_dir_strategy 20260622142730_simplify_session_context_epoch
20260622170816_reset_v2_session_state 20260622202450_simplify_session_input
20260804233008_loose_psylocke 20260805200742_import_legacy_credentials
20260808023530_workspace_domain 20260811161259_execution_claim_attempts
20260812181746_session_inbox 20260812213948_worktree
20260819222447_session_viewed_state 20260823191254_nullable_workspace_binding
20260910120000_clear_v1_session_permission 20260923013825_project_time_active
20261007190000_azure_cli_external_credential
20260730195856_optional_session_title
""".split())
_EVENT_V1 = """created agent.selected model.selected moved renamed metadata.updated
permissions viewed message.content.updated usage.recorded inbox.delivered inbox.enqueued
inbox.cancelled inbox.delivery.changed execution.started execution.succeeded execution.failed
execution.interrupted synthetic skill.activated shell.started shell.ended step.started
step.streamed step.ended step.failed text.started text.ended reasoning.started reasoning.ended
tool.input.started tool.input.ended tool.called retry.scheduled compaction.started
compaction.ended compaction.failed revert.staged revert.cleared revert.committed instructions.reset"""
_EVENT_TYPES = frozenset(
    [f"session.{name}.1" for name in _EVENT_V1.split()]
    + [f"session.{name}.2" for name in ("deleted", "forked", "instructions.updated", "tool.success", "tool.failed")]
    + ["worktree.resolved.1"]
)
_MESSAGE_TYPES = frozenset("user assistant system synthetic agent-switched model-switched location-switched skill shell compaction idle".split())


def refuse_v2_mutation(connection: sqlite3.Connection) -> None:
    """Refuse unported v2 mutation paths without changing legacy admission.

    ``connection`` is already open. Returns None for legacy layouts; raises
    SchemaError for any current-v2 indicator, including incomplete v2 layouts.
    Only schema metadata is read; this is not a mutation-schema validator.
    """
    tables = _tables(connection)
    if tables & {"session_v2", "session_inbox", "session_pending", "instruction_state", "instruction_blob", "instruction_entry"}:
        raise SchemaError("v2 database mutations are not supported by this operation")


def detect_schema(connection: sqlite3.Connection) -> Schema:
    """Recognize a supported persisted layout, refusing ambiguous ownership.

    Reads schema metadata and version markers from ``connection``; returns a
    Schema. Raises SchemaError for unknown versions, mixed layouts, linked tables
    or triggers. Full non-FK row closure is checked by estimate functions. Legacy
    inspection retains its column-based compatibility; only pre-split
    session_message/session_input/session_context_epoch presence makes it
    transitional, not event tables alone. Current v2 uses pinned closed
    columns/FKs so future references cannot silently disappear.
    """
    tables = _tables(connection)
    if "project" not in tables or "id" not in _columns(connection, "project"):
        raise SchemaError("inspection schema is incomplete")
    if "session_v2" in tables:
        if tables & {"session_input", "session_context_epoch"}:
            raise SchemaError("mixed session schema is unsupported")
        for table, names in _V2_COLUMNS.items():
            if table not in tables or set(_columns(connection, table)) != set(names.split()):
                raise SchemaError("v2 database schema is unsupported or incomplete")
        _v2_foreign_keys(connection)
        if "migration" not in tables:
            raise SchemaError("v2 schema version is unavailable")
        marker = connection.execute("SELECT value FROM kv WHERE key='migration.v1-v2'").fetchone()
        if marker is not None and _object(marker[0]) != {"phase": "completed"}:
            raise SchemaError("v1 to v2 migration is incomplete or unsupported")
        if marker is None and "session" in tables and connection.execute("SELECT 1 FROM session LIMIT 1").fetchone():
            raise SchemaError("v1 to v2 migration completion is unavailable")
        family, session_table = "v2", "session_v2"
        owned = _CURRENT | {t: c for t, c in _LEGACY.items() if t in tables}
    else:
        if tables & {"session_inbox", "session_pending", "instruction_state", "instruction_blob", "instruction_entry"}:
            raise SchemaError("pre-split instruction schema is unsupported")
        family = "transitional" if tables & {"session_message", "session_input", "session_context_epoch"} else "v1"
        session_table = "session"
        owned = {t: c for t, c in (_LEGACY | _TRANSITIONAL).items() if t in tables}
    if "migration" in tables:
        if not {"id", "time_completed"} <= set(_columns(connection, "migration")):
            raise SchemaError("database schema version is unsupported")
        if any(row[0] not in _MIGRATIONS for row in connection.execute("SELECT id FROM migration")):
            raise SchemaError("database schema version is unsupported")
    _refuse_unknown_links(connection, tables, set(owned) | {"instruction_blob"})
    if family == "v2":
        _validate_event_versions(connection)
        if any(row[0] not in _MESSAGE_TYPES for row in connection.execute("SELECT DISTINCT type FROM session_message")):
            raise SchemaError("database message type is unsupported")
    return Schema(family, session_table, frozenset(tables), tuple(owned.items()))


def session_logical_sizes(
    connection: sqlite3.Connection, *, project_id: str | None = None,
    session_id: str | None = None,
    check_deadline: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Estimate complete known payload closure for each matching session.

    ``connection`` must be in a caller-owned consistent read transaction. Exact
    optional IDs filter authoritative sessions. Returns byte counts, never row
    bodies. Raises SchemaError for incomplete/unknown ownership or references.
    V2 closures include ancestors, retained legacy rows, history-only instruction
    blobs and reset KV state; shared dependencies count once per closure. Values
    use SQLite BLOB lengths, excluding physical SQLite overhead. No SQL writes.
    Optional ``check_deadline`` is a zero-argument cooperative callback, invoked
    during session inventory, reference and ancestor loops; its exceptions
    propagate unchanged. Omit it for the existing unchecked read-only behavior.
    Callers still own SQLite progress handling; callbacks do not preempt a SQL
    statement or an individual JSON decode.
    """
    schema = detect_schema(connection)
    rows = _session_projects(connection, schema, check_deadline=check_deadline)
    selected = [sid for sid, pid in _checked(rows.items(), check_deadline) if (project_id is None or pid == project_id) and (session_id is None or sid == session_id)]
    payloads, dependencies, blobs, extras = _inventory(connection, schema, rows, check_deadline=check_deadline)
    return {sid: _closure_size({sid}, payloads, dependencies, blobs, extras, check_deadline=check_deadline) for sid in _checked(selected, check_deadline)}


def project_logical_sizes(connection: sqlite3.Connection) -> dict[str, int]:
    """Return each project's logical session closure, deduplicating shared state.

    Uses a caller-owned read snapshot, raises SchemaError for incomplete closure,
    and writes nothing. V2 dependencies shared by sessions count once per project;
    cross-project ancestors can make project estimates overlap. Project records,
    global credentials/configuration and unrelated aggregates are not session
    payload. V1 estimates retain the sum-of-owned-session-payload convention.
    """
    return _project_logical_sizes(connection)


def project_logical_bytes(connection: sqlite3.Connection, project_id: str) -> int:
    """Return one exact project's closure bytes, or zero when absent.

    Parameters, failure behavior and read-only side effects match
    project_logical_sizes; the complete inventory is validated before computing
    only the requested closure. No private row values are returned.
    """
    return _project_logical_sizes(connection, project_id=project_id).get(project_id, 0)


def session_dependencies(
    connection: sqlite3.Connection, session_ids: frozenset[str],
) -> SessionDependencies:
    """Return exact known dependency selectors for current-v2 ``session_ids``.

    The caller owns an open consistent read transaction and integrity checks.
    Validates the same schema/reference inventory as logical estimates, expands
    only ancestors (never children), and returns immutable keys without row
    values. Raises SchemaError for another family, missing selected IDs or an
    incomplete inventory, including a binding without its Project/root worktree
    registration; unbound locations need no registration. SQLite errors
    propagate. No SQL writes occur. Transfer must separately validate archive
    scope, compatibility and destination
    collision policy before using this metadata for mutation.
    """
    schema = detect_schema(connection)
    if schema.family != "v2":
        raise SchemaError("session dependency selectors require current v2")
    sessions = _session_projects(connection, schema)
    if not session_ids <= sessions.keys():
        raise SchemaError("database selected session dependency is missing")
    _, dependencies, references, _ = _inventory(connection, schema, sessions)
    closure = _expand_closure(session_ids, dependencies)
    used = set().union(*(references[sid] for sid in closure)) if closure else set()
    def keys(kind):
        return frozenset(key for category, key in used if category == kind)
    return SessionDependencies(frozenset(closure), keys("blob"), keys("workspace"), keys("kv"), keys("project-event"))


def _project_logical_sizes(
    connection: sqlite3.Connection, *, project_id: str | None = None,
) -> dict[str, int]:
    schema = detect_schema(connection)
    rows = _session_projects(connection, schema)
    payloads, dependencies, blobs, extras = _inventory(connection, schema, rows)
    projects = _unique_strings(connection.execute("SELECT id FROM project"))
    if not set(rows.values()) <= projects:
        raise SchemaError("database session project dependency is missing")
    grouped: dict[str, set[str]] = {pid: set() for pid in projects}
    for sid, owner in rows.items():
        grouped[owner].add(sid)
    selected = projects if project_id is None else projects & {project_id}
    return {pid: _closure_size(grouped[pid], payloads, dependencies, blobs, extras) for pid in sorted(selected)}


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row[0].lower() for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _columns(db: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = db.execute(f"PRAGMA table_xinfo({_quote(table)})").fetchall()
    if not rows or any(row[6] for row in rows):
        raise SchemaError("database schema is unsupported")
    return tuple(row[1].lower() for row in rows)


def _v2_foreign_keys(db: sqlite3.Connection) -> None:
    expected = {"session_v2": {("project_id", "project", "id")},
                "event": {("aggregate_id", "event_sequence", "aggregate_id")}}
    for table in ("session_message", "session_inbox", "session_pending", "instruction_entry", "instruction_state"):
        expected[table] = {("session_id", "session_v2", "id")}
    for table in ("instruction_blob", "event_sequence", "kv", "workspace"):
        expected[table] = set()
    for table, required in expected.items():
        actual = {(row[3].lower(), row[2].lower(), row[4].lower()) for row in db.execute(f"PRAGMA foreign_key_list({_quote(table)})")}
        if actual != required:
            raise SchemaError("v2 database schema has unfamiliar foreign keys")


def _refuse_unknown_links(db: sqlite3.Connection, tables: set[str], owned: set[str]) -> None:
    known = owned | {"project", "project_directory", "worktree"}
    for table in tables - known:
        columns = set(_columns(db, table))
        if columns & {"session_id", "aggregate_id", "fork_session_id", "parent_id"}:
            raise SchemaError("unknown session-linked table")
        if any(row[2].lower() in owned for row in db.execute(f"PRAGMA foreign_key_list({_quote(table)})")):
            raise SchemaError("unknown session-linked table")
    for (table,) in db.execute("SELECT tbl_name FROM sqlite_schema WHERE type='trigger'"):
        if table.lower() in owned | {"kv", "project", "project_directory", "workspace", "worktree"}:
            raise SchemaError("database session schema has unsupported triggers")


def _object(value: object) -> dict:
    try:
        result = json.loads(value)
    except (ValueError, TypeError) as error:
        raise SchemaError("database dependency data is malformed") from error
    if not isinstance(result, dict):
        raise SchemaError("database dependency data is malformed")
    return result


def _unique_strings(rows, *, check_deadline=None) -> set[str]:
    values = [row[0] for row in _checked(rows, check_deadline)]
    if any(not isinstance(v, str) or not v for v in _checked(values, check_deadline)) or len(set(_checked(values, check_deadline))) != len(values):
        raise SchemaError("database ownership is malformed")
    return set(_checked(values, check_deadline))


def _session_projects(db: sqlite3.Connection, schema: Schema, *, check_deadline=None) -> dict[str, str]:
    if schema.session_table not in schema.tables or not {"id", "project_id", "time_updated"} <= set(_columns(db, schema.session_table)):
        raise SchemaError("database session schema is incomplete")
    records = db.execute(f"SELECT id, project_id FROM {_quote(schema.session_table)}").fetchall()
    _unique_strings(records, check_deadline=check_deadline)
    if any(not isinstance(pid, str) or not pid for _, pid in _checked(records, check_deadline)):
        raise SchemaError("database session ownership is malformed")
    return dict(_checked(records, check_deadline))


def _payload(db: sqlite3.Connection, table: str) -> str:
    return " + ".join(f"COALESCE(length(CAST({_quote(c)} AS BLOB)), 0)" for c in _columns(db, table))


def _validate_event_versions(db: sqlite3.Connection) -> None:
    if any(row[0] not in _EVENT_TYPES for row in db.execute("SELECT DISTINCT type FROM event")):
        raise SchemaError("database event type or version is unsupported")


def validate_legacy_part_ownership(connection: sqlite3.Connection) -> None:
    """Read only the legacy part/message ownership invariant on an open snapshot.

    Returns None when legacy parts are absent or each part names an existing
    message with the same session owner. Raises SchemaError for mismatches or a
    missing message table; SQLite read errors propagate. Performs no SQL writes
    and does not require unrelated v2 dependencies that import may supply.
    """
    tables = _tables(connection)
    if "part" not in tables:
        return
    if "message" not in tables or connection.execute("SELECT 1 FROM part p LEFT JOIN message m ON m.id=p.message_id WHERE m.id IS NULL OR p.session_id != m.session_id LIMIT 1").fetchone():
        raise SchemaError("database legacy part ownership is malformed")


def directory_binding_key(directory: str, workspace_id: str | None) -> str:
    """Return the persisted exact-location KV key for a directory and workspace.

    ``directory`` is the stored directory string; ``workspace_id`` is its stored
    ID or None. Mirrors the pinned directoryBindingKey JSON encoding, preserving
    Unicode and null workspace identity. Pure: no I/O, normalization or writes;
    serialization errors propagate for values outside these parameter types.
    """
    return "mkchad.directory:" + json.dumps([directory, workspace_id], ensure_ascii=False, separators=(",", ":"))


def _inventory(db: sqlite3.Connection, schema: Schema, sessions: dict[str, str], *, check_deadline=None):
    payloads = dict.fromkeys(_checked(sessions, check_deadline), 0)
    dependencies = {sid: set() for sid in _checked(sessions, check_deadline)}
    hashes = {sid: set() for sid in _checked(sessions, check_deadline)}
    extras: dict[tuple[str, str], int] = {}
    if schema.family != "v2":
        # Retain the complete legacy estimate boundary, even for empty tables.
        if not set(_LEGACY) <= schema.tables:
            raise SchemaError("database session schema is incomplete")
    for table, selector in _checked(schema.owned, check_deadline):
        if selector not in _columns(db, table):
            raise SchemaError("database session schema is incomplete")
        for owner, size in _checked(db.execute(f"SELECT {_quote(selector)}, SUM({_payload(db, table)}) FROM {_quote(table)} GROUP BY {_quote(selector)}"), check_deadline):
            if owner in payloads:
                payloads[owner] += size
            elif schema.family != "v2" or (table not in _LEGACY and table not in {"event_sequence", "event"}):
                raise SchemaError("database session dependency is missing")
    validate_legacy_part_ownership(db)
    if schema.family != "v2":
        return payloads, dependencies, hashes, extras
    _validate_v2_sequences(db, check_deadline=check_deadline)
    for sid, parent, fork, boundary in _checked(db.execute("SELECT id,parent_id,fork_session_id,fork_boundary FROM session_v2"), check_deadline):
        for ref in (parent, fork):
            if ref is not None:
                _dependency(dependencies[sid], ref, sessions)
        if boundary is not None:
            _fork_boundary(db, fork, boundary)
    for sid, initial, current in _checked(db.execute("SELECT session_id,initial_values,current_values FROM instruction_state"), check_deadline):
        hashes[sid].update(("blob", h) for h in _checked(_hashes(_object(initial), check_deadline=check_deadline), check_deadline))
        hashes[sid].update(("blob", h) for h in _checked(_hashes(_object(current), check_deadline=check_deadline), check_deadline))
    projects = _unique_strings(db.execute("SELECT id FROM project"), check_deadline=check_deadline)
    deleted = {row[0] for row in _checked(db.execute("SELECT aggregate_id FROM event WHERE type='session.deleted.2'"), check_deadline)}
    for owner, kind, value in _checked(db.execute("SELECT aggregate_id,type,data FROM event"), check_deadline):
        data = _object(value)
        if kind == "worktree.resolved.1":
            if data.get("projectID") != owner or owner not in projects:
                raise SchemaError("database event ownership is malformed")
            continue
        if data.get("sessionID") != owner:
            raise SchemaError("database event ownership is malformed")
        if owner not in sessions:
            if owner not in deleted:
                raise SchemaError("database event aggregate ownership is unknown")
            continue  # Confirmed deleted aggregates are not extant session payload.
        if kind == "session.instructions.updated.2":
            hashes[owner].update(("blob", h) for h in _checked(_hashes(data.get("delta"), delta=True, check_deadline=check_deadline), check_deadline))
        if kind == "session.forked.2":
            _dependency(dependencies[owner], data.get("parentID"), sessions)
            _fork_boundary(db, data.get("parentID"), json.dumps(data.get("boundary")))
            if "instructions" in data:
                hashes[owner].update(("blob", h) for h in _checked(_hashes(data["instructions"], check_deadline=check_deadline), check_deadline))
        if kind == "session.created.1" and data.get("parentID") is not None:
            _dependency(dependencies[owner], data["parentID"], sessions)
    referenced = set()
    for references in _checked(hashes.values(), check_deadline):
        referenced.update(_checked(references, check_deadline))
    for hash_value, size in _checked(db.execute(f"SELECT hash, {_payload(db, 'instruction_blob')} FROM instruction_blob"), check_deadline):
        if ("blob", hash_value) in referenced:
            extras[("blob", hash_value)] = size
    if any(ref not in extras for ref in _checked(referenced, check_deadline)):
        raise SchemaError("database instruction blob dependency is missing")
    if not set(_checked(sessions.values(), check_deadline)) <= projects:
        raise SchemaError("database session project dependency is missing")
    # Project-resolution aggregates are shared replay dependencies of placement,
    # not session events. Never interpret global credential/KV rows as payload.
    for project in _checked(projects, check_deadline):
        size = 0
        for table in ("event_sequence", "event"):
            size += db.execute(f"SELECT COALESCE(SUM({_payload(db, table)}),0) FROM {_quote(table)} WHERE aggregate_id=?", (project,)).fetchone()[0]
        if size:
            reference = ("project-event", project)
            extras[reference] = size
            for sid, owner in _checked(sessions.items(), check_deadline):
                if owner == project:
                    hashes[sid].add(reference)
    workspace_payload = _payload(db, "workspace")
    kv_payload = _payload(db, "kv")
    workspaces = {}
    bindings = {}
    for sid, directory, workspace_id in _checked(db.execute("SELECT id,directory,workspace_id FROM session_v2"), check_deadline):
        if workspace_id is not None:
            if workspace_id not in workspaces:
                workspaces[workspace_id] = db.execute(f"SELECT {workspace_payload} FROM workspace WHERE id=?", (workspace_id,)).fetchone()
            workspace = workspaces[workspace_id]
            if workspace is None:
                raise SchemaError("database workspace dependency is missing")
            reference = ("workspace", workspace_id)
            extras[reference] = workspace[0]
            hashes[sid].add(reference)
        row = db.execute(f"SELECT value, {kv_payload} FROM kv WHERE key=?", (f"mkchad.instructions-reset:{sid}",)).fetchone()
        if row is not None:
            try:
                cutoff = json.loads(row[0])
            except (ValueError, TypeError) as error:
                raise SchemaError("database instruction cutoff is malformed") from error
            if type(cutoff) is not int or cutoff < 0:
                raise SchemaError("database instruction cutoff is malformed")
            reference = ("kv", f"mkchad.instructions-reset:{sid}")
            extras[reference] = row[1]
            hashes[sid].add(reference)
        key = directory_binding_key(directory, workspace_id)
        if key not in bindings:
            bindings[key] = db.execute(f"SELECT value, {kv_payload} FROM kv WHERE key=?", (key,)).fetchone()
        binding = bindings[key]
        if binding is not None:
            value = _object(binding[0])
            if value.get("projectID") not in projects or not isinstance(value.get("root"), str) or not value["root"].startswith("/"):
                raise SchemaError("database directory binding dependency is missing")
            if db.execute("SELECT COUNT(*) FROM worktree WHERE project_id=? AND directory=?", (value["projectID"], value["root"])).fetchone()[0] != 1:
                raise SchemaError("database directory binding worktree dependency is missing")
            reference = ("kv", key)
            extras[reference] = binding[1]
            hashes[sid].add(reference)
    return payloads, dependencies, hashes, extras


def _hashes(values: object, *, delta: bool = False, check_deadline=None) -> set[str]:
    if not isinstance(values, dict) or any(not isinstance(v, str) or not v for v in _checked(values.values(), check_deadline)):
        raise SchemaError("database instruction references are malformed")
    return {v for v in _checked(values.values(), check_deadline) if not (delta and v == "removed")}


def _dependency(target: set[str], reference: object, sessions: dict[str, str]) -> None:
    if not isinstance(reference, str) or reference not in sessions:
        raise SchemaError("database parent or fork dependency is missing")
    target.add(reference)


def _fork_boundary(db: sqlite3.Connection, parent: object, boundary: object) -> None:
    value = _object(boundary)
    if value.get("type") not in {"before", "through"} or not isinstance(value.get("messageID"), str):
        raise SchemaError("database fork boundary is malformed")
    if db.execute("SELECT 1 FROM session_message WHERE session_id=? AND id=?", (parent, value["messageID"])).fetchone() is None:
        raise SchemaError("database fork boundary dependency is missing")


def _validate_v2_sequences(db: sqlite3.Connection, *, check_deadline=None) -> None:
    watermarks = dict(_checked(db.execute("SELECT aggregate_id,seq FROM event_sequence"), check_deadline))
    if any(type(seq) is not int or seq < -1 for seq in _checked(watermarks.values(), check_deadline)):
        raise SchemaError("database sequence watermark is malformed")
    for table, owner, sequence in (("session_message", "session_id", "seq"),
                                   ("session_inbox", "session_id", "enqueued_seq"),
                                   ("session_pending", "session_id", "admitted_seq"),
                                   ("instruction_state", "session_id", "through_seq"),
                                   ("instruction_state", "session_id", "epoch_start"),
                                   ("event", "aggregate_id", "seq")):
        for sid, seq in _checked(db.execute(f"SELECT {_quote(owner)},{_quote(sequence)} FROM {_quote(table)}"), check_deadline):
            if type(seq) is not int or seq < 0 or sid not in watermarks or seq > watermarks[sid]:
                raise SchemaError("database sequence watermark dependency is missing")


def _expand_closure(selected, dependencies, *, check_deadline=None):
    closure = set(_checked(selected, check_deadline))
    pending = list(_checked(selected, check_deadline))
    while pending:
        if check_deadline is not None:
            check_deadline()
        for ancestor in _checked(dependencies[pending.pop()], check_deadline):
            if ancestor not in closure:
                closure.add(ancestor)
                pending.append(ancestor)
    return closure


def _closure_size(selected, payloads, dependencies, hashes, extras, *, check_deadline=None) -> int:
    closure = _expand_closure(selected, dependencies, check_deadline=check_deadline)
    used = set()
    for sid in _checked(closure, check_deadline):
        used.update(_checked(hashes[sid], check_deadline))
    return sum(payloads[sid] for sid in _checked(closure, check_deadline)) + sum(extras[h] for h in _checked(used, check_deadline))
