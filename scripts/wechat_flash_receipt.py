"""Validate a Flash edition and its original exhibits without writer dependencies."""

import hashlib
import json
from pathlib import Path
import re

FORMAT = "flash-markdown-v1"
MODEL = "deepseek-flash"
RECEIPT = "wechat_flash.json"
TITLE_SOURCE = "deepseek_flash_reading"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def is_flash_edition(directory, status=None):
    if (directory / RECEIPT).exists() or (directory / RECEIPT).is_symlink():
        return True
    if status is None:
        try:
            status = json.loads((directory / "status.json").read_bytes())
        except (OSError, ValueError):
            return False
    return isinstance(status, dict) and status.get("wechat_title_source") == TITLE_SOURCE


def asset_path(root, row):
    digest = row["source_sha256"]
    rel = row["path"]
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not re.fullmatch(
        rf"assets/flash_{digest}\.(?:png|jpg|webp|gif|tif|bmp)", rel
    ):
        raise ValueError("Invalid Flash figure binding")
    path = root / rel
    if path.resolve() != path or _sha(path.read_bytes()) != digest:
        raise ValueError("Flash figure differs from source receipt")
    return path


def load_receipt(root, source_id=None, request_key=None):
    """Validate all archived article and exhibit bytes before accepting a hit."""
    root = Path(root).resolve()
    path = root / RECEIPT
    if path.is_symlink():
        raise ValueError("Invalid Flash receipt path")
    result = json.loads(path.read_text(encoding="utf-8"))
    markdown = result["markdown"]
    if (result["format"] != FORMAT or result["model"] != MODEL
            or not isinstance(markdown, str) or not markdown.startswith("# ")
            or not re.fullmatch(r"[a-f0-9]{64}", result["source_text_sha256"])
            or not re.fullmatch(r"[a-f0-9]{64}", result["source_id"])
            or _sha(markdown.encode()) != result["markdown_sha256"]
            or markdown.splitlines()[0] != "# " + result["title"]
            or (source_id and source_id != result["source_id"])
            or (request_key and request_key != result["request_key"])):
        raise ValueError("Flash report receipt does not match the requested article")
    markers = re.findall(r"(?m)^\[\[FIG[1-3]\]\]$", markdown)
    tokens = [row["token"] for row in result["figures"]]
    if len(tokens) > 3 or tokens != [f"[[FIG{i}]]" for i in range(1, len(tokens) + 1)] or sorted(markers) != tokens:
        raise ValueError("Flash article did not preserve its selected exhibits")
    for row in result["figures"]:
        asset_path(root, row)
    return result
