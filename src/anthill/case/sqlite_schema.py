"""Versioned DDL for the SQLite domain store."""

MIGRATIONS = (
    """
    CREATE TABLE cases (
        case_id TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL
    );
    CREATE TABLE scopes (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, revision)
    );
    CREATE TABLE case_contexts (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES cases(case_id),
        revision INTEGER NOT NULL CHECK (revision >= 0)
    );
    CREATE TABLE context_needs (
        case_id TEXT NOT NULL REFERENCES case_contexts(case_id),
        need_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, need_id)
    );
    CREATE TABLE observations (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, observation_id)
    );
    CREATE TABLE evidence (
        case_id TEXT NOT NULL,
        evidence_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, evidence_id),
        FOREIGN KEY (case_id, observation_id) REFERENCES observations(case_id, observation_id)
    );
    CREATE TABLE evidence_invalidations (
        case_id TEXT NOT NULL,
        evidence_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        FOREIGN KEY (case_id, evidence_id) REFERENCES evidence(case_id, evidence_id)
    );
    CREATE INDEX invalidations_by_evidence ON evidence_invalidations(case_id, evidence_id);
    CREATE TABLE findings (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        finding_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, finding_id)
    );
    CREATE TABLE network_views (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES cases(case_id),
        revision INTEGER NOT NULL CHECK (revision >= 0)
    );
    CREATE TABLE network_relations (
        case_id TEXT NOT NULL REFERENCES network_views(case_id),
        relation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, relation_id)
    );
    CREATE TABLE budget_ledgers (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        stage TEXT NOT NULL CHECK (stage <> ''),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, stage)
    );
    CREATE TABLE discovery_executions (
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, request_id),
        UNIQUE (case_id, observation_id),
        FOREIGN KEY (case_id, observation_id) REFERENCES observations(case_id, observation_id)
    );
    CREATE TABLE discovery_rounds (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        round_number INTEGER NOT NULL CHECK (round_number > 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, round_number)
    );
    """,
    """
    CREATE TABLE case_inventories (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        source_ref TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, source_ref)
    );
    CREATE TABLE discovery_progress_events (
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, request_id),
        FOREIGN KEY (case_id, request_id) REFERENCES discovery_executions(case_id, request_id)
    );
    """,
    """
    CREATE TABLE discovery_actions (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        action_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, action_id)
    );
    CREATE TABLE discovery_attempts (
        case_id TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'RESERVED', 'RUNNING', 'COMMITTED', 'RELEASED', 'UNCERTAIN'
        )),
        lease_token TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, attempt_id),
        FOREIGN KEY (case_id, action_id) REFERENCES discovery_actions(case_id, action_id)
    );
    CREATE UNIQUE INDEX discovery_one_in_flight ON discovery_attempts (case_id)
        WHERE status IN ('RESERVED', 'RUNNING');
    CREATE TABLE discovery_bindings (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES cases(case_id),
        payload TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE discovery_event_receipts (
        case_id TEXT NOT NULL,
        consumer_id TEXT NOT NULL CHECK (length(trim(consumer_id)) > 0),
        request_id TEXT NOT NULL,
        consumed_at TEXT NOT NULL,
        PRIMARY KEY (case_id, consumer_id, request_id),
        FOREIGN KEY (case_id, request_id)
            REFERENCES discovery_progress_events(case_id, request_id)
    );
    """,
    """
    CREATE TABLE diagnosis_events (
        case_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, sequence)
    );
    """,
    """
    CREATE TABLE evidence_spans (
        case_id TEXT NOT NULL,
        span_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, span_id),
        FOREIGN KEY (case_id, observation_id) REFERENCES observations(case_id, observation_id)
    );
    CREATE INDEX evidence_spans_source ON evidence_spans (case_id, observation_id);
    """,
    """
    CREATE TABLE repair_runs (
        run_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        sequence INTEGER NOT NULL DEFAULT 0,
        candidate_revision INTEGER NOT NULL DEFAULT 0,
        finished INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL
    );
    CREATE TABLE repair_events (
        run_id TEXT NOT NULL REFERENCES repair_runs(run_id),
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (run_id, sequence)
    );
    """,
    """
    CREATE TABLE topology_discoveries (
        case_id TEXT NOT NULL REFERENCES network_views(case_id),
        record_ref TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, record_ref)
    );
    """,
)

SCHEMA_VERSION = len(MIGRATIONS)
