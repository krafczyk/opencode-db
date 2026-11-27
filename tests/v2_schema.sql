-- Synthetic fixture DDL transcribed from Core database/schema.gen.ts at
-- 795e88fba7b7bb51755873af52672a8281ceeca8 (upstream 4617210822bd).
-- Column order, types, defaults, PKs and FKs retained; indexes below are the
-- ownership/ordering indexes. Legacy tables are from migration 20260127222353.
CREATE TABLE project (
 id text PRIMARY KEY, worktree text NOT NULL, vcs text, name text,
 icon_url text, icon_url_override text, icon_color text,
 time_created integer NOT NULL, time_updated integer NOT NULL,
 time_initialized integer, time_active integer DEFAULT 0 NOT NULL,
 sandboxes text NOT NULL, commands text
);
CREATE TABLE project_directory (
 project_id text NOT NULL REFERENCES project(id) ON DELETE CASCADE,
 directory text NOT NULL, type text, strategy text, time_created integer NOT NULL,
 PRIMARY KEY(project_id, directory)
);
CREATE TABLE worktree (
 project_id text NOT NULL REFERENCES project(id) ON DELETE CASCADE,
 directory text NOT NULL, strategy text, time_created integer NOT NULL,
 PRIMARY KEY(project_id, directory)
);
CREATE TABLE workspace (
 id text PRIMARY KEY, provider text NOT NULL, binding text,
 created_at integer NOT NULL, last_used_at integer NOT NULL
);
CREATE TABLE session_v2 (
 id text PRIMARY KEY, project_id text NOT NULL REFERENCES project(id) ON DELETE CASCADE,
 workspace_id text, parent_id text, fork_session_id text, fork_boundary text,
 slug text NOT NULL, directory text NOT NULL, path text, title text, version text NOT NULL,
 share_url text, summary_additions integer, summary_deletions integer,
 summary_files integer, summary_diffs text, metadata text, cost real DEFAULT 0 NOT NULL,
 tokens_input integer DEFAULT 0 NOT NULL, tokens_output integer DEFAULT 0 NOT NULL,
 tokens_reasoning integer DEFAULT 0 NOT NULL, tokens_cache_read integer DEFAULT 0 NOT NULL,
 tokens_cache_write integer DEFAULT 0 NOT NULL, revert text, permission text,
 agent text, model text, time_created integer NOT NULL, time_updated integer NOT NULL,
 time_idle integer, time_viewed integer, idle_outcome text, time_compacting integer,
 time_archived integer, time_suspended integer, resume_attempts integer DEFAULT 0 NOT NULL
);
CREATE TABLE session_message (
 id text PRIMARY KEY, session_id text NOT NULL REFERENCES session_v2(id) ON DELETE CASCADE,
 type text NOT NULL, seq integer NOT NULL, time_created integer NOT NULL,
 time_updated integer NOT NULL, data text NOT NULL
);
CREATE UNIQUE INDEX session_message_session_seq_idx ON session_message(session_id, seq);
CREATE TABLE session_pending (
 id text PRIMARY KEY, session_id text NOT NULL REFERENCES session_v2(id) ON DELETE CASCADE,
 type text NOT NULL, data text NOT NULL, delivery text,
 admitted_seq integer NOT NULL, time_created integer NOT NULL
);
CREATE TABLE session_inbox (
 id text PRIMARY KEY, session_id text NOT NULL REFERENCES session_v2(id) ON DELETE CASCADE,
 type text NOT NULL, payload text NOT NULL, delivery text NOT NULL,
 enqueued_seq integer NOT NULL, time_created integer NOT NULL
);
CREATE UNIQUE INDEX session_inbox_session_enqueued_seq_idx ON session_inbox(session_id, enqueued_seq);
CREATE TABLE instruction_blob (hash text PRIMARY KEY, value text);
CREATE TABLE instruction_entry (
 session_id text NOT NULL REFERENCES session_v2(id) ON DELETE CASCADE,
 key text NOT NULL, value text, removed integer DEFAULT false NOT NULL,
 time_created integer NOT NULL, time_updated integer NOT NULL, PRIMARY KEY(session_id, key)
);
CREATE TABLE instruction_state (
 session_id text PRIMARY KEY REFERENCES session_v2(id) ON DELETE CASCADE,
 epoch_start integer NOT NULL, through_seq integer NOT NULL,
 initial_values text NOT NULL, current_values text NOT NULL
);
CREATE TABLE event_sequence (aggregate_id text PRIMARY KEY, seq integer NOT NULL, owner_id text);
CREATE TABLE event (
 id text PRIMARY KEY, aggregate_id text NOT NULL REFERENCES event_sequence(aggregate_id) ON DELETE CASCADE,
 seq integer NOT NULL, created integer DEFAULT 0 NOT NULL, type text NOT NULL, data text NOT NULL
);
CREATE UNIQUE INDEX event_aggregate_seq_idx ON event(aggregate_id, seq);
CREATE TABLE kv (key text PRIMARY KEY, value text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL);
CREATE TABLE migration (id TEXT PRIMARY KEY, time_completed INTEGER NOT NULL);
CREATE TABLE credential (
 id text PRIMARY KEY, integration_id text, label text NOT NULL, value text NOT NULL,
 connector_id text, method_id text, active integer, time_created integer NOT NULL, time_updated integer NOT NULL
);
CREATE TABLE session (
 id text PRIMARY KEY, project_id text NOT NULL REFERENCES project(id) ON DELETE CASCADE,
 parent_id text, slug text NOT NULL, directory text NOT NULL, title text NOT NULL,
 version text NOT NULL, share_url text, summary_additions integer,
 summary_deletions integer, summary_files integer, summary_diffs text, revert text,
 permission text, time_created integer NOT NULL, time_updated integer NOT NULL,
 time_compacting integer, time_archived integer
);
CREATE TABLE message (
 id text PRIMARY KEY, session_id text NOT NULL REFERENCES session(id) ON DELETE CASCADE,
 time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL
);
CREATE TABLE part (
 id text PRIMARY KEY, message_id text NOT NULL REFERENCES message(id) ON DELETE CASCADE,
 session_id text NOT NULL, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL
);
CREATE TABLE todo (
 session_id text NOT NULL REFERENCES session(id) ON DELETE CASCADE,
 content text NOT NULL, status text NOT NULL, priority text NOT NULL, position integer NOT NULL,
 time_created integer NOT NULL, time_updated integer NOT NULL, PRIMARY KEY(session_id, position)
);
CREATE TABLE session_share (
 session_id text PRIMARY KEY REFERENCES session(id) ON DELETE CASCADE,
 id text NOT NULL, secret text NOT NULL, url text NOT NULL,
 time_created integer NOT NULL, time_updated integer NOT NULL
);
-- Additions retained on legacy session by the pinned migration chain.
ALTER TABLE session ADD workspace_id text;
ALTER TABLE session ADD path text;
ALTER TABLE session ADD agent text;
ALTER TABLE session ADD model text;
ALTER TABLE session ADD cost real DEFAULT 0 NOT NULL;
ALTER TABLE session ADD tokens_input integer DEFAULT 0 NOT NULL;
ALTER TABLE session ADD tokens_output integer DEFAULT 0 NOT NULL;
ALTER TABLE session ADD tokens_reasoning integer DEFAULT 0 NOT NULL;
ALTER TABLE session ADD tokens_cache_read integer DEFAULT 0 NOT NULL;
ALTER TABLE session ADD tokens_cache_write integer DEFAULT 0 NOT NULL;
ALTER TABLE session ADD metadata text;
