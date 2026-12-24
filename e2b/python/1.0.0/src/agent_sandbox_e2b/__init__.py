"""E2B's native data operations for Agent Sandbox handles."""

import agent_sandbox_sdk as _sdk

if not hasattr(_sdk, "DataPlanePlugin") or not hasattr(_sdk.DataPlanePlugin, "prepare_async"):
    raise ImportError(
        "agent-sandbox-e2b requires an Agent Sandbox SDK build with plugin preparation hooks. "
        "Install the SDK revision specified in the plugin installation guide."
    )

from e2b import ConnectionConfig, VolumeConnectionConfig, WriteInfo, get_signature

from ._file_info import EntryInfo
from .plugin import AsyncE2BSandbox, E2BPlugin, E2BSandbox

__all__ = [
    "E2BPlugin", "E2BSandbox", "AsyncE2BSandbox",
    "ConnectionConfig", "VolumeConnectionConfig", "EntryInfo", "WriteInfo", "get_signature",
]
