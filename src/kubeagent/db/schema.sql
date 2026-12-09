-- KubeAgent schema v1. PostgreSQL is the single source of truth for actors, tasks,
-- allocation queue, worker slots, recovery points and durable events.
-- Invariants are enforced with constraints, not just application code.

CREATE TABLE IF NOT EXISTS schema_version (
    version     integer PRIMARY KEY,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS users (
    user_id       text PRIMARY KEY,
    display_name  text NOT NULL,
    credential_hash text NOT NULL,  -- scrypt hash of the demo password
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS actors (
    actor_id                  text PRIMARY KEY,
    user_id                   text NOT NULL UNIQUE REFERENCES users(user_id),
    thread_id                 text NOT NULL UNIQUE,
    status                    text NOT NULL DEFAULT 'CREATED' CHECK (status IN (
                                  'CREATED', 'QUEUED', 'RESTORING', 'RUNNING', 'IDLE',
                                  'CHECKPOINTING', 'SUSPENDED', 'RECOVERING', 'FAILED')),
    lease_epoch               bigint NOT NULL DEFAULT 0,
    assignment_id             text,
    pod_name                  text,
    pod_uid                   text,
    node_name                 text,
    idle_since                timestamptz,
    last_health_check         timestamptz,
    current_recovery_point_id bigint,
    recovery_attempts         integer NOT NULL DEFAULT 0,
    image_version             text,
    status_reason             text,
    created_at                timestamptz NOT NULL DEFAULT now(),
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'IDLE') = (idle_since IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id       text PRIMARY KEY,
    actor_id      text NOT NULL REFERENCES actors(actor_id),
    prompt        text NOT NULL,
    status        text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
                      'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED')),
    attempt       integer NOT NULL DEFAULT 0,
    result        jsonb,
    error         text,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at    timestamptz,
    completed_at  timestamptz
);
-- One Actor processes exactly one task at a time.
CREATE UNIQUE INDEX IF NOT EXISTS tasks_one_active_per_actor
    ON tasks (actor_id) WHERE status IN ('PENDING', 'RUNNING');
-- 'files': a workspace edit/upload from the UI, run by the Actor like any task so it is
-- fenced and committed as a recovery point. payload holds the files until it finishes.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'agent';
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS payload jsonb;

CREATE TABLE IF NOT EXISTS worker_slots (
    slot_id        integer PRIMARY KEY CHECK (slot_id BETWEEN 1 AND 3),
    state          text NOT NULL DEFAULT 'FREE',
    actor_id       text UNIQUE REFERENCES actors(actor_id),
    assignment_id  text UNIQUE,
    lease_epoch    bigint,
    pod_name       text,
    pod_uid        text,
    node_name      text,
    probe_state    text,
    note           text,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (state <> 'FREE' OR (actor_id IS NULL AND pod_name IS NULL AND assignment_id IS NULL)),
    CHECK (state NOT IN ('RESERVED', 'ASSIGNED') OR actor_id IS NOT NULL)
);

-- Replace the original inline CHECK on existing installations as well as fresh ones.
-- The slot table has at most three rows; migrate() serializes this transaction.
ALTER TABLE worker_slots DROP CONSTRAINT IF EXISTS worker_slots_state_check;
ALTER TABLE worker_slots ADD CONSTRAINT worker_slots_state_check CHECK (
    state IN ('FREE', 'WARMING', 'STANDBY', 'RESERVED', 'ASSIGNED', 'RELEASING', 'QUARANTINED')
    AND (state NOT IN ('WARMING', 'STANDBY') OR
         (actor_id IS NULL AND assignment_id IS NULL AND lease_epoch IS NULL AND pod_name IS NOT NULL))
    AND (state <> 'STANDBY' OR (pod_uid IS NOT NULL AND node_name IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS allocation_queue (
    queue_id     bigserial PRIMARY KEY,
    actor_id     text NOT NULL REFERENCES actors(actor_id),
    task_id      text REFERENCES tasks(task_id),
    reason       text NOT NULL CHECK (reason IN ('FIRST_RUN', 'RESUME', 'RECOVERY')),
    status       text NOT NULL DEFAULT 'WAITING' CHECK (status IN (
                     'WAITING', 'ALLOCATING', 'DONE', 'CANCELLED', 'FAILED')),
    attempt      integer NOT NULL DEFAULT 0,
    enqueued_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
-- One active allocation per Actor; FIFO by (enqueued_at, queue_id).
CREATE UNIQUE INDEX IF NOT EXISTS allocation_one_active_per_actor
    ON allocation_queue (actor_id) WHERE status IN ('WAITING', 'ALLOCATING');
CREATE INDEX IF NOT EXISTS allocation_fifo
    ON allocation_queue (enqueued_at, queue_id) WHERE status = 'WAITING';

CREATE TABLE IF NOT EXISTS recovery_points (
    rp_id                    bigserial PRIMARY KEY,
    actor_id                 text NOT NULL REFERENCES actors(actor_id),
    task_id                  text REFERENCES tasks(task_id),
    phase                    text NOT NULL CHECK (phase IN ('tool_done', 'task_done')),
    -- Plan A (PROJECT_SPEC 8.3): exact LangGraph PostgresSaver checkpoint identity.
    state_backend            text NOT NULL DEFAULT 'langgraph-postgres',
    graph_thread_id          text NOT NULL,
    graph_checkpoint_ns      text NOT NULL DEFAULT '',
    graph_checkpoint_id      text NOT NULL,
    workflow_state           jsonb NOT NULL DEFAULT '{}'::jsonb,  -- metadata only
    workflow_schema_version  integer NOT NULL,
    step_id                  integer NOT NULL,
    workspace_key            text NOT NULL,
    workspace_sha256         text NOT NULL,
    workspace_bytes          bigint NOT NULL,
    workspace_files          integer NOT NULL,
    image_version            text NOT NULL,
    epoch                    bigint NOT NULL,
    invalid_reason           text,
    committed_at             timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS recovery_points_actor ON recovery_points (actor_id, rp_id);

CREATE TABLE IF NOT EXISTS events (
    event_id    bigserial PRIMARY KEY,
    actor_id    text REFERENCES actors(actor_id),
    task_id     text,
    event_type  text NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb,
    epoch       bigint,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS events_actor_cursor ON events (actor_id, event_id);
CREATE INDEX IF NOT EXISTS events_task_cursor ON events (task_id, event_id);

-- Demo sessions (P6a): only the SHA-256 of the bearer token is stored.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  text PRIMARY KEY,
    user_id     text NOT NULL REFERENCES users(user_id),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

CREATE TABLE IF NOT EXISTS brain_jobs (
    job_id           bigserial PRIMARY KEY,
    actor_id         text NOT NULL REFERENCES actors(actor_id),
    task_id          text REFERENCES tasks(task_id),
    epoch            bigint NOT NULL,
    kind             text NOT NULL CHECK (kind IN ('restore', 'run_task', 'checkpoint')),
    status           text NOT NULL DEFAULT 'READY' CHECK (status IN ('READY', 'CLAIMED', 'DONE')),
    outcome          text CHECK (outcome IN ('ok','failed','sandbox_lost','stale','error','lease_expired')),
    payload          jsonb NOT NULL DEFAULT '{}',
    result           jsonb,
    error            text,
    claimed_by       text,
    claimed_at       timestamptz,
    lease_expires_at timestamptz,
    finished_at      timestamptz,
    processed_at     timestamptz,
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((status = 'DONE') = (outcome IS NOT NULL)),
    CHECK (processed_at IS NULL OR status = 'DONE')
);
CREATE UNIQUE INDEX IF NOT EXISTS brain_jobs_one_active_per_actor
    ON brain_jobs (actor_id) WHERE processed_at IS NULL;
CREATE INDEX IF NOT EXISTS brain_jobs_ready ON brain_jobs (job_id) WHERE status = 'READY';
