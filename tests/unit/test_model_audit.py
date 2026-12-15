"""SDK audit hashes the wire and only writes redacted material."""

import json
from hashlib import sha256
from stat import S_IMODE

import pytest

from anthill.experiments.model_audit import ModelSDKArchive


def test_sensitive_sdk_fields_and_embedded_credentials(tmp_path):
    archive = ModelSDKArchive(tmp_path, "private-fixture-key")
    values = {
        "Authorization": "Basic private-authorization",
        "password": "private-password",
        "token": "private-token",
        "snmp_community": "private-community",
        "config": "snmp-server community private-config ro",
        "pem": "-----BEGIN RSA PRIVATE KEY-----\nprivate-bytes\n-----END RSA PRIVATE KEY-----",
        "text": "private-fixture-key sk-abcdefghijklmno",
        "safe": "retained",
    }
    raw = json.dumps({"messages": [{"role": "user", "content": json.dumps(values)}]}).encode()
    archive._save(1, "request", raw)
    path = tmp_path / "sdk/0001-request.json"
    assert S_IMODE(path.parent.stat().st_mode) == 0o700
    assert S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    record = json.loads(text)
    assert record["body_sha256"] == sha256(raw).hexdigest()
    assert record["body_bytes"] == len(raw)
    assert "retained" in text and "private-" not in text and "sk-abcdefghijklmno" not in text
    with pytest.raises(FileExistsError):
        archive._save(1, "request", b"{}")
    assert path.read_text() == text


@pytest.mark.parametrize("wire", [b'{"x":1,"x":2}', b'{"x":1e999}', b'{"x":NaN}'])
def test_ambiguous_sdk_body_only_retains_metadata(tmp_path, wire):
    archive = ModelSDKArchive(tmp_path, None)
    archive._save(1, "response", wire)
    saved = json.loads((tmp_path / "sdk/0001-response.json").read_bytes())
    assert saved["body_status"] == "unavailable" and "body" not in saved
    assert saved["body_sha256"] == sha256(wire).hexdigest()


def test_sdk_archive_rejects_directory_substitution(tmp_path):
    archive = ModelSDKArchive(tmp_path, None)
    destination = tmp_path / "other"
    archive.directory.rename(destination)
    archive.directory.symlink_to(destination)
    with pytest.raises(OSError):
        archive._save(1, "request", b"{}")
    assert not list(destination.iterdir())
