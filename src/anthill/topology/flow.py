"""Bind explicit symptom endpoints for projection and investigation."""

import re
from ipaddress import IPv4Address

_IP = r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)"


def symptom_vlans(question):
    return [
        int(v)
        for v in re.findall(r"(?i)\bvlan(?:if)?\s*(\d{1,4})\b", question)
        if 1 <= int(v) <= 4094
    ]


def endpoints(question):
    """Bind only an explicit direction and unambiguous local address hints."""
    endpoint = rf"(?:[\w.-]+\s*\(({_IP})\)|({_IP}|[\w.-]+))"
    pairs = re.findall(rf"(?i)(?:\bfrom\s+|从\s*){endpoint}\s*(?:to\s+|到\s*){endpoint}", question)
    if len(pairs) != 1:
        return None
    left_ip, left, right_ip, right = pairs[0]
    return left_ip or left, right_ip or right


def symptom_flow(question, addresses):
    pair = endpoints(question)
    if not pair:
        return None
    resolved = []
    for token in pair:
        try:
            resolved.append(str(IPv4Address(token)))
        except ValueError:
            owners = {row["address"] for row in addresses if row["device"].upper() == token.upper()}
            if len(owners) != 1:
                return None
            resolved.append(owners.pop())
    return tuple(resolved)
