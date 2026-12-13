"""Trusted, exact-prefix projection of an archived FRR BGP route capture.

The caller must authorize the physical capture separately before invoking this
function. The returned payload contains no raw table or table-wide counters.
"""
from __future__ import annotations

import hashlib
import json
from ipaddress import ip_address, ip_network
from math import isfinite
from re import fullmatch

from anthill.evidence.status import ObservationStatus
from anthill.network.read_types import PrefixQuerySemantics
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import ReadRequest, bgp_route_selection
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.capabilities import BgpRouteCapability, BgpRouteResponse, BgpRouteScope
from anthill.network.frr import compile_read

PEER_PROJECTION_VERSION = "frr-peer-exact-v1"
LOC_RIB_PROJECTION_VERSION = "frr-loc-rib-exact-v1"
ROUTE_PROJECTION_VERSIONS = frozenset({PEER_PROJECTION_VERSION, LOC_RIB_PROJECTION_VERSION})
ROUTE_PROJECTION_KINDS = frozenset({"bgp_peer_prefix_projection", "bgp_loc_rib_prefix_projection"})
_LOC_RIB_METADATA = {
    "vrfId": int, "vrfName": str, "tableVersion": int, "routerId": str,
    "defaultLocPrf": int, "localAS": int, "totalPrefixCounter": int,
}
# This local startup diagnostic says nothing about execution of the BGP query.
_VTYSH_STARTUP = b"% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'.\n"
_VTYSH_STARTUP_DIGEST = hashlib.sha256(_VTYSH_STARTUP).hexdigest()


def route_projection_version(row: ObservationRecord) -> str | None:
    capture = row.payload.get("capture_scope")
    if not isinstance(capture, dict) or capture.get("requested_semantics") != "exact_prefix":
        return None
    if capture.get("capture") == "PEER_VIEW":
        return PEER_PROJECTION_VERSION
    if capture.get("capture") == "PREFIX_AND_MORE_SPECIFICS" and capture.get("view") == "loc_rib":
        return LOC_RIB_PROJECTION_VERSION
    return None


def _reject() -> None:
    raise ContractViolation("untrusted or invalid BGP route capture")


def _peer_paths(paths: list[dict], scope: BgpRouteScope) -> list[dict]:
    """Return typed fields only, with no free-form or neighboring route data."""
    result = []
    for path in paths:
        identities = {
            "addrPrefix": str(scope.prefix.network_address),
            "network": str(scope.prefix),
            "prefixLen": scope.prefix.prefixlen,
            "peerId": str(scope.peer),
            "peer": str(scope.peer),
            "neighbor": str(scope.peer),
            "afi": scope.afi_safi,
            "afi_safi": scope.afi_safi,
            "vrfName": scope.vrf,
            "vrf": scope.vrf,
            "view": scope.table,
            "table": scope.table,
        }
        for field, expected in identities.items():
            if field in path and (type(path[field]) is not type(expected) or path[field] != expected):
                _reject()
        if "prefix" in path and path["prefix"] not in (str(scope.prefix), identities["addrPrefix"]):
            _reject()
        row = {}
        for key in ("valid", "bestpath", "multipath"):
            if key in path:
                if type(path[key]) is not bool:
                    _reject()
                row[key] = path[key]
        for key in ("weight", "metric", "localPref"):
            if key in path:
                if type(path[key]) is not int or not 0 <= path[key] <= 2**32 - 1:
                    _reject()
                row[key] = path[key]
        if "path" in path:
            value = path["path"]
            if not isinstance(value, str) or not fullmatch(r"[0-9., {}()\[\]]*", value):
                _reject()
            row["as_path"] = value
        for key, choices in (("bgpOriginCode", ("i", "e", "?")), ("origin", ("IGP", "EGP", "incomplete"))):
            if key in path:
                if path[key] not in choices:
                    _reject()
                row[key] = path[key]
        if "appliedStatusSymbols" in path:
            symbols = path["appliedStatusSymbols"]
            if not isinstance(symbols, dict) or any(
                key not in "sdh*>=irSR" or len(key) != 1 or type(value) is not bool
                for key, value in symbols.items()
            ):
                _reject()
            row["appliedStatusSymbols"] = symbols
        if "nextHop" in path:
            row["next_hop"] = _next_hop(path["nextHop"], None)
        if "nexthops" in path:
            next_hops = path["nexthops"]
            if not isinstance(next_hops, list) or any(not isinstance(hop, dict) for hop in next_hops):
                _reject()
            row["next_hops"] = [
                _next_hop(hop.get("ip"), hop.get("afi")) for hop in next_hops
            ]
        result.append(row)
    return result


def _next_hop(value: object, afi: object) -> str:
    if not isinstance(value, str) or "%" in value:
        _reject()
    try:
        address = ip_address(value)
    except ValueError:
        _reject()
    if afi is not None and afi != f"ipv{address.version}":
        _reject()
    return str(address)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite_number(value: str) -> float:
    parsed = float(value)
    if not isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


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
        result = json.loads(
            raw, object_pairs_hook=_unique_object,
            parse_constant=_finite_number, parse_float=_finite_number,
        )
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(result, dict) or _has_warning(result):
        return False
    routes = result.get("routes")
    return (
        isinstance(routes, dict) and routes.keys() <= {str(prefix)}
        and result.get("vrfName") == request.scope.vrf
        and all(type(value) is _LOC_RIB_METADATA.get(key) for key, value in result.items() if key != "routes")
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
    result, _ = _project_bgp_route(request, observation, raw)
    return result


def project_peer_route(request: ReadRequest, observation: ObservationRecord, raw: bytes) -> dict:
    response, paths = _project_bgp_route(request, observation, raw, peer_projection=True)
    return {
        "selection": response["scope"],
        "paths": paths,
        "presence": ("OBSERVED" if paths else
                     "NOT_OBSERVED_IN_VIEW" if response["completeness"] == "COMPLETE" else
                     "INDETERMINATE"),
        "completeness": response["completeness"],
    }


def _read_route_capture(
    request: ReadRequest, observation: ObservationRecord, raw: bytes,
    *, exact_projection_capture: str | None = None,
) -> tuple[BgpRouteScope, dict, dict, bool]:
    reject = _reject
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
            or (exact_projection_capture is not None and capture["capture"] != exact_projection_capture)
            or observation.payload.get("capture_scope") != capture):
        reject()
    refs = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
    if (len(refs) != 1 or refs[0].truncated or refs[0].capture_complete is False
            or (exact_projection_capture is not None and refs[0].capture_complete is not True)
            or refs[0].captured_bytes != len(raw)
            or refs[0].digest != hashlib.sha256(raw).hexdigest()):
        reject()
    stderr = [ref for ref in observation.raw_output_refs if ref.stream == "stderr"]
    if len(stderr) > 1 or any(
        ref.truncated or ref.capture_complete is not True or (
            ref.captured_bytes and not (
                exact_projection_capture is not None and ref.digest == _VTYSH_STARTUP_DIGEST
                and ref.captured_bytes == len(_VTYSH_STARTUP)
            )
        )
        for ref in stderr
    ):
        reject()
    try:
        result = json.loads(
            raw, object_pairs_hook=_unique_object,
            parse_constant=_finite_number, parse_float=_finite_number,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        reject()
    if not isinstance(result, dict) or _has_warning(result):
        reject()
    if "vrfName" in result and result["vrfName"] != scope.vrf:
        reject()
    return scope, capture, result, refs[0].capture_complete is True


def project_loc_rib_route(request: ReadRequest, observation: ObservationRecord, raw: bytes) -> dict:
    """Project exact entry presence from FRR's bounded longer-prefixes response."""
    scope, _, result, _ = _read_route_capture(
        request, observation, raw, exact_projection_capture="PREFIX_AND_MORE_SPECIFICS",
    )
    if (
        scope.table != "loc_rib" or observation.payload.get("command") != compile_read(request).command
        or observation.exit_code != 0
        or not {"vrfId", "vrfName", "tableVersion", "routerId", "defaultLocPrf", "localAS"} <= result.keys()
        or any(type(value) is not _LOC_RIB_METADATA.get(key)
               or (type(value) is int and value < 0)
               for key, value in result.items() if key != "routes")
    ):
        _reject()
    _next_hop(result["routerId"], "ipv4")
    rows = result.get("routes")
    if not isinstance(rows, dict) or result.get("totalPrefixCounter", len(rows)) != len(rows):
        _reject()
    for prefix, paths in rows.items():
        try:
            network = ip_network(prefix, strict=True)
        except ValueError:
            _reject()
        if (str(network) != prefix or network.version != scope.prefix.version
                or not network.subnet_of(scope.prefix) or not isinstance(paths, list) or not paths):
            _reject()
        for path in paths:
            if not isinstance(path, dict) or path.get("network") != prefix or (
                path.get("prefix") != str(network.network_address)
                or type(path.get("prefixLen")) is not int or path["prefixLen"] != network.prefixlen
                or type(path.get("valid")) is not bool
                or ("bestpath" in path and type(path["bestpath"]) is not bool)
            ):
                _reject()
    present = str(scope.prefix) in rows
    return {
        "device": scope.device, "vrf": scope.vrf, "afi_safi": scope.afi_safi, "safi": "unicast",
        "view": scope.table, "requested_prefix": str(scope.prefix), "requested_semantics": scope.semantics,
        "presence": "PRESENT" if present else "ABSENT", "present": present, "completeness": "COMPLETE",
    }


def _project_bgp_route(
    request: ReadRequest, observation: ObservationRecord, raw: bytes, *, peer_projection: bool = False,
) -> tuple[dict, list[dict]]:
    reject = _reject
    scope, capture, result, complete = _read_route_capture(
        request, observation, raw, exact_projection_capture="PEER_VIEW" if peer_projection else None,
    )
    key = {"loc_rib": "routes", "adj_rib_in_post_policy": "routes",
           "adj_rib_in_pre_policy": "receivedRoutes", "adj_rib_out": "advertisedRoutes"}[scope.table]
    rows = result.get(key)
    if not isinstance(rows, dict):
        reject()
    if peer_projection:
        metadata = {
            "bgpTableVersion", "bgpLocalRouterId", "defaultLocPrf", "localAS", "bgpStatusCodes",
            "bgpOriginCodes", "totalPrefixCounter", "filteredPrefixCounter", "vrfId", "vrfName",
            "tableVersion", "routerId",
        }
        selectors = {"peer": str(scope.peer), "neighbor": str(scope.peer),
                     "afi": scope.afi_safi, "view": scope.table}
        if result.keys() - {key} - metadata - selectors.keys() or any(
            name in result and result[name] != expected for name, expected in selectors.items()
        ):
            reject()
    found = False
    ambiguous_selection = False
    projected_paths = []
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
        if peer_projection and network == scope.prefix:
            projected_paths = _peer_paths(paths, scope)
    count = result.get("totalPrefixCounter")
    if count is not None and (type(count) is not int or count < 0):
        reject()
    completeness = ("COMPLETE" if complete and count == len(rows)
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
        return BgpRouteResponse.model_validate(payload).model_dump(mode="json"), projected_paths
    except ValueError as exc:
        raise ContractViolation("invalid projected BGP route") from exc
