"""Versioned DDL for the SQLite domain store."""

SCHEMA_VERSION = 22
"""Pre-cutover stores require their original Anthill version."""

SCHEMA = """
    CREATE TABLE cases (
        case_id TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        owner TEXT,
        limits TEXT,
        FOREIGN KEY(case_id, owner) REFERENCES instances(case_id, handle)
    );
    CREATE TABLE material_names (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        ordinal INTEGER NOT NULL CHECK (ordinal > 0),
        material_ref TEXT NOT NULL,
        PRIMARY KEY (case_id, ordinal), UNIQUE (case_id, material_ref)
    );
    CREATE TABLE instances (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        handle TEXT NOT NULL,
        capability TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('RUNNING','WAITING','DONE')),
        deadline REAL NOT NULL,
        limits TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        PRIMARY KEY(case_id, handle)
    );
    CREATE TABLE messages (
        case_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        primitive TEXT NOT NULL CHECK(primitive IN ('REQUEST','REPORT','INFORM','HANDOFF')),
        sender TEXT NOT NULL,
        receiver TEXT NOT NULL,
        content TEXT NOT NULL CHECK(length(trim(content)) > 0),
        pins TEXT NOT NULL,
        request_id TEXT,
        PRIMARY KEY(case_id, message_id),
        FOREIGN KEY(case_id,sender) REFERENCES instances(case_id,handle),
        FOREIGN KEY(case_id,receiver) REFERENCES instances(case_id,handle),
        FOREIGN KEY(case_id,request_id) REFERENCES messages(case_id,message_id),
        CHECK((primitive = 'REPORT') = (request_id IS NOT NULL)),
        UNIQUE(case_id, request_id)
    );
    CREATE TABLE open_requests (
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        caller TEXT NOT NULL,
        callee TEXT NOT NULL,
        PRIMARY KEY(case_id, request_id),
        UNIQUE(case_id, callee),
        FOREIGN KEY(case_id,request_id) REFERENCES messages(case_id,message_id),
        FOREIGN KEY(case_id,caller) REFERENCES instances(case_id,handle),
        FOREIGN KEY(case_id,callee) REFERENCES instances(case_id,handle),
        CHECK(caller <> callee)
    );
    CREATE TABLE model_turns (
        case_id TEXT NOT NULL,
        turn TEXT NOT NULL,
        actor TEXT NOT NULL,
        reply TEXT,
        finished INTEGER NOT NULL DEFAULT 0 CHECK(finished IN (0,1)),
        PRIMARY KEY(case_id, turn),
        FOREIGN KEY(case_id,actor) REFERENCES instances(case_id,handle)
    );
    CREATE UNIQUE INDEX one_live_turn ON model_turns(case_id,actor) WHERE finished = 0;
    CREATE TABLE inbox (
        case_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        recipient TEXT NOT NULL,
        confirmed TEXT,
        PRIMARY KEY(case_id,sequence),
        FOREIGN KEY(case_id,sequence) REFERENCES diagnosis_events(case_id,sequence),
        FOREIGN KEY(case_id,recipient) REFERENCES instances(case_id,handle),
        FOREIGN KEY(case_id,confirmed) REFERENCES model_turns(case_id,turn)
    );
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
    CREATE UNIQUE INDEX one_execution ON diagnosis_events(
        case_id, json_extract(payload,'$.turn'), json_extract(payload,'$.ordinal')
    ) WHERE json_extract(payload,'$.kind') = 'action';
    CREATE UNIQUE INDEX one_request_outcome ON diagnosis_events(
        case_id, json_extract(payload,'$.request_id')
    ) WHERE json_extract(payload,'$.kind') = 'closed';
    CREATE UNIQUE INDEX one_case_outcome ON diagnosis_events(case_id)
        WHERE json_extract(payload,'$.kind') IN ('stopped','finished');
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
