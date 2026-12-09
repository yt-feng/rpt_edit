"""Issuer-based publication policy shared by the static site and release tools."""
import json
import re
import unicodedata

_ISSUER = re.compile(r"(?:^|[^a-z0-9])(?:jefferies|jef)(?![a-z0-9])|[杰傑]富瑞|富瑞", re.I)
_PREFIX = re.compile(r"^[\s\d._()\[\]【-]*(?:jefferies|jef|[杰傑]?富瑞)(?![a-z0-9])", re.I)


def _text(value):
    return re.sub(r"[\u200b-\u200d\ufeff]", "", unicodedata.normalize("NFKC", str(value or ""))).strip()


def member_only_report(row):
    if not isinstance(row, dict):
        return False
    return (any(_ISSUER.search(_text(row.get(key))) for key in
                ("bank_code", "bank_name", "bank", "institution", "institution_name", "institution_cn",
                 "institution_en", "publisher", "broker", "org", "orgName", "securities"))
            or any(_PREFIX.match(_text(row.get(key))) for key in
                   ("filename", "title", "title_zh", "title_cn", "title_en", "report_title",
                    "display_title", "source_report_name")))


def public_catalog_projection(catalog):
    items = [item for item in catalog["items"] if not member_only_report(item)]
    return {**{k: v for k, v in catalog.items() if k not in {"member_only_blog_slugs", "member_only_text"}}, "items": items, "item_count": len(items)}


def public_catalog_bytes(catalog):
    return (json.dumps(public_catalog_projection(catalog), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
