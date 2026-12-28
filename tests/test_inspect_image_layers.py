"""Inspection of older Docker images (SEC-040)."""
from __future__ import annotations

import io
import json
import tarfile

from scripts.maintenance import inspect_image_layers as inspect


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _image(path, *layers, env=()):
    config = json.dumps({"rootfs": {}, "config": {"Env": list(env)}, "history": []}).encode()
    path.write_bytes(_tar({"config.json": config, **{f"{i}/layer.tar": _tar(x) for i, x in enumerate(layers)}}))
    return str(path)


def test_file_deleted_by_a_later_layer_is_found_without_printing_its_name(tmp_path, capsys):
    image = _image(
        tmp_path / "old.tar",
        {"app/.env": b"x", "app/output/f/Jan_Testowy.pdf": b"x", "app/instance/a.pem": b"-----BEGIN PRIVATE KEY-----"},
        {"app/.wh..env": b"", "app/.wh.output": b"", "app/app.py": b"x"},
        env=["API_TOKEN=tajna-wartosc", "PATH=/bin"])
    assert inspect.main([image]) == 1
    output = capsys.readouterr().out
    assert "konfiguracja .env: 1" in output and "dokumenty i dane: 1" in output and "klucze prywatne: 1" in output
    assert "sekrety w konfiguracji obrazu: 1" in output
    assert "Testowy" not in output and "tajna" not in output
    assert inspect.main([image, "--names"]) == 1
    output = capsys.readouterr().out
    assert "Jan_Testowy.pdf" in output and "tajna" not in output


def test_clean_image_and_unreadable_file(tmp_path, capsys):
    clean = _image(tmp_path / "new.tar", {
        "app/app.py": b"x", "app/examples/forms/a.json": b"{}", "usr/share/doc/a.pdf": b"x", "app/.env.example": b"x",
        "app/instance/certificates/signatures/ca.crt": b"-----BEGIN CERTIFICATE-----"})
    assert inspect.main([clean]) == 0
    broken = tmp_path / "broken.tar"
    broken.write_bytes(b"not an image")
    assert inspect.main([str(broken)]) == 2
    broken.write_bytes(_tar({"config.json": b'{"rootfs": {}}', "blobs/sha256/x": b"(\xb5/\xfd zstd"}))
    assert inspect.main([str(broken)]) == 2
