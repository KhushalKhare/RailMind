-- 0005: operational API records (additive; new schema "ops").
-- Every disruption event is SIMULATED input. Approval decisions record a human decision only:
-- nothing is ever executed on a railway. LangGraph checkpoints live in schema "checkpoint"
-- (created by the API at startup through PostgresSaver.setup()).

CREATE SCHEMA IF NOT EXISTS ops;

-- One row per accepted event. event_id is the client's idempotency key; payload_sha256 is the
-- SHA-256 of the canonical JSON of the validated payload (same id + different payload = conflict).
CREATE TABLE ops.disruption_event (
    id              uuid        PRIMARY KEY,
    event_id        text        NOT NULL UNIQUE CHECK (event_id ~ '^[A-Za-z0-9._:-]{1,64}$'),
    source          text        NOT NULL CHECK (source IN ('simulator', 'operator')),
    data_class      text        NOT NULL DEFAULT 'simulated' CHECK (data_class = 'simulated'),
    payload         jsonb       NOT NULL,
    payload_sha256  char(64)    NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX disruption_event_created_idx ON ops.disruption_event (created_at DESC, id);

-- One agent run per event (resumed on the same row and LangGraph thread; attempt counts turns).
CREATE TABLE ops.agent_run (
    id              uuid        PRIMARY KEY,
    disruption_id   uuid        NOT NULL UNIQUE REFERENCES ops.disruption_event (id),
    thread_id       text        NOT NULL UNIQUE,
    status          text        NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    final_status    text        CHECK (final_status IN ('RECOMMENDED', 'ESCALATED_HUMAN_REVIEW',
                                'NEEDS_CLARIFICATION', 'UNKNOWN', 'ERROR', 'LIMIT_REACHED', 'INVALID_INPUT')),
    approval_state  text        NOT NULL DEFAULT 'not_applicable'
                    CHECK (approval_state IN ('not_applicable', 'pending', 'approved', 'rejected')),
    llm_mode        text        NOT NULL CHECK (llm_mode IN ('mock', 'groq')),
    input_text      text        NOT NULL,           -- text of the current turn (request, or resume answer)
    attempt         integer     NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    result          jsonb,
    metrics         jsonb,
    trace_id        text        CHECK (trace_id ~ '^[0-9a-f]{32}$'),
    error           jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'completed') = (final_status IS NOT NULL)),
    CHECK (approval_state = 'not_applicable' OR final_status IN ('RECOMMENDED', 'ESCALATED_HUMAN_REVIEW'))
);
CREATE INDEX agent_run_open_idx ON ops.agent_run (created_at) WHERE status IN ('queued', 'running');

-- Append-only audit history of human decisions (at most one per run: both decisions are final).
CREATE TABLE ops.approval_decision (
    id                     uuid        PRIMARY KEY,
    run_id                 uuid        NOT NULL UNIQUE REFERENCES ops.agent_run (id),
    decision               text        NOT NULL CHECK (decision IN ('approved', 'rejected')),
    operator               text        NOT NULL CHECK (operator ~ '^[A-Za-z0-9._ -]{1,64}$'),
    comment                text        CHECK (char_length(comment) <= 500),
    recommendation_sha256  char(64)    NOT NULL CHECK (recommendation_sha256 ~ '^[0-9a-f]{64}$'),
    decided_at             timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION ops.reject_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ops.approval_decision is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$$;

CREATE TRIGGER approval_decision_append_only
    BEFORE UPDATE OR DELETE ON ops.approval_decision
    FOR EACH ROW EXECUTE FUNCTION ops.reject_audit_change();

CREATE TRIGGER approval_decision_no_truncate
    BEFORE TRUNCATE ON ops.approval_decision
    FOR EACH STATEMENT EXECUTE FUNCTION ops.reject_audit_change();
