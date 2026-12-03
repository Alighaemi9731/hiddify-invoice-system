"""Split encrypted backups for Telegram and reassemble verified uploads."""
import hashlib
import json
import re
from pathlib import Path

from app.services.backup_envelope import CHUNK_BYTES


def _copy(source, target, budget: int):
    digest = hashlib.sha256()
    size = 0
    while size < budget and (chunk := source.read(min(CHUNK_BYTES, budget - size))):
        digest.update(chunk)
        target.write(chunk)
        size += len(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def split(archive: Path, limit: int, name: str) -> list[Path]:
    folder = archive.parent
    prefix = f"{name}.{folder.name.rsplit('-', 1)[-1]}"
    parts = []
    with archive.open("rb") as source:
        count = (archive.stat().st_size + limit - 1) // limit
        for index in range(1, count + 1):
            part = folder / f"{prefix}.part{index:03d}"
            with part.open("wb") as target:
                parts.append({"name": part.name, **_copy(source, target, limit)})
    manifest = folder / f"{prefix}.manifest.json"
    manifest.write_text(json.dumps({"format": 1, "parts": parts}), encoding="utf-8")
    return [folder / p["name"] for p in parts] + [manifest]


def assemble(files: dict[str, Path], output: Path, limit: int) -> None:
    manifests = [p for name, p in files.items() if name.endswith(".manifest.json")]
    if len(manifests) != 1 or manifests[0].stat().st_size > 64 << 10:
        raise ValueError("فهرست قطعه‌های پشتیبان لازم است.")
    manifest = json.loads(manifests[0].read_text())
    prefix = manifests[0].name.removesuffix(".manifest.json")
    parts = manifest.get("parts", []) if isinstance(manifest, dict) and manifest.get("format") == 1 else []
    if not parts or len(parts) != len(files) - 1:
        raise ValueError("مجموعهٔ پشتیبان کامل نیست.")
    consumed = 0
    with output.open("wb") as target:
        for index, part in enumerate(parts, 1):
            name = f"{prefix}.part{index:03d}"
            if not isinstance(part, dict) or part.get("name") != name or name not in files:
                raise ValueError("ترتیب یا نام قطعه معتبر نیست.")
            actual = files[name].stat().st_size
            if not actual or consumed + actual > limit or actual != part.get("size"):
                raise ValueError("اندازهٔ قطعه معتبر نیست.")
            with files[name].open("rb") as source:
                receipt = _copy(source, target, actual)
            if not re.fullmatch(r"[a-f0-9]{64}", str(part.get("sha256"))) or receipt["sha256"] != part["sha256"]:
                raise ValueError("قطعهٔ پشتیبان آسیب دیده است.")
            consumed += actual
