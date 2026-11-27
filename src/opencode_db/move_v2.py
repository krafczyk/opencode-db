"""Internal U36 structured current-v2 relocation, separate from transfer/pruning.

Only source-defined placement fields are writable. Callers own the consistent
snapshot, captured Git evidence, confirmation, bounded writer and rollback.
Opaque history, provider bindings and content-addressed instruction values are
never path-substituted. See docs/schema-support.md for the closed field list.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable, Mapping
import hashlib
import json
import os
import sqlite3
from typing import TYPE_CHECKING

from . import schema

if TYPE_CHECKING:
    from .move import CapturedRow, CapturedState, MoveMapping, _ProjectCapture
    from .move_repair import RepairMapping

_Progress = Callable[[str, int | None, int | None, bool], None]

CATEGORIES = {name: name + '.directory' for name in ('project_directory', 'session_v2', 'worktree')}
CATEGORIES.update({name: name for name in (
    'kv.directory', 'kv.root', 'event.location', 'event.expectedSource',
    'event.root', 'event.directory', 'event.inbox.location',
    'session_message.location', 'session_message.previous',
    'session_inbox.location', 'session_pending.location')})


@dataclass(frozen=True)
class Record:
    """Private immutable exact SQLite row, including its primary-key predicate."""

    table: str
    columns: tuple[str, ...]
    values: tuple[object, ...]
    keys: tuple[str, ...]

    def value(self, column: str) -> object:
        """Return a stored scalar without I/O or coercion."""
        return self.values[self.columns.index(column)]


@dataclass(frozen=True)
class Field:
    """One closed structured location field and its exact owning record."""

    category: str
    identity: tuple[str, ...]
    record: int
    column: str
    path: tuple[str, ...] = ()


@dataclass(frozen=True)
class Capture:
    """Private rows/field selectors plus a bounded non-FK freshness digest."""

    records: tuple[Record, ...]
    fields: tuple[Field, ...]
    dependency_digest: str


def capture(
    db: sqlite3.Connection, project_id: str, *, deadline: float | None = None,
    progress: _Progress | None = None,
) -> tuple[_ProjectCapture, tuple[CapturedRow, ...]]:
    """Read selected v2 placement and dependency evidence within the caller snapshot.

    Returns the move module's project/row pair. Raises MoveError for ambiguous
    mapping/dependencies or capture bounds; writes nothing. SQLite errors remain
    caller-owned. The shared inventory validates references, not move admission.
    Foreign current-session move controls are bounded freshness observations;
    destinations naming the selected Project refuse even without archived events.
    """
    from . import move
    records, fields, rows = [], [], []
    digest = hashlib.sha256()
    count, size = 0, 0

    def charge(table, values):
        nonlocal count, size
        move._check_optional_deadline(deadline)
        count += 1
        size += sum(move._captured_scalar_size(value) for value in values)
        if count > move.MAX_SELECTED_ROWS or size > move.MAX_CAPTURE_BYTES:
            raise move.MoveError('move v2 capture limit exceeded')
        digest.update(repr((table, tuple(values))).encode('utf-8', 'surrogatepass'))

    def read(table, where, params, keys):
        columns = tuple(row[1] for row in db.execute(f'PRAGMA table_info({move._quote(table)})'))
        order = ','.join(move._quote(column) for column in keys)
        for values in db.execute(f'SELECT * FROM {move._quote(table)} WHERE {where} ORDER BY {order}', params):
            charge(table, values)
            yield Record(table, columns, tuple(values), keys)

    def retain(record):
        records.append(record)
        return len(records) - 1

    def location(record_index, category, column, path=(), *, payload=()):
        if len(rows) >= move.MAX_SELECTED_ROWS:
            raise move.MoveError('move v2 selected location limit exceeded')
        record = records[record_index]
        value = record.value(column)
        if path:
            value = _object(value)
            for name in path:
                if not isinstance(value, dict) or name not in value:
                    raise move.MoveError('move v2 structured location is malformed')
                value = value[name]
        value = move._absolute_value(value, category)
        identity = tuple(move._identifier(record.value(key), 'v2 row identity') for key in record.keys)
        fields.append(Field(CATEGORIES.get(category, category), identity, record_index, column, path))
        rows.append(move.CapturedRow(category, identity, value, payload))

    def workspace(workspace_id):
        if workspace_id is None:
            return
        move._identifier(workspace_id, 'workspace identity')
        found = list(read('workspace', 'id=?', (workspace_id,), ('id',)))
        if len(found) != 1:
            raise move.MoveError('move v2 workspace dependency is missing')
        # Binding is driver-owned arbitrary JSON, not a documented local path API.
        if found[0].value('binding') is not None:
            raise move.MoveError('move v2 provider-bound workspace relocation is unsupported')

    def location_ref(index, category, column, path):
        value = _object(records[index].value(column))
        for name in path:
            if not isinstance(value, dict) or name not in value:
                raise move.MoveError('move v2 location reference is malformed')
            value = value[name]
        if not isinstance(value, dict) or set(value) - {'directory', 'workspaceID'}:
            raise move.MoveError('move v2 location reference is unsupported')
        workspace(value.get('workspaceID'))
        location(index, category, column, (*path, 'directory'))

    def owner(value, *, required=False):
        if (required or value is not None) and value != project_id:
            raise move.MoveError('move v2 cross-project placement mapping is ambiguous')

    try:
        description = schema.detect_schema(db)
        project_rows = list(read('project', 'id=?', (project_id,), ('id',)))
        if len(project_rows) != 1:
            raise move.MoveError('project ID was not found or is ambiguous')
        project_record = project_rows[0]
        retain(project_record)
        project = {'id': project_id,
                   'worktree': move._absolute_value(project_record.value('worktree'), 'project worktree'),
                   'sandboxes': move._sandbox_text(project_record.value('sandboxes'), deadline=deadline)}
        selected = list(read('session_v2', 'project_id=?', (project_id,), ('id',)))
        session_ids = frozenset(record.value('id') for record in selected)
        # The shared inventory checks references globally. Bound that read set
        # before it materializes JSON/IDs, without reading global credentials.
        inventory_count, inventory_size = 0, 0
        for table in sorted(set(dict(description.owned)) | {'instruction_blob', 'workspace', 'kv', 'project', 'worktree', 'project_directory', 'migration'}):
            columns = tuple(row[1] for row in db.execute(f'PRAGMA table_info({move._quote(table)})'))
            lengths = '+'.join(f'COALESCE(length(CAST({move._quote(column)} AS BLOB)),0)' for column in columns)
            for (length,) in db.execute(f'SELECT {lengths} FROM {move._quote(table)} LIMIT ?', (move.MAX_SELECTED_ROWS + 1,)):
                move._check_optional_deadline(deadline)
                inventory_count += 1
                inventory_size += length
                if inventory_count > move.MAX_SELECTED_ROWS or inventory_size > move.MAX_CAPTURE_BYTES:
                    raise move.MoveError('move v2 dependency inventory limit exceeded')
        dependencies = schema.session_dependencies(db, session_ids)
        # Bind all retained baseline/tail/blob/ancestor dependencies, without
        # turning those selectors into authority to change their contents.
        selectors = {table: (column, dependencies.session_ids) for table, column in description.owned}
        for table in ('event', 'event_sequence'):
            selectors[table] = ('aggregate_id', dependencies.session_ids | dependencies.project_aggregates)
        selectors.update({'instruction_blob': ('hash', dependencies.blob_hashes),
                          'workspace': ('id', dependencies.workspace_ids),
                          'kv': ('key', dependencies.kv_keys | {'migration.v1-v2'})})
        for table, (column, keys) in sorted(selectors.items()):
            columns = tuple(row[1] for row in db.execute(f'PRAGMA table_info({move._quote(table)})'))
            order = ','.join(move._quote(name) for name in columns)
            for key in sorted(keys):
                for values in db.execute(f'SELECT * FROM {move._quote(table)} WHERE {move._quote(column)}=? ORDER BY {order}', (key,)):
                    charge(table, values)
        for record in read('migration', '1', (), ('id',)):
            pass
        for table in ('project_directory', 'worktree'):
            for record in read(table, 'project_id=?', (project_id,), ('project_id', 'directory')):
                payload = tuple(record.value(name) for name in (('type', 'strategy', 'time_created') if table == 'project_directory' else ('strategy', 'time_created')))
                location(retain(record), table, 'directory', payload=payload)
        for record in selected:
            workspace(record.value('workspace_id'))
            location(retain(record), 'session_v2', 'directory')

        current_keys = {schema.directory_binding_key(record.value('directory'), record.value('workspace_id')) for record in selected}
        # Include dormant re-registrations belonging to this Project, not only
        # current-session bindings. Another Project's exact-location state refuses.
        for record in read('kv', "key LIKE 'mkchad.directory:%'", (), ('key',)):
            value = _object(record.value('value'))
            if value.get('projectID') != project_id:
                if record.value('key') in current_keys:
                    raise move.MoveError('move v2 directory binding belongs to another project')
                continue
            if set(value) != {'projectID', 'root'}:
                raise move.MoveError('move v2 directory binding is unsupported')
            try:
                pair = json.loads(record.value('key')[len('mkchad.directory:'):])
            except (ValueError, TypeError) as error:
                raise move.MoveError('move v2 directory binding key is malformed') from error
            if not isinstance(pair, list) or len(pair) != 2 or schema.directory_binding_key(*pair) != record.value('key'):
                raise move.MoveError('move v2 directory binding key is unsupported')
            workspace(pair[1])
            move._absolute_value(pair[0], 'binding directory')
            if db.execute('SELECT 1 FROM session_v2 WHERE project_id!=? AND directory=? AND workspace_id IS ? LIMIT 1', (project_id, *pair)).fetchone():
                raise move.MoveError('move v2 source binding is shared with another project')
            if db.execute('SELECT COUNT(*) FROM worktree WHERE project_id=? AND directory=?', (project_id, value['root'])).fetchone() != (1,):
                raise move.MoveError('move v2 binding worktree dependency is missing')
            index = retain(record)
            identity = (record.value('key'),)
            fields.append(Field('kv.directory', identity, index, 'key'))
            rows.append(move.CapturedRow('kv.directory', identity, pair[0]))
            location(index, 'kv.root', 'value', ('root',))

        for record in read('event', '1', (), ('id',)):
            kind, value = record.value('type'), _object(record.value('data'))
            if kind == 'worktree.resolved.1':
                if value.get('projectID') != project_id:
                    if value.get('previous') == project_id or project_id in value.get('adopted', []):
                        raise move.MoveError('move v2 cross-project resolution mapping is ambiguous')
                    continue
                location(retain(record), 'event.directory', 'data', ('directory',))
                continue
            if record.value('aggregate_id') not in session_ids:
                control = value.get('directoryControl')
                item = value.get('item')
                if (kind in {'session.created.1', 'session.moved.1'} and
                    (value.get('projectID') == project_id or isinstance(control, dict) and control.get('projectID') == project_id)):
                    raise move.MoveError('move v2 foreign placement history references selected project')
                if (kind == 'session.inbox.enqueued.1' and isinstance(item, dict) and item.get('type') == 'move'
                    and isinstance(item.get('payload'), dict) and item['payload'].get('projectID') == project_id):
                    raise move.MoveError('move v2 foreign move history references selected project')
                continue
            if kind in {'session.created.1', 'session.moved.1'}:
                owner(value.get('projectID'), required=True)
                index = retain(record)
                location_ref(index, 'event.location', 'data', ('location',))
                if 'directoryControl' in value:
                    control = value['directoryControl']
                    if kind != 'session.moved.1' or not isinstance(control, dict) or set(control) != {'expectedSource', 'projectID', 'root'}:
                        raise move.MoveError('move v2 directory control is unsupported')
                    owner(control.get('projectID'), required=True)
                    location_ref(index, 'event.expectedSource', 'data', ('directoryControl', 'expectedSource'))
                    location(index, 'event.root', 'data', ('directoryControl', 'root'))
            if kind == 'session.inbox.enqueued.1':
                item = value.get('item')
                if not isinstance(item, dict):
                    raise move.MoveError('move v2 retained inbox item is malformed')
                if item.get('type') == 'move':
                    payload = item.get('payload')
                    if not isinstance(payload, dict):
                        raise move.MoveError('move v2 retained move is malformed')
                    owner(payload.get('projectID'), required=True)
                    location_ref(retain(record), 'event.inbox.location', 'data', ('item', 'payload', 'location'))
        for table, column in (('session_message', 'data'), ('session_inbox', 'payload'), ('session_pending', 'data')):
            for sid in sorted(session_ids):
                for record in read(table, 'session_id=?', (sid,), ('id',)):
                    kind = record.value('type')
                    if kind != ('location-switched' if table == 'session_message' else 'move'):
                        continue
                    value = _object(record.value(column))
                    owner(value.get('projectID'), required=table != 'session_message')
                    index = retain(record)
                    location_ref(index, table + '.location', column, ('location',))
                    if table == 'session_message' and 'previous' in value:
                        previous = value['previous']
                        if not isinstance(previous, dict):
                            raise move.MoveError('move v2 previous location is malformed')
                        owner(previous.get('projectID'))
                        location_ref(index, 'session_message.previous', column, ('previous', 'location'))
        for table, column in (('session_inbox', 'payload'), ('session_pending', 'data')):
            for record in read(table, "type='move' AND session_id IN (SELECT id FROM session_v2 WHERE project_id!=?)", (project_id,), ('id',)):
                value = _object(record.value(column))
                if value.get('projectID') == project_id:
                    raise move.MoveError('move v2 foreign pending move references selected project')
        project['v2'] = Capture(tuple(records), tuple(fields), digest.hexdigest())
        move._report_progress(progress, 'collection', count, count, True)
        return project, tuple(rows)
    except schema.SchemaError as error:
        raise move.MoveError(str(error)) from error


def _object(value: object) -> dict:
    from . import move
    if not isinstance(value, str) or len(value.encode('utf-8', 'surrogatepass')) > move.MAX_SANDBOX_BYTES:
        raise move.MoveError('move v2 structured JSON limit or type is unsupported')
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise move.MoveError('move v2 structured JSON has ambiguous keys')
            result[key] = item
        return result
    try:
        result = json.loads(value, object_pairs_hook=pairs)
    except (ValueError, TypeError, RecursionError) as error:
        raise move.MoveError('move v2 structured JSON is malformed') from error
    if not isinstance(result, dict):
        raise move.MoveError('move v2 structured JSON is malformed')
    return result


def repair_action(
    kv_records: Mapping[str, Record], row: CapturedRow, target: str, action: str,
    source_parent: str, target_parent: str,
) -> str:
    """Label compatible exact-location binding twins as drops during repair.

    Inputs are a capture-local exact KV-key index, a captured row and validated
    lexical parents. Returns an action string, or raises MoveError for conflicting
    binding twins; no I/O. Validated KV primary keys make each lookup unique.
    """
    from . import move
    if row.table != 'kv.directory':
        return action
    original = kv_records[row.identity[0]]
    pair = json.loads(original.value('key')[len('mkchad.directory:'):])
    key = schema.directory_binding_key(target, pair[1])
    twin = kv_records.get(key)
    if twin is None:
        return action
    value = _object(original.value('value'))
    target_value = _object(twin.value('value'))
    for binding in (value, target_value):
        if os.path.dirname(binding['root']) == source_parent:
            binding['root'] = os.path.join(target_parent, os.path.basename(binding['root']))
    if value != target_value:
        raise move.MoveError('move repair directory binding has a conflicting target')
    return 'drop'


def prepare(
    db: sqlite3.Connection, state: CapturedState,
    mappings: tuple[MoveMapping, ...] | tuple[RepairMapping, ...], *,
    repair: bool, deadline: float | None = None,
) -> tuple[tuple[Record, tuple[object, ...] | None], ...]:
    """Preflight exact row transitions without SQL writes; return private patches.

    Mapping membership is supplied by captured Git-backed move/repair planning.
    Unknown target ownership, conflicting keys or non-compatible repair twins
    raise MoveError before persistent DML. Does not infer authority from estimates.
    """
    from . import move
    capture = state.v2
    actions = {(member.category, member.row_identity):
               (getattr(member, 'action', 'rebase'), mapping.target)
               for mapping in mappings for member in mapping.memberships}
    changed = {}
    drops = set()
    for field in capture.fields:
        move._check_optional_deadline(deadline)
        record = capture.records[field.record]
        action = actions.get((field.category, field.identity))
        if action is None:
            continue
        values = changed.setdefault(field.record, dict(zip(record.columns, record.values)))
        disposition, target = action
        if disposition == 'drop' and field.category in {'project_directory.directory', 'worktree.directory', 'kv.directory'}:
            drops.add(field.record)
            continue
        if field.path:
            value = _object(values[field.column])
            node = value
            for name in field.path[:-1]:
                node = node[name]
            node[field.path[-1]] = target
            values[field.column] = json.dumps(value, ensure_ascii=False)
        elif field.category == 'kv.directory':
            pair = json.loads(record.value('key')[len('mkchad.directory:'):])
            values['key'] = schema.directory_binding_key(target, pair[1])
        else:
            values[field.column] = target
    project = capture.records[0]
    values = changed.setdefault(0, dict(zip(project.columns, project.values)))
    if not repair:
        values['worktree'] = actions[('project.worktree', (state.project_id,))][1]
    sandboxes = []
    for index, path in enumerate(json.loads(state.sandboxes)):
        action = actions.get(('project.sandbox', (state.project_id, str(index))))
        if action is None:
            sandboxes.append(path)
        elif action[0] != 'drop':
            sandboxes.append(action[1])
    if not repair or sandboxes != json.loads(state.sandboxes):
        values['sandboxes'] = json.dumps(sandboxes)
    patches = []
    for index, values in sorted(changed.items()):
        move._check_optional_deadline(deadline)
        record = capture.records[index]
        expected = None if index in drops else tuple(values[column] for column in record.columns)
        if expected == record.values:
            continue
        if expected is not None and any(values[key] != record.value(key) for key in record.keys):
            predicate = ' AND '.join(f'{move._quote(key)} IS ?' for key in record.keys)
            occupied = db.execute(f'SELECT 1 FROM {move._quote(record.table)} WHERE {predicate}', tuple(values[key] for key in record.keys)).fetchone()
            if occupied:
                raise move.MoveError('move v2 target key is occupied')
        patches.append((record, expected))
    # An unrelated Project may already own an unbound target location or root.
    targets = {mapping.target for mapping in mappings}
    for target in targets:
        move._check_optional_deadline(deadline)
        for table, column in (('project', 'worktree'), ('project_directory', 'directory'), ('worktree', 'directory'), ('session_v2', 'directory')):
            owner = 'id' if table == 'project' else 'project_id'
            if db.execute(f'SELECT 1 FROM {move._quote(table)} WHERE {move._quote(column)}=? AND {move._quote(owner)}!=? LIMIT 1', (target, state.project_id)).fetchone():
                raise move.MoveError('move v2 target location belongs to another project')
    for key, value in db.execute("SELECT key,value FROM kv WHERE key LIKE 'mkchad.directory:%'"):
        move._check_optional_deadline(deadline)
        try:
            pair = json.loads(key[len('mkchad.directory:'):])
        except (ValueError, TypeError) as error:
            raise move.MoveError('move v2 binding key is malformed') from error
        if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
            raise move.MoveError('move v2 binding key is malformed')
        if pair[0] in targets and _object(value).get('projectID') != state.project_id:
            raise move.MoveError('move v2 target binding belongs to another project')
    return tuple(patches)


def apply(
    db: sqlite3.Connection, state: CapturedState,
    mappings: tuple[MoveMapping, ...] | tuple[RepairMapping, ...], *,
    repair: bool, deadline: float, progress: _Progress | None = None,
) -> None:
    """Apply preflighted exact structured patches under the caller's writer lock.

    Returns None after row/post-dependency checks, without committing. The public
    caller owns commit/rollback, health checks and interruption handling. Updates
    only changed columns and never rewrites blobs, opaque bodies or timestamps.
    """
    from . import move
    patches = prepare(db, state, mappings, repair=repair, deadline=deadline)
    for completed, (record, expected) in enumerate(patches, 1):
        move._check_transaction_deadline(deadline)
        predicate = ' AND '.join(f'{move._quote(column)} IS ?' for column in record.columns)
        if expected is None:
            cursor = db.execute(f'DELETE FROM {move._quote(record.table)} WHERE {predicate}', record.values)
        else:
            changes = [(column, value) for column, old, value in zip(record.columns, record.values, expected) if old != value]
            assignments = ','.join(f'{move._quote(column)}=?' for column, _ in changes)
            cursor = db.execute(f'UPDATE {move._quote(record.table)} SET {assignments} WHERE {predicate}', (*[value for _, value in changes], *record.values))
        if cursor.rowcount != 1:
            raise move.MoveError('move v2 update affected an unexpected row count')
        move._after_move_update_group(record.table)
        move._report_progress(progress, 'update groups', completed, len(patches), completed == len(patches))
    for record, expected in patches:
        move._check_transaction_deadline(deadline)
        values = dict(zip(record.columns, expected or record.values))
        predicate = ' AND '.join(f'{move._quote(column)} IS ?' for column in record.keys)
        observed = db.execute(f'SELECT * FROM {move._quote(record.table)} WHERE {predicate}', tuple(values[key] for key in record.keys)).fetchall()
        if observed != ([] if expected is None else [expected]):
            raise move.MoveError('move v2 post-update validation failed')
    capture(db, state.project_id, deadline=deadline)
