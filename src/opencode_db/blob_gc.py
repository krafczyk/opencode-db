"""Account for database blobs and schedule zero-reference rows, never external files.

References include retained projections, queued input, instruction snapshots and
durable event history, not merely blob_ref or the current instruction baseline.
The external blob_v2 catalog is itself a reference to file-backed content and is
reported but never garbage-collected here. No blob value, hash or transcript is
rendered in public accounting summaries.
"""

from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3

from .session_schema import SessionLayout, session_relation
from .transfer import TransferError, _columns, _quote

_MAX_BLOBS = 1_000_000
_MAX_REFERENCES = 2_000_000
_MAX_JSON_BYTES = 64 * 1024 * 1024
_MAX_METADATA_BYTES = 128 * 1024 * 1024
BlobKey = tuple[str, str]
"""Private blob identity: database table and its content-addressed key."""


@dataclass(frozen=True)
class BlobSummary:
    """Expose safe aggregate reference accounting for one blob storage family.

    Counts refer to physical blob hashes, and references count stored-row edges.
    Logical byte counts use the same non-NULL-value convention as session sizes.
    ``external`` marks catalog-accounted files: their payloads are not inspected,
    included in the database target or deleted. Construction performs no I/O.
    """

    table: str
    blobs_before: int
    references_before: int
    blobs_to_delete: int
    logical_bytes_to_delete: int
    blobs_after: int
    external: bool = False


class BlobInventory:
    """Keep bounded private sizes/reference counts from one SQLite snapshot.

    ``storage`` supplies blob rows; ``references`` supplies retained state and may
    differ during staged catch-up. The caller supplies a validated ``layout`` and
    a deadline ``check`` callback. Metadata/JSON failures raise TransferError;
    SQLite and deadline errors propagate. Reads only: deletion is separate.
    Content-addressed instruction values may reference media, never other
    instruction values; the supported reference graph is therefore acyclic.
    """

    def __init__(self, storage: sqlite3.Connection, references: sqlite3.Connection, layout: SessionLayout, check: Callable[[], None], *, additional: sqlite3.Connection | None = None):
        """Read bounded blob metadata/JSON; optional additional storage supplies old candidate values."""
        self.sizes: dict[BlobKey, int] = {}
        self.edges: dict[BlobKey, set[BlobKey]] = {}
        self.roots: dict[str | None, Counter[BlobKey]] = {}
        self.tables = layout.shared
        self.external: tuple[int, int] | None = None
        self.check = check
        self.metadata_bytes = 0
        if not self.tables:
            return
        for source in (additional, storage):
            if source is None:
                continue
            for table in self.tables:
                fields = _columns(source, table)
                size = " + ".join(f"COALESCE(length(CAST({_quote(field)} AS BLOB)),0)" for field in fields)
                seen = set()
                for row in source.execute(f"SELECT hash,{size} FROM {_quote(table)}"):
                    check()
                    key = (table, row[0])
                    if not isinstance(row[0], str) or not row[0] or len(row[0].encode()) > 16384 or type(row[1]) is not int or row[1] < 0:
                        raise TransferError("blob reference accounting found malformed storage metadata")
                    if key in seen:
                        raise TransferError("blob identities are not unique")
                    seen.add(key)
                    if key not in self.sizes:
                        self._account(len(row[0].encode()) + 32)
                    self.sizes[key] = row[1]
                    if table == "instruction_blob":
                        self.edges[key] = set()
                    if len(self.sizes) > _MAX_BLOBS:
                        raise TransferError("blob reference accounting exceeds supported bounds")
        if "blob_v2" in layout.independent:
            rows, hashes = references.execute("SELECT COUNT(*),COUNT(DISTINCT hash) FROM blob_v2").fetchone()
            self.external = (rows, hashes)
        if not self.sizes:
            check()
            return
        # All keys must be known before interpreting outgoing media references.
        links = 0
        for source in (additional, storage):
            if source is None or "instruction_blob" not in self.tables:
                continue
            for key, value in source.execute("SELECT hash,value FROM instruction_blob"):
                check()
                found = self._keys(self._json(value), media_only=True)
                edges = self.edges[("instruction_blob", key)]
                new_links = len(found - edges)
                edges.update(found)
                links += new_links
                self._account(32 * new_links)
                if links > _MAX_REFERENCES:
                    raise TransferError("blob reference accounting exceeds supported bounds")
        identifiers = set()
        for (identifier,) in references.execute(f"SELECT id FROM {session_relation(references, ('id',))}"):
            check()
            if not isinstance(identifier, str) or not identifier or len(identifiers) >= _MAX_BLOBS:
                raise TransferError("blob reference accounting found unsupported session metadata")
            identifiers.add(identifier)
            self._account(len(identifier.encode()) + 32)
        owned = dict(layout.owned)
        scans = {
            "session": ("id", ("metadata", "revert", "summary_diffs", "permission", "fork_boundary", "model"), ()),
            "session_v2": ("id", ("metadata", "revert", "summary_diffs", "permission", "fork_boundary", "model"), ()),
            "message": ("session_id", ("data",), ()),
            "part": ("session_id", ("data",), ()),
            "session_message": ("session_id", ("data",), ()),
            "session_part": ("session_id", ("data",), ()),
            "session_inbox": ("session_id", ("payload",), ()),
            "session_pending": ("session_id", ("data",), ()),
            "instruction_entry": ("session_id", ("value",), ()),
            "instruction_state": ("session_id", ("initial_values", "current_values"), ()),
            "event": ("aggregate_id", ("data", "metadata"), ()),
            "job": ("session_id", ("recovery",), ("output", "error")),
            "schedule": ("session_id", ("payload", "input", "data", "action", "state"), ("prompt",)),
            "automation": (None, ("action", "trigger", "state", "event_position"), ("last_output",)),
            "blob_v2": (None, ("metadata",), ()),
        }
        available_tables = set(owned) | set(layout.independent)
        for table, (owner, json_fields, text_fields) in scans.items():
            if table not in available_tables:
                continue
            fields = _columns(references, table)
            selected_json = [field for field in json_fields if field in fields]
            selected_text = [field for field in text_fields if field in fields]
            selected = selected_json + selected_text
            if not selected:
                continue
            query = f"SELECT {_quote(owner) if owner else 'NULL'}," + ",".join(map(_quote, selected)) + f" FROM {_quote(table)}"
            for row in references.execute(query):
                check()
                session_id = row[0] if row[0] in identifiers else None
                keys = set()
                for index, value in enumerate(row[1:]):
                    keys.update(self._keys(self._json(value) if index < len(selected_json) else value))
                if keys:
                    self.roots.setdefault(session_id, Counter()).update(keys)
                    links += len(keys)
                    self._account(32 * len(keys))
                    if links > _MAX_REFERENCES:
                        raise TransferError("blob reference accounting exceeds supported bounds")
        if "blob_ref" in owned:
            for owner, key in references.execute("SELECT session_id,hash FROM blob_ref"):
                check()
                if ("blob", key) in self.sizes:
                    self.roots.setdefault(owner if owner in identifiers else None, Counter())[("blob", key)] += 1
                    links += 1
                    self._account(32)
                    if links > _MAX_REFERENCES:
                        raise TransferError("blob reference accounting exceeds supported bounds")
        check()

    def _account(self, size):
        self.metadata_bytes += size
        if self.metadata_bytes > _MAX_METADATA_BYTES:
            raise TransferError("blob reference accounting exceeds supported bounds")

    @staticmethod
    def _json(value):
        if value is None:
            return None
        if not isinstance(value, str) or len(value.encode()) > _MAX_JSON_BYTES:
            raise TransferError("blob reference accounting found unsupported JSON metadata")
        try:
            def invalid_constant(_):
                raise ValueError("non-JSON numeric constant")
            return json.loads(value, parse_constant=invalid_constant)
        except (ValueError, RecursionError) as error:
            raise TransferError("blob reference accounting found malformed JSON metadata") from error

    def _keys(self, value, *, media_only=False):
        found = set()
        stack = [value]
        while stack:
            self.check()
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str):
                if item.startswith("media:") and ("blob", item[6:]) in self.sizes:
                    found.add(("blob", item[6:]))
                for match in re.finditer(r"media:([a-f0-9]{64})(?![a-f0-9])", item):
                    if ("blob", match[1]) in self.sizes:
                        found.add(("blob", match[1]))
                if not media_only:
                    for table in self.tables:
                        if (table, item) in self.sizes:
                            found.add((table, item))
        return found

    def state(self, owners: set[str] | None = None):
        """Return independent in-memory reference counts for all or scoped owners.

        None includes global references. A set computes only that project's
        logical blob budget; actual GC always uses the unscoped state so another
        project's references are never released by a scoped prune.
        """
        return BlobState(self, owners)

    def fingerprint(self) -> str:
        """Hash private deletion-authority metadata without rendering content/keys."""
        digest = hashlib.sha256()
        for key, size in sorted(self.sizes.items()):
            self.check()
            digest.update(json.dumps([key, size, sorted(self.edges.get(key, ()))], ensure_ascii=True).encode())
        for owner in sorted(self.roots, key=lambda item: (item is not None, item or "")):
            self.check()
            digest.update(json.dumps([owner, sorted(self.roots[owner].items())], ensure_ascii=True).encode())
        return digest.hexdigest()


class BlobState:
    """Schedule zero-reference database rows as logical session owners are removed.

    Mutates only private counters. Shared media is released only after every
    stored reference and referenced instruction value lets go. External catalogs
    remain references to their files and are never scheduled here.
    """

    def __init__(self, inventory: BlobInventory, owners: set[str] | None):
        """Initialize private counters and schedule existing orphans; performs no SQLite writes."""
        self.inventory = inventory
        self.owners = owners
        self.counts = Counter({key: 0 for key in inventory.sizes})
        self.deleted: set[BlobKey] = set()
        self.remaining_bytes = sum(inventory.sizes.values())
        for values in inventory.edges.values():
            inventory.check()
            self.counts.update(values)
        for owner, values in inventory.roots.items():
            inventory.check()
            if owners is None or owner in owners:
                self.counts.update(values)
        self.before = self.counts.copy()
        self._schedule(key for key in self.counts if self.counts[key] == 0)

    def _schedule(self, keys):
        queue = deque(keys)
        while queue:
            self.inventory.check()
            key = queue.popleft()
            if key in self.deleted or self.counts[key] != 0:
                continue
            self.deleted.add(key)
            self.remaining_bytes -= self.inventory.sizes[key]
            for referenced in self.inventory.edges.get(key, ()):
                self.counts[referenced] -= 1
                if self.counts[referenced] == 0:
                    queue.append(referenced)

    def remove_session(self, identifier: str) -> None:
        """Release that logical session's edges; schedules rows but performs no I/O."""
        if self.owners is not None and identifier not in self.owners:
            return
        keys = self.inventory.roots.get(identifier, {})
        for key, count in keys.items():
            self.counts[key] -= count
        self._schedule(key for key in keys if self.counts[key] == 0)

    def summaries(self) -> tuple[BlobSummary, ...]:
        """Return content-free before/after counts and reclaimable logical bytes."""
        result = []
        for table in self.inventory.tables:
            self.inventory.check()
            keys = {key for key in self.inventory.sizes if key[0] == table}
            selected = keys & self.deleted
            result.append(BlobSummary(table, len(keys), sum(self.before[key] for key in keys), len(selected),
                                      sum(self.inventory.sizes[key] for key in selected), len(keys - selected)))
        if self.inventory.external is not None:
            rows, hashes = self.inventory.external
            result.append(BlobSummary("blob_v2", hashes, rows, 0, 0, hashes, True))
        return tuple(result)


def delete_scheduled(connection: sqlite3.Connection, selected: tuple[BlobKey, ...], check: Callable[[], None]) -> None:
    """Delete exactly the reviewed zero-reference database blob rows atomically.

    The caller holds the same immediate transaction that revalidated reference
    accounting and deleted session families. Counts must match or TransferError
    refuses before commit. No filesystem access or external catalog deletion.
    """
    connection.execute("CREATE TEMP TABLE _opencode_db_blob_selection(table_name TEXT,hash TEXT,PRIMARY KEY(table_name,hash))")
    for offset in range(0, len(selected), 1000):
        check()
        connection.executemany("INSERT INTO temp._opencode_db_blob_selection VALUES (?,?)", selected[offset:offset+1000])
    for table in ("instruction_blob", "blob"):
        expected = sum(name == table for name, _ in selected)
        if not expected:
            continue
        check()
        predicate = " AND NOT EXISTS (SELECT 1 FROM blob_ref WHERE blob_ref.hash=blob.hash)" if table == "blob" else ""
        deleted = connection.execute(f"DELETE FROM {_quote(table)} WHERE hash IN (SELECT hash FROM temp._opencode_db_blob_selection WHERE table_name=?)" + predicate, (table,)).rowcount
        if deleted != expected:
            raise TransferError("blob deletion no longer matches reviewed reference accounting")
    connection.execute("DROP TABLE temp._opencode_db_blob_selection")
