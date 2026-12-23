"""E2B's native data operations for Agent Sandbox handles."""

import agent_sandbox_sdk as _sdk

if not hasattr(_sdk, "DataPlanePlugin"):
    raise ImportError(
        "agent-sandbox-e2b requires an Agent Sandbox SDK build with DataPlanePlugin. "
        "Install the SDK revision specified in the plugin installation guide."
    )

from .plugin import AsyncE2BSandbox, E2BPlugin, E2BSandbox

__all__ = ["E2BPlugin", "E2BSandbox", "AsyncE2BSandbox"]
