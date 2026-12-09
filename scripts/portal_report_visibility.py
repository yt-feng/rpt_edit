"""Issuer-based publication policy shared by the static site and release tools."""
import json
import re
import unicodedata
from pathlib import Path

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


def retired_report_ids(catalog):
    """An inherited ID remains retired even if a later feed omits or relabels its issuer."""
    marked = catalog.get("retired_report_ids", [])
    if not isinstance(marked, list) or any(not isinstance(i, str) or not i for i in marked):
        raise ValueError("Invalid retired report inventory")
    return set(marked) | {row["id"] for row in catalog.get("items", [])
                          if member_only_report(row) and isinstance(row.get("id"), str) and row["id"]}


FLOOR_PATH = Path(__file__).resolve().parents[1] / "workers/portal-suite-worker/src/retired-report-ids.json"


def retirement_floor(path=None):
    file = Path(path) if path is not None else FLOOR_PATH
    if path is None and not file.exists():
        return set()  # Standalone sparse tools. Production always supplies the required file.
    raw = json.loads(file.read_bytes())
    values = raw.get("retired_report_ids") if isinstance(raw, dict) else raw
    if not isinstance(values, list) or not values or not all(
            isinstance(v, str) and re.fullmatch("[a-f0-9]{24}", v) for v in values):
        raise ValueError("Invalid fixed publisher retirement list")
    return set(values)


def retired_runtime_catalog(catalog, ids=(), slugs=(), chart_ids=()):
    ids = set(ids) | retired_report_ids(catalog)
    return {**public_catalog_projection({**catalog, "retired_report_ids": sorted(ids)}),
            "retired_report_ids": sorted(ids),
            "retired_chart_ids": sorted(set(catalog.get("retired_chart_ids", [])) | set(chart_ids)),
            "member_only_blog_slugs": sorted(set(catalog.get("member_only_blog_slugs", [])) | set(slugs)),
            "member_only_text": {"schema_version": 1, "items": []}}


def public_catalog_projection(catalog):
    blocked = retired_report_ids(catalog)
    items = [item for item in catalog["items"] if item.get("id") not in blocked and not member_only_report(item)]
    return {**{k: v for k, v in catalog.items() if not k.startswith("member_only_") and k not in {"retired_report_ids","retired_chart_ids"}},
            "items": items, "item_count": len(items)}


def public_catalog_bytes(catalog):
    return (json.dumps(public_catalog_projection(catalog), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def filtered_runtime_inputs(catalog_raw, read_search, floor=()):
    """Return only changed private catalog/index bytes. Verified sources are read-only."""
    catalog = json.loads(catalog_raw)
    if not isinstance(catalog.get("items"), list):
        raise ValueError("Invalid private report catalog")
    current = retired_runtime_catalog(catalog, floor)
    result = {}
    if current != catalog:
        result["catalog.json"] = (json.dumps(current, ensure_ascii=False, indent=2) + "\n").encode()
    search = json.loads(read_search())
    if not isinstance(search.get("items"), list):
        raise ValueError("Invalid private report search index")
    allowed = {item["id"] for item in current["items"]}
    rows = [item for item in search["items"] if item.get("id") in allowed]
    if len(search["items"]) != len(rows):
        search.update(items=rows, item_count=len(rows))
        for _ in range(8):
            data = (json.dumps(search, ensure_ascii=False, indent=2) + "\n").encode()
            if "text_storage_size_bytes" not in search or search["text_storage_size_bytes"] == len(data):
                break
            search["text_storage_size_bytes"] = len(data)
        result["search_index.json"] = data
    return result
