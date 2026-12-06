"""Versioned DDL for the SQLite domain store."""

SCHEMA_VERSION = 10
"""Current Case topology. Previous Case schemas require their original Anthill version."""

SCHEMA = """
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
        revision INTEGER NOT NULL CHECK (revision >= 0),
        leads_json TEXT NOT NULL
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
        target_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, edge_id),
        FOREIGN KEY (case_id, source_id) REFERENCES topology_nodes(case_id, node_id),
        FOREIGN KEY (case_id, target_id) REFERENCES topology_nodes(case_id, node_id),
        CHECK (source_id <> target_id)
    );
"""
