"""Export only translations of public catalog titles to the shared CI cache."""
import argparse
import json
from pathlib import Path

from portal_report_visibility import member_only_report


def project(cache, catalog):
    public, private = set(), set()
    for row in catalog["items"]:
        (private if member_only_report(row) else public).add(row.get("title"))
    allowed = public - private - {None, ""}
    entries = {
        key: {k: row[k] for k in ("source", "title_zh", "model", "prompt_version")}
        for key, row in cache["entries"].items()
        if row["source"] in allowed and not member_only_report({"title_zh": row["title_zh"]})
    }
    return {"schema_version": cache["schema_version"], "provider": cache["provider"], "entries": entries}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("catalog", type=Path)
    p.add_argument("cache", type=Path)
    args = p.parse_args()
    result = project(json.loads(args.cache.read_bytes()), json.loads(args.catalog.read_bytes()))
    temporary = args.cache.with_suffix(".projected.tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    temporary.replace(args.cache)
