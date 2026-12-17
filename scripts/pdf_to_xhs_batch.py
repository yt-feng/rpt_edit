#!/usr/bin/env python3
"""Repo PDFs -> MinerU -> Xiaohongshu cards/notes + WeChat teaser articles."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from institution_names import ensure_title_has_institution, infer_institution_name
except Exception:  # pragma: no cover
    def ensure_title_has_institution(title: str, _institution: str) -> str:
        return title

    def infer_institution_name(*_values: Any) -> str:
        return ""

from wechat_title_optimizer import (
    build_filename_title_repair_prompt,
    build_filename_title_translation_prompt,
    decide_filename_anchored_title,
    ensure_publishable_neutral_title,
    extract_title_candidates,
)
from sensitive_content_guard import sanitize_wechat_stock_language
from wechat_jefferies import SKIP_REASON as JEFFERIES_SKIP_REASON, jefferies_wechat_match
from wechat_editorial_output import (SOURCE_TRANSLATOR, attributed_excerpt, completed_commentary,
                                    edition_for_report, source_excerpt_prompt)
from wechat_article_quality import (
    WECHAT_ARTICLE_BLOCKERS,
    WECHAT_EDITOR_SYSTEM_PROMPT,
    audit_wechat_article_markdown,
    compose_wechat_editor_prompt,
    sanitize_wechat_article_markdown,
)
from deepseek_http import deepseek_api_keys_from_env, request_with_key_fallback
from wechat_editorial_binding import bind_generated_article
from mineru_task_ledger import R2Store, digest, exact_json, from_environment, input_sources, schema_v1, LedgerError, DefinitiveAuthRejection, DefinitiveQuotaRejection, ProviderTransportError, ProviderProtocolError
from mineru_result_cache import OPTIONS as CACHE_OPTIONS, SUPPORTED_SCOPES, ResultCache, ResultCacheError
from mineru_daily_result_cache import persist_authentication
from mineru_daily_result_transport import download_result
from mineru_completed_child_reuse import result_lineage, reuse_completed_children
from mineru_figure_sources import FigureSourceError
from consume_legacy_mineru import ConsumerError, NetworkStop, download_once, safe_unzip, valid_url

MINERU_BASE_URL = "https://mineru.net"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
DONE_STATES = {"done", "success", "completed"}
XHS_CANVAS_SIZE = (1080, 1440)
XHS_BG_COLOR = (9, 31, 64)
XHS_CARD_COLOR = (255, 255, 255)
XHS_WATERMARK = "KC桌面"
CHART_FILENAME_RE = re.compile(r"(?:chart|figure|fig|exhibit|table|graph|plot|source_image)", re.I)
NON_CHART_FILENAME_RE = re.compile(r"(?:avatar|author|headshot|portrait|profile|logo|cover|hero|banner|photo)", re.I)


def log(message: str) -> None:
    print(message, flush=True)


def slug(value: str) -> str:
    value = Path(value).name
    value = re.sub(r"\.pdf$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return value[:80] or "report"


def split_secret_tokens(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in re.split(r"[\n,;]+", value) if part.strip()]


def mineru_tokens_from_env() -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    seen: set[str] = set()
    numbered_names = sorted(
        (
            env_name
            for env_name in os.environ
            if re.fullmatch(r"MINER_U_\d+", env_name)
        ),
        key=lambda name: int(name.rsplit("_", 1)[1]),
    )
    for env_name in ["MINER_U_KEYS", "MINER_U", *numbered_names, "MINERU_API_KEY"]:
        parts = split_secret_tokens(os.getenv(env_name))
        for index, token in enumerate(parts, 1):
            if token in seen:
                continue
            seen.add(token)
            label = env_name if len(parts) == 1 else f"{env_name}_{index}"
            tokens.append((label, token))
    if tokens:
        try:
            offset = int(os.getenv("MINER_U_TOKEN_OFFSET", "0")) % len(tokens)
        except ValueError:
            offset = 0
        tokens = tokens[offset:] + tokens[:offset]
    return tokens


def parse_json_response(response: requests.Response, label: str) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception as exc:
        raise RuntimeError(f"{label}: HTTP {response.status_code}, non-json response: {response.text[:500]}") from exc
    code = data.get("code")
    if response.status_code >= 400 or code not in (None, 0, "0"):
        raise RuntimeError(f"{label}: HTTP {response.status_code}, response={json.dumps(data, ensure_ascii=False)[:1000]}")
    return data


def find_pdfs(input_dir: Path, output_dir: Path) -> list[Path]:
    if not input_dir.exists():
        raise RuntimeError(f"Input folder does not exist: {input_dir}")
    output_dir = output_dir.resolve()
    return sorted(p for p in input_dir.rglob("*.pdf") if p.is_file() and output_dir not in p.resolve().parents)


def download_and_unzip(url: str, result_dir: Path) -> None:
    result_dir.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, timeout=300)
    response.raise_for_status()
    with zipfile.ZipFile(BytesIO(response.content)) as zf:
        zf.extractall(result_dir)


class ResultCertificateExpired(NetworkStop):
    """Strict HTTPS rejected the official result CDN before any bytes were read."""


def download_source_result(url, scope):
    if scope not in {'institution', 'consulting'}:
        return download_result(url, strict_downloader=download_once)
    # These workflows can use the verified original PDF. Never enter the
    # separate daily workflow's certificate recovery path for their ZIPs.
    try:
        return download_once(url), None
    except NetworkStop as error:
        if error.args != ('tls_certificate_expired',):
            raise
        from mineru_pinned_result_transport import fixed_result_uri, PinnedTransportError
        try:
            fixed_result_uri(url)  # Only validate the same exact origin, without connecting.
        except PinnedTransportError:
            raise NetworkStop('fixed_result_origin_required') from None
        raise ResultCertificateExpired('tls_certificate_expired') from None


def reuse_segmented_originals(ledger, sources, plans, workspace, result_cache, *, timeout, interval):
    """GET-only effective coverage; an original provider failure remains a failure."""
    from mineru_completed_child_reuse import _controller, read_completed_batch
    from mineru_page_segments import preflight_segment_claims, run_segments
    from mineru_terminal_recovery import page_limit_failure
    from mineru_task_ledger import DONE, FAILED, encoded
    selected, groups, snapshots, segment_tasks = {}, {}, {}, {}
    deadline = ledger.clock() + timeout
    for path, source in sources:
        binding = ledger.bind(path, source); sid = binding['id']
        key = 'sources/' + sid; claim, _ = ledger.store.get(key)
        if (not schema_v1(claim) or not exact_json(claim.get('binding'), binding)
                or not isinstance(claim.get('batch_key'), str)):
            raise LedgerError('Completed-child source claim mismatch')
        root, _ = ledger._read_batch(claim['batch_key'])
        if (root['state'] not in {'accepted', 'uploaded', 'terminal'} or not root.get('batch_id')
                or 'recovery_parent' in root or sum(exact_json(item,binding) for item in root['files']) != 1):
            raise LedgerError('Completed-child original task mismatch')
        selected[sid] = (Path(path), source, binding); groups[root['key']] = root
        snapshots[key] = encoded(claim); snapshots[root['key']] = encoded(root)
    for root in groups.values():
        terminal, key, control = _controller(ledger,root)
        snapshots[key] = encoded(control)
        for entry in (control or {}).get('children', []):
            child, _ = terminal._child(root,key,entry,create=False)
            if child is None or child['state'] not in {'accepted','uploaded','terminal'} or not child.get('batch_id'):
                raise LedgerError('Page segments: original child submission unresolved')
    for sid, plan in plans.items():
        if sid in selected:
            segment_tasks[sid] = preflight_segment_claims(ledger,plan,required=False)
    resolved, batches, gets = {}, [], 0
    for root in groups.values():
        rows, counts = read_completed_batch(ledger,root)
        gets += counts.pop('provider_gets'); counts.pop('provider_posts'); counts.pop('reused_sources')
        batches.append(counts); resolved.update(rows)
    original = {key: sum(row[key] for row in batches) for key in ('completed','failed','pending')}
    deliveries = {}
    for sid, (path, source, binding) in selected.items():
        row = resolved.get(sid)
        if row is None or not page_limit_failure(row) or sid not in segment_tasks:
            continue
        tasks = segment_tasks[sid]
        if not all(task is not None and task['state'] in {'accepted','uploaded','terminal'} and task.get('batch_id')
                   for task in tasks):
            continue  # Existing provider failure stays incomplete until reviewed recovery.
        if result_cache is None:
            raise LedgerError('Page segments: durable result cache required')
        budget = deadline - ledger.clock()
        if budget <= 0:
            raise LedgerError('Page segments: execution deadline reached')
        assembled = run_segments(ledger,path,source,Path(workspace)/sid,result_cache=result_cache,
            downloader=lambda url: download_source_result(url, ledger.scope),
            timeout=budget,interval=interval,allow_new=False)
        deliveries[sid] = {'state':'segmented_complete','data_id':sid,'_segment_delivery':assembled}
    for key, expected in snapshots.items():
        if encoded(ledger.store.get(key)[0]) != expected:
            raise LedgerError('Completed-child accepted snapshot changed')
    for path, source, binding in selected.values():
        if not exact_json(ledger.bind(path,source),binding):
            raise LedgerError('Completed-child source bytes changed')
    effective = {sid: row for sid,row in resolved.items() if str(row.get('state','')).lower() in DONE}
    effective.update(deliveries)
    # Every member of every original root must be covered, including unselected
    # members; selecting the four healthy siblings cannot bypass a failed fifth.
    ready = all(all(item['id'] in effective for item in root['files']) for root in groups.values())
    completed = sum(sid in effective for sid in selected)
    failed = sum(sid not in effective and str(resolved.get(sid,{}).get('state','')).lower() in FAILED for sid in selected)
    summary = {'requested':len(sources),'completed':completed,'failed':failed,'pending':len(sources)-completed-failed,
        'batch_keys':list(groups),'provider_posts':0,'provider_gets':gets,'original_batches':batches,
        'original_outcomes':original,'ready_for_generation':ready,
        'source_delivery_counts':{'provider':completed-len(deliveries),'page_segments':len(deliveries)}}
    return ([(path,effective[sid]) for sid,(path,_,_) in selected.items()] if ready else []),summary


def run_source_batch(ledger, sources, *, timeout, interval=15, queue_budget=600, result_cache=None):
    """Resolve original PDFs, keeping physically split delivery distinct from provider rows."""
    from mineru_page_segments import prepare_segments, preflight_segment_claims, run_segments, SegmentArchive
    if result_cache is None and isinstance(ledger.store, R2Store):
        result_cache = ResultCache.single_attempt(ledger.store.client, ledger.store.bucket)
    archive = SegmentArchive(result_cache.client, result_cache.bucket) if result_cache is not None else None
    deadline = ledger.clock() + timeout
    def remaining():
        value = deadline - ledger.clock()
        if value <= 0:
            raise LedgerError('Page segments: execution deadline reached')
        return value
    with tempfile.TemporaryDirectory(prefix='mineru-batch-segments-') as temporary:
        plans, normal, segmented, existing_long = {}, [], [], set()
        for path, source in sources:
            binding = ledger.bind(path, source)
            plan = prepare_segments(ledger, path, source, Path(temporary) / binding['id'],
                                    allow_plan_write=not ledger.forbid_new_submissions, archive=archive)
            claim, _ = ledger.store.get('sources/' + binding['id'])
            # Existing original failures retain their complete provider admission
            # gate. The full-source recovery adapter resolves them via segments.
            if plan is not None:
                plans[binding['id']] = plan
            if plan is None or claim is not None:
                normal.append((path, source))
                if plan is not None:
                    existing_long.add(binding['id'])
            else:
                plans[binding['id']] = plan
                segmented.append((path, source, binding))
        if segmented:
            from mineru_completed_child_reuse import _controller
            for path, source in normal:
                binding = ledger.bind(path,source)
                claim, _ = ledger.store.get('sources/'+binding['id'])
                if claim is None:
                    continue
                if not schema_v1(claim) or not exact_json(claim.get('binding'),binding):
                    raise LedgerError('Source claim binding mismatch')
                root, _ = ledger._read_batch(claim['batch_key'])
                if sum(exact_json(item,binding) for item in root['files']) != 1:
                    raise LedgerError('Completed-child original task mismatch')
                terminal, key, control = _controller(ledger,root)
                for entry in (control or {}).get('children',[]):
                    child, _ = terminal._child(root,key,entry,create=False)
                    if child is None or child['state'] not in {'accepted','uploaded','terminal'} or not child.get('batch_id'):
                        raise LedgerError('Page segments: original child submission unresolved')
        for plan in plans.values():
            preflight_segment_claims(ledger, plan, required=ledger.forbid_new_submissions)
        if existing_long:
            claimed, fresh = [], []
            for path, source in normal:
                binding = ledger.bind(path,source)
                claim, _ = ledger.store.get('sources/'+binding['id'])
                (fresh if claim is None else claimed).append((path,source))
            results, summary = reuse_segmented_originals(ledger,claimed,plans,temporary,result_cache,
                timeout=remaining(),interval=interval)
            if fresh:
                fresh_results, fresh_summary = ledger.run(fresh,timeout=remaining(),interval=interval,queue_budget=queue_budget)
                ready = summary['ready_for_generation'] and fresh_summary['ready_for_generation']
                summary['requested'] += fresh_summary['requested']
                for key in ('completed','failed','pending','provider_posts'):
                    summary[key] += fresh_summary[key]
                summary['batch_keys'].extend(fresh_summary['batch_keys'])
                summary['original_batches'].extend(fresh_summary['original_batches'])
                for key in ('completed','failed','pending'):
                    summary['original_outcomes'][key] += fresh_summary[key]
                summary['source_delivery_counts']['provider'] += fresh_summary['completed']
                summary['ready_for_generation'] = ready
                results = results+fresh_results if ready else []
        elif normal:
            results, summary = ledger.run(normal, timeout=remaining(), interval=interval, queue_budget=queue_budget)
            results, summary = reuse_completed_children(ledger, normal, results, summary)
        else:
            results, summary = [], {'requested': 0, 'completed': 0, 'failed': 0, 'pending': 0,
                'batch_keys': [], 'provider_posts': 0, 'original_batches': [], 'ready_for_generation': True}
        if not segmented:
            return results, summary
        if result_cache is None:
            if not isinstance(ledger.store, R2Store):
                raise LedgerError('Page segments: durable result cache required')
            result_cache = ResultCache.single_attempt(ledger.store.client, ledger.store.bucket)
        original_outcomes = summary.get('original_outcomes',
            {key: summary[key] for key in ('completed', 'failed', 'pending')})
        previous_delivery = summary.get('source_delivery_counts',
            {'provider':summary['completed'],'page_segments':0})
        deliveries = []
        for path, source, binding in segmented:
            assembled = run_segments(ledger, path, source, Path(temporary) / binding['id'],
                result_cache=result_cache,
                downloader=lambda url: download_source_result(url, ledger.scope),
                timeout=remaining(), interval=interval, allow_new=not ledger.forbid_new_submissions)
            summary['provider_posts'] += assembled['provider_posts']
            deliveries.append((Path(path), {'state': 'segmented_complete', 'data_id': binding['id'],
                '_segment_delivery': assembled}))
        summary.update(requested=len(sources), completed=summary['completed'] + len(deliveries),
            original_outcomes=original_outcomes,
            source_delivery_counts={'provider':previous_delivery['provider'],
                'page_segments':previous_delivery['page_segments']+len(deliveries)})
        # A complete derived PDF cannot release a missing member of another root.
        return (results + deliveries if summary['ready_for_generation'] else []), summary


def result_cache_contexts(ledger, sources, results):
    """Read exact original or verified recovery contexts for selected source rows."""
    if (not isinstance(ledger.store, R2Store) or ledger.scope not in SUPPORTED_SCOPES
            or (ledger.scope in {'institution', 'consulting'} and not exact_json(ledger.options, CACHE_OPTIONS))):
        return None, {}
    cache = ResultCache.single_attempt(ledger.store.client, ledger.store.bucket)
    contexts = {}
    for path, source in sources:
        if results.get(Path(path), {}).get('state') == 'segmented_complete':
            continue
        binding = ledger.bind(path, source)
        claim, _ = ledger.store.get('sources/' + binding['id'])
        if (not schema_v1(claim) or not exact_json(claim.get('binding'), binding)
                or not isinstance(claim.get('batch_key'), str)):
            raise ResultCacheError('cache_original_claim')
        batch, _ = ledger._read_batch(claim['batch_key'])
        if ('recovery_parent' in batch or batch['state'] not in {'accepted', 'uploaded', 'terminal'}
                or not batch.get('batch_id')
                or sum(exact_json(item, binding) for item in batch['files']) != 1
                or not isinstance(results.get(Path(path)), dict)
                or results[Path(path)].get('data_id') != binding['id']):
            raise ResultCacheError('cache_original_task')
        lineage = result_lineage(ledger, binding, batch, results[Path(path)])
        contexts[Path(path).resolve()] = (binding, lineage)
    return cache, contexts


def download_cached_result(pdf_path, row, raw_dir, cache, contexts):
    context = contexts.get(Path(pdf_path).resolve())
    if not isinstance(context, tuple) or len(context) != 2:
        raise ResultCacheError('cache_source_context')
    binding, lineage = context
    raw = Path(pdf_path).read_bytes()
    if (len(raw) != binding['size'] or digest(raw) != binding['sha256']
            or row.get('data_id') != binding['id']):
        raise ResultCacheError('cache_source_changed')
    valid_url(row['full_zip_url'])
    payload = cache.get(binding, lineage)
    cache_hit = payload is not None
    authentication = None
    if not cache_hit:
        payload, authentication = download_source_result(row['full_zip_url'], binding['scope'])
    # Never merge a new extraction into an old raw directory. Validate and
    # persist the complete archive before releasing text to paid generation.
    with tempfile.TemporaryDirectory(prefix='.mineru-result-', dir=raw_dir.parent) as temporary:
        stage = Path(temporary) / 'raw'
        safe_unzip(payload, stage)
        if not cache_hit:
            if authentication is not None:
                persist_authentication(cache, binding, lineage, payload, authentication)
            cache.put(binding, lineage, payload)
        if raw_dir.is_symlink():
            raise ResultCacheError('cache_raw_symlink')
        if raw_dir.exists():
            shutil.rmtree(raw_dir)
        stage.replace(raw_dir)


def find_markdown(result_dir: Path) -> Path | None:
    candidates = list(result_dir.rglob("full.md")) or list(result_dir.rglob("*.md"))
    return max(candidates, key=lambda path: path.stat().st_size) if candidates else None


def load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    # The optional system-font download can time out. PyMuPDF already bundles a
    # CJK font, so covers must keep Chinese glyphs instead of using Latin-only
    # DejaVu/default box glyphs. The bundled fallback has one regular weight.
    return ImageFont.truetype(BytesIO(fitz.Font("cjk").buffer), size)


def load_kai_font(size: int):
    candidates = [
        "/usr/share/fonts/truetype/arphic/ukai.ttc",
        "/usr/share/fonts/opentype/arphic/ukai.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return load_font(size, bold=False)


def safe_open_image(path: Path) -> Image.Image | None:
    try:
        return Image.open(path).convert("RGB")
    except Exception as exc:
        log(f"Skip unreadable image {path}: {exc}")
        return None


def image_edge_density(image: Image.Image) -> float:
    gray = image.convert("L").resize((96, 96))
    pixels = list(gray.getdata())
    edges = 0
    total = 0
    width = 96
    for y in range(95):
        row = y * width
        next_row = (y + 1) * width
        for x in range(95):
            current = pixels[row + x]
            if abs(current - pixels[row + x + 1]) > 26 or abs(current - pixels[next_row + x]) > 26:
                edges += 1
            total += 1
    return edges / max(1, total)


def chart_image_score(path: Path, *, filename_hint: str | None = None) -> tuple[int, str]:
    image = safe_open_image(path)
    if image is None:
        return -100, "unreadable"
    width, height = image.size
    area = width * height
    ratio = width / max(1, height)
    if width < 320 or height < 180 or area < 100_000:
        return -100, f"too_small:{width}x{height}"

    score = 0
    reasons: list[str] = []
    name = path.name if filename_hint is None else filename_hint
    if CHART_FILENAME_RE.search(name):
        score += 2
        reasons.append("chart_filename")
    if NON_CHART_FILENAME_RE.search(name):
        score -= 4
        reasons.append("non_chart_filename")
    if 1.05 <= ratio <= 3.8:
        score += 1
        reasons.append("chart_ratio")
    if 0.72 <= ratio <= 1.35 and not CHART_FILENAME_RE.search(name):
        score -= 3
        reasons.append("square_without_chart_hint")
    if ratio < 0.38 or ratio > 4.8:
        score -= 3
        reasons.append(f"odd_ratio:{ratio:.2f}")
    density = image_edge_density(image)
    if density >= 0.10:
        score += 2
        reasons.append(f"edge:{density:.2f}")
    elif density < 0.045:
        score -= 2
        reasons.append(f"low_edge:{density:.2f}")
    stat = ImageStat.Stat(image.convert("L").resize((80, 80)))
    if stat.stddev and stat.stddev[0] > 34:
        score += 1
        reasons.append("contrast")
    if area >= 350_000:
        score += 1
        reasons.append("large")
    return score, ",".join(reasons)


def select_chart_images(images: list[Path], max_images: int) -> list[Path]:
    scored: list[tuple[int, int, Path, str]] = []
    for path in images:
        score, reason = chart_image_score(path)
        if score >= 3:
            scored.append((score, path.stat().st_size, path, reason))
        else:
            log(f"Skip non-chart visual asset {path.name}: score={score};{reason}")
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [path for _score, _size, path, _reason in scored[:max_images]]


def draw_centered_text(draw: ImageDraw.ImageDraw, text: str, y: int, font: ImageFont.ImageFont, fill: tuple[int, int, int, int] | tuple[int, int, int], max_chars: int = 12, line_gap: int = 18) -> int:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return y
    lines = [text[i : i + max_chars] for i in range(0, len(text), max_chars)]
    for line in lines[:4]:
        bbox = draw.textbbox((0, 0), line, font=font)
        x = (XHS_CANVAS_SIZE[0] - (bbox[2] - bbox[0])) // 2
        draw.text((x, y), line, font=font, fill=fill)
        y += bbox[3] - bbox[1] + line_gap
    return y


def draw_portal_watermark(draw: ImageDraw.ImageDraw) -> None:
    watermark_font = load_kai_font(38)
    bbox = draw.textbbox((0, 0), XHS_WATERMARK, font=watermark_font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(((XHS_CANVAS_SIZE[0] - text_w) // 2, XHS_CANVAS_SIZE[1] - text_h - 46), XHS_WATERMARK, font=watermark_font, fill=(226, 234, 246, 150))


def draw_title_card(title: str, target_path: Path) -> None:
    """Create the first Xiaohongshu card with the report title."""
    canvas = Image.new("RGB", XHS_CANVAS_SIZE, XHS_BG_COLOR).convert("RGBA")
    draw = ImageDraw.Draw(canvas)

    title = re.sub(r"[《》#>*\-]+", "", title).strip() or "研报速览"
    title_font = load_font(78, bold=True)
    subtitle_font = load_font(34, bold=False)
    small_font = load_kai_font(32)

    # Soft title card block.
    block = (92, 430, 988, 860)
    shadow = Image.new("RGBA", XHS_CANVAS_SIZE, (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle((block[0] + 12, block[1] + 18, block[2] + 12, block[3] + 18), radius=44, fill=(0, 0, 0, 90))
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    canvas = Image.alpha_composite(canvas, shadow)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(block, radius=44, fill=(255, 255, 255, 232))

    draw_centered_text(draw, title, 545, title_font, fill=(15, 29, 48, 255), max_chars=9, line_gap=20)
    subtitle = "研报图表速览"
    bbox = draw.textbbox((0, 0), subtitle, font=subtitle_font)
    draw.text(((XHS_CANVAS_SIZE[0] - (bbox[2] - bbox[0])) // 2, 770), subtitle, font=subtitle_font, fill=(78, 93, 112, 255))

    hint = "向右滑动查看图表 →"
    bbox = draw.textbbox((0, 0), hint, font=small_font)
    draw.text(((XHS_CANVAS_SIZE[0] - (bbox[2] - bbox[0])) // 2, 1068), hint, font=small_font, fill=(218, 230, 246, 190))
    draw_portal_watermark(draw)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(target_path, quality=94)


def draw_chart_badge(draw: ImageDraw.ImageDraw, number: int) -> None:
    badge_font = load_font(40, bold=True)
    cx, cy, r = 102, 100, 44
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255, 230))
    text = str(number)
    bbox = draw.textbbox((0, 0), text, font=badge_font)
    draw.text((cx - (bbox[2] - bbox[0]) / 2, cy - (bbox[3] - bbox[1]) / 2 - 4), text, font=badge_font, fill=(9, 31, 64, 255))


def draw_next_arrow(draw: ImageDraw.ImageDraw) -> None:
    arrow_font = load_font(70, bold=True)
    arrow = "→"
    bbox = draw.textbbox((0, 0), arrow, font=arrow_font)
    x = XHS_CANVAS_SIZE[0] - 112
    y = XHS_CANVAS_SIZE[1] // 2 - (bbox[3] - bbox[1]) // 2
    draw.rounded_rectangle((x - 18, y - 12, x + 74, y + 82), radius=32, fill=(255, 255, 255, 42))
    draw.text((x, y), arrow, font=arrow_font, fill=(226, 234, 246, 210))


def draw_xhs_chart_card(image: Image.Image, target_path: Path, chart_number: int, show_next_arrow: bool) -> None:
    """Pad source chart on a clean deep-blue 1080x1440 canvas with chart number and optional right arrow."""
    canvas = Image.new("RGB", XHS_CANVAS_SIZE, XHS_BG_COLOR)
    image = ImageOps.contain(image.convert("RGB"), (930, 1120), method=Image.Resampling.LANCZOS)
    image_x = (XHS_CANVAS_SIZE[0] - image.width) // 2
    image_y = (XHS_CANVAS_SIZE[1] - image.height) // 2 - 28
    image_y = max(118, image_y)

    margin = 28
    card_box = (
        max(36, image_x - margin),
        max(110, image_y - margin),
        min(XHS_CANVAS_SIZE[0] - 36, image_x + image.width + margin),
        min(XHS_CANVAS_SIZE[1] - 150, image_y + image.height + margin),
    )

    canvas_rgba = canvas.convert("RGBA")
    shadow = Image.new("RGBA", XHS_CANVAS_SIZE, (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle((card_box[0] + 10, card_box[1] + 14, card_box[2] + 10, card_box[3] + 14), radius=34, fill=(0, 0, 0, 80))
    shadow = shadow.filter(ImageFilter.GaussianBlur(16))
    canvas_rgba = Image.alpha_composite(canvas_rgba, shadow)

    draw = ImageDraw.Draw(canvas_rgba)
    draw.rounded_rectangle(card_box, radius=32, fill=XHS_CARD_COLOR)
    canvas_rgba.paste(image.convert("RGBA"), (image_x, image_y))
    draw_chart_badge(draw, chart_number)
    if show_next_arrow:
        draw_next_arrow(draw)
    draw_portal_watermark(draw)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    canvas_rgba.convert("RGB").save(target_path, quality=94)


def pad_image_for_xhs(source_path: Path, target_path: Path, chart_number: int, show_next_arrow: bool) -> bool:
    image = safe_open_image(source_path)
    if image is None:
        return False
    draw_xhs_chart_card(image, target_path, chart_number=chart_number, show_next_arrow=show_next_arrow)
    return True


def render_pdf_page_cards(pdf_path: Path, assets_dir: Path, max_pages: int, title: str) -> list[str]:
    cards: list[str] = []
    draw_title_card(title, assets_dir / "xhs_card_01.png")
    cards.append("assets/xhs_card_01.png")
    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        log(f"Cannot open PDF for fallback image cards: {pdf_path}: {exc}")
        return cards
    try:
        page_count = min(max_pages, len(doc))
        for index in range(page_count):
            pix = doc[index].get_pixmap(matrix=fitz.Matrix(1.8, 1.8), alpha=False)
            image = Image.open(BytesIO(pix.tobytes("png"))).convert("RGB")
            target = assets_dir / f"xhs_card_{index + 2:02d}.png"
            draw_xhs_chart_card(image, target, chart_number=index + 1, show_next_arrow=index < page_count - 1)
            cards.append(str(target.relative_to(assets_dir.parent)))
    finally:
        doc.close()
    return cards


def write_source_image_map(result_dir: Path, assets_dir: Path, copied_images: list[tuple[Path, Path]], *,
                           provider_references: dict[str, str] | None = None) -> None:
    """Preserve original Markdown references after private handoff drops raw OCR."""
    import hashlib

    report_dir = assets_dir.parent
    markdown_path = find_markdown(result_dir)
    references: dict[str, str] = {}
    ambiguous: set[str] = set()
    for image, target in copied_images:
        asset = target.relative_to(report_dir).as_posix()
        relative = image.relative_to(result_dir).as_posix()
        aliases = {relative, f"mineru_raw/{relative}"}
        if markdown_path:
            aliases.add(Path(os.path.relpath(image, markdown_path.parent)).as_posix())
        for reference in aliases:
            if reference in references and references[reference] != asset:
                ambiguous.add(reference)
            references[reference] = asset
    for reference in ambiguous:
        references.pop(reference, None)
    for reference, target in (provider_references or {}).items():
        if reference in references and references[reference] != target:
            raise ValueError("Conflicting provider image reference")
        references[reference] = target
    source = report_dir / "source_mineru.md"
    payload = {
        "version": 1,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else "",
        "images": references,
    }
    (report_dir / "source_image_map.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def create_visual_assets(result_dir: Path, pdf_path: Path, assets_dir: Path, max_images: int, title: str) -> list[str]:
    """Create stable Xiaohongshu image cards.

    xhs_card_01.png is always a title card.
    xhs_card_02.png and later are chart cards with 1/2/3... badges and right arrows until the last chart.
    """
    assets_dir.mkdir(parents=True, exist_ok=True)
    images = [p for p in result_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    cards: list[str] = []
    copied_images: list[tuple[Path, Path]] = []
    write_source_image_map(result_dir, assets_dir, copied_images)

    if images:
        draw_title_card(title, assets_dir / "xhs_card_01.png")
        cards.append("assets/xhs_card_01.png")
        chart_images = select_chart_images(images, max_images)
        if not chart_images:
            log("MinerU images did not look like charts; keeping only the title card and letting downstream AI fill body images.")
            return cards
        total = len(chart_images)
        for index, image in enumerate(chart_images, 1):
            original_target = assets_dir / f"source_image_{index:02d}{image.suffix.lower()}"
            shutil.copy2(image, original_target)
            copied_images.append((image, original_target))
            card_target = assets_dir / f"xhs_card_{index + 1:02d}.png"
            if pad_image_for_xhs(image, card_target, chart_number=index, show_next_arrow=index < total):
                cards.append(str(card_target.relative_to(assets_dir.parent)))
            else:
                cards.append(str(original_target.relative_to(assets_dir.parent)))
    else:
        log("MinerU result contained no standalone chart images; creating title card only.")
        draw_title_card(title, assets_dir / "xhs_card_01.png")
        cards.append("assets/xhs_card_01.png")
    write_source_image_map(result_dir, assets_dir, copied_images)
    return cards


def create_chart_source_assets(result_dir: Path, assets_dir: Path, max_images: int, *,
                               original_pdf_sha256: str | None = None,
                               auth_original_pdf: Path | None = None,
                               markdown_sha256: str | None = None) -> list[str]:
    """Retain source figures and their provider page/caption bindings."""
    from mineru_figure_sources import create_figure_sources

    assets_dir.mkdir(parents=True, exist_ok=True)
    source = assets_dir.parent / "source_mineru.md"
    source_sha = markdown_sha256 or (digest(source.read_bytes()) if source.is_file() else "")
    sidecar = assets_dir.parent / 'source_figure_map.json'
    if sidecar.is_file() and original_pdf_sha256 is not None:
        from mineru_figure_sources import validate_figure_sources
        previous = json.loads(sidecar.read_bytes())
        if previous.get('max_images') == max_images:
            native = assets_dir.parent / 'source_original_figures.json'
            selected = json.loads(native.read_bytes()) if native.is_file() else previous
            existing_images = [row['path'] for row in selected['assets']]
            if auth_original_pdf is not None and digest(Path(auth_original_pdf).read_bytes()) != original_pdf_sha256:
                raise ValueError('original_figure_pdf_binding_mismatch')
            validate_figure_sources(assets_dir.parent, expected_original_sha256=original_pdf_sha256,
                expected_markdown_sha256=source_sha, expected_images=existing_images)
            mapping = json.loads((assets_dir.parent / 'source_image_map.json').read_bytes())
            if (mapping.get('source_sha256') != source_sha
                    or set(mapping.get('images', {}).values()) != set(existing_images)):
                raise ValueError('source_figure_map_binding_mismatch')
            return existing_images
    selection = create_figure_sources(
        result_dir, assets_dir, original_pdf_sha256=original_pdf_sha256,
        markdown_sha256=source_sha, auth_original_pdf=auth_original_pdf,
        max_images=max_images,
    )
    if selection is not None:
        write_source_image_map(result_dir, assets_dir, selection["copied_images"],
                               provider_references=selection["reference_images"])
        if not selection['images'] and auth_original_pdf is not None and max_images > 0:
            # Layout/HTML tables can have no standalone provider bitmap.
            from original_pdf_figures import extract as original_figures, write as write_original_figures
            raw_pdf = Path(auth_original_pdf).read_bytes()
            if digest(raw_pdf) != original_pdf_sha256:
                raise ValueError('original_figure_pdf_binding_mismatch')
            with fitz.open(stream=raw_pdf, filetype='pdf') as document:
                pages = [{'page': index + 1, 'text': page.get_text('text')} for index, page in enumerate(document)]
            evidence, native_images = original_figures(raw_pdf, pages, source_sha256=source_sha, maximum=min(3, max_images))
            if native_images:
                write_original_figures(assets_dir.parent, evidence, native_images)
                return list(native_images)
        return selection["images"]

    # Older cached results without provider metadata keep their previous route.
    images = [p for p in result_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]
    copied: list[str] = []
    copied_images: list[tuple[Path, Path]] = []
    for index, image in enumerate(select_chart_images(images, max_images), 1):
        target = assets_dir / f"source_image_{index:02d}{image.suffix.lower()}"
        shutil.copy2(image, target)
        copied_images.append((image, target))
        copied.append(str(target.relative_to(assets_dir.parent)))
    write_source_image_map(result_dir, assets_dir, copied_images)
    return copied


def trim_source_text(source_text: str, prompt_chars: int) -> str:
    source_text = re.sub(r"\n{3,}", "\n\n", source_text).strip()
    if len(source_text) > prompt_chars:
        head_len = int(prompt_chars * 0.72)
        tail_len = int(prompt_chars * 0.22)
        source_text = source_text[:head_len] + "\n\n[中间内容因长度限制已省略]\n\n" + source_text[-tail_len:]
    return source_text


def build_xhs_prompt(template_path: Path, source_text: str, args: argparse.Namespace) -> str:
    source_text = trim_source_text(source_text, args.prompt_chars)
    disclaimer = "不要写免责声明，不要出现‘投资’或‘非投资建议’。"
    tags = "末尾只允许保留一个话题标签：#学习笔记。不要输出任何其他标签。"
    return template_path.read_text(encoding="utf-8").format(
        style_preset=args.style,
        target_length=args.length,
        emoji_density=args.emoji,
        disclaimer_rule=disclaimer,
        hashtag_rule=tags,
        source_text=source_text,
    )


def build_wechat_prompt(template_path: Path, source_text: str, args: argparse.Namespace, institution_name: str = "") -> str:
    source_text = trim_source_text(source_text, args.wechat_prompt_chars)
    prompt = template_path.read_text(encoding="utf-8").format(
        target_length=args.wechat_length,
        community_cta=args.community_cta,
        institution_name=institution_name or "可从报告标题识别的机构中文名",
        source_text=source_text,
    )
    return compose_wechat_editor_prompt(prompt)


def ensure_markdown_h1_institution(markdown: str, institution_name: str) -> str:
    if not institution_name:
        return markdown
    lines = markdown.splitlines()
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("# "):
            title = re.sub(r"^#\s*", "", stripped).strip()
            updated = ensure_title_has_institution(title, institution_name)
            if updated != title:
                lines[index] = f"# {updated}"
            return "\n".join(lines)
    return markdown


def call_deepseek(
    prompt: str,
    args: argparse.Namespace,
    label: str,
    temperature: float = 0.7,
    system_content: str | None = None,
) -> str:
    api_keys = deepseek_api_keys_from_env()
    if getattr(args, "checkpoint_single_request", False):
        api_keys = api_keys[:1]
    if not api_keys:
        raise RuntimeError(f"Missing DEEPSEEK_API_KEY for {label}")
    url = args.deepseek_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": args.model,
        "temperature": temperature,
        "messages": [
            {
                "role": "system",
                "content": system_content or "你是严谨但有传播力的中文内容编辑，输出必须可直接发布。",
            },
            {"role": "user", "content": prompt},
        ],
    }
    response = request_with_key_fallback(
        url,
        headers={"Content-Type": "application/json"},
        payload=payload,
        label=label,
        api_keys=api_keys,
        timeout=180,
        max_attempts=1 if getattr(args, "checkpoint_single_request", False) else getattr(args, "deepseek_max_attempts", 4),
        allow_model_fallback=not getattr(args, "checkpoint_single_request", False),
        retry_base_seconds=getattr(args, "deepseek_retry_base_seconds", 4),
        retry_max_seconds=getattr(args, "deepseek_retry_max_seconds", 45),
        logger=log,
    )
    data = parse_json_response(response, f"DeepSeek generate {label}")
    try:
        return data["choices"][0]["message"]["content"].strip() + "\n"
    except Exception as exc:
        raise RuntimeError(f"Unexpected DeepSeek response: {json.dumps(data, ensure_ascii=False)[:1000]}") from exc


def safe_generate_text(
    prompt: str,
    args: argparse.Namespace,
    label: str,
    temperature: float = 0.7,
    system_content: str | None = None,
) -> str:
    try:
        return call_deepseek(prompt, args, label, temperature=temperature, system_content=system_content)
    except Exception as exc:
        raise RuntimeError(f"DeepSeek generation failed for {label}: {exc}") from exc


def replace_first_markdown_heading(markdown: str, title: str) -> str:
    lines = markdown.splitlines()
    for index, raw in enumerate(lines):
        if raw.strip().startswith("#"):
            lines[index] = f"# {title}"
            return "\n".join(lines).strip() + "\n"
    return f"# {title}\n\n{markdown.strip()}\n"


def wechat_title_from_filename(
    source_filename: str,
    wechat_article: str,
    institution_name: str,
    args: argparse.Namespace,
    *, request=None, previous_decision=None, source_text=None,
) -> tuple[str, dict[str, Any]]:
    from article_generation_progress import ProgressError
    from title_source_claim_support import source_context
    context = source_context(source_filename, source_text)
    request = request or call_deepseek
    if not getattr(args, "wechat_title_refine", True):
        return decide_filename_anchored_title([], source_filename, institution_name)
    article_excerpt = re.sub(r"[ \t]+", " ", re.sub(r"[#>*`!\\[\\]()]+", " ", wechat_article))
    article_excerpt = re.sub(r"\n{2,}", "\n", article_excerpt).strip()[:2200]
    prompt = build_filename_title_translation_prompt(source_filename, institution_name, article_excerpt)
    if previous_decision is not None:
        # Only a separately authenticated retained body supplies this decision.
        candidates = list(previous_decision.get("raw_candidates", []))
    else:
        try:
            raw = request(
                prompt,
                args,
                f"WeChat filename title: {source_filename[:40]}",
                temperature=0.25,
                system_content="你是中文标题编辑，以原始 PDF 文件名为语义锚点，公开标题必须事实化、无立场、无好坏判断，只输出严格 JSON。",
            )
            candidates = extract_title_candidates(raw)
        except ProgressError:
            raise
        except Exception as exc:
            print(f"Filename-anchored title fine-tuning failed for {source_filename[:80]}: {exc}", flush=True)
            candidates = []
    selected, decision = decide_filename_anchored_title(
        candidates,
        source_filename,
        institution_name,
        evidence_text=article_excerpt, source_context=context,
    )
    decision["repair_attempted"] = False
    if not decision.get("needs_model_repair"):
        return selected, decision

    repair_reasons = list(decision.get("selected_quality_issues") or [])
    for rejected in decision.get("rejected_candidates", [])[:6]:
        repair_reasons.extend(rejected.get("reasons") or [])
    repair_prompt = build_filename_title_repair_prompt(
        source_filename,
        institution_name,
        article_excerpt,
        candidates,
        list(dict.fromkeys(repair_reasons)),
    )
    try:
        repair_raw = request(
            repair_prompt,
            args,
            f"WeChat title repair: {source_filename[:40]}",
            temperature=0.15,
            system_content="你是中文标题纠错编辑，只输出严格 JSON；标题必须完整、自然、事实化、无立场、无好坏判断。",
        )
        repair_candidates = extract_title_candidates(repair_raw)
        repaired, repaired_decision = decide_filename_anchored_title(
            [*repair_candidates, *candidates],
            source_filename,
            institution_name,
            evidence_text=article_excerpt, source_context=context,
        )
        repaired_decision["repair_attempted"] = True
        repaired_decision["initial_selection"] = {
            "title": selected,
            "reason": decision.get("selection_reason"),
            "quality_issues": decision.get("selected_quality_issues", []),
        }
        repaired_decision["repair_candidates"] = repair_candidates
        if getattr(args, "checkpoint_single_request", False) and repaired_decision.get("needs_model_repair"):
            for round_number in (2, 3):
                reasons = list(repaired_decision.get("selected_quality_issues") or [])
                for rejected in repaired_decision.get("rejected_candidates", [])[:6]:
                    reasons.extend(rejected.get("reasons") or [])
                followup = build_filename_title_repair_prompt(source_filename, institution_name, article_excerpt,
                    [*repair_candidates, *candidates], list(dict.fromkeys(reasons)))
                followup += f"\n修订轮次 {round_number}。上一轮未通过来源语义约束；请重新提出忠于文件名和正文证据的完整标题，不要复用被拒绝候选。\n"
                extra_raw = request(followup,args,f"WeChat title repair: {source_filename[:40]}",temperature=0.15,
                    system_content="你是中文标题纠错编辑，只输出严格 JSON；标题必须完整、自然、事实化、无立场、无好坏判断。")
                extra = extract_title_candidates(extra_raw)
                repair_candidates = [*extra, *repair_candidates]
                repaired, repaired_decision = decide_filename_anchored_title([*repair_candidates,*candidates],
                    source_filename,institution_name,evidence_text=article_excerpt,source_context=context)
                repaired_decision.update(repair_attempted=True,repair_candidates=repair_candidates,
                    repair_rounds=round_number,initial_selection={"title":selected,"reason":decision.get("selection_reason"),
                    "quality_issues":decision.get("selected_quality_issues",[])})
                if not repaired_decision.get("needs_model_repair"):
                    break
        return repaired, repaired_decision
    except ProgressError:
        raise
    except Exception as exc:
        decision["repair_attempted"] = True
        decision["repair_error"] = str(exc)
        print(f"Filename title repair failed for {source_filename[:80]}: {exc}", flush=True)
        return selected, decision


def visible_char_count(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def truncate_visible_text(text: str, max_chars: int, suffix: str = "…") -> str:
    if max_chars <= 0 or visible_char_count(text) <= max_chars:
        return text
    budget = max(1, max_chars - visible_char_count(suffix))
    kept: list[str] = []
    used = 0
    for char in text:
        if char.isspace():
            kept.append(char)
            continue
        if used >= budget:
            break
        kept.append(char)
        used += 1
    return "".join(kept).rstrip("，,。；;：:\n ") + suffix


def limit_xhs_note_length(note: str, max_chars: int) -> str:
    if max_chars <= 0 or visible_char_count(note) <= max_chars:
        return note
    text = note.strip()
    tag = "#学习笔记"
    body = re.sub(r"(?:^|\n)\s*#学习笔记\s*$", "", text).strip()
    tag_budget = visible_char_count(tag)
    body_budget = max(120, max_chars - tag_budget)
    limited = truncate_visible_text(body, body_budget)
    return limited.strip() + "\n\n#学习笔记\n"


def clean_xhs_note(note: str) -> str:
    """Post-process note.md so it is directly publishable on XHS."""
    text = note.strip()
    # Remove explicit framework labels / thinking-process headings.
    banned_heading_patterns = [
        r"^\s*#+\s*(一句话结论|我最想提醒的一点|配图建议|免责声明)\s*[:：]?.*$",
        r"^\s*(一句话结论|我最想提醒的一点|配图建议|免责声明)\s*[:：].*$",
    ]
    lines = []
    skip_after_image_suggestion = False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            if not skip_after_image_suggestion:
                lines.append(line)
            continue
        if re.match(r"^#+\s*配图建议\s*[:：]?$", stripped) or re.match(r"^配图建议\s*[:：]", stripped):
            skip_after_image_suggestion = True
            continue
        if skip_after_image_suggestion:
            # Once 配图建议 starts, drop everything after it. We will append #学习笔记 later.
            continue
        if any(re.match(pattern, stripped, flags=re.IGNORECASE) for pattern in banned_heading_patterns):
            # Preserve the content after colon when a line is like “一句话结论：xxx”.
            if "：" in stripped or ":" in stripped:
                content = re.split(r"[:：]", stripped, 1)[-1].strip()
                if content and content not in {"一句话结论", "我最想提醒的一点", "配图建议", "免责声明"}:
                    lines.append(content)
            continue
        if re.search(r"非\s*投资\s*建议|仅\s*(?:做|作|供)?\s*学习交流|不构成.*投资", stripped):
            continue
        lines.append(line)
    text = "\n".join(lines).strip()

    # Remove hashtags line(s), then append only #学习笔记.
    text = re.sub(r"(?:^|\n)\s*(?:#[^\n#\s]+\s*)+\s*$", "", text, flags=re.MULTILINE).strip()
    text = re.sub(r"#(?:投资学习|财经|金融|股票|基金|理财|研报解读|小红书笔记|笔记分享|干货分享)\b", "", text)
    # Remove remaining disallowed disclaimer phrases wherever they appear.
    text = re.sub(r"非\s*投资\s*建议[，,。；;\s]*", "", text)
    text = re.sub(r"仅\s*(?:做|作|供)?\s*学习交流[，,。；;\s]*", "", text)
    text = re.sub(r"不构成[^\n。；;]*投资[^\n。；;]*[。；;]?", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text + "\n\n#学习笔记\n"


def embed_images_in_wechat_article(article: str, image_paths: list[str], max_images: int = 3) -> str:
    clean_paths = [p for p in image_paths if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
    if not clean_paths:
        return article
    images = [f"\n![研报图表 {i}]({path})\n" for i, path in enumerate(clean_paths[:max_images], 1)]
    lines = article.strip().splitlines()
    if not lines:
        return "\n".join(images).strip() + "\n"
    h2_indices = [idx for idx, line in enumerate(lines) if line.startswith("## ")]
    inserted = 0
    if h2_indices:
        lines.insert(h2_indices[0], images[0])
        inserted = 1
        offset = 1
        for img, original_idx in zip(images[1:], h2_indices[1:max_images]):
            lines.insert(original_idx + offset, img)
            offset += 1
            inserted += 1
    if inserted == 0:
        insert_at = min(len(lines), 5)
        for img in reversed(images):
            lines.insert(insert_at, img)
    return "\n".join(lines).strip() + "\n"


def extract_cover_titles(note: str, fallback: str) -> tuple[str, str]:
    lines = [re.sub(r"^[#>*\-\s]+", "", line).strip() for line in note.splitlines() if line.strip()]
    short_title = ""
    subtitle = ""
    for line in lines[:10]:
        if "封面短标题" in line:
            short_title = re.split(r"[:：]", line, 1)[-1].strip()
        if "封面副标题" in line:
            subtitle = re.split(r"[:：]", line, 1)[-1].strip()
    if not short_title:
        short_title = lines[0] if lines else fallback
    if not subtitle:
        subtitle = "研报重点一图看懂"
    return short_title[:10], subtitle[:18]


def center_crop(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    source_w, source_h = image.size
    target_w, target_h = size
    scale = max(target_w / source_w, target_h / source_h)
    resized = image.resize((int(source_w * scale), int(source_h * scale)), Image.Resampling.LANCZOS)
    left = (resized.width - target_w) // 2
    top = (resized.height - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def make_cover(pdf_path: Path, cover_path: Path, title: str, subtitle: str, watermark: str) -> None:
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(pdf_path)
    try:
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
        image = Image.open(BytesIO(pix.tobytes("png"))).convert("RGB")
    finally:
        doc.close()
    image = center_crop(image, XHS_CANVAS_SIZE).filter(ImageFilter.GaussianBlur(0.4)).convert("RGBA")
    overlay = Image.new("RGBA", XHS_CANVAS_SIZE, (*XHS_BG_COLOR, 75))
    image = Image.alpha_composite(image, overlay)
    draw = ImageDraw.Draw(image)
    box = (110, 500, 970, 900)
    blurred = image.crop(box).filter(ImageFilter.GaussianBlur(16))
    image.paste(blurred, box)
    draw.rounded_rectangle(box, radius=42, fill=(255, 255, 255, 222), outline=(40, 40, 40, 55), width=2)
    title_font = load_font(88, bold=True)
    subtitle_font = load_font(38, bold=False)
    watermark_font = load_kai_font(28)
    for text, y, font, fill in [(title, 620, title_font, (18, 18, 18, 255)), (subtitle, 745, subtitle_font, (70, 70, 70, 255))]:
        bbox = draw.textbbox((0, 0), text, font=font)
        x = (1080 - (bbox[2] - bbox[0])) // 2
        draw.text((x, y), text, font=font, fill=fill)
    draw.text((54, 1368), watermark, font=watermark_font, fill=(255, 255, 255, 210), stroke_width=2, stroke_fill=(0, 0, 0, 110))
    image.convert("RGB").save(cover_path, quality=92)


def generate_wechat_article(item_dir: Path, source_filename: str, source_text: str,
                            args: argparse.Namespace, status: dict[str, Any], *, progress=None, previous_decision=None) -> dict[str, Any]:
    """Generate from already authenticated text/assets without provider parsing."""
    def skip_if_excluded(field, *values):
        match = jefferies_wechat_match(*values)
        if not match:
            return False
        status.setdefault("original_filename", Path(source_filename).name)
        status["wechat_skip_reason"] = JEFFERIES_SKIP_REASON
        status["wechat_skip_evidence"] = {"field": field, "matched_text": match,
                                        "source_sha256": digest(source_text.encode("utf-8"))}
        # Only discard superseded WeChat products in this report's staging directory.
        for name in ("wechat_article.md", "wechat_article_en.md", "prompt_for_wechat.md", "wechat_flash.json"):
            (item_dir / name).unlink(missing_ok=True)
        for key in ("wechat_article", "wechat_title", "wechat_title_decision", "wechat_editorial_binding",
                    "wechat_editorial_model", "wechat_title_source", "wechat_source_excerpt_edition",
                    "kc_commentary_edition", "wechat_flash_format"):
            status.pop(key, None)
        return True

    if skip_if_excluded("source", source_filename, Path(str(status.get("source_pdf") or "")).name,
                        source_text, {k: status.get(k) for k in (
            "bank_name", "bank_code", "institution_name", "title", "source_title", "source_url", "original_filename",
            "original_report_name", "source_report_original_name", "wechat_routing_source_name")}):
        return status
    institution_name = infer_institution_name(source_filename, Path(str(status.get("source_pdf") or "")).name, source_text[:2000])
    if institution_name:
        status["institution_name"] = institution_name
    import wechat_flash_producer as flash
    if flash.enabled():
        result = flash.reading(item_dir, item_dir, source_text, source_filename, institution_name, status)
        if (skip_if_excluded("generated_wechat_body", result["markdown"])
                or skip_if_excluded("generated_wechat_title", result["title"])):
            return status
        for key in ("wechat_skip_reason", "wechat_skip_evidence", "wechat_source_excerpt_edition", "kc_commentary_edition"):
            status.pop(key, None)
        (item_dir / "wechat_article.md").write_text(result["markdown"], encoding="utf-8")
        status.update(flash.title_metadata(result), wechat_article="wechat_article.md")
        if not bind_generated_article(item_dir, status):
            raise ValueError("Flash article did not bind to its original source")
        return status
    from kc_commentary import KC_COMMENTARY_START, enrich_kc_commentary
    edition = edition_for_report(item_dir)
    faithful_source = edition is not None and edition >= KC_COMMENTARY_START
    if faithful_source:
        digest_source = trim_source_text(source_text, args.wechat_prompt_chars)
        wechat_prompt = source_excerpt_prompt(digest_source, source_filename, institution_name, args.wechat_length)
        body_instruction = SOURCE_TRANSLATOR
    else:
        wechat_prompt = build_wechat_prompt(Path(args.wechat_prompt_template), source_text, args, institution_name)
        body_instruction = WECHAT_EDITOR_SYSTEM_PROMPT
    (item_dir / "prompt_for_wechat.md").write_text(wechat_prompt, encoding="utf-8")
    if progress is not None:
        import copy
        args = copy.copy(args)
        args.checkpoint_single_request = True
        def request_text(prompt, options, label, **kwargs):
            kind = "body" if label == "WeChat article" else "title"
            identity = {"model": options.model, "base_url": options.deepseek_base_url, **kwargs}
            return progress.request(kind, prompt, identity,
                lambda: call_deepseek(prompt, options, label, **kwargs))
        wechat_article = progress.saved_body()
        if wechat_article is None:
            wechat_article = request_text(wechat_prompt,args,"WeChat article",temperature=0.38,
                system_content=body_instruction)
    else:
        request_text = None
        wechat_article = safe_generate_text(wechat_prompt,args,"WeChat article",temperature=0.38,
            system_content=body_instruction)
    if skip_if_excluded("generated_wechat_body", wechat_article):
        return status
    if faithful_source:
        wechat_article = attributed_excerpt(wechat_article, institution_name)
        status["wechat_source_excerpt_edition"] = edition.isoformat()
    wechat_article, stock_changes = sanitize_wechat_stock_language(wechat_article)
    if stock_changes:
        status["wechat_stock_language_sanitized"] = stock_changes[:40]
    wechat_article, quality_changes = sanitize_wechat_article_markdown(wechat_article)
    if quality_changes:
        status["wechat_editorial_guard_changes"] = quality_changes[:40]
    wechat_article = ensure_markdown_h1_institution(wechat_article, institution_name)
    refined_wechat_title, title_decision = wechat_title_from_filename(
        source_filename,
        wechat_article,
        institution_name,
        args,
        source_text=source_text,
        **({"request": request_text, "previous_decision": previous_decision} if progress is not None else {}),
    )
    if skip_if_excluded("generated_wechat_title", refined_wechat_title):
        return status
    refined_wechat_title, title_stock_changes = sanitize_wechat_stock_language(
        refined_wechat_title,
        strict_wording=False,
    )
    if title_stock_changes:
        status["wechat_title_stock_language_sanitized"] = title_stock_changes[:20]
    title_before_neutralization = refined_wechat_title
    refined_wechat_title, title_neutralization_changes = ensure_publishable_neutral_title(
        refined_wechat_title,
        institution_name,
        source_filename,
        evidence_text=wechat_article,
    )
    if title_neutralization_changes:
        status["wechat_title_neutralization_changes"] = title_neutralization_changes
        title_decision["pre_neutralization_title"] = title_before_neutralization
        title_decision["pre_neutralization_selection_reason"] = title_decision.get("selection_reason", "")
        title_decision["selection_reason"] = "deterministic_neutralization"
        title_decision["neutralization_changes"] = title_neutralization_changes
        title_decision["selected_title"] = refined_wechat_title
        log(
            "Neutralized WeChat title while keeping the report: "
            f"{title_before_neutralization[:80]} -> {refined_wechat_title[:80]}"
        )
    title_decision["final_title_after_wording_guard"] = refined_wechat_title
    wechat_article = replace_first_markdown_heading(wechat_article, refined_wechat_title)
    status["wechat_title"] = refined_wechat_title
    status["wechat_title_source"] = "source_filename_weighted_finetune"
    status["wechat_title_decision"] = title_decision
    wechat_article = embed_images_in_wechat_article(wechat_article, status.get("images", []), max_images=3)
    wechat_article, stock_changes_after_images = sanitize_wechat_stock_language(
        wechat_article,
        strict_h1_wording=False,
    )
    if stock_changes_after_images:
        status.setdefault("wechat_stock_language_sanitized", [])
        status["wechat_stock_language_sanitized"].extend(stock_changes_after_images[:20])
    wechat_article, final_quality_changes = sanitize_wechat_article_markdown(wechat_article)
    if final_quality_changes:
        status.setdefault("wechat_editorial_guard_changes", [])
        status["wechat_editorial_guard_changes"].extend(final_quality_changes[:20])
    blocking_issues = [
        issue
        for issue in audit_wechat_article_markdown(wechat_article)
        if issue in WECHAT_ARTICLE_BLOCKERS
    ]
    if blocking_issues:
        raise RuntimeError(f"WeChat article failed deterministic editorial guard: {blocking_issues}")
    if faithful_source:
        wechat_article = enrich_kc_commentary(wechat_article, source_text=source_text,
            source_title=source_filename, institution=institution_name or "", report_dir=item_dir,
            api_key=os.getenv("DEEPSEEK_API_KEY", ""), base_url=args.deepseek_base_url,
            model=args.model, edition_date=edition)
        if completed_commentary(item_dir, wechat_article, edition):
            status["kc_commentary_edition"] = edition.isoformat()
        else:
            status.pop("kc_commentary_edition", None)
    if skip_if_excluded("wechat_commentary", refined_wechat_title, wechat_article):
        return status
    status.pop("wechat_skip_reason", None)
    status.pop("wechat_skip_evidence", None)
    (item_dir / "wechat_article.md").write_text(wechat_article, encoding="utf-8")
    status["wechat_article"] = "wechat_article.md"
    status["wechat_editorial_model"] = args.model
    bind_generated_article(item_dir, status)
    return status


def process_pdf(pdf_path: Path, result_row: dict[str, Any], output_root: Path, args: argparse.Namespace) -> dict[str, Any]:
    state = str(result_row.get("state", "")).lower()
    fallback_title = slug(pdf_path.name)[:18]
    chart_source_only = bool(getattr(args, "chart_source_only", False))
    status: dict[str, Any] = {
        "source_pdf": pdf_path.name if chart_source_only else str(pdf_path),
        "mineru_state": result_row.get("state"),
        "mineru_error": result_row.get("err_msg") or result_row.get("error") or "",
    }
    segmented = state == "segmented_complete" and isinstance(result_row.get("_segment_delivery"), dict)
    if not segmented and (state not in DONE_STATES or not result_row.get("full_zip_url")):
        status["error"] = "MinerU did not return a successful full_zip_url for this PDF."
        log(f"Skipping incomplete MinerU result for {pdf_path.name}: state={result_row.get('state')}")
        return status

    item_dir = output_root / slug(pdf_path.name)
    raw_dir = item_dir / "mineru_raw"
    assets_dir = item_dir / "assets"
    item_dir.mkdir(parents=True, exist_ok=True)
    result_cache = getattr(args, '_mineru_result_cache', None)
    if segmented:
        from mineru_page_segments import validate_segment_receipt
        assembled = result_row['_segment_delivery']
        receipt = assembled['receipt']
        original = receipt['original_binding']
        if (digest(pdf_path.read_bytes()) != original['sha256']
                or pdf_path.stat().st_size != original['size'] or result_row.get('data_id') != original['id']):
            raise LedgerError('Page segments: original bytes changed')
        validate_segment_receipt(receipt, original, assembled['zip_bytes'])
        status['source_delivery'] = {'kind': 'page_segments', 'receipt': receipt}
        if raw_dir.is_symlink():
            raise LedgerError('Page segments: output directory symlink')
        with tempfile.TemporaryDirectory(prefix='.mineru-segment-result-', dir=item_dir) as temporary:
            stage = Path(temporary) / 'raw'
            safe_unzip(assembled['zip_bytes'], stage)
            if raw_dir.exists():
                shutil.rmtree(raw_dir)
            stage.replace(raw_dir)
    elif result_cache is None:
        download_and_unzip(result_row["full_zip_url"], raw_dir)
    else:
        download_cached_result(pdf_path, result_row, raw_dir, result_cache,
                               getattr(args, '_mineru_result_contexts', {}))
    markdown_path = find_markdown(raw_dir)
    if not markdown_path:
        if chart_source_only:
            status["chart_source_only"] = True
            status["images"] = create_chart_source_assets(raw_dir, assets_dir, args.max_images)
            status["chart_source_image_count"] = len(status["images"])
            if not getattr(args, "keep_mineru_raw", False):
                shutil.rmtree(raw_dir)
        else:
            status["images"] = create_visual_assets(
                raw_dir,
                pdf_path,
                assets_dir,
                args.max_images,
                title=fallback_title,
            )
        status["error"] = "MinerU result zip did not contain markdown."
        (item_dir / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        return status
    source_text = markdown_path.read_text(encoding="utf-8", errors="ignore")
    (item_dir / "source_mineru.md").write_text(source_text, encoding="utf-8")
    if chart_source_only:
        status["chart_source_only"] = True
        status["source_markdown"] = "source_mineru.md"
        status["original_pdf_sha256"] = digest(pdf_path.read_bytes())
        status["images"] = create_chart_source_assets(
            raw_dir, assets_dir, args.max_images,
            original_pdf_sha256=status["original_pdf_sha256"], auth_original_pdf=pdf_path,
            markdown_sha256=digest((item_dir / "source_mineru.md").read_bytes()),
        )
        sidecar = item_dir / "source_figure_map.json"
        if sidecar.is_file():
            status["source_figure_map"] = sidecar.name
            status["source_figure_map_sha256"] = digest(sidecar.read_bytes())
        status["chart_source_image_count"] = len(status["images"])
        original_sidecar = item_dir / 'source_original_figures.json'
        if original_sidecar.is_file():
            status.update(original_figures_sha256=digest(original_sidecar.read_bytes()),
                          image_source_kind='original_pdf_figures')
        if not getattr(args, "keep_mineru_raw", False):
            shutil.rmtree(raw_dir)
        (item_dir / "status.json").write_text(
            json.dumps(status, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return status
    institution_name = infer_institution_name(pdf_path.name, status.get("source_pdf"), source_text[:2000])
    if institution_name:
        status["institution_name"] = institution_name
    # XHS is optional; WeChat and the report pipeline do not require its copy.
    # Keep existing note.md files intact when the stage is disabled.
    title, subtitle = fallback_title, "研报原图与阅读笔记"
    status["xhs_generation_enabled"] = bool(getattr(args, "generate_xhs", False))
    if status["xhs_generation_enabled"]:
        xhs_prompt = build_xhs_prompt(Path(args.prompt_template), source_text, args)
        (item_dir / "prompt_for_xhs.md").write_text(xhs_prompt, encoding="utf-8")
        note = safe_generate_text(xhs_prompt, args, "Xiaohongshu note")
        note = clean_xhs_note(note)
        note = limit_xhs_note_length(note, args.length)
        (item_dir / "note.md").write_text(note, encoding="utf-8")
        title, subtitle = extract_cover_titles(note, fallback_title)
    status["cover_short_title"] = title
    status["cover_subtitle"] = subtitle
    # The normal WeChat path needs the same original-page/layout proof as the
    # source-only recovery path. Standalone bitmap heuristics miss vector plots
    # and HTML tables even when MinerU supplied their page/bbox metadata.
    status['source_markdown'] = 'source_mineru.md'
    status['original_pdf_sha256'] = digest(pdf_path.read_bytes())
    status['images'] = create_chart_source_assets(raw_dir, assets_dir, args.max_images,
        original_pdf_sha256=status['original_pdf_sha256'], auth_original_pdf=pdf_path,
        markdown_sha256=digest((item_dir / 'source_mineru.md').read_bytes()))
    status['chart_source_image_count'] = len(status['images'])
    if status['xhs_generation_enabled']:
        # Build optional cards from the verified originals without overwriting
        # the source assets or their immutable image map.
        draw_title_card(title, assets_dir / 'xhs_card_01.png')
        cards = ['assets/xhs_card_01.png']
        for index, reference in enumerate(status['images'], 1):
            card = assets_dir / f'xhs_card_{index + 1:02d}.png'
            if pad_image_for_xhs(item_dir / reference, card, chart_number=index,
                                 show_next_arrow=index < len(status['images'])):
                cards.append(card.relative_to(item_dir).as_posix())
            else:
                cards.append(reference)
        status['xhs_images'] = cards
    original_sidecar = item_dir / 'source_original_figures.json'
    if original_sidecar.is_file():
        status.update(original_figures_sha256=digest(original_sidecar.read_bytes()),
                      image_source_kind='original_pdf_figures')
    sidecar = item_dir / 'source_figure_map.json'
    if sidecar.is_file():
        status['source_figure_map'] = sidecar.name
        status['source_figure_map_sha256'] = digest(sidecar.read_bytes())
    # Preserve the verified parse if text generation later times out. A retry
    # replays these existing crop proofs instead of rebuilding over them.
    (item_dir / 'status.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    generate_wechat_article(item_dir, pdf_path.name, source_text, args, status)
    try:
        make_cover(pdf_path, assets_dir / "cover.png", title, subtitle, args.watermark)
        status["cover"] = "assets/cover.png"
    except Exception as exc:
        status["cover_error"] = str(exc)
    (item_dir / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return status


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert repo PDFs to WeChat articles; optional XHS copy is disabled by default.")
    parser.add_argument("--input-dir", default="pdfs")
    parser.add_argument("--output-dir", default="xhs_notes")
    parser.add_argument("--prompt-template", default="prompts/xhs_report_note_prompt.md")
    parser.add_argument("--generate-xhs", action="store_true", help="Opt in to optional Xiaohongshu copy generation.")
    parser.add_argument("--wechat-prompt-template", default="prompts/wechat_report_article_prompt.md")
    parser.add_argument("--model", default=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"))
    parser.add_argument("--deepseek-base-url", default=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
    parser.add_argument("--deepseek-max-attempts", type=int, default=int(os.getenv("DEEPSEEK_MAX_ATTEMPTS", "4")))
    parser.add_argument("--deepseek-retry-base-seconds", type=float, default=float(os.getenv("DEEPSEEK_RETRY_BASE_SECONDS", "4")))
    parser.add_argument("--deepseek-retry-max-seconds", type=float, default=float(os.getenv("DEEPSEEK_RETRY_MAX_SECONDS", "45")))
    parser.add_argument("--mineru-model", default="vlm")
    parser.add_argument("--language", default="en")
    parser.add_argument("--ocr", default="true")
    parser.add_argument("--style", default="投研博主风：信息密度高，但像给朋友讲逻辑")
    parser.add_argument("--length", type=int, default=1000)
    parser.add_argument("--wechat-length", type=int, default=1200)
    parser.add_argument("--no-wechat-title-refine", dest="wechat_title_refine", action="store_false",
                        help="Skip filename-anchored DeepSeek fine-tuning and use the deterministic filename fallback.")
    parser.set_defaults(wechat_title_refine=True)
    parser.add_argument(
        "--chart-source-only",
        action="store_true",
        help="Run MinerU and retain source markdown/chart images without generating XHS or WeChat content.",
    )
    parser.add_argument("--keep-mineru-raw", action="store_true", help="In source-only mode retain original image paths for downstream report rendering.")
    parser.add_argument(
        "--community-cta",
        default=(
            "更新信息参见portal.example.invalid"
        ),
    )
    parser.add_argument("--emoji", default="中")
    parser.add_argument("--hashtags", default="#学习笔记")
    parser.add_argument("--disclaimer", action="store_true", default=False)
    parser.add_argument("--max-images", type=int, default=8)
    parser.add_argument("--prompt-chars", type=int, default=24000)
    parser.add_argument("--wechat-prompt-chars", type=int, default=26000)
    parser.add_argument("--poll-timeout", type=int, default=3600)
    parser.add_argument("--poll-interval", type=int, default=15)
    parser.add_argument("--mineru-retries", type=int, default=1, help="Compatibility option; accepted or ambiguous tasks are never resubmitted.")
    parser.add_argument("--mineru-no-progress-timeout", type=int, default=600, help="End this poll attempt after no state progress; retain the accepted task for the next run.")
    parser.add_argument("--mineru-source-map", help="Exact local source bindings supplied by the batch wrapper.")
    parser.add_argument("--provider-outcome-path", help=argparse.SUPPRESS)
    parser.add_argument("--institution-ocr-fallback", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ocr-fallback-inventory-path", help=argparse.SUPPRESS)
    parser.add_argument("--watermark", default=XHS_WATERMARK)
    return parser


def record_provider_outcome(args, category):
    path = getattr(args, "provider_outcome_path", None)
    if path:
        inventory_path = getattr(args, "ocr_fallback_inventory_path", None)
        inventory = getattr(args, "_ocr_fallback_inventory", None)
        if category == "mineru_unavailable" and inventory_path and inventory is not None:
            Path(inventory_path).write_text(json.dumps(inventory), encoding="utf-8")
        Path(path).write_text(json.dumps({"schema": 1, "category": category}), encoding="utf-8")


def recoverable_provider_error(error):
    if isinstance(error, (DefinitiveAuthRejection, DefinitiveQuotaRejection, ProviderTransportError, ProviderProtocolError)):
        return True
    if isinstance(error, NetworkStop):
        return str(error) in {"network_stop", "tls_certificate_expired"}
    if isinstance(error, LedgerError):
        return (str(error) in {
            "All configured MinerU credentials were definitively rejected; saved batch is auth_rejected",
            "All configured MinerU credentials are rejected or quota-limited; saved batch retained",
            "Task attempt time budget exhausted; saved task retained",
            "MinerU GET transport outcome unknown; saved task retained",
            "MinerU POST transport outcome unknown; saved task retained",
        } or re.fullmatch(r"MinerU (?:request rejected or malformed|upload did not complete|response is not valid JSON): HTTP (?:401|402|403|408|429|5[0-9]{2})", str(error)) is not None)
    return False


def ocr_metadata_failure_fields(ledger, path, source_name, args, error):
    """Permit independent OCR only for the frozen opt-in source's rejected metadata."""
    if not (args.institution_ocr_fallback and args.chart_source_only
            and ledger.scope in {'institution', 'consulting'} and isinstance(error, FigureSourceError)):
        return {}
    from institution_ocr_fallback import METADATA_FAILURES
    if error.category not in METADATA_FAILURES:
        return {}
    binding = ledger.bind(path, source_name)
    frozen = {key: binding[key] for key in ('source', 'sha256', 'size')}
    if frozen not in args._ocr_fallback_inventory['sources']:
        raise LedgerError('Metadata fallback source binding changed')
    return {'original_pdf_sha256': binding['sha256'],
            'mineru_figure_failure_category': error.category}


def preserve_institution_completed_sources(ledger, sources, output_dir, args):
    """Materialize exact healthy sources for the opt-in mixed extraction handoff.

    This does not mark any partial provider batch ready or release paid copy.
    Each result retains its original/child lineage and the regular cache proof;
    the wrapper must still cover every eligible source before translation.
    """
    from mineru_completed_child_reuse import read_completed_batch
    from mineru_page_segments import read_segment_plan
    if (ledger.scope != 'institution' or not args.chart_source_only or not args.institution_ocr_fallback
            or not isinstance(ledger.store, R2Store)):
        raise LedgerError('Partial source preservation requires opted-in Institution source-only extraction')
    selected, roots = {}, {}
    for path, source in sources:
        binding = ledger.bind(path, source)
        claim, _ = ledger.store.get('sources/' + binding['id'])
        if claim is None and read_segment_plan(ledger, binding) is not None:
            continue  # A split original has no original provider task to reuse.
        if (not schema_v1(claim) or not exact_json(claim.get('binding'), binding)
                or not isinstance(claim.get('batch_key'), str)):
            raise LedgerError('Institution partial source claim mismatch')
        root, _ = ledger._read_batch(claim['batch_key'])
        if (root['state'] not in {'accepted', 'uploaded', 'terminal'} or not root.get('batch_id')
                or 'recovery_parent' in root or sum(exact_json(item, binding) for item in root['files']) != 1):
            raise LedgerError('Institution partial source task mismatch')
        selected[binding['id']] = (Path(path), source, binding)
        roots[root['key']] = root
    successful = {}
    for root in roots.values():
        try:
            rows, _ = read_completed_batch(ledger, root)
        except Exception as error:
            if not recoverable_provider_error(error):
                raise
            continue
        for sid, row in rows.items():
            if sid in selected and str(row.get('state', '')).lower() in DONE_STATES:
                successful[selected[sid][0]] = row
    # Validate every local source before writing any partial materialization.
    for path, source, binding in selected.values():
        if not exact_json(ledger.bind(path, source), binding):
            raise LedgerError('Institution partial source bytes changed')
    available = [(path, source) for path, source in sources if Path(path) in successful]
    args._mineru_result_cache, args._mineru_result_contexts = result_cache_contexts(ledger, available, successful)
    if args._mineru_result_cache is None:
        raise LedgerError('Institution partial source preservation requires its exact result cache contract')
    retained = 0
    for path, source_name in available:
        try:
            status = process_pdf(Path(path), successful[Path(path)], output_dir, args)
            if status.get('error') or status.get('source_markdown') != 'source_mineru.md':
                raise LedgerError('Institution partial source materialization incomplete')
            retained += 1
        except Exception as error:
            fields = ocr_metadata_failure_fields(ledger, path, source_name, args, error)
            if fields:
                row = successful[Path(path)]
                status = {'source_pdf': Path(path).name, 'mineru_state': row.get('state'),
                    'mineru_error': row.get('err_msg') or row.get('error') or '',
                    'error': f'Report generation failed: {error}', **fields}
                item_dir = output_dir / slug(Path(path).name)
                item_dir.mkdir(parents=True, exist_ok=True)
                (item_dir / 'status.json').write_text(json.dumps(status), encoding='utf-8')
                log('MinerU figure diagnostic: ' + json.dumps(error.diagnostic, sort_keys=True))
                continue
            if not recoverable_provider_error(error):
                raise
    return retained


def main() -> int:
    args = build_arg_parser().parse_args()
    try:
        # Retry receipts must describe this exact child invocation. A later
        # binding failure cannot reuse an earlier provider-only OCR permission.
        for receipt_path in (args.provider_outcome_path, args.ocr_fallback_inventory_path):
            if receipt_path:
                Path(receipt_path).unlink(missing_ok=True)
        mineru_tokens = mineru_tokens_from_env()
        if not mineru_tokens:
            # Replay must first prove an existing accepted binding. Missing
            # credentials cannot become a synthetic provider failure receipt.
            if os.environ.get("MINERU_FORBID_NEW_SUBMISSIONS") != "1":
                record_provider_outcome(args, "mineru_unavailable")
            raise RuntimeError("Missing MinerU token. Please add repo secret MINER_U.")
        input_dir = Path(args.input_dir).resolve()
        output_dir = Path(args.output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        pdfs = find_pdfs(input_dir, output_dir)
        if not pdfs:
            raise RuntimeError(f"No PDF files found under {input_dir}")
        log(f"Found {len(pdfs)} PDFs. MinerU token slots available={len(mineru_tokens)}.")
        ledger = from_environment(output_dir, requests, MINERU_BASE_URL, {
            "model": args.mineru_model, "language": args.language,
            "ocr": args.ocr.lower() == "true",
        }, mineru_tokens)
        sources = input_sources(pdfs, input_dir, args.mineru_source_map)
        from institution_original_cache import preserve_sources
        preserve_sources(ledger, sources)
        dependencies_enabled = os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1'
        institution_ocr_fallback = args.institution_ocr_fallback and ledger.scope == 'institution' and dependencies_enabled
        consulting_ocr_fallback = (args.institution_ocr_fallback and ledger.scope == 'consulting'
                                   and not dependencies_enabled and isinstance(ledger.store, R2Store))
        if args.institution_ocr_fallback and (not (institution_ocr_fallback or consulting_ocr_fallback)
                                            or not args.chart_source_only or not args.ocr_fallback_inventory_path):
            raise LedgerError('Original PDF OCR fallback requires source-only extraction and exact source inventory')
        deferred_sources = 0
        ocr_paths = set()
        def record_deferred(count):
            if args.provider_outcome_path:
                Path(args.provider_outcome_path).write_text(json.dumps({'schema': 1,
                    'category': 'institution_dependencies_deferred', 'deferred_sources': count}))
        if dependencies_enabled:
            from institution_dependency_backlog import filter_sources, hold_terminal_failure, preserve_manifest_versions
            preserve_manifest_versions(ledger, sources)
            sources, deferred_sources = filter_sources(
                ledger, sources, ocr_paths=ocr_paths if institution_ocr_fallback else None)
            if not sources:
                record_deferred(deferred_sources)
                log(f'Institution dependency hold: {deferred_sources} source(s); no provider requests or publication.')
                return 0
            eligible_paths = {Path(path) for path, _ in sources}
            pdfs = [path for path in pdfs if path in eligible_paths]
            ocr_paths.intersection_update(eligible_paths)
        elif consulting_ocr_fallback:
            roots = {}
            for path, name in sources:
                _, needs_ocr = ledger.extraction_claim(ledger.bind(path, name), roots, allow_ocr=True)
                if needs_ocr:
                    ocr_paths.add(Path(path))

        # Keep the entire eligible inventory for the wrapper. It rechecks each
        # frozen PDF and reuses healthy MinerU output alongside independent OCR.
        eligible_sources = sources
        def ocr_inventory():
            return {'schema': 1, 'sources': [
                {key: binding[key] for key in ('source', 'sha256', 'size')}
                for binding in (ledger.bind(path, name) for path, name in eligible_sources)
            ], 'deferred_sources': deferred_sources}

        if ocr_paths:
            log(f'Original MinerU credential unavailable for {len(ocr_paths)} PDF(s); retaining tasks and using original PDF OCR.')
            sources = [(path, name) for path, name in sources if path not in ocr_paths]
            pdfs = [path for path in pdfs if path not in ocr_paths]
            if not sources:
                args._ocr_fallback_inventory = ocr_inventory()
                record_provider_outcome(args, 'mineru_unavailable')
                return 2
        if institution_ocr_fallback:
            args._ocr_fallback_inventory = ocr_inventory()
        try:
            results, task_summary = run_source_batch(ledger,
                sources,
                timeout=args.poll_timeout, interval=args.poll_interval,
                queue_budget=args.mineru_no_progress_timeout,
            )
        except ResultCertificateExpired:
            # Segmented results are downloaded before the ordinary report loop.
            if consulting_ocr_fallback:
                args._ocr_fallback_inventory = ocr_inventory()
            raise
        if (dependencies_enabled and not institution_ocr_fallback and not task_summary.get("ready_for_generation")
                and hold_terminal_failure(ledger, sources)):
            sources, held_now = filter_sources(ledger, sources)
            deferred_sources += held_now
            if sources:
                # These sources were already admitted by the first pass. A
                # healthy sibling must finish, but this pass grants no POST.
                import copy
                reader = copy.copy(ledger)
                reader.forbid_new_submissions = True
                first_summary = task_summary
                results, task_summary = run_source_batch(reader, sources, timeout=args.poll_timeout,
                    interval=args.poll_interval, queue_budget=args.mineru_no_progress_timeout)
                task_summary['before_dependency_holds'] = first_summary
                task_summary['provider_posts'] += first_summary.get('provider_posts', 0)
                eligible_paths = {Path(path) for path, _ in sources}
                pdfs = [path for path in pdfs if path in eligible_paths]
            else:
                record_deferred(deferred_sources)
                (output_dir / "mineru_attempts_summary.json").write_text(json.dumps(task_summary, indent=2))
                log(f'Institution terminal dependencies preserved: {deferred_sources} source(s); no incomplete report released.')
                return 0
        successful_rows = dict(results)
        (output_dir / "mineru_attempts_summary.json").write_text(
            json.dumps(task_summary, ensure_ascii=False, indent=2), encoding="utf-8")
        log("MinerU durable task summary: " + json.dumps(task_summary, sort_keys=True))
        if (task_summary.get("ready_for_generation") is not True
                or task_summary["pending"] or task_summary["failed"]):
            # No paid generation or downstream publication on partial extraction.
            log("Extraction incomplete; saved tasks retained for exact-source recovery.")
            original_failed = any(batch["failed"] for batch in task_summary.get("original_batches", []))
            if institution_ocr_fallback:
                retained = preserve_institution_completed_sources(ledger, sources, output_dir, args)
                log(f'Institution partial sources retained from MinerU: {retained}; remaining eligible sources require OCR.')
            record_provider_outcome(args, "mineru_unavailable")
            return 2 if task_summary["failed"] or original_failed else 75

        args._mineru_result_cache, args._mineru_result_contexts = result_cache_contexts(ledger, sources, successful_rows)
        if consulting_ocr_fallback:
            args._ocr_fallback_inventory = ocr_inventory()

        summary: list[dict[str, Any]] = []
        successful_reports = 0
        for pdf_path in pdfs:
            row = successful_rows.get(pdf_path)
            if not row:
                raise RuntimeError("Complete task omitted an exact selected source")
            try:
                status = process_pdf(pdf_path, row, output_dir, args)
            except Exception as exc:
                if isinstance(exc, FigureSourceError):
                    log("MinerU figure diagnostic: " + json.dumps(exc.diagnostic, sort_keys=True))
                status = {
                    "source_pdf": pdf_path.name if args.chart_source_only else str(pdf_path),
                    "mineru_state": row.get("state"),
                    "mineru_error": row.get("err_msg") or row.get("error") or "",
                    "error": f"Report generation failed: {exc}",
                }
                source_name = next(name for path, name in sources if Path(path) == pdf_path)
                status.update(ocr_metadata_failure_fields(ledger, pdf_path, source_name, args, exc))
                item_dir = output_dir / slug(pdf_path.name)
                item_dir.mkdir(parents=True, exist_ok=True)
                (item_dir / "status.json").write_text(
                    json.dumps(status, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                log(f"Report generation failed for {pdf_path.name}: {exc}")
                if args._mineru_result_cache is not None and isinstance(exc, (ResultCacheError, NetworkStop, ConsumerError)):
                    # No retries, CDN fallback or later paid generation after a
                    # failed private cache read or strict result download.
                    if ((not consulting_ocr_fallback or isinstance(exc, ResultCertificateExpired))
                            and recoverable_provider_error(exc)
                            and all(not item.get("error") or item.get("mineru_figure_failure_category")
                                    for item in summary)):
                        record_provider_outcome(args, "mineru_unavailable")
                    return 2
            summary.append(status)
            if not status.get("error"):
                if args.chart_source_only and status.get("chart_source_only") is True:
                    successful_reports += 1
                elif (status.get("wechat_article") == "wechat_article.md"
                      or status.get("wechat_skip_reason") == JEFFERIES_SKIP_REASON):
                    successful_reports += 1
                    if os.environ.get('DAILY_PROGRESSIVE_WECHAT_READY') == 'true':
                        # Optional per-source handoff is outside generation's
                        # failure handler. Full-shard delivery remains intact.
                        try:
                            from progressive_wechat_ready import try_publish_ready
                            try_publish_ready(pdf_path, output_dir / slug(pdf_path.name), args)
                        except Exception as ready_error:
                            log('Progressive WeChat source ready: unavailable ('
                                + type(ready_error).__name__ + '); full-shard handoff retained.')
        (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"Done. Results written to {output_dir}; successful_reports={successful_reports}.")
        failures = [item for item in summary if item.get('error')]
        if (args.institution_ocr_fallback and (failures or ocr_paths)
                and all(item.get('mineru_figure_failure_category') for item in failures)):
            # The exact original bytes remain independently eligible for OCR;
            # rejected metadata and every other integrity failure stay rejected.
            record_provider_outcome(args, "mineru_unavailable")
            return 2
        if deferred_sources and not failures:
            record_deferred(deferred_sources)
        return 0 if successful_reports == len(pdfs) else 2
    except Exception as exc:
        if isinstance(exc, FigureSourceError):
            log("MinerU figure diagnostic: " + json.dumps(exc.diagnostic, sort_keys=True))
        if recoverable_provider_error(exc):
            record_provider_outcome(args, "mineru_unavailable")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
