"""Optional, read-only recovery of the December MS equipment report on a Linux runner."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import tarfile
import tempfile
from contextlib import closing

DATES = (("261203", "47147596602"), ("261204", "47373798788"))
SOURCE = "source_mineru.md"
SIDECARS = {
    "source_image_map.json",
    "source_figure_map.json",
    "source_original_figures.json",
}
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".gif", ".bmp"}
MIB = 1024 * 1024


class Deadline(BaseException):
    pass


def expire(*_):
    raise Deadline()


def prefixes():
    for date, run in DATES:
        for shard in (7, 0, 1, 2):
            yield f"_workflow-cache/report-generation/v1/{date}/shard_{shard}/"
        for group in ("xhs", "market-views-available"):
            yield f"_private-workflow-handoff/{group}/{run}/{date}/"


def matches(directory, preview):
    # OCR often separates the sector heading and title with Markdown and a date.
    text = re.sub(r"[^a-z0-9]", "", preview.lower())
    heading = "doweneedcuts" in text and "2027outlook" in text
    sector = "semiconductorcapitalequipment" in text
    bank = "morganstanley" in text
    if directory.name.startswith(
        "0005-40-Morgan-Stanley-Semiconductor-Capital-Equipment-2027-Outlook-Do-we-need-c"
    ) and (sector or bank):
        return True
    if heading and (sector or bank):
        return True
    # Numbering can recur on another day. Allow damaged title OCR only when
    # issuer, sector, publication date and a distinctive title fragment agree.
    numbered = re.search(r"(?<!\\d)0005-40(?!\\d)", directory.name)
    dated = any(
        date in text
        for date in (
            "december22026",
            "2december2026",
            "dec22026",
            "02dec2026",
            "20261202",
            "12022026",
        )
    )
    return bool(numbered and bank and sector and dated and "needcuts" in text)


def recover_archive(blob, dest):
    """Inspect headers and short previews first. Copy regular source files only."""
    with tarfile.open(fileobj=blob, mode="r:gz") as archive:
        files, reports, hits = {}, set(), []
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                not member.isfile()
                or path.is_absolute()
                or ".." in path.parts
                or "\\" in member.name
                or not path.name
            ):
                continue
            if path in files:
                raise ValueError("duplicate member")
            files[path] = member
            if path.name == SOURCE:
                reports.add(path.parent)
                if 0 < member.size <= 32 * MIB:
                    preview = (
                        archive.extractfile(member)
                        .read(65536)
                        .decode("utf-8", "ignore")
                    )
                    if preview.strip() and matches(path.parent, preview):
                        hits.append(path.parent)
        if len(hits) != 1:
            return None
        root = hits[0]
        dest.mkdir(mode=0o700)
        count = total = 0
        for path, member in files.items():
            if next((p for p in path.parents if p in reports), None) != root:
                continue
            rel = path.relative_to(root)
            image = rel.suffix.lower() in IMAGES and not rel.name.startswith(
                "xhs_card_"
            )
            if (
                not image
                and rel.as_posix() not in SIDECARS | {SOURCE}
                and not (
                    rel.parts[0] == "figure_source_evidence" and rel.suffix == ".json"
                )
            ):
                continue
            total += member.size
            if total > 512 * MIB:
                raise ValueError("source too large")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out, MIB)
            count += int(image and member.size > 0)
        return count


def scan(client, bucket, scratch, stats):
    objects = {}
    for prefix in prefixes():
        try:
            pages = client.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=prefix
            )
            for page in pages:
                for row in page.get("Contents", []):
                    key = row["Key"]
                    if key.startswith(prefix) and key.endswith(".tar.gz"):
                        objects[key] = row["Size"]
        except Exception:
            stats["errors"] += 1
    stats["available"] = len(objects)
    for index, key in enumerate(
        sorted(objects, key=lambda k: ("/261203/shard_7" not in k, objects[k]))
    ):
        stats["attempted"] += 1
        try:
            with tempfile.TemporaryFile(dir=scratch) as blob:
                with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as body:
                    shutil.copyfileobj(body, blob, MIB)
                blob.seek(0)
                dest = scratch / str(index)
                count = recover_archive(blob, dest)
            if count is not None:
                (scratch / "ready").mkdir(exist_ok=True)
                dest.rename(scratch / "ready" / str(index))
                if count:
                    return
        except Exception:
            stats["errors"] += 1


def main():
    # Never emit exception messages, object names, report text or SDK diagnostics.
    logging.disable(logging.CRITICAL)
    stats = dict(status="not_found", available=0, attempted=0, errors=0, images=0)
    signal.signal(signal.SIGALRM, expire)
    signal.alarm(172)
    try:
        base = Path(os.environ["RUNNER_TEMP"])
        output = base / "reading-input"
        if output.is_symlink() or output.is_file():
            output.unlink()
        elif output.exists():
            shutil.rmtree(output)
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            scratch = Path(tmp)
            try:
                from private_workflow_handoff import build_r2_client, r2_bucket

                scan(build_r2_client(), r2_bucket(), scratch, stats)
                if stats["errors"]:
                    stats["status"] = "incomplete_search"
            except Deadline:
                stats["status"] = "timeout"
            except Exception:
                stats["status"] = "unavailable"
            ready = list((scratch / "ready").glob("*"))
            if ready:
                chosen = max(ready, key=lambda p: int(p.name))
                stats["images"] = sum(
                    p.suffix.lower() in IMAGES and p.stat().st_size > 0
                    for p in chosen.rglob("*")
                    if p.is_file()
                )
                chosen.rename(output)
                stats["status"] = "restored" if stats["images"] else "text_only"
    except (Exception, Deadline):
        stats["status"] = "unavailable"
    finally:
        signal.alarm(0)
    print(json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
