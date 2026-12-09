#!/usr/bin/env python3
"""Restore approved R2 candidates and assemble them into one fresh inactive tree.

The candidate map is an explicit approval boundary: every locale named for the
release must have a matching complete candidate id.  Restores use the private
R2 client and a temporary runner directory; only the verified assembled tree
and a small review identity are left for the normal release workflow.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile

from offline_translation import MODEL_ID, PROVIDER
from portal_extended_locales import ExpansionError, select_locales, stable_bytes
from portal_extended_r2 import HEX64, R2Store, safe_part
from portal_extended_publication import compose, read_active_batches
from portal_extended_publication import LEDGER, checked_batches


def restored_identity(root: Path) -> dict:
    """Recover review identity only from an already SHA-verified uploaded tree.

    The caller must restore via resume_portal_locale_candidate, which verifies
    the committed static manifest and extended page inventory. Never recompose
    or infer translations when recovering an immutable uploaded release.
    """
    path = root / LEDGER
    if not path.is_file():
        return {'schema_version': 1, 'ready': False, 'paid_provider_requests': 0}
    value = json.loads(path.read_text())
    if value.get('schema_version') != 2 or value.get('status') != 'assembled':
        raise ExpansionError('Restored extended ledger is not a complete publication')
    batches = checked_batches(value['batches'])
    candidates = {}
    for batch in batches:
        candidates.update(batch['candidates'])
    locales = value['locales']
    if not batches or set(locales) != set(candidates) or value.get('paid_provider_requests') != 0:
        raise ExpansionError('Restored extended approval identities are incomplete')
    counts = value['page_counts']
    if set(counts) != set(locales) or any(type(n) is not int or n < 1 for n in counts.values()):
        raise ExpansionError('Restored extended page counts are invalid')
    return {'schema_version': 1, 'ready': True, 'locales': locales,
            'source_generation': batches[-1]['generation'], 'candidate_ids': candidates,
            'pages_per_locale': min(counts.values()), 'page_counts': counts,
            'model': MODEL_ID, 'provider': PROVIDER, 'paid_provider_requests': 0}


def parse_candidate_specs(value: str, approved_locales: str) -> tuple[tuple[str, ...], dict[str, str]]:
    """Parse an explicit ``locale=candidate_sha256`` approval map."""
    approved = select_locales(approved_locales)
    rows = [item.strip() for item in str(value or '').split(',') if item.strip()]
    if not rows:
        raise ExpansionError('At least one approved R2 candidate is required')
    candidates: dict[str, str] = {}
    for row in rows:
        locale, separator, candidate_id = row.partition('=')
        if not separator or locale not in approved or locale in candidates:
            raise ExpansionError('Candidate map must contain one id for each approved locale')
        candidate_id = candidate_id.strip()
        if HEX64.fullmatch(candidate_id) is None:
            raise ExpansionError(f'Invalid candidate id for {locale}')
        candidates[locale] = candidate_id
    if set(candidates) != set(approved):
        raise ExpansionError('Candidate map must exactly match the approved locale set')
    return approved, candidates


def restore_and_assemble(
    *,
    root: Path,
    prefix: str,
    source_generation: str,
    approved_locales: str,
    candidate_specs: str,
    evidence_out: Path,
    active_state: Path | None = None,
    handoff: str = '',
    restricted: dict | None = None,
) -> dict:
    requested = bool(approved_locales or candidate_specs or source_generation)
    if requested:
        approved, candidates = parse_candidate_specs(candidate_specs, approved_locales)
        generation = safe_part(source_generation, label='source generation', pattern=HEX64)
    store = R2Store.from_env(prefix)
    if handoff:
        from portal_extended_handoff import verify_handoff
        if not requested:
            raise ExpansionError('Handoff requires exact release candidate inputs')
        verify_handoff(store, handoff, generation, candidates)
    identity = json.loads(active_state.read_text()) if active_state else None
    batches = read_active_batches(store, identity)
    if requested:
        batches.append({'generation': generation, 'candidates': candidates})
    with tempfile.TemporaryDirectory(prefix='extended-r2-restore-') as temporary:
        workspace = Path(temporary)
        result = compose(root, store, batches, workspace, active_identity=identity, restricted=restricted)
        evidence = {
            'schema_version': 1,
            'ready': result['ready'],
            'source_generation': result.get('source_generation', ''),
            'locales': result['locales'],
            'candidate_ids': result.get('candidate_ids', {}),
            'pages_per_locale': result.get('pages_per_locale', 0),
            'page_counts': result.get('page_counts', {}),
            'assembly': result,
            'model': MODEL_ID,
            'provider': PROVIDER,
            'paid_provider_requests': 0,
            'indexable_after_approval': True,
        }
    evidence_out.parent.mkdir(parents=True, exist_ok=True)
    evidence_out.write_bytes(stable_bytes(evidence))
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--prefix', default='_extended-locales/v1')
    parser.add_argument('--source-generation', default='')
    parser.add_argument('--approved-locales', default='')
    parser.add_argument('--candidates', default='', help='locale=sha256,locale=sha256')
    parser.add_argument('--active-state', type=Path, help='Pinned active release identity for approved carry-forward')
    parser.add_argument('--handoff', default='', help='Optional immutable daily publication handoff receipt')
    parser.add_argument('--evidence-out', required=True, type=Path)
    parser.add_argument('--restricted-paths', type=Path)
    args = parser.parse_args()
    result = restore_and_assemble(
        root=args.root,
        prefix=args.prefix,
        source_generation=args.source_generation,
        approved_locales=args.approved_locales,
        candidate_specs=args.candidates,
        evidence_out=args.evidence_out,
        active_state=args.active_state,
        handoff=args.handoff,
        restricted=json.loads(args.restricted_paths.read_bytes()) if args.restricted_paths else None,
    )
    print(json.dumps({
        'source_generation': result['source_generation'],
        'locales': result['locales'],
        'candidate_ids': result['candidate_ids'],
        'pages_per_locale': result['pages_per_locale'],
        'model': result['model'],
        'provider': result['provider'],
    }, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
