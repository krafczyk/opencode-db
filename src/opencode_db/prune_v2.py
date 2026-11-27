"""Internal current-v2 prune admission, union estimates and exact deletion.

The public prune module owns snapshots, deadlines, confirmation, writer freshness,
transactions and post-commit vacuum recovery. Shared read-only inventory supplies
closure; this adapter separately limits deletion to selected Session ownership.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json

from . import schema


@dataclass(frozen=True)
class Inventory:
    """Private bounded snapshot inventory; never render stored keys or payloads."""

    description: schema.Schema
    payloads: dict[str, int] = field(repr=False)
    dependencies: dict[str, set[str]] = field(repr=False)
    references: dict[str, set[tuple[str, str]]] = field(repr=False)
    extras: dict[tuple[str, str], int] = field(repr=False)
    holders: dict[str, set[str]] = field(repr=False)
    digest: str

    def target_selection(self, candidates, target, deadline):
        """Keep a newest prefix by union closure bytes, counting shared rows once."""
        from . import prune
        retained, used, total = set(), set(), 0
        for index, (sid, _) in enumerate(candidates):
            prune._check_prune_deadline(deadline)
            added, pending = set(), [sid]
            while pending:
                prune._check_prune_deadline(deadline)
                key = pending.pop()
                if key in retained or key in added:
                    continue
                added.add(key)
                pending.extend(self.dependencies[key])
            refs = set().union(*(self.references[key] for key in added)) if added else set()
            total += sum(self.payloads[key] for key in added)
            total += sum(self.extras[key] for key in refs - used)
            if total > target:
                return tuple(sid for sid, _ in candidates[index:])
            retained.update(added)
            used.update(refs)
        return ()

    def deleted_blobs(self, selected):
        """Return only selected-used hashes with no surviving current/history holder."""
        return tuple(sorted(key for key, owners in self.holders.items()
                            if owners & selected and not owners - selected))

    def deleted_bytes(self, db, selected, blobs, deadline):
        """Count actual removable row payload, excluding retained shared dependencies."""
        from . import prune
        total = sum(self.payloads[sid] for sid in selected)
        for sid in selected:
            prune._check_prune_deadline(deadline)
            total += db.execute(f"SELECT COALESCE(SUM({schema._payload(db, 'kv')}),0) FROM kv WHERE key=?",
                                ('mkchad.instructions-reset:' + sid,)).fetchone()[0]
        for key in blobs:
            prune._check_prune_deadline(deadline)
            total += db.execute(f"SELECT {schema._payload(db, 'instruction_blob')} FROM instruction_blob WHERE hash=?", (key,)).fetchone()[0]
        return total


def is_current(db):
    """Detect the authoritative split table without admitting incomplete layouts."""
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND lower(name)='session_v2'").fetchone() is not None


def validate(db):
    """Read-only v2 prune schema admission, separate from all other mutations."""
    from .prune import PruneError
    try:
        description = schema.detect_schema(db)
        if description.family != 'v2':
            raise PruneError('current v2 prune schema is required')
        # Event IDs and Session IDs share aggregate keys, but never ownership.
        if db.execute('SELECT 1 FROM session_v2 JOIN project USING(id) LIMIT 1').fetchone():
            raise PruneError('session and Project aggregate ownership is ambiguous')
        return description
    except schema.SchemaError as error:
        raise PruneError(str(error)) from error


def capture(db, deadline):
    """Bound and validate all known references before planning or persistent DML."""
    from .prune import PruneError
    try:
        return _capture(db, deadline)
    except schema.SchemaError as error:
        raise PruneError(str(error)) from error


def _object(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise schema.SchemaError('database dependency ownership is ambiguous')
            result[key] = item
        return result
    try:
        result = json.loads(value, object_pairs_hook=pairs)
    except (TypeError, ValueError) as error:
        raise schema.SchemaError('database dependency data is malformed') from error
    if not isinstance(result, dict):
        raise schema.SchemaError('database dependency data is malformed')
    return result


def _capture(db, deadline):
    from . import prune
    description = validate(db)
    digest = hashlib.sha256()
    count = size = 0
    tables = set(dict(description.owned)) | {'instruction_blob', 'workspace', 'kv', 'project', 'worktree', 'migration'}
    if 'project_directory' in description.tables:
        tables.add('project_directory')
    for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"):
        prune._check_prune_deadline(deadline)
        encoded = repr(row).encode('utf-8')
        count += 1
        size += len(encoded)
        if count > prune._MAX_PRUNE_CANDIDATES or size > prune._MAX_PRUNE_EVIDENCE_BYTES:
            raise prune.PruneOperationalError('prune v2 dependency inventory exceeds supported bounds')
        digest.update(encoded)
    for table in sorted(tables):
        columns = schema._columns(db, table)
        where = "WHERE key='migration.v1-v2' OR key LIKE 'mkchad.instructions-reset:%' OR key LIKE 'mkchad.directory:%'" if table == 'kv' else ''
        for (length,) in db.execute(f'SELECT {schema._payload(db, table)} FROM {schema._quote(table)} {where} LIMIT ?', (prune._MAX_PRUNE_CANDIDATES + 1,)):
            prune._check_prune_deadline(deadline)
            count += 1
            size += length
            if count > prune._MAX_PRUNE_CANDIDATES or size > prune._MAX_PRUNE_EVIDENCE_BYTES:
                raise prune.PruneOperationalError('prune v2 dependency inventory exceeds supported bounds')
        order = ','.join(map(schema._quote, columns))
        for row in db.execute(f'SELECT * FROM {schema._quote(table)} {where} ORDER BY {order}'):
            prune._check_prune_deadline(deadline)
            digest.update(repr((table, row)).encode('utf-8', 'surrogatepass'))
    sessions = schema._session_projects(db, description)
    payloads, dependencies, references, extras = schema._inventory(db, description, sessions)
    known_aggregates = set(sessions) | schema._unique_strings(db.execute('SELECT id FROM project'))
    known_aggregates.update(row[0] for row in db.execute("SELECT aggregate_id FROM event WHERE type='session.deleted.2'"))
    if any(row[0] not in known_aggregates for row in db.execute('SELECT aggregate_id FROM event_sequence')):
        raise schema.SchemaError('database sequence aggregate ownership is unknown')
    holders = {}

    def hold(owner, values, *, delta=False):
        for key in schema._hashes(values, delta=delta):
            holders.setdefault(key, set()).add(owner)

    for sid, initial, current in db.execute('SELECT session_id,initial_values,current_values FROM instruction_state'):
        hold(sid, _object(initial))
        hold(sid, _object(current))
    # Deleted aggregates remain historical holders too. The estimate inventory
    # intentionally excludes them from extant-session closure, not from GC.
    for owner, kind, value in db.execute('SELECT aggregate_id,type,data FROM event'):
        prune._check_prune_deadline(deadline)
        data = _object(value)
        if kind == 'session.instructions.updated.2':
            hold(owner, data.get('delta'), delta=True)
        if kind == 'session.forked.2':
            schema._fork_boundary(db, data.get('parentID'), json.dumps(data.get('boundary')))
            if 'instructions' in data:
                hold(owner, data['instructions'])
        if kind == 'session.forked.2' or kind == 'session.created.1' and data.get('parentID') is not None:
            parent = data.get('parentID')
            if not isinstance(parent, str) or parent not in sessions:
                raise schema.SchemaError('database historical parent dependency is missing')
    available = schema._unique_strings(db.execute('SELECT hash FROM instruction_blob'))
    if holders.keys() - available:
        raise schema.SchemaError('database instruction blob dependency is missing')
    return Inventory(description, payloads, dependencies, references, extras, holders, digest.hexdigest())


def preflight(db, inventory, selected, blobs, deadline):
    """Refuse retained parent/fork references and any outside-selection FK cascade."""
    from . import prune
    selected = set(selected)
    for sid, ancestors in inventory.dependencies.items():
        if sid not in selected and ancestors & selected:
            raise prune.PruneError('retained session depends on a selected session')
    if 'session' in inventory.description.tables and 'parent_id' in schema._columns(db, 'session'):
        for sid, parent in db.execute('SELECT id,parent_id FROM session WHERE parent_id IS NOT NULL'):
            if sid not in selected and parent in selected:
                raise prune.PruneError('retained legacy session depends on a selected session')
    for owner, kind, value in db.execute("SELECT aggregate_id,type,data FROM event WHERE type IN ('session.created.1','session.forked.2')"):
        if owner not in selected and schema._object(value).get('parentID') in selected:
            raise prune.PruneError('retained history depends on a selected session')
    selectors = {table: (column, selected) for table, column in inventory.description.owned}
    selectors['instruction_blob'] = ('hash', set(blobs))
    selectors['kv'] = ('key', {'mkchad.instructions-reset:' + sid for sid in selected})
    # Inspect real FK relationships, including retained legacy cascade chains and
    # metadata tables exempted from read-only session-link recognition.
    for table in sorted(inventory.description.tables):
        prune._check_prune_deadline(deadline)
        grouped = {}
        for row in db.execute(f'PRAGMA foreign_key_list({schema._quote(table)})'):
            grouped.setdefault((row[0], row[2].lower()), []).append((row[3], row[4]))
        for (_, parent), columns in grouped.items():
            if parent not in selectors:
                continue
            parent_selector, keys = selectors[parent]
            if not keys:
                continue
            if any(not child or not target for child, target in columns):
                raise prune.PruneError('database prune foreign key is unsupported')
            join = ' AND '.join(f'c.{schema._quote(c)}=p.{schema._quote(p)}' for c, p in columns)
            child_selector, child_keys = selectors.get(table, (None, set()))
            child_expr = f'c.{schema._quote(child_selector)}' if child_selector else 'NULL'
            for parent_key, child_key in db.execute(f'SELECT p.{schema._quote(parent_selector)},{child_expr} FROM {schema._quote(table)} c JOIN {schema._quote(parent)} p ON {join}'):
                prune._check_prune_deadline(deadline)
                if parent_key in keys and child_key not in child_keys:
                    raise prune.PruneError('foreign key crosses prune selection')


def delete(db, inventory, selected, blobs, deadline):
    """Delete only preflighted Session/reset/blob rows in the caller transaction."""
    from . import prune
    preflight(db, inventory, selected, blobs, deadline)
    table = schema._quote(prune._SELECTION_TABLE)
    # Explicit child-first ordering avoids relying on optional native cascades.
    for name, column in reversed(inventory.description.owned):
        if name in {'session', 'session_v2'}:
            continue
        prune._check_prune_deadline(deadline)
        db.execute(f'DELETE FROM {schema._quote(name)} WHERE {schema._quote(column)} IN (SELECT id FROM temp.{table})')
    for sid in selected:
        prune._check_prune_deadline(deadline)
        db.execute('DELETE FROM kv WHERE key=?', ('mkchad.instructions-reset:' + sid,))
    for key in blobs:
        prune._check_prune_deadline(deadline)
        db.execute('DELETE FROM instruction_blob WHERE hash=?', (key,))
    if 'session' in inventory.description.tables:
        db.execute(f'DELETE FROM session WHERE id IN (SELECT id FROM temp.{table})')
    deleted = db.execute(f'DELETE FROM session_v2 WHERE id IN (SELECT id FROM temp.{table})').rowcount
    if deleted != len(selected):
        raise prune.PruneError('session deletion did not match selected sessions')
