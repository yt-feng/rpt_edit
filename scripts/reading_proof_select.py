"""Select one exact MinerU source for a manual proof. No sample fallback."""

from contextlib import closing
from datetime import date
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import warnings

from private_workflow_handoff import build_r2_client, r2_bucket
from reading_proof_restore import IMAGES, SIDECARS, SOURCE

MIB = 1024 * 1024
KEY = re.compile(
    r"(?:_workflow-cache/report-generation/v1/(?:[0-9]{6}|[0-9]{8})/shard_[0-9]+/[a-f0-9]{64}"
    r"|_private-workflow-handoff/(?:xhs|market-views-available)/[1-9][0-9]{0,19}/"
    r"(?:[0-9]{6}|[0-9]{8})/shard_[0-9]+)\.tar\.gz"
)
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
FIELDS = {"key", "sha256", "report", "author", "institution", "as_of", "domains", "figure_count"}


def require(condition):
    if not condition:
        raise ValueError("Invalid private proof input")


def unique(pairs):
    values = dict(pairs)
    require(len(values) == len(pairs))
    return values


def parse(raw):
    require(len(raw) <= 16384)
    data = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(data, dict) and set(data) == FIELDS)
    key = data.pop("key")
    require(KEY.fullmatch(key))
    require(re.fullmatch(r"[0-9A-Fa-f]{64}", data["sha256"]))
    data["sha256"] = data["sha256"].lower()
    require(date.fromisoformat(data["as_of"]).isoformat() == data["as_of"])
    for name, limit in (("report", 512), ("author", 128), ("institution", 160)):
        value = data[name]
        require(isinstance(value, str) and 0 < len(value) <= limit)
        require(value.isprintable() and value.strip() == value and "://" not in value)
        require("<" not in value and ">" not in value)
    count = data["figure_count"]
    require(type(count) is int and 1 <= count <= 5)
    domains = data["domains"]
    require(isinstance(domains, list) and 1 <= len(domains) <= 32)
    hosts = []
    for domain in domains:
        require(isinstance(domain, str) and domain.isascii())
        host = domain.lower()
        require(len(host) <= 253 and DOMAIN.fullmatch(host))
        require(host.split(".")[-1] not in {"localhost", "local", "internal", "invalid", "test", "onion"})
        require(host not in hosts)
        hosts.append(host)
    data["domains"] = hosts
    return key, data


def source_file(rel):
    return (
        rel.as_posix() in SIDECARS | {SOURCE}
        or (rel.suffix.lower() in IMAGES and not rel.name.lower().startswith("xhs_card_"))
        or (rel.parts[0] == "figure_source_evidence" and rel.suffix == ".json")
    )


def extract(blob, digest, dest):
    # Scan the entire archive before selecting. A second occurrence is ambiguous
    # even when both copies have identical text, since their charts can differ.
    with tarfile.open(fileobj=blob, mode="r:gz") as archive:
        files, roots, hits = {}, set(), []
        expanded = 0
        for member in archive:
            path = PurePosixPath(member.name)
            require(not path.is_absolute() and ".." not in path.parts and "\\" not in member.name)
            if member.isdir():
                continue
            require(member.isfile() and not member.issparse() and path.name and path not in files)
            expanded += member.size
            require(len(files) < 100000 and 0 <= member.size and expanded <= 8 * 1024 * MIB)
            files[path] = member
            if path.name == SOURCE:
                roots.add(path.parent)
                require(member.size <= 64 * MIB)
                with archive.extractfile(member) as stream:
                    raw = stream.read()
                if hashlib.sha256(raw).hexdigest() == digest:
                    require(raw.decode("utf-8-sig").strip())
                    hits.append(path.parent)
        # tarfile stops at the end marker, before gzip necessarily checks its CRC.
        # Consume ordinary tar padding and reject truncated or appended payloads.
        tail = archive.fileobj.read(MIB + 1)
        require(len(tail) <= MIB and not tail.strip(b"\0"))
        require(len(hits) == 1)
        root = hits[0]
        dest.mkdir(mode=0o700)
        size = 0
        for path, member in files.items():
            if next((p for p in path.parents if p in roots), None) != root:
                continue
            rel = path.relative_to(root)
            if not source_file(rel):
                continue
            size += member.size
            require(size <= 512 * MIB)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out, MIB)
        require(hashlib.sha256((dest / SOURCE).read_bytes()).hexdigest() == digest)


def clear(paths):
    for path in paths:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)


def select():
    runner = os.environ["RUNNER_TEMP"]
    require(Path(runner).is_absolute() and Path(runner).is_dir())
    base = Path(runner)
    outputs = (base / "reading-input", base / "reading-meta.json")
    # A failed reselection must never leave yesterday's sample available.
    clear(outputs)
    key, meta = parse(os.environ["READING_SELECTOR"])
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        stage = Path(tmp)
        with tempfile.TemporaryFile(dir=stage) as blob:
            response = build_r2_client().get_object(Bucket=r2_bucket(), Key=key)
            with closing(response["Body"]) as body:
                while chunk := body.read(MIB):
                    require(blob.tell() + len(chunk) <= 4 * 1024 * MIB)
                    blob.write(chunk)
            require(blob.tell() == response.get("ContentLength", blob.tell()))
            blob.seek(0)
            extract(blob, meta["sha256"], stage / "report")
        metadata = stage / "meta"
        metadata.write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
        metadata.chmod(0o600)
        try:
            (stage / "report").rename(outputs[0])
            metadata.rename(outputs[1])
        except Exception:
            clear(outputs)
            raise


def main():
    # SDK diagnostics and archive exceptions can contain private keys and names.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            select()
    except Exception:
        print("Private report selection failed.")
        return 1
    finally:
        logging.disable(previous)
    print("Private report selected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
