"""Confinement is what lets model-written code run: it must actually confine."""

import json
import sys
from pathlib import Path

import pytest

from jarviscore.execution import isolation
from jarviscore.execution.coder_sandbox import create_coder_sandbox
from jarviscore.execution.isolation import confinement_prefix

confined_host = pytest.mark.skipif(
    confinement_prefix(Path.cwd()) is None, reason="this host offers no process confinement"
)


def probe(path):
    return (
        "import os, socket\n"
        "async def main():\n"
        "    out = {}\n"
        f"    try:\n        open({str(path)!r}).read(); out['outside_read'] = 'allowed'\n"
        "    except Exception as exc:\n        out['outside_read'] = type(exc).__name__\n"
        "    try:\n        socket.create_connection(('1.1.1.1', 443), timeout=3); out['network'] = 'allowed'\n"
        "    except Exception as exc:\n        out['network'] = type(exc).__name__\n"
        "    open('note.txt', 'w').write('kept'); out['workspace_write'] = open('note.txt').read()\n"
        "    try:\n        open('logs/function_registry/atom.py', 'w').write('x'); out['registry_write'] = 'allowed'\n"
        "    except Exception as exc:\n        out['registry_write'] = type(exc).__name__\n"
        "    return out\n"
    )


@confined_host
@pytest.mark.asyncio
async def test_confined_code_runs_without_the_opt_in_but_cannot_escape(tmp_path):
    secret = tmp_path.parent / f"{tmp_path.name}-secret.env"
    secret.write_text("API_KEY=do-not-read")
    workspace = tmp_path / "run"
    registry = workspace / "logs" / "function_registry"
    registry.mkdir(parents=True)
    (registry / "atom.py").write_text("original")
    sandbox = create_coder_sandbox(workspace_dir=workspace, timeout=60)
    sandbox.protected_paths = (workspace / "logs",)

    result = await sandbox.execute(probe(secret))

    assert result["status"] == "success", result
    assert result["data"]["workspace_write"] == "kept"
    assert result["data"]["outside_read"] != "allowed"
    assert result["data"]["network"] != "allowed"
    assert result["data"]["registry_write"] != "allowed"
    assert (registry / "atom.py").read_text() == "original"


@confined_host
def test_workspace_commands_use_the_same_confinement_and_protected_paths(tmp_path):
    secret = tmp_path / "outside.env"
    secret.write_text("TEST_ONLY=outside-workspace")
    workspace = tmp_path / "run"
    registry = workspace / "logs" / "function_registry"
    registry.mkdir(parents=True)
    (registry / "atom.py").write_text("original")
    sandbox = create_coder_sandbox(workspace_dir=workspace)
    sandbox.protected_paths = (workspace / "logs",)
    (workspace / "probe.py").write_text(
        probe(secret) + "\nimport asyncio, json\nprint(json.dumps(asyncio.run(main())))\n"
    )

    result = sandbox.run_workspace("python probe.py")

    assert result["success"], result
    data = json.loads(result["stdout"])
    assert data["workspace_write"] == "kept"
    assert data["outside_read"] == "PermissionError"
    assert data["network"] == "PermissionError"
    assert data["registry_write"] == "PermissionError"
    assert (registry / "atom.py").read_text() == "original"


@confined_host
@pytest.mark.asyncio
async def test_confined_generated_code_can_run_workspace_commands(tmp_path):
    secret = tmp_path / "outside.env"
    secret.write_text("TEST_ONLY=outside-workspace")
    sandbox = create_coder_sandbox(workspace_dir=tmp_path / "workspace")
    registry = sandbox.workspace / "logs" / "function_registry"
    registry.mkdir(parents=True)
    (registry / "atom.py").write_text("original")
    sandbox.protected_paths = (sandbox.workspace / "logs",)
    (sandbox.workspace / "probe.py").write_text(
        probe(secret) + "\nimport asyncio, json\nprint(json.dumps(asyncio.run(main())))\n"
    )

    result = await sandbox.execute(
        'result = {"data": bash("python -c \'print(7 * 6)\'")}'
    )

    assert result["status"] == "success", result
    assert result["data"]["success"] is True, result
    assert result["data"]["stdout"] == "42"

    result = await sandbox.execute('result = {"data": bash("python probe.py")}')

    assert result["status"] == "success", result
    assert result["data"]["success"] is True, result
    data = json.loads(result["data"]["stdout"])
    assert data["workspace_write"] == "kept"
    assert data["outside_read"] == "PermissionError"
    assert data["network"] == "PermissionError"
    assert data["registry_write"] == "PermissionError"
    assert (registry / "atom.py").read_text() == "original"


@confined_host
def test_the_profile_names_no_home_directory_beyond_runtime_and_workspace(tmp_path):
    prefix = confinement_prefix(tmp_path)
    if sys.platform != "darwin":
        pytest.skip("seatbelt profile is macOS-specific")
    profile = prefix[2]
    assert "(deny default)" in profile
    assert "network" not in profile.replace("(deny default)", "")
    assert f'(subpath "{Path.home()}")' not in profile


def test_an_installed_mechanism_that_cannot_start_a_child_is_not_confinement(tmp_path, monkeypatch):
    refuse = [sys.executable, "-c", "import sys; sys.exit('No permissions to create a new namespace')"]
    monkeypatch.setattr(isolation, "_mechanism", lambda: "bubblewrap")
    monkeypatch.setattr(isolation, "_prefix_for", lambda *args: refuse)
    monkeypatch.setattr(isolation, "_CONFINEMENT", [])
    assert confinement_prefix(tmp_path) is None
    assert "No permissions to create a new namespace" in isolation.confinement_unavailable_reason()


def test_a_slow_confined_start_is_probed_again_rather_than_ruled_out(tmp_path, monkeypatch):
    slow = [sys.executable, "-c", "import time; time.sleep(5)"]
    monkeypatch.setattr(isolation, "_mechanism", lambda: "seatbelt")
    monkeypatch.setattr(isolation, "_prefix_for", lambda *args: slow)
    monkeypatch.setattr(isolation, "_CONFINEMENT", [])
    monkeypatch.setattr(isolation, "_PROBE_TIMEOUT_S", 0.5)
    assert "did not start" in isolation.confinement_unavailable_reason()
    monkeypatch.setattr(isolation, "_prefix_for", lambda *args: [])
    monkeypatch.setattr(isolation, "_PROBE_TIMEOUT_S", 120)
    assert isolation.confinement_unavailable_reason() is None
