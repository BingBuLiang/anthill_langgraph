"""Versioned DDL for the SQLite domain store."""

SCHEMA_VERSION = 37
"""Pre-cutover stores require their original Anthill version."""

SCHEMA = """
    CREATE TABLE cases (
        case_id TEXT PRIMARY KEY NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL,
        owner TEXT,
        limits TEXT,
        FOREIGN KEY(case_id, owner) REFERENCES instances(case_id, agent_id)
    );
    CREATE TABLE diagnostic_tasks (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        task_id TEXT NOT NULL CHECK(length(trim(task_id))>0),
        scope TEXT NOT NULL,
        ledger_high_water INTEGER NOT NULL DEFAULT 0 CHECK(ledger_high_water >= 0),
        PRIMARY KEY(case_id, task_id)
    );
    CREATE TABLE diagnostic_ledger_identity (
        case_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(typeof(seq)='integer' AND seq>0),
        scope TEXT NOT NULL,
        device TEXT CHECK(device IS NULL OR length(trim(device, ' '||char(9,10,11,12,13)))>0),
        feature TEXT CHECK(feature IS NULL OR length(trim(feature, ' '||char(9,10,11,12,13)))>0),
        CHECK((scope='TASK' AND device IS NULL AND feature IS NOT NULL)
           OR (scope='DEVICE' AND device IS NOT NULL)),
        PRIMARY KEY(case_id, task_id, seq),
        FOREIGN KEY(case_id, task_id) REFERENCES diagnostic_tasks(case_id, task_id)
    );
    CREATE UNIQUE INDEX ledger_task ON diagnostic_ledger_identity(case_id, task_id, feature)
        WHERE scope='TASK';
    CREATE UNIQUE INDEX ledger_device ON diagnostic_ledger_identity(case_id, task_id, device)
        WHERE scope='DEVICE' AND feature IS NULL;
    CREATE UNIQUE INDEX ledger_feature ON diagnostic_ledger_identity
        (case_id, task_id, device, feature)
        WHERE scope='DEVICE' AND feature IS NOT NULL;
    CREATE TABLE diagnostic_ledger (
        case_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN
            ('PENDING','INVESTIGATING','INVESTIGATED','UNRESOLVED','IRRELEVANT')),
        refs TEXT NOT NULL DEFAULT '[]',
        note TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(case_id, task_id, seq),
        FOREIGN KEY(case_id, task_id, seq)
            REFERENCES diagnostic_ledger_identity(case_id, task_id, seq)
    );
    CREATE TABLE instances (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        agent_id TEXT NOT NULL,
        capability TEXT NOT NULL,
        task_id TEXT,
        hypothesis_id TEXT CHECK(hypothesis_id IS NULL OR
            (capability='diagnosis.verifier' AND task_id IS NOT NULL
             AND length(hypothesis_id)>0 AND instr(hypothesis_id,'@')=0)),
        status TEXT NOT NULL CHECK(status IN ('RUNNING','SUSPENDED','DONE')),
        ready INTEGER,
        fingerprint TEXT NOT NULL,
        PRIMARY KEY(case_id, agent_id),
        FOREIGN KEY(case_id, task_id) REFERENCES diagnostic_tasks(case_id, task_id),
        CHECK(capability != 'diagnosis.verifier' OR hypothesis_id IS NOT NULL),
        CHECK(capability != 'diagnosis.scoping' OR task_id IS NULL),
        CHECK(capability NOT IN ('diagnosis.general','diagnosis.verifier') OR task_id IS NOT NULL),
        CHECK((status = 'RUNNING') = (ready IS NOT NULL))
    );
    CREATE UNIQUE INDEX verifier_binding ON instances(case_id, task_id, hypothesis_id)
        WHERE capability='diagnosis.verifier' AND hypothesis_id IS NOT NULL AND status <> 'DONE';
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
        FOREIGN KEY(case_id,sender) REFERENCES instances(case_id,agent_id),
        FOREIGN KEY(case_id,receiver) REFERENCES instances(case_id,agent_id),
        FOREIGN KEY(case_id,request_id) REFERENCES messages(case_id,message_id),
        CHECK((primitive = 'REPORT') = (request_id IS NOT NULL)),
        UNIQUE(case_id, request_id)
    );
    CREATE TABLE open_requests (
        position INTEGER PRIMARY KEY,
        case_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        caller TEXT NOT NULL,
        callee TEXT NOT NULL,
        UNIQUE(case_id, request_id),
        FOREIGN KEY(case_id,request_id) REFERENCES messages(case_id,message_id),
        FOREIGN KEY(case_id,caller) REFERENCES instances(case_id,agent_id),
        FOREIGN KEY(case_id,callee) REFERENCES instances(case_id,agent_id),
        CHECK(caller <> callee)
    );
    CREATE TABLE model_turns (
        case_id TEXT NOT NULL,
        turn TEXT NOT NULL,
        actor TEXT NOT NULL,
        reply TEXT,
        finished INTEGER NOT NULL DEFAULT 0 CHECK(finished IN (0,1)),
        PRIMARY KEY(case_id, turn),
        FOREIGN KEY(case_id,actor) REFERENCES instances(case_id,agent_id)
    );
    CREATE UNIQUE INDEX one_live_turn ON model_turns(case_id, actor) WHERE finished = 0;
    CREATE TABLE inbox (
        case_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        recipient TEXT NOT NULL,
        confirmed TEXT,
        PRIMARY KEY(case_id,sequence),
        FOREIGN KEY(case_id,sequence) REFERENCES diagnosis_events(case_id,sequence),
        FOREIGN KEY(case_id,recipient) REFERENCES instances(case_id,agent_id),
        FOREIGN KEY(case_id,confirmed) REFERENCES model_turns(case_id,turn)
    );
    CREATE TABLE observations (
        case_id TEXT NOT NULL REFERENCES cases(case_id),
        observation_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (case_id, observation_id)
    );
    CREATE UNIQUE INDEX observation_source ON observations(
        case_id, json_extract(payload, '$.acquisition_id')
    );
    CREATE TABLE budget_ledgers (
        case_id TEXT PRIMARY KEY NOT NULL REFERENCES cases(case_id),
        revision INTEGER NOT NULL CHECK (revision >= 0),
        payload TEXT NOT NULL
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
    CREATE INDEX task_cognition ON diagnosis_events(case_id, json_extract(payload,'$.task_id'), sequence)
        WHERE json_extract(payload,'$.kind') IN ('cognition_committed','relation_retracted');
    CREATE UNIQUE INDEX saved_result ON diagnosis_events(case_id, json_extract(payload,'$.ref'))
        WHERE json_extract(payload,'$.kind')='result_proposed';
    CREATE UNIQUE INDEX saved_content ON diagnosis_events(
        case_id, json_extract(payload,'$.task_id'), json_extract(payload,'$.actor'),
        json_extract(payload,'$.fingerprint'))
        WHERE json_extract(payload,'$.kind')='result_proposed';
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
    CREATE UNIQUE INDEX span_coordinates ON evidence_spans (
        case_id, observation_id, json_extract(payload, '$.stream'),
        json_extract(payload, '$.start_byte'), json_extract(payload, '$.end_byte')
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
        FOREIGN KEY (case_id, target_id) REFERENCES topology_nodes(case_id, node_id)
    );
"""
