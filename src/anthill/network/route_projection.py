"""Trusted, exact-prefix projection of an archived FRR BGP route capture.

The caller must authorize the physical capture separately before invoking this
function. The returned payload contains no raw table or table-wide counters.
"""
from __future__ import annotations

import hashlib
import json
from ipaddress import ip_network

from anthill.contracts.enums import ObservationStatus, PrefixQuerySemantics
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest, bgp_route_selection
from anthill.contracts.observations import ObservationRecord
from anthill.network.capabilities import BgpRouteCapability, BgpRouteResponse
from anthill.network.frr import compile_read


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _has_warning(value: object) -> bool:
    if isinstance(value, dict):
        return any((str(key).casefold() in {"warning", "warnings", "error", "errors"} and bool(item))
                   or _has_warning(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_warning(item) for item in value)
    return False


def exact_loc_rib_stdout(request: ReadRequest, raw: bytes) -> bool:
    """Check whether a complete prefix lookup contains any other route entries."""
    if (
        request.operation != "READ_BGP_ROUTE" or request.scope.table != "loc_rib"
        or request.args.get("semantics", PrefixQuerySemantics.EXACT_PREFIX) != PrefixQuerySemantics.EXACT_PREFIX
    ):
        return False
    try:
        prefix = ip_network(request.args.get("prefix"), strict=True)
        result = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(result, dict) or _has_warning(result):
        return False
    metadata = {
        "vrfId": int, "vrfName": str, "tableVersion": int, "routerId": str,
        "defaultLocPrf": int, "localAS": int, "totalPrefixCounter": int,
    }
    routes = result.get("routes")
    return (
        isinstance(routes, dict) and routes.keys() <= {str(prefix)}
        and result.get("vrfName") == request.scope.vrf
        and all(type(value) is metadata.get(key) for key, value in result.items() if key != "routes")
        and (
            "totalPrefixCounter" not in result or result["totalPrefixCounter"] == len(routes)
        )
    )


def project_bgp_route(request: ReadRequest, observation: ObservationRecord, raw: bytes) -> dict:
    """Return only the requested exact-prefix result, bound to archived bytes.

    The caller must independently authorize the physical capture and verify the
    observation's provenance. Matching a raw stdout digest only binds the bytes
    to the supplied reference; it does not establish capture authorization.
    Complete coverage requires both a complete stream and an explicit matching
    FRR prefix count. An uncounted valid capture can still provide a witness.
    """
    def reject() -> None:
        raise ContractViolation("untrusted or invalid BGP route capture")

    if (request.operation != "READ_BGP_ROUTE" or observation.request != request
            or not observation.matches_request(request)
            or observation.status is not ObservationStatus.SUCCEEDED
            or observation.truncated or observation.error_code is not None):
        reject()
    try:
        command = compile_read(request)
        capability = BgpRouteCapability(parser_version="containerlab-frr-v3", semantic_model_version="bgp-route-v4")
        scope = capability.requested_scope(request)
    except (ValueError, KeyError, TypeError):
        reject()
    capture = command.capture_scope()
    if (scope.semantics is not PrefixQuerySemantics.EXACT_PREFIX
            or capture["capture"] not in {"PREFIX_AND_MORE_SPECIFICS", "PEER_VIEW"}
            or observation.payload.get("capture_scope") != capture):
        reject()
    refs = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
    if (len(refs) != 1 or refs[0].truncated or refs[0].capture_complete is False
            or refs[0].captured_bytes != len(raw)
            or refs[0].digest != hashlib.sha256(raw).hexdigest()):
        reject()
    stderr = [ref for ref in observation.raw_output_refs if ref.stream == "stderr"]
    if len(stderr) > 1 or any(ref.truncated or ref.captured_bytes for ref in stderr):
        reject()
    try:
        result = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeDecodeError, RecursionError):
        reject()
    if not isinstance(result, dict) or _has_warning(result):
        reject()
    if "vrfName" in result and result["vrfName"] != scope.vrf:
        reject()
    key = {"loc_rib": "routes", "adj_rib_in_post_policy": "routes",
           "adj_rib_in_pre_policy": "receivedRoutes", "adj_rib_out": "advertisedRoutes"}[scope.table]
    rows = result.get(key)
    if not isinstance(rows, dict):
        reject()
    found = False
    ambiguous_selection = False
    for prefix, row in rows.items():
        try:
            network = ip_network(prefix, strict=True)
        except (TypeError, ValueError):
            reject()
        if str(network) != prefix or network.version != scope.prefix.version:
            reject()
        if capture["capture"] == "PREFIX_AND_MORE_SPECIFICS" and not network.subnet_of(scope.prefix):
            reject()
        paths = row if isinstance(row, list) else [row]
        if not paths or any(not isinstance(path, dict) for path in paths):
            reject()
        if scope.table in {"loc_rib", "adj_rib_in_post_policy"}:
            if not isinstance(row, list):
                reject()
            for path in paths:
                if "valid" in path and type(path["valid"]) is not bool:
                    reject()
                if "bestpath" in path and type(path["bestpath"]) is not bool:
                    reject()
            selected = any(path.get("valid") is True and path.get("bestpath") is True for path in paths)
            if network == scope.prefix and any(
                "valid" not in path or "bestpath" not in path for path in paths
            ):
                ambiguous_selection = True
        else:
            selected = True
        if network == scope.prefix and selected:
            found = True
    count = result.get("totalPrefixCounter")
    if count is not None and (type(count) is not int or count < 0):
        reject()
    completeness = ("COMPLETE" if refs[0].capture_complete is True and count == len(rows)
                    and not ambiguous_selection else "UNKNOWN")
    selection = bgp_route_selection(scope.table)
    payload = {
        "scope": scope.model_dump(mode="json"), "selection": selection,
        "routes": ([{"prefix": str(scope.prefix), "selected": None if selection == "any" else True}]
                   if found else []),
        "completeness": completeness,
        "config_epoch": observation.payload.get("config_epoch"),
        "state_epoch": observation.payload.get("state_epoch"),
    }
    try:
        return BgpRouteResponse.model_validate(payload).model_dump(mode="json")
    except ValueError as exc:
        raise ContractViolation("invalid projected BGP route") from exc
