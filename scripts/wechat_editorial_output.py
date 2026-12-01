"""Select the publication date and authenticate the WeChat edition of a translation."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
import re

from wechat_account_routing import wechat_publication_date


KC_REFERENCE = re.compile(r"（外部参照[：:]\s*\[([^\]\n]{1,300})\]\(([^\s<>]+)\)）\s*$", re.M)


def protect_kc_references(text):
    """Preserve exact bibliographic labels and destinations through copy editing."""
    citations = {}
    def mask(match):
        prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
        if not re.match(r"^\s*>\s*(?:\*\*)?KC评论[：:]", prefix):
            return match[0]
        from kc_web_evidence import source_url
        if not source_url(match[2]):
            return match[0]
        reference = match[0].rstrip()
        token = "KCREF" + hashlib.sha256(reference.encode()).hexdigest() + "END"
        citations[token] = reference
        return token + match[0][len(reference):]
    masked = KC_REFERENCE.sub(mask, text)
    def restore(edited):
        for token, reference in citations.items():
            edited = edited.replace(token, reference)
        return edited
    return masked, restore


def edition_for_report(directory: Path) -> date | None:
    # An old replay keeps its authenticated source date, including when run today.
    for folder in directory.parents:
        scope = folder.parent
        if (scope.parent.name == "xhs_notes" and scope.name in {"dropbox", "institutions", "consulting", "ark"}
                and re.fullmatch(r"(?:20)?[0-9]{6}", folder.name)):
            return wechat_publication_date(folder.name, scope.name)
    return None


def write_wechat_edition(directory: Path, article: str) -> dict:
    (directory / "wechat_article.md").write_text(article, encoding="utf-8")
    return {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
            for name in ("source_clean.md", "translated.md", "wechat_article.md")}


def translated_wechat_markdown(directory: Path, status=None) -> str:
    sidecar = directory / "wechat_article.md"
    metadata = directory / "translation_status.json"
    if status is None and metadata.is_file():
        status = json.loads(metadata.read_bytes())
    binding = status.get("wechat_edition_files") if isinstance(status, dict) else None
    if binding is None:
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("Unbound WeChat translation edition")
        return (directory / "translated.md").read_text(encoding="utf-8")
    files = {"wechat_article.md", "source_clean.md", "translated.md"}
    if not isinstance(binding, dict) or set(binding) != files:
        raise ValueError("Invalid WeChat translation edition binding")
    article = None
    for name in files:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Bound WeChat edition file unavailable")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != binding[name]:
            raise ValueError("WeChat edition changed after generation")
        if name == "wechat_article.md":
            article = content.decode("utf-8")
    return article
