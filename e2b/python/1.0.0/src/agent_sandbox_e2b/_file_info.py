# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Public constructors for upload receipts and filesystem entries."""
import re
from datetime import datetime
from typing import Dict

from e2b import EntryInfo as NativeEntryInfo, FileType, WriteInfo


class EntryInfo(NativeEntryInfo):
    @classmethod
    def from_dict(cls, payload: Dict) -> "EntryInfo":
        """Decode the fields of a filesystem listing or stat into an E2B entry."""
        for field in ("name", "path", "permissions", "owner", "group"):
            if not isinstance(payload[field], str):
                raise TypeError(f"{field} must be a string")
        for field, low, high in (("size", -(2**63), 2**63 - 1), ("mode", 0, 2**32 - 1)):
            value = payload[field]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{field} must be an integer in [{low}, {high}]")
        metadata = payload.get("metadata")
        if metadata is not None and (not isinstance(metadata, dict) or
                any(not isinstance(k, str) or not isinstance(v, str) for k, v in metadata.items())):
            raise TypeError("metadata must contain string keys and values")
        target = payload.get("symlink_target", payload.get("symlinkTarget"))
        if target is not None and not isinstance(target, str):
            raise TypeError("symlink_target must be a string or None")
        basic = WriteInfo.from_dict(payload)
        modified = payload["modified_time"] if "modified_time" in payload else payload["modifiedTime"]
        if isinstance(modified, str):
            match = re.fullmatch(
                r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", modified
            )
            if not match:
                raise ValueError("modified_time requires an RFC 3339 timestamp with an offset")
            seconds, fraction, offset = match.groups()
            # Python 3.10 accepts fractional seconds with three or six digits.
            microseconds = "." + fraction[:6].ljust(6, "0") if fraction else ""
            modified = datetime.fromisoformat(seconds + microseconds + ("+00:00" if offset == "Z" else offset))
        if not isinstance(modified, datetime) or modified.utcoffset() is None:
            raise TypeError("modified_time must be a timezone-aware datetime or RFC 3339 string")
        return cls(
            name=basic.name, path=basic.path, metadata=basic.metadata,
            type=FileType.SYMLINK if payload.get("type") == "symlink" else basic.type,
            size=payload["size"], mode=payload["mode"], permissions=payload["permissions"],
            owner=payload["owner"], group=payload["group"], modified_time=modified,
            symlink_target=target,
        )
