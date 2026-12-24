# Adapted from Alibaba-Agent-Sandbox/agent-sandbox-python-sdk 1e210e3 (Apache-2.0).
"""Offline failure and ownership checks for the opt-in envd acceptance programs."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import httpx
import pytest


PROGRAM_DIR = Path(__file__).resolve().parent


@pytest.mark.parametrize("choice", ["TYPO", "H09"])
def test_invalid_or_inapplicable_selection_fails_before_reading_credentials(tmp_path, choice):
    output = tmp_path / "results.json"
    result = subprocess.run([sys.executable, "-I", str(PROGRAM_DIR / "envd_methods.py"),
                             "--mode", "sync", "--output", str(output), "--only", choice],
                            stdin=subprocess.DEVNULL, capture_output=True)
    assert result.returncode == 2 and not output.exists()


def test_malformed_successful_create_is_reconciled_by_unique_marker(monkeypatch):
    spec = importlib.util.spec_from_file_location("envd_current", PROGRAM_DIR / "envd_current.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("E2B_API_KEY", "synthetic-key")
    monkeypatch.setenv("E2B_DOMAIN", "cn-hangzhou.e2b.fc.aliyuncs.com")
    monkeypatch.setenv("E2B_API_URL", "https://api.cn-hangzhou.e2b.fc.aliyuncs.com")
    client_type = httpx.Client
    seen = []
    allocated = []

    def service(request):
        import json
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            # An accepted write loses its instance ID from the response.
            allocated.append({"sandboxID": "owned", "metadata": json.loads(request.content)["metadata"]})
            return httpx.Response(201, json={})
        if request.url.path == "/sandboxes":
            return httpx.Response(200, json=[{"sandboxID": "borrowed", "metadata": {}}, *allocated])
        assert request.url.path == "/sandboxes/owned"
        return httpx.Response(204 if request.method == "DELETE" else 404)

    def client(**kwargs):
        return client_type(transport=httpx.MockTransport(service), base_url=kwargs["base_url"])

    monkeypatch.setattr(module.httpx, "Client", client)
    report = {}
    with pytest.raises(KeyError, match="sandboxID"), module.owned_instance(report):
        pytest.fail("malformed create was presented as a usable connection")
    assert seen == [("GET", "/sandboxes"), ("POST", "/sandboxes"), ("GET", "/sandboxes"),
                    ("DELETE", "/sandboxes/owned"), ("GET", "/sandboxes/owned")]
    assert report["uncertain_create_matches"] == 1 and report["independent_final_get"] == 404


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_worker_binds_the_installed_model_before_running_envd_methods(mode):
    spec = importlib.util.spec_from_file_location("envd_methods", PROGRAM_DIR / "envd_methods.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = {
        "region": "cn-hangzhou", "sandboxID": "sandbox-test", "domain": "cn-hangzhou.e2b.fc.aliyuncs.com",
        "envdVersion": "0.5.2", "envdAccessToken": "sample-instance-token", "http_status": 201,
    }
    sandbox, direct, binding = module.bind_sandbox(source, mode)
    assert sandbox.sandbox_id == source["sandboxID"]
    assert direct == "https://49983-sandbox-test.cn-hangzhou.e2b.fc.aliyuncs.com"
    assert sandbox.envd_api_url == sandbox.envd_direct_url == direct
    assert sandbox.commands and sandbox.files and sandbox.pty and sandbox.git
    assert binding == "fixture-target-envelope-real-current-envd" and sandbox.result.api_metadata.status_code == 200
