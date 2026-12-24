# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
from dataclasses import replace

import pytest

from agent_sandbox_sdk import AgentSandbox, DataConnectionUnavailable, models
from agent_sandbox_e2b import ConnectionConfig, E2BPlugin, VolumeConnectionConfig


@pytest.mark.parametrize("resource", ["Sandbox", "AsyncSandbox"])
def test_bound_connection_config(resource, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "ambient-team-key")
    monkeypatch.setenv("E2B_API_URL", "https://unrelated.example")
    monkeypatch.setenv("E2B_SANDBOX_URL", "https://unrelated.example")
    monkeypatch.setenv("E2B_DOMAIN", "unrelated.example")

    def unexpected_key_lookup():
        raise AssertionError("a bound instance must not consult ambient Team credentials")

    monkeypatch.setattr(ConnectionConfig, "_api_key", staticmethod(unexpected_key_lookup))
    def bind(*, connection, envd_url, envd_version, envd_direct_url=None, **kwargs):
        plugin = E2BPlugin(envd_url=envd_url, envd_version=envd_version, envd_direct_url=envd_direct_url)
        client = AgentSandbox(endpoint="https://sandbox.cn-hangzhou.aliyuncs.com", data_plane=plugin)
        return getattr(client, resource)(connection=connection, **kwargs)

    metadata = models.ApiMetadata(status_code=200, headers={})
    receipt = models.SandboxConnectionResult(
        api_metadata=metadata, request_id="example", code="OK", message="",
        sandbox=models.SandboxConnectionInfo(
            api_metadata=metadata, sandbox_id="test-instance", team_id="example",
            state="running", on_timeout="kill", auto_resume=False, domain="sandbox.example",
            access_token="instance-token", traffic_access_token="port-token",
        ),
    )
    sb = bind(
        connection=receipt, envd_version="0.6.1", envd_url="https://envd.example",
        envd_direct_url="https://files.example", request_timeout=7,
        api_headers={"User-Agent": "instance-example", "X-Control-Only": "control"},
    )
    cfg = sb.connection_config
    assert isinstance(cfg, ConnectionConfig)
    assert cfg.get_sandbox_url(sb.sandbox_id, sb.sandbox_domain) == "https://envd.example"
    assert cfg.get_sandbox_direct_url(sb.sandbox_id, sb.sandbox_domain) == "https://files.example"
    assert cfg.get_request_timeout() == 7
    options = cfg.get_api_params()
    assert options["api_url"] == "https://envd.example" and options["api_key"] is None
    assert options["headers"] == {"User-Agent": "instance-example"}
    assert {k.lower(): v for k, v in cfg.sandbox_headers.items()} == {
        "user-agent": "instance-example", "e2b-sandbox-id": sb.sandbox_id,
        "e2b-sandbox-port": "49983", "x-access-token": "instance-token",
    }
    cfg.headers.clear()
    assert sb.connection_config.sandbox_headers["User-Agent"] == "instance-example"
    no_direct = bind(connection=receipt, envd_version="0.6.1", envd_url="https://envd.example")
    cfg = no_direct.connection_config
    assert cfg.get_sandbox_url(sb.sandbox_id, sb.sandbox_domain) == "https://envd.example"
    assert cfg.get_sandbox_direct_url(sb.sandbox_id, sb.sandbox_domain) == ""
    missing = bind(
        connection=replace(receipt, sandbox=replace(receipt.sandbox, access_token=None)),
        envd_version="0.6.1", envd_url="https://envd.example",
    )
    with pytest.raises(DataConnectionUnavailable):
        _ = missing.connection_config


def test_connection_settings_merge_all_upstream_fields(monkeypatch):
    monkeypatch.setenv("E2B_DOMAIN", "env.example")
    cfg = ConnectionConfig(api_key="base", api_url="https://control.example", headers={"A": "1"})
    try:
        ConnectionConfig.set_integration("audit/fixture")
        result = cfg.get_api_params(
            request_timeout=0, retries=0, headers={"A": "2", "B": "3"}, api_headers={"A": "4"},
            api_key="", validate_api_key=False, domain="", api_url="", debug=False, proxy="http://proxy.example",
            sandbox_url="https://envd.example",
        )
        assert result == {
            "api_key": "", "validate_api_key": False, "api_url": "", "domain": "", "debug": False,
            "request_timeout": None, "headers": {"A": "4", "B": "3", "User-Agent": result["headers"]["User-Agent"]},
            "proxy": "http://proxy.example", "sandbox_url": "https://envd.example", "logger": None, "retries": 0,
        }
        assert "audit/fixture" in result["headers"]["User-Agent"] and cfg.headers["A"] == "1"
        assert cfg.get_request_timeout() == 60 and cfg.get_request_timeout(0) is None
        assert cfg.get_host("id", "env.example", 8080) == "8080-id.env.example"
        assert cfg.get_sandbox_direct_url("id", "e2b.dev") == "https://49983-id.e2b.dev"
        assert cfg.get_sandbox_url("id", "e2b.dev") == "https://sandbox.e2b.dev"
        volume = VolumeConnectionConfig(domain="initial", token="initial")
        result = volume.get_api_params(domain="", debug=True, token="", api_url="https://volume.example",
                                       request_timeout=0, headers={"Marker": "f"}, proxy="http://proxy.example", logger=None)
        assert (result["domain"], result["debug"], result["token"], result["api_url"], result["request_timeout"],
                result["headers"]["Marker"], result["proxy"], result["logger"]) == (
            "", True, "", "https://volume.example", None, "f", "http://proxy.example", None)
        assert volume.get_request_timeout(3.5) == 3.5
    finally:
        ConnectionConfig.set_integration(None)
