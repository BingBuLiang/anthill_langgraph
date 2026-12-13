from typing import Literal

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.topology.paths import PathQuery


class QueryTopologyAction(StrictModel):
    """Look up committed or reported structural knowledge within the current scope."""
    operation: Literal["query_topology"] = "query_topology"
    mode: Literal[
        "LIST_DEVICES", "LIST_COMMANDS", "GET_RELATIONS", "GET_NEIGHBORS", "GET_DEPENDENCIES",
        "FIND_PATH", "GET_RELATION_DETAIL", "GET_NODE", "FIND_ADDRESS",
    ]
    device: str | None = Field(default=None, max_length=120)
    relation_type: str | None = Field(default=None, max_length=100)
    relation_ref: str | None = Field(default=None, max_length=400)
    path_query: PathQuery | None = None
    cursor: str | None = Field(default=None, max_length=80)
    node_ref: str | None = Field(default=None, max_length=400)
    address: str | None = Field(default=None, max_length=80, description="Exact IP or colon-separated MAC.")
    routing_context: str | None = Field(default=None, max_length=120, description="Match explicitly sourced context.")

    @model_validator(mode="after")
    def validate_query(self) -> "QueryTopologyAction":
        if (self.mode == "FIND_ADDRESS") != bool(self.address) or (
            self.routing_context is not None and self.mode != "FIND_ADDRESS"
        ):
            raise ValueError("Supply address for FIND_ADDRESS. Omit address and routing_context for other modes.")
        if (self.mode == "GET_NODE") != bool(self.node_ref):
            raise ValueError("Supply node_ref for GET_NODE. Omit it for other modes.")
        if (self.mode == "GET_RELATION_DETAIL") != bool(self.relation_ref):
            raise PydanticCustomError(
                "evidence_topology_relation_selector",
                "Supply relation_ref for GET_RELATION_DETAIL. Omit it for other modes.",
                {"field": "relation_ref"},
            )
        if (self.mode == "FIND_PATH") != (self.path_query is not None):
            raise PydanticCustomError(
                "evidence_topology_path_selector",
                "Supply path_query for FIND_PATH. Omit it for other modes.",
                {"field": "path_query"},
            )
        if self.mode == "LIST_COMMANDS" and (not self.device or self.relation_type):
            raise ValueError("Supply an exact device for LIST_COMMANDS; omit relation_type.")
        if self.mode == "GET_NEIGHBORS" and not self.device:
            raise PydanticCustomError(
                "evidence_topology_neighbor_selector",
                "Supply device for GET_NEIGHBORS.",
                {"field": "device"},
            )
        if self.mode in {"FIND_PATH", "GET_RELATION_DETAIL", "GET_NODE"} and (self.device or self.relation_type):
            raise PydanticCustomError(
                "evidence_topology_exclusive_selector",
                "For FIND_PATH or GET_RELATION_DETAIL, use its selector and omit extra filters.",
                {"field": "mode"},
            )
        if self.mode == "FIND_PATH" and self.cursor:
            raise PydanticCustomError(
                "evidence_topology_path_scope",
                "FIND_PATH searches current structural relationships. Omit cursor.",
                {"field": "mode"},
            )
        if self.mode in {"LIST_DEVICES", "FIND_ADDRESS"} and self.relation_type:
            raise PydanticCustomError(
                "evidence_topology_inventory_filter",
                "Use GET_RELATIONS to filter by relation_type.",
                {"field": "mode"},
            )
        return self
