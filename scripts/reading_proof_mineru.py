"""Collect original MinerU exhibits for an offline reading proof."""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
import re
import shutil
from urllib.parse import unquote

from PIL import Image, ImageOps

from wechat_image_quality import (
    is_article_image_candidate,
    is_publication_furniture_metadata,
)

try:
    import zxingcpp
except ImportError:
    zxingcpp = (
        None  # Offline installations still filter known contact artwork and labels.
    )


NON_CHART = re.compile(
    r"水印|封面|二维码|二維碼|扫码|(?<![a-z])(?:water[-_ ]?mark(?:ed)?|cover(?:[-_ ]?page)?|"
    r"qr(?:[-_ ]?code)?|logo|zsxq|xhs[-_]card|title[-_ ]card|contact[-_ ]card)(?![a-z])",
    re.I,
)
IMAGE = re.compile(
    r"""!\[(?P<alt>[^\]\n]*)\]\(\s*(?P<ref><[^>\n]+>|(?:[^\s()]|\([^()\n]*\))+)(?:\s+["'][^\n]*?["'])?\s*\)"""
    r"""|<img\b(?P<attrs>(?:[^>"']|"[^"]*"|'[^']*')*)>""",
    re.I,
)
ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
ASSET = re.compile(r"assets/source_image_\d+\.(?:png|jpe?g|webp|gif|bmp|tiff?)", re.I)


def _local(root, name):
    if not name or "\x00" in name or "\\" in name or ":" in name:
        return None
    p = Path(name)
    if p.is_absolute() or ".." in p.parts:
        return None
    candidate = root / p
    if candidate.resolve() != candidate or not candidate.is_file():
        return None
    return candidate


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate MinerU map key")
    return result


def _json(root, name):
    if not (root / name).exists() and not (root / name).is_symlink():
        return None
    path = _local(root, name)
    if path is None:
        raise ValueError("Unsafe MinerU map")
    value = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("Invalid MinerU map")
    return value


def _key(ref):
    ref = unquote(
        html.unescape(ref).strip().strip("<>").split("#", 1)[0].split("?", 1)[0]
    )
    return ref.removeprefix("./")


def _bindings(root, digest):
    mapping = _json(root, "source_image_map.json")
    sidecar = _json(root, "source_figure_map.json")
    aliases, captions, excluded = {}, {}, set()
    if mapping is not None:
        if (
            type(mapping.get("version")) is not int
            or mapping["version"] != 1
            or mapping.get("source_sha256") != digest
            or not isinstance(mapping.get("images"), dict)
        ):
            raise ValueError("Invalid or mismatched MinerU image map")
        for ref, target in mapping["images"].items():
            if not ref or not isinstance(target, str) or not ASSET.fullmatch(target):
                raise ValueError("Invalid MinerU asset mapping")
            path = _local(root, target)
            if path is None:
                continue
            # A provider alias is an opaque lookup key. Only its checked target is opened.
            for key in (_key(ref), target):
                if aliases.setdefault(key, path) != path:
                    raise ValueError("Ambiguous MinerU image alias")
            if NON_CHART.search(_key(ref)):
                excluded.add(path)
    if sidecar is not None:
        if sidecar.get("markdown_sha256") != digest:
            raise ValueError("Mismatched MinerU figure map")
        records = {
            r["index"]: r for r in sidecar.get("metadata", {}).get("records", [])
        }
        for item in sidecar["assets"]:
            target = item["path"]
            path = _local(root, target) if ASSET.fullmatch(target) else None
            if path is None:
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
                raise ValueError("Mismatched MinerU figure bytes")
            record = records.get(item["index"], {})
            labels = [
                *record.get("content_captions", []),
                *(r["text"] for r in record.get("captions", [])),
            ]
            captions[path] = " ".join(dict.fromkeys(labels))
            if (
                is_publication_furniture_metadata(record)
                or is_publication_furniture_metadata(item)
                or NON_CHART.search(captions[path])
            ):
                excluded.add(path)
            for key in (_key(item.get("ref", target)), target):
                if aliases.setdefault(key, path) != path:
                    raise ValueError("Conflicting MinerU figure binding")
        excluded.update(set(aliases.values()) - captions.keys())
    return (
        aliases if mapping is not None or sidecar is not None else None,
        captions,
        excluded,
    )


def _has_code(path):
    if zxingcpp is None:
        return False
    with Image.open(path) as image:
        return bool(
            zxingcpp.read_barcodes(
                image.convert("RGB"),
                formats=zxingcpp.BarcodeFormat.QRCode,
                return_errors=True,
            )
        )


def load(root: Path) -> tuple[str, list[dict]]:
    root = root.resolve()
    source = _local(root, "source_mineru.md")
    if source is None:
        raise ValueError("Missing or unsafe MinerU Markdown")
    raw = source.read_bytes()
    markdown = raw.decode("utf-8-sig")
    aliases, captions, excluded = _bindings(root, hashlib.sha256(raw).hexdigest())
    contexts = {}
    for match in IMAGE.finditer(markdown):
        ref, label = match["ref"], match["alt"]
        if ref is None:
            attrs = {
                k.lower(): a or b or c for k, a, b, c in ATTR.findall(match["attrs"])
            }
            ref = attrs.get("src", "")
            label = " ".join(
                attrs.get(k, "") for k in ("alt", "title", "class")
            ).strip()
        key = _key(ref)
        if not key:
            continue
        if aliases is not None:
            path = aliases.get(key)
        else:
            direct = _local(root, key)
            nested = (
                _local(root, "mineru_raw/" + key) if not key.startswith("/") else None
            )
            if direct and nested and direct.read_bytes() != nested.read_bytes():
                raise ValueError("Ambiguous MinerU image path")
            path = direct or nested
        if path is None:
            continue
        if NON_CHART.search(key + " " + html.unescape(label)):
            excluded.add(path)
        before = markdown[max(0, match.start() - 200) : match.start()]
        after = markdown[match.end() : match.end() + 200]
        contexts.setdefault(path, "\n".join((before, label, after)).strip())
    # Unembedded assets have no reliable paragraph location. Preserve only real captions.
    for path in (aliases or {}).values():
        contexts.setdefault(path, "")
    seen, result = set(), []
    for path, context in contexts.items():
        if (
            path in excluded
            or NON_CHART.search(path.name)
            or not is_article_image_candidate(path)
        ):
            continue
        identity = hashlib.sha256(path.read_bytes()).digest()
        if identity in seen or _has_code(path):
            continue
        seen.add(identity)
        result.append(
            dict(
                path=path,
                context="\n".join(filter(None, (captions.get(path), context))),
            )
        )
    return markdown, result


def export_png(path: Path, dest: Path) -> None:
    with Image.open(path) as image:
        if image.format == "PNG":
            image.verify()
            if path.resolve() != dest.resolve():
                shutil.copyfile(path, dest)
            return
        full = ImageOps.exif_transpose(image)
        if full.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "I;16"):
            full = full.convert("RGB")
        full.save(dest, format="PNG")
