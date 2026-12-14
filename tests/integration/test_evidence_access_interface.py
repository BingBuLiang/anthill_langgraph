"""Batch 2 exercised through the real Provider projection, memory transport and SQLite."""

from collections import Counter

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, WAIT, diagnose, visible_text_from_wire
from test_structural_assertions_k4 import StructuralEnvironment, archive_raw


async def test_literal_locator_is_a_read_selector_and_not_a_span(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "access.db")
    submitted = []
    state = {}
    capture = "Header 中文\nVlanif120 READY\nFooter\n" + "Vlanif120 READY\n" * 11

    def respond(ctx):
        turn = len(submitted)
        wb = ctx["workbench"]
        feedback = wb["feedback"]
        if turn == 1:
            ref = archive_raw(store, text=capture)
            state["query"] = {"observations": [ref], "query": "Vlanif120"}
            tools = {item["function"]["name"]: item["function"]["parameters"]
                     for item in submitted[-1]["tools"]}
            assert {"read_observation", "search_observations", "recall_context", "inspect_evidence"} <= tools.keys()
            assert {"restore_evidence", "search_evidence", "recall"}.isdisjoint(tools)
            assert "byte_range" not in tools["search_observations"]["properties"]
            return [("search_observations", state["query"])]
        response, = feedback
        result = response.get("result", {})
        if turn == 2:
            assert result["status"] == "OK" and len(result["matches"]) == 10
            assert not result.get("material_ref") and result["next_cursor"]
            assert result["matches"][0]["line"] == 2
            state["read"] = result["matches"][0]["read"]
            assert state["read"]["lines"] == [1, 3]
            state["cursor"] = result["next_cursor"]
            return [("search_observations", {**state["query"], "cursor": state["cursor"]})]
        if turn == 3:
            assert [match["line"] for match in result["matches"]] == [13, 14]
            assert result["next_cursor"] is None
            return [("read_observation", state["read"])]
        if turn == 4:
            assert result["lines_read"] == [1, 3] and result["status"] == "OK"
            material = result["material_ref"]
            assert visible_text_from_wire(ctx, submitted[-1], material) == capture.split("Footer\n")[0] + "Footer\n"
            assert result["byte_range"] == [0, len("Header 中文\nVlanif120 READY\nFooter\n".encode())]
            return [("read_observation", state["read"])]
        if turn == 5:
            assert result["status"] == "ALREADY_VISIBLE" and "text" not in result
            return [("inspect_evidence", {"ref": state["query"]["observations"][0]})]
        if turn == 6:
            assert response["reason_code"] == "OBSERVATION_REQUIRES_OBSERVATION_TOOL"
            assert "read_observation" in response["guidance"]
            return [("read_observation", {"observation": state["read"]["observation"], "lines": [5, 4]})]
        if turn == 7:
            assert response["outcome"] == "REJECTED"
            assert response["detail"][0]["field_path"] == "lines"
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=StructuralEnvironment(),
        allow_model_raw_output=True, submitted=submitted,
    )
    with store.transaction(write=False) as tx:
        actions = [row for row in tx.diagnosis_events(CASE) if row["kind"] == "action"]
        allowed = Counter(row["name"] for row in actions if row["outcome"] == "EXECUTED")
        assert allowed["read_observation"] == 2 and allowed["search_observations"] == 2
        assert not any(row.get("result", {}).get("material_ref") for row in actions
                       if row["name"] == "search_observations")


async def test_utf8_line_window_and_continuation_preserve_original_span_bytes(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "long-line.db")
    submitted = []
    original = "A" * 8191 + "界終\n"
    state = {}

    def respond(ctx):
        turn = len(submitted)
        if turn == 1:
            state["ref"] = archive_raw(store, sample="long", text=original)
            return [("read_observation", {"observation": state["ref"], "lines": [1, 1]})]
        [row] = ctx["workbench"]["feedback"]
        result = row.get("result", {})
        if turn == 2:
            assert result["status"] == "OK" and result["window_truncated"]
            assert result["byte_range"] == [0, 8191]
            assert result["continuation"]["byte_range"] == [8191, len(original.encode())]
            return [("read_observation", result["continuation"])]
        if turn == 3:
            assert result["byte_range"] == [8191, len(original.encode())]
            assert visible_text_from_wire(ctx, submitted[-1], result["material_ref"]) == "界終\n"
            return [("read_observation", {"observation": state["ref"]})]
        if turn == 4:
            assert result["status"] == "ALL_OBSERVATION_TEXT_DELIVERED"
            assert "text" not in result
            return [("read_observation", {"observation": state["ref"], "byte_range": [8192, 8194]})]
        if turn == 5:
            assert result["reason_code"] == "ARCHIVE_INVALID_UTF8_RANGE"
            assert result["errors"][0]["field"] == "byte_range"
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=StructuralEnvironment(),
        allow_model_raw_output=True, submitted=submitted,
    )
    with store.transaction(write=False) as tx:
        read = [e["result"] for e in tx.diagnosis_events(CASE) if e.get("name") == "read_observation"
                and e.get("kind") == "action" and e.get("result", {}).get("material_ref")]
        assert "".join(row["text"] for row in read).encode() == original.encode()
        for window in read:
            span = tx.span(CASE, window["material_ref"])
            assert (span.start_byte, span.end_byte) == tuple(window["byte_range"])
