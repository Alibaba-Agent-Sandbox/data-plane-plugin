# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""File metadata and local URL signatures in the plugin distribution."""
from datetime import timezone

import pytest
from e2b import FileType

from agent_sandbox_e2b import EntryInfo, WriteInfo, get_signature


def test_file_details():
    payload = dict(name="link", path="/link", type="symlink", metadata={"purpose": "fixture"},
                   size=3, mode=511, permissions="rwxrwxrwx", owner="user", group="group",
                   modified_time="2026-12-11T12:00:00Z", symlink_target="dst")
    info = EntryInfo.from_dict(payload)
    assert (info.type, info.metadata, info.symlink_target, info.modified_time.tzinfo) == (
        FileType.SYMLINK, {"purpose": "fixture"}, "dst", timezone.utc)
    assert (info.size, info.mode, info.permissions, info.owner, info.group) == (3, 511, "rwxrwxrwx", "user", "group")
    with pytest.raises(KeyError):
        EntryInfo.from_dict({"name": "x", "path": "/x"})
    assert WriteInfo.from_dict({"name": "a", "path": "/a", "type": "file"}).type == FileType.FILE


def test_entry_json_field_types_and_subseconds():
    complete = dict(name="a", path="/a", type="file", size=0, mode=420, permissions="rw-r--r--",
                    owner="user", group="user", modifiedTime="2026-12-11T12:00:00.1Z")
    assert EntryInfo.from_dict(complete).modified_time.microsecond == 100000
    for key, value in (("metadata", {"a": None}), ("mode", -1), ("size", "0"),
                       ("name", 3), ("modifiedTime", "2026-12-11")):
        with pytest.raises((ValueError, TypeError)):
            EntryInfo.from_dict({**complete, key: value})


def test_file_signature():
    assert get_signature("/reports/a b", "read", None, "unit-token") == {
        "signature": "v1_275Y9lFLPvtwGmbOMXjcai/X8FBDa7pNodp6+qgeiNU", "expiration": None,
    }
    with pytest.raises(ValueError):
        get_signature("/reports/a b", "read", None, None)
