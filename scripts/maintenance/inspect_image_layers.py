"""Look for confidential files in every layer of a Docker image (SEC-040). Read-only, standard library only.

    docker save IMAGE -o image.tar
    python scripts/maintenance/inspect_image_layers.py image.tar

A file deleted by a later layer is still in the image, so the final file system is not enough.
File names may contain names of participants, so only counts are printed; ``--names`` lists the paths.
Exit code: 0 nothing found, 1 something found, 2 the file is not a Docker image.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import re
import sys
import tarfile

SYSTEM = re.compile(r"^(usr|lib|lib64|bin|sbin|etc|var|opt|proc|sys|boot|run|ms-playwright)/")
HARMLESS = re.compile(r"(^|/)(static|templates|system_mail_templates|examples)/|\.env\.example$")
RULES = (
    ("konfiguracja .env", re.compile(r"(^|/)\.env($|\.)")),
    ("klucze prywatne", re.compile(r"\.(key|p12|pfx|jks)$|(^|/)id_(rsa|ed25519|ecdsa)$")),
    ("bazy, zrzuty i kopie", re.compile(r"\.(db|sqlite3?|sql|dump|bak|back)(\.gz)?$|(^|/)backups?/")),
    ("dokumenty i dane", re.compile(r"\.(pdf|csv|xlsx?|docx?|odt|asice?|xades|p7[ms]|zip)$")),
    ("katalogi robocze", re.compile(r"(^|/)(output|data|uploads|storage|instance/(?!certificates/)|graphify-out|\.git|\.venv)/.")),
    ("raporty i logi", re.compile(r"(^|/)pytest[^/]*\.txt$|\.log$")),
)
SECRET_NAME = re.compile(r"(SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE|CREDENTIAL|DATABASE_URL|(^|_)KEYS?$)")
PUBLIC_NAMES = {"GPG_KEY"}  # fingerprint of the Python release key
PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def classify(name: str) -> str | None:
    if SYSTEM.search(name) or HARMLESS.search(name):
        return None
    return next((label for label, rule in RULES if rule.search(name.lower())), None)


def inspect_layer(stream, found) -> int:
    count = 0
    with tarfile.open(fileobj=stream, mode="r|*") as layer:
        for item in layer:
            count += 1
            name = item.name.removeprefix("./")
            if not item.isfile() or name.rsplit("/", 1)[-1].startswith(".wh."):  # marker of a deleted file
                continue
            label = classify(name)
            if label is None and name.endswith((".pem", ".crt", ".cer")) and not SYSTEM.search(name):
                if PRIVATE_KEY.search(layer.extractfile(item).read(1024 * 1024)):
                    label = "klucze prywatne"
            if label:
                found[label].append(name)
    return count


def inspect_config(raw: bytes, found) -> bool:
    """Names of variables that hold a secret, from the environment and build history."""
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict) or "rootfs" not in data:
        return False
    lines = list((data.get("config") or {}).get("Env") or [])
    lines += [str(item.get("created_by") or "") for item in data.get("history") or []]
    names = {name for line in lines for name, value in re.findall(r"\b([A-Z][A-Z0-9_]+)=(\S+)", line)
             if value.strip("\"'") and SECRET_NAME.search(name) and name not in PUBLIC_NAMES}
    found["sekrety w konfiguracji obrazu"] += sorted(names)
    return True


def inspect_image(path: str) -> tuple[int, dict[str, list[str]]]:
    found: dict[str, list[str]] = defaultdict(list)
    layers = configs = 0
    with tarfile.open(path) as image:
        for item in image:
            if not item.isfile() or not item.size:
                continue
            head = image.extractfile(item).read(1)
            if head == b"{":
                configs += item.size < 16 * 1024 * 1024 and inspect_config(image.extractfile(item).read(), found)
                continue
            try:
                inspect_layer(image.extractfile(item), found)
                layers += 1
            except tarfile.ReadError:
                if item.name.startswith("blobs/") or item.name.endswith("layer.tar"):
                    raise  # An unreadable layer (for example zstd) must not count as clean.
    if not layers or not configs:
        raise tarfile.ReadError("no layers or no image configuration")
    return layers, {label: names for label, names in found.items() if names}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archive", help="plik z polecenia docker save")
    parser.add_argument("--names", action="store_true", help="wypisz ścieżki (mogą zawierać dane osobowe)")
    args = parser.parse_args(argv)
    try:
        layers, found = inspect_image(args.archive)
    except (OSError, EOFError, tarfile.TarError) as exc:
        print(f"Nie można sprawdzić obrazu: {exc}", file=sys.stderr)
        return 2
    print(f"Sprawdzone warstwy: {layers}")
    for label, names in found.items():
        print(f"{label}: {len(names)}")
        if args.names:
            print("".join(f"  {name}\n" for name in names), end="")
    print("WYNIK: " + ("znaleziono pliki do oceny" if found else "nic nie znaleziono według reguł"))
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
