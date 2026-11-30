"""Upload targets survive JSON and HTTP header encoding, and cannot add fields."""

import importlib
import json

import pytest

atom = importlib.import_module("jarviscore.integrations.atoms.dropbox.dropbox_upload_file")


@pytest.mark.parametrize("target", [
    '/Reports/quote".pdf',
    "/Reports/back\\slash.xlsx",
    "/Reports/évidence 📄.pdf",
    '/Reports/a.pdf", "mode": "overwrite',  # a crafted path cannot set the mode
])
async def test_upload_target_is_sent_exactly(monkeypatch, tmp_path, target):
    sent = []

    async def nexus_call(method, url, **kwargs):
        sent.append(kwargs["headers"]["Dropbox-API-Arg"])
        return {"status_code": 200, "json": {}, "body": {}}

    monkeypatch.setattr(atom, "nexus_call", nexus_call, raising=False)
    local = tmp_path / "file.bin"
    local.write_bytes(b"x")
    result = await atom.dropbox_upload_file(str(local), target, overwrite=False)
    assert result["success"], result["error"]
    header = sent[0]
    assert header.encode("ascii")
    assert json.loads(header) == {"path": target, "mode": "add", "autorename": True}
