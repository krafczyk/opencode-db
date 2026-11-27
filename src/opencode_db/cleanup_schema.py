"""Operation-specific read-only admission for whole-database copied cleanup.

Legacy generic SQLite cleanup remains supported. Current-v2 cleanup preserves
every table through SQLite backup, but requires known ownership/reference closure
before claiming a complete candidate. This grants no other mutation authority.
"""

from collections.abc import Callable
import json
import sqlite3

from . import schema


def validate_cleanup_schema(
    connection: sqlite3.Connection, *, check_deadline: Callable[[], None],
) -> str:
    """Validate copied cleanup input and return its authoritative session table.

    ``connection`` is caller-owned scratch or a standalone candidate, never the
    captured source. The caller supplies a finite-budget callback and SQLite
    progress handler. Returns ``session`` for legacy generic SQLite compatibility
    or ``session_v2`` after pinned schema and full known reference checks. Raises
    ``SchemaError`` for unknown/incomplete current-v2 ownership, including retained
    historical hash holders, or propagates SQLite/deadline failures. Reads only;
    it does not replay events, delete state, change journaling or read global
    credential/configuration payloads.
    """
    check_deadline()
    try:
        schema.refuse_v2_mutation(connection)
    except schema.SchemaError:
        pass
    else:
        return "session"
    description = schema.detect_schema(connection)
    if description.family != "v2":
        raise schema.SchemaError("cleanup schema is unsupported")
    sessions = schema._session_projects(connection, description, check_deadline=check_deadline)
    projects = schema._unique_strings(connection.execute("SELECT id FROM project"), check_deadline=check_deadline)
    if sessions.keys() & projects:
        raise schema.SchemaError("cleanup aggregate ownership is ambiguous")
    references = set()
    for initial, current in schema._checked(connection.execute("SELECT initial_values,current_values FROM instruction_state"), check_deadline):
        references.update(schema._hashes(_object(initial), check_deadline=check_deadline))
        references.update(schema._hashes(_object(current), check_deadline=check_deadline))
    deleted = set()
    for owner, kind, value in schema._checked(connection.execute("SELECT aggregate_id,type,data FROM event"), check_deadline):
        data = _object(value)
        if kind == "session.deleted.2":
            deleted.add(owner)
        if kind == "session.instructions.updated.2":
            references.update(schema._hashes(data.get("delta"), delta=True, check_deadline=check_deadline))
        if kind == "session.forked.2":
            if "instructions" in data:
                references.update(schema._hashes(data["instructions"], check_deadline=check_deadline))
            schema._fork_boundary(connection, data.get("parentID"), json.dumps(data.get("boundary")))
        if kind == "session.forked.2" or kind == "session.created.1" and data.get("parentID") is not None:
            parent = data.get("parentID")
            if not isinstance(parent, str) or parent not in sessions:
                raise schema.SchemaError("cleanup historical parent dependency is missing")
    for (owner,) in schema._checked(connection.execute("SELECT aggregate_id FROM event_sequence"), check_deadline):
        if owner not in sessions and owner not in projects and owner not in deleted:
            raise schema.SchemaError("cleanup aggregate ownership is unknown")
    available = schema._unique_strings(connection.execute("SELECT hash FROM instruction_blob"), check_deadline=check_deadline)
    if references - available:
        raise schema.SchemaError("cleanup historical instruction dependency is missing")
    # Reuse the source-backed current closure without calculating every session's
    # overlapping closure size. Historical holders above also cover deleted owners.
    schema._inventory(connection, description, sessions, check_deadline=check_deadline)
    check_deadline()
    return description.session_table


def _object(value: object) -> dict:
    """Reject ambiguous reference JSON without retaining or reporting row values."""
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise schema.SchemaError("cleanup dependency ownership is ambiguous")
            result[key] = item
        return result
    try:
        result = json.loads(value, object_pairs_hook=pairs)
    except (TypeError, ValueError) as error:
        raise schema.SchemaError("cleanup dependency data is malformed") from error
    if not isinstance(result, dict):
        raise schema.SchemaError("cleanup dependency data is malformed")
    return result
