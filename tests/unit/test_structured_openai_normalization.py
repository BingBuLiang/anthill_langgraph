"""Host-side recovery of bounded diagnosis attribution targets."""

from anthill.infrastructure.agent_backends.structured_openai import (
    _normalize_diagnosis_fault_targets,
)


def test_fault_targets_are_deduplicated_and_truncated_in_input_order() -> None:
    payload = {
        "hypotheses": [
            {
                "ref": "H1",
                "fault_targets": [
                    "FW_01", "FW_01", "FW_02", "CORE_SW_01", "AGG_SW_01",
                    "EDGE_SW_01", "GW_01", "GW_02", "CLIENT_01", "CLIENT_02",
                    "SERVER_01", "SERVER_02", "SERVER_03",
                ],
            },
        ],
    }

    normalized, changes = _normalize_diagnosis_fault_targets(payload)

    assert normalized == {
        "hypotheses": [{
            "ref": "H1",
            "fault_targets": [
                "FW_01", "FW_02", "CORE_SW_01", "AGG_SW_01", "EDGE_SW_01",
                "GW_01", "GW_02", "CLIENT_01", "CLIENT_02", "SERVER_01",
            ],
        }],
    }
    assert changes == ({
        "field": "hypotheses[0].fault_targets",
        "original_count": 13,
        "accepted_count": 10,
        "dropped_duplicates": 1,
        "dropped_overflow": 2,
    },)


def test_fault_targets_already_within_host_contract_are_left_unchanged() -> None:
    payload = {"hypotheses": [{"ref": "H1", "fault_targets": ["FW_01", "FW_02"]}]}

    normalized, changes = _normalize_diagnosis_fault_targets(payload)

    assert normalized is payload
    assert changes == ()
