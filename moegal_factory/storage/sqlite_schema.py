"""Windows 本机库的建表语句。conversation_* 表由 SDK 的 SqliteConversationStore 建立。"""

SCHEMA_VERSION = 1

OWNERSHIP = """
CREATE TABLE IF NOT EXISTS moegal_runtime (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), mode TEXT NOT NULL CHECK (mode = 'local')
);
INSERT INTO moegal_runtime VALUES (1, 'local') ON CONFLICT DO NOTHING;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, username TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_avatars (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, version TEXT NOT NULL, png BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS user_model_preferences (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, hidden_model_ids MOEGAL_ARRAY_TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_model_efforts (
    user_id TEXT REFERENCES users(id) ON DELETE CASCADE, model_id TEXT NOT NULL, effort TEXT NOT NULL,
    PRIMARY KEY(user_id,model_id)
);
CREATE TABLE IF NOT EXISTS login_sessions (
    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS login_expiry ON login_sessions(expires);

CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), name TEXT NOT NULL,
    created_at MOEGAL_TIME_TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('creating','active','removing')),
    execution_environment TEXT NOT NULL DEFAULT 'windows' CHECK (execution_environment = 'windows')
);
CREATE INDEX IF NOT EXISTS workspaces_owner ON workspaces(owner_id,created_at);
CREATE TABLE IF NOT EXISTS moegal_deleted_workspaces (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS moegal_deleted_sessions (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS moegal_uploads (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), name TEXT NOT NULL,
    size INTEGER NOT NULL, digest TEXT, state TEXT NOT NULL, kind TEXT, scope TEXT,
    request_key TEXT, original_name TEXT NOT NULL, intent TEXT NOT NULL,
    created MOEGAL_TIME_TEXT NOT NULL DEFAULT (now()), image_info TEXT,
    execution_environment TEXT NOT NULL DEFAULT 'windows' CHECK (execution_environment = 'windows'),
    UNIQUE(owner,request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS moegal_upload_name
    ON moegal_uploads(owner,kind,scope,lower(name));
CREATE TABLE IF NOT EXISTS moegal_session_upload_dirs (
    owner TEXT NOT NULL, session_id TEXT NOT NULL, execution_environment TEXT NOT NULL CHECK (execution_environment='windows'),
    PRIMARY KEY(owner,session_id,execution_environment)
);
CREATE TABLE IF NOT EXISTS moegal_upload_cleanup (
    owner TEXT NOT NULL, session_id TEXT NOT NULL, execution_environment TEXT NOT NULL CHECK (execution_environment='windows'),
    PRIMARY KEY(owner,session_id,execution_environment)
);

CREATE TABLE IF NOT EXISTS moegal_chat_stops (
    session_id TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL, confirmed_at MOEGAL_TIME_TEXT NOT NULL,
    outcome TEXT NOT NULL, interrupted_reply MOEGAL_BOOL NOT NULL, cleared MOEGAL_BOOL NOT NULL,
    jobs MOEGAL_ARRAY_TEXT NOT NULL, shells MOEGAL_ARRAY_TEXT NOT NULL, aliases MOEGAL_ARRAY_TEXT NOT NULL DEFAULT '[]',
    delivered MOEGAL_BOOL NOT NULL DEFAULT false, PRIMARY KEY(session_id,id)
);
CREATE INDEX IF NOT EXISTS moegal_stops_pending ON moegal_chat_stops(session_id) WHERE outcome='stopping';

CREATE TABLE IF NOT EXISTS moegal_jobs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
    project TEXT, model TEXT NOT NULL, prompt TEXT NOT NULL, command TEXT NOT NULL, description TEXT NOT NULL,
    created MOEGAL_TIME_TEXT NOT NULL DEFAULT (now()), state TEXT NOT NULL DEFAULT 'submitting',
    snapshot TEXT NOT NULL DEFAULT '{}', delivered INTEGER NOT NULL DEFAULT 0, wake_failed INTEGER NOT NULL DEFAULT 0,
    cancel_requested MOEGAL_BOOL NOT NULL DEFAULT false, discarded MOEGAL_BOOL NOT NULL DEFAULT false,
    confirm_later MOEGAL_BOOL NOT NULL DEFAULT false, backend TEXT NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}', execution_environment TEXT NOT NULL CHECK (execution_environment = 'windows'),
    notice TEXT, list_hidden MOEGAL_BOOL NOT NULL DEFAULT false, suppress_wake MOEGAL_BOOL NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS moegal_jobs_session ON moegal_jobs(owner,session_id,created);
CREATE INDEX IF NOT EXISTS moegal_jobs_pending ON moegal_jobs(created) WHERE delivered < 2;
CREATE INDEX IF NOT EXISTS moegal_jobs_poll ON moegal_jobs(created)
    WHERE state IN ('submitting','queued','starting','running') OR cancel_requested;

CREATE TABLE IF NOT EXISTS moegal_context_checkpoints (
    session_id TEXT PRIMARY KEY REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    head_id TEXT NOT NULL, messages TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS moegal_run_checkpoints (
    session_id TEXT REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    turn_id TEXT, attempt INTEGER, settled TEXT, frontier TEXT, effects TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(session_id,turn_id,attempt)
);
CREATE TABLE IF NOT EXISTS moegal_image_snapshots (
    session_id TEXT NOT NULL, owner TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
    path TEXT NOT NULL, media_type TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
    data BLOB NOT NULL, created MOEGAL_TIME_TEXT NOT NULL DEFAULT (now()),
    PRIMARY KEY(session_id,id), UNIQUE(session_id,digest)
);
CREATE INDEX IF NOT EXISTS moegal_queued_sessions ON conversation_records(conversation_id)
    WHERE json_type(metadata,'$.moegal_queue') IS NOT NULL OR json_type(metadata,'$.moegal_compact_pending') IS NOT NULL;

CREATE TABLE IF NOT EXISTS moegal_trace_events (
    session_id TEXT REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    id TEXT, revision INTEGER NOT NULL DEFAULT 0, header TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(session_id,id)
);
CREATE INDEX IF NOT EXISTS moegal_trace_updates ON moegal_trace_events(session_id,revision);
CREATE TABLE IF NOT EXISTS moegal_trace_commits (
    session_id TEXT REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    id TEXT, PRIMARY KEY(session_id,id)
);
CREATE TABLE IF NOT EXISTS moegal_trace_blobs (
    session_id TEXT REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    digest TEXT, content TEXT NOT NULL, PRIMARY KEY(session_id,digest)
);
CREATE TABLE IF NOT EXISTS moegal_trace_chunks (
    session_id TEXT, id TEXT, seq INTEGER PRIMARY KEY AUTOINCREMENT, delivery TEXT NOT NULL UNIQUE, content TEXT NOT NULL,
    FOREIGN KEY(session_id,id) REFERENCES moegal_trace_events(session_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS moegal_trace_event_chunks ON moegal_trace_chunks(session_id,id,seq);
CREATE TABLE IF NOT EXISTS moegal_trace_images (
    session_id TEXT REFERENCES conversation_records(conversation_id) ON DELETE CASCADE,
    digest TEXT NOT NULL, origins MOEGAL_ARRAY_TEXT NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(session_id,digest)
);
CREATE TABLE IF NOT EXISTS moegal_trace_clock (singleton INTEGER PRIMARY KEY CHECK(singleton=1), value INTEGER NOT NULL);
INSERT INTO moegal_trace_clock VALUES(1,0) ON CONFLICT DO NOTHING;
"""


def trace_triggers() -> str:
    """为事件分配可续传的游标，原件或快照删除时在同一事务内撤销对应的图片引用。"""
    statements = []
    # 仅更新 revision 不会再次触发游标分配。事件更新和图片撤销都要推进 SSE 游标。
    for name, action in (("insert", "INSERT"), ("update", "UPDATE OF header,body")):
        statements.append(f"""
            CREATE TRIGGER IF NOT EXISTS moegal_trace_{name} AFTER {action} ON moegal_trace_events
            BEGIN
                UPDATE moegal_trace_clock SET value=value+1;
                UPDATE moegal_trace_events SET revision=(SELECT value FROM moegal_trace_clock)
                    WHERE session_id=NEW.session_id AND id=NEW.id;
            END;
        """)
    for name, action, condition in (
        ("upload_removal", "UPDATE OF state ON moegal_uploads", "NEW.state='deleting' AND OLD.state<>NEW.state"),
        ("upload_delete", "DELETE ON moegal_uploads", "true"),
        ("snapshot_delete", "DELETE ON moegal_image_snapshots", "true"),
    ):
        scope = "session_id=OLD.session_id AND" if name == "snapshot_delete" else ""
        matches = f"{scope} OLD.id IN (SELECT value FROM json_each(origins))"
        statements.append(f"""
            CREATE TRIGGER IF NOT EXISTS moegal_trace_{name} AFTER {action}
            WHEN {condition} AND EXISTS (SELECT 1 FROM moegal_trace_images WHERE {matches})
            BEGIN
                UPDATE moegal_trace_images
                   SET origins=(SELECT json_group_array(value) FROM json_each(origins) WHERE value<>OLD.id)
                   WHERE {matches};
                DELETE FROM moegal_trace_images WHERE {scope} origins='[]';
                UPDATE moegal_trace_events SET header=json_set(header,'$.media_revision',revision+1)
                    WHERE {scope} OLD.id IN (SELECT value FROM json_each(header,'$.image_source_ids'));
            END;
        """)
    return "".join(statements)
