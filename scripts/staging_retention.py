"""Pure staging retention planner. All decisions use the supplied snapshot."""

from collections import defaultdict
from datetime import datetime
import hashlib
import json
import re
import unicodedata


def require(condition):
    if not condition:
        raise ValueError("Unverified staging inventory")


def canonical(value):
    require(isinstance(value, str) and value.startswith("/"))
    require(not any(ord(c) < 32 or ord(c) == 127 or c == chr(92) for c in value))
    require(all(part and part.strip() and part not in (".", "..") for part in value[1:].split("/")))
    return unicodedata.normalize("NFC", value).casefold()


def fingerprint(entries):
    """Order-independent digest of the supplied rows, including their IDs and revisions.

    For one candidate include both the top-level row and all its descendants.
    Never compare a child-only listing against a complete candidate digest.
    """
    rows = sorted(json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                             allow_nan=False) for row in entries)
    return hashlib.sha256(("\n".join(rows) + "\n").encode("ascii")).hexdigest()


def _day(name):
    require(len(name) in (6, 8))
    stamp = datetime.strptime(name, "%y%m%d" if len(name) == 6 else "%Y%m%d")
    return stamp.date()


def plan(config, entries, assessment):
    """Return whole top-level candidates or raise before returning any partial plan.

    Start at or above the upper byte limit. Stop strictly below the lower
    limit. Sort by the oldest file timestamp in each group, then by path.
    A blocked oldest group is never bypassed in favor of newer input.
    """
    require(isinstance(config, dict) and isinstance(assessment, dict))
    require(assessment.get("coverage") == "complete" and assessment.get("protected") == "clear")
    require(assessment.get("checkpoint", "unchecked") in ("match", "unchecked"))
    root = config.get("root")
    canonical(root)
    prefix = root.lower() + "/"
    high, low, keep = (config.get(field) for field in ("high", "low", "keep"))
    require(all(type(n) is int and n > 0 for n in (high, low, keep)) and high > low)
    suffix = config.get("suffix")
    require(isinstance(suffix, str) and suffix.startswith(".") and len(suffix) > 1)

    by_path, groups, occupied = {}, defaultdict(list), set()
    names, ids, dates, populated = set(), set(), {}, set()
    total = 0
    for row in entries:
        require(isinstance(row, dict))
        tag, path, identity = row.get(".tag"), row.get("path_lower"), row.get("id")
        require(tag in ("folder", "file"))
        require(isinstance(identity, str) and identity.strip() and identity == identity.strip())
        key = canonical(path)
        require(path.startswith(prefix) and path == path.lower())
        require(key not in names and identity not in ids)
        names.add(key)
        ids.add(identity)
        if "path_display" in row:
            require(canonical(row["path_display"]) == key)
        if "name" in row:
            require(isinstance(row["name"], str) and "/" not in row["name"])
            require(canonical("/" + row["name"]) == canonical("/" + path.rsplit("/", 1)[1]))
        require(all(row.get(k) is None for k in ("symlink_info", "shortcut_info", "link_target")))
        require(not row.get("is_symlink") and not row.get("is_link"))
        require(row.get("is_downloadable") is not False)
        sharing = row.get("sharing_info") or {}
        require(isinstance(sharing, dict) and not row.get("shared_folder_id") and not sharing.get("read_only"))
        relative = path[len(prefix):]
        top, nested, _ = relative.partition("/")
        require(bool(top))
        groups[top].append(row)
        by_path[path] = row
        if tag == "folder":
            if not nested and re.fullmatch(r"[0-9]{6,8}", top):
                dates[top] = _day(top)
            continue
        size = row.get("size")
        require(type(size) is int and size >= 0)
        modified = row.get("server_modified")
        require(isinstance(modified, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", modified))
        datetime.strptime(modified, "%Y-%m-%dT%H:%M:%SZ")
        total += size
        if nested and size and path.endswith(suffix.lower()):
            populated.add(top)

    # Every ancestor must be explicit. A folder is occupied only when it
    # contains at least one actual file, possibly through nested children.
    for path, row in by_path.items():
        parent = path.rsplit("/", 1)[0]
        while parent != prefix[:-1]:
            require(parent in by_path and by_path[parent][".tag"] == "folder")
            if row[".tag"] == "file":
                occupied.add(parent)
            parent = parent.rsplit("/", 1)[0]
    require(len(dates) >= keep and len(set(dates.values())) == len(dates))
    protected = set(sorted(dates, key=int, reverse=True)[:keep])
    require(protected <= populated)
    # Ambiguous mixed-width date names must never expose the newest inputs.
    require(protected == set(sorted(dates, key=dates.get, reverse=True)[:keep]))
    require(assessment.get("capacity") == ("reached" if total >= high else "below"))
    if total < high:
        return []

    candidates = []
    for top, members in groups.items():
        files = [r for r in members if r[".tag"] == "file"]
        if not files:
            continue
        row = by_path[prefix + top]
        candidates.append({
            "path_lower": row["path_lower"], "id": row["id"], "kind": row[".tag"],
            "size": sum(r["size"] for r in files), "file_count": len(files),
            "oldest": min(r["server_modified"] for r in files),
            "fingerprint": fingerprint(members),
        })
    chosen = []
    for candidate in sorted(candidates, key=lambda c: (c["oldest"], c["path_lower"])):
        if total < low:
            break
        top = candidate["path_lower"][len(prefix):]
        require(top not in protected)
        require(all(r[".tag"] != "folder" or r["path_lower"] in occupied for r in groups[top]))
        chosen.append(candidate)
        total -= candidate["size"]
    require(total < low)
    return chosen
