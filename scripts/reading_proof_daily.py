"""Select one fresh daily MinerU input on the hosted runner, before any paid call."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib, io, json, logging, os, re, shutil, tempfile
from pathlib import Path
import private_workflow_handoff as store
from institution_names import infer_institution_name
from push_portal_translated_to_wechat_drafts import (
    clean_source_report_name,
    translation_volunteer_for_article,
)
import reading_proof_mineru as mineru
from reading_proof_select import KEY, clear, source_file

BANKS = set(
    "高盛 摩根士丹利 摩根大通 汇丰 瑞银 花旗 美银 巴克莱 德意志银行 德银 野村 伯恩斯坦 杰富瑞 麦格理 法兴".split()
)
DOMAINS = """sec.gov federalreserve.gov bls.gov bea.gov treasury.gov eia.gov usgs.gov iea.org imf.org worldbank.org oecd.org bis.org ecb.europa.eu stats.gov.cn pbc.gov.cn hkexnews.hk sse.com.cn szse.cn gold.org silverinstitute.org lme.com cmegroup.com copperalliance.org spglobal.com wsts.org semiconductors.org tsmc.com nvidia.com microsoft.com alphabet.com amazon.com meta.com apple.com samsung.com skhynix.com micron.com asml.com amd.com intel.com goldmansachs.com jpmorgan.com morganstanley.com hds.co.jp jpx.co.jp tesla.com""".split()


def inspect(path, today, day):
    status = json.loads((path.parent / "status.json").read_text())
    filename = Path(status.get("source_original_filename") or status["source_pdf"]).name
    name = clean_source_report_name(filename)
    issuer = infer_institution_name(filename) or status.get("institution_name", "")
    if issuer not in BANKS or not name or status.get("error"):
        return
    if re.search(
        r"semiconductor[ _-]+capital[ _-]+equipment|do we need cuts", name, re.I
    ):
        return
    raw, charts = mineru.load(path.parent)
    if len(raw) < 9000 or len(charts) < 3:
        return
    # Rank using original metadata and the availability of exhibits. No article text.
    score = (
        int(
            bool(
                re.search(
                    r"outlook|strateg|sector|commodit|equity|metals|展望|策略",
                    name,
                    re.I,
                )
            )
        ),
        min(len(charts), 12),
        min(len(raw), 110000),
    )
    return score, dict(
        report=name,
        author=translation_volunteer_for_article(issuer, name),
        institution={"德意志银行": "德银"}.get(issuer, issuer),
        as_of=today.isoformat(),
        domains=DOMAINS,
        figure_count=3,
        source_day=day,
        source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def stage_report(root, dest):
    # Carry only the source and its exhibit bindings, never a previously written article.
    dest.mkdir()
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if p.is_file() and not p.is_symlink() and source_file(rel):
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, out)


def select(base, today, client, bucket, replay=""):
    days = [(today - timedelta(days=delta)).strftime("%y%m%d") for delta in range(7)]
    digest = ""
    if replay:
        match = re.fullmatch(r"([0-9]{6})/([0-9a-f]{64})", replay)
        if match is None:
            raise ValueError("Expected a source day and SHA-256")
        days = [match[1]]
        digest = match[2]
    dest = base / "reading-input"
    metadata = base / "reading-meta.json"
    clear((dest, metadata))
    counts = dict(archives=0, sources=0, eligible=0, errors=0)
    for day in days:
        prefix = f"_workflow-cache/report-generation/v1/{day}/"
        pages = client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=prefix
        )
        rows = [
            r
            for page in pages
            for r in page.get("Contents", [])
            if KEY.fullmatch(r["Key"]) and 0 < r["Size"] < 400 * 1024**2
        ]
        with tempfile.TemporaryDirectory(dir=base) as td:
            best = None
            for j, row in enumerate(sorted(rows, key=lambda x: x["Key"])[:24]):
                root = Path(td) / str(j)
                try:
                    with redirect_stdout(io.StringIO()):
                        store.download_directory(
                            row["Key"], root, client=client, bucket=bucket
                        )
                    counts["archives"] += 1
                except Exception:
                    counts["errors"] += 1
                    continue
                for path in sorted(root.rglob("source_mineru.md")):
                    counts["sources"] += 1
                    try:
                        if digest and hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                            continue
                        result = inspect(path, today, day)
                    except Exception:
                        counts["errors"] += 1
                        continue
                    if result:
                        counts["eligible"] += 1
                        score, meta = result
                        if best is None or score > best[0]:
                            best = score, meta, path.parent
                if best is None or root not in (best[2], *best[2].parents):
                    shutil.rmtree(root)
                if (digest and best) or counts["eligible"] >= 8:
                    break
            if best:
                _, meta, root = best
                stage_report(root, dest)
                raw, charts = mineru.load(dest)
                if (
                    len(charts) < 3
                    or hashlib.sha256(
                        (dest / "source_mineru.md").read_bytes()
                    ).hexdigest()
                    != meta["source_sha256"]
                ):
                    raise ValueError("Incomplete source")
                metadata.write_text(json.dumps(meta, ensure_ascii=False))
                print(
                    json.dumps(
                        dict(**counts, day=day, charts=len(charts), characters=len(raw))
                    ),
                    flush=True,
                )
                return
    print(json.dumps(counts))
    raise ValueError("No recent eligible input")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        select(
            Path(os.environ["RUNNER_TEMP"]),
            datetime.now(timezone(timedelta(hours=8))).date(),
            store.build_r2_client(),
            store.r2_bucket(),
            os.environ.get("READING_REPLAY", ""),
        )
    except Exception as e:
        raise SystemExit("No daily reading input staged: " + type(e).__name__) from None
