"""Versioned DDL for the SQLite domain store."""

SCHEMA_VERSION = 18
"""Current Case topology and formal communication. Previous Case schemas require their original Anthill version."""

SCHEMA = """
    CREATE TABLE cases (
        case_id TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL
    );
    CREATE TABLE material_names (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        ordinal INTEGER NOT NULL CHECK (ordinal > 0),
        material_ref TEXT NOT NULL,
        PRIMARY KEY (case_id, ordinal), UNIQUE (case_id, material_ref)
    );
    CREATE TABLE communication_envelopes (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        message_id TEXT NOT NULL,
        primitive TEXT NOT NULL CHECK (primitive IN ('REQUEST', 'REPORT', 'HANDOFF')),
        sender_role TEXT NOT NULL,
        sender_ref TEXT NOT NULL,
        receiver_role TEXT NOT NULL,
        receiver_ref TEXT NOT NULL,
        invocation TEXT NOT NULL,
        call_id TEXT NOT NULL,
        correlation_ref TEXT,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, message_id),
        UNIQUE (case_id, sender_role, sender_ref, invocation, call_id, primitive)
    );
    CREATE INDEX communication_by_recipient
        ON communication_envelopes(case_id, receiver_role, receiver_ref, correlation_ref, primitive);
    CREATE UNIQUE INDEX single_handoff_per_execution
        ON communication_envelopes(case_id, sender_ref) WHERE primitive = 'HANDOFF';
    CREATE UNIQUE INDEX single_report_per_request
        ON communication_envelopes(case_id, correlation_ref) WHERE primitive = 'REPORT';
    CREATE TABLE scopes (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, revision)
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
    CREATE TABLE budget_ledgers (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        stage TEXT NOT NULL CHECK (stage <> ''),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, stage)
    );
    CREATE TABLE case_inventories (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        source_ref TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, source_ref)
    );
    CREATE TABLE diagnosis_events (
        case_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, sequence)
    );
    CREATE TABLE evidence_spans (
        case_id TEXT NOT NULL,
        span_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, span_id),
        FOREIGN KEY (case_id, observation_id) REFERENCES observations(case_id, observation_id)
    );
    CREATE INDEX evidence_spans_source ON evidence_spans (case_id, observation_id);
    CREATE TABLE topology_nodes (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        node_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, node_id)
    );
    CREATE TABLE topology_edges (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        edge_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        target_id TEXT,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, edge_id),
        FOREIGN KEY (case_id, source_id) REFERENCES topology_nodes(case_id, node_id),
        FOREIGN KEY (case_id, target_id) REFERENCES topology_nodes(case_id, node_id),
        CHECK ((target_id IS NOT NULL AND source_id <> target_id)
            OR (target_id IS NULL AND json_type(payload, '$.target') IS 'object'))
    );
"""
