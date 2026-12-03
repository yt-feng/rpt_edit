#!/usr/bin/env python3
"""Pinned Hy-MT2 CPU translation, exclusively on Linux GitHub Actions.

Amounts and rates remain inside complete sentences. Opaque Markdown resources,
code and bounded controlled terminology (including a source-derived five-year
planning period) are masked; accepted translations are memoized by exact source and model.
The private runner-local llama server never uses a paid translation provider.
"""
from __future__ import annotations
import atexit
from collections import Counter
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time
import unicodedata
from typing import Callable, Sequence

from compare_hymt_translation import LANGUAGES, SCRIPT_PATTERNS, ModelHTTPError, request_json, require_actions, verify_model, file_sha256
from financial_quantity_integrity import FIVE_YEAR_PERIOD_RE, NUMBER, CURRENCY, SCALE, quantities, quantity_issues

MANIFEST_PATH = Path(__file__).with_name('hymt_translation_model_manifest.json')
MANIFEST = json.loads(MANIFEST_PATH.read_text(encoding='utf-8'))
PROVIDER = 'hymt'
MODEL = MANIFEST['model']['repository']
REVISION = MANIFEST['model']['revision']
# Keep the durable model identity stable across a quality-policy improvement:
# rows already accepted by the strict gates remain safe to resume, while rows
# rejected by the old policy are retried below. The pinned model/runtime and
# validation contract are unchanged.
MODEL_ID = f"{MODEL}@{REVISION}:Q8_0:natural-sentence-v4-table-structure:{hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest()[:16]}"
INSTALL_COMMAND = 'Use .github/actions/setup-offline-translation on a Linux GitHub Actions runner'
# Accept every printable Unicode scalar plus layout whitespace. The pinned
# runtime's grammar sampler rejects malformed/unfinished UTF-8 token sequences
# before its chat parser sees them; no replacement or dropped byte is allowed.
UNICODE_TEXT_GRAMMAR = r'root ::= [\x09\x0A\x0D\x20-\uD7FF\uE000-\U0010FFFF]*'
# English editorial output already rejects Hiragana, Katakana, Han and Hangul.
# Exclude the same ranges during decoding so a bilingual gloss cannot use up
# the editorial retry budget.
ENGLISH_EDITORIAL_GRAMMAR = (
    r'root ::= [\x09\x0A\x0D\x20-\u303F\u3100-\u33FF\uA000-\uABFF'
    r'\uD7B0-\uD7FF\uE000-\U0010FFFF]*'
)
# Recognize the complete reserved token even when a filename underscore or
# Markdown emphasis touches it; those surrounding underscores are punctuation.
_PLACEHOLDERS = re.compile(r'__(?:KC_PH_\d+|HYMTPH_\d+)__|__[A-Za-z0-9][A-Za-z0-9_]*?__')
_LETTERS = re.compile(r'[^\W\d_]', re.UNICODE)
# Used only by the final bounded retry after a quantity validation failure.
# The complete expression stays visible to the model on the normal path; the
# retry protects the source fact as one unit so a small CPU model cannot change
# its scale while still translating the surrounding proposition.
_QUANTITY_FACT = re.compile(
    r'(?<![A-Za-z0-9_])(?:'
    r'(?:USD|CNY|RMB|HKD|JPY|EUR|GBP|US\$|HK\$|\$|€|£)\s*[+\-−]?\d+(?:[.,]\d+)*'
    r'(?:\s*(?:thousand|million|billion|trillion|mn|mln|bn|bln|tn|万亿|千亿|百亿|十亿|千万|百万|十万|亿元|亿美元|港元|人民币|美元|元))?'
    # Keep the basis-point scale with its number, including ASCII units
    # touching Chinese/Khmer prose. Unicode word boundaries miss that case.
    rf'|{NUMBER}\s*(?:(?i:basis\s+points?|bps?)(?![A-Za-z0-9_])|(?:个|個)?(?:基点|基點))'
    r'|[+\-−]?\d+(?:[.,]\d+)*\s*(?:%|％|percentage\s+points?|百分点|個百分點|百分點|亿元|亿美元|港元|人民币|美元|元人民币|元|万亿|千亿|百亿|十亿|千万|百万|十万|亿|万)'
    r'|\d{4}年\d{1,2}月(?:\d{1,2}日)?'
    r'|\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?'
    r'|\d{1,2}[QH]\d{2,4}|\d{2,4}[QH]\d{1,2}'
    r'|[A-Za-z][A-Za-z0-9._-]*\d[A-Za-z0-9._-]*'
    r'|[+\-−]?\d+(?:st|nd|rd|th)(?![A-Za-z0-9_])'
    r'|[+\-−]?\d+(?:[.,]\d+)*(?![A-Za-z0-9_])'
    r'|\d{1,8}'
    r')(?![A-Za-z0-9_])')
# English recovery protects complete source facts, including the unit and the
# reporting period. Materialization is derived from the strict quantity parser,
# so Chinese scale words are not copied into an otherwise English sentence.
_ENGLISH_FACT = (
    rf'(?<![A-Za-z0-9_])(?:(?:{CURRENCY})\s*{NUMBER}\s*(?:{SCALE})?'
    rf'|{NUMBER}\s*(?:{SCALE})?\s*(?:{CURRENCY})'
    r'|(?:\d{4}|\d{2})\s*(?:Q[1-4]|H[12])'
    r'|(?:Q[1-4]|[1-4]Q|H[12]|[12]H)(?:\s*[,\'’\-]?\s*(?:\d{4}|\d{2}))?)(?![A-Za-z0-9_])'
    r'|(?<!\d)(?:(?:\d{4}|\d{2})\s*年\s*)?第?[一二三四1-4]季度'
    r'|(?<!\d)(?:(?:\d{4}|\d{2})\s*年\s*)?[上下]半年'
    r'|(?<![零〇一二两三四五六七八九十\d])[一二两三四五六七八九十]成[零〇一二两三四五六七八九]?(?!不变|不變)'
)
_ENGLISH_QUANTITY_FACT = re.compile(
    r'(?P<english_fact>' + _ENGLISH_FACT + r')|' + _QUANTITY_FACT.pattern, re.I)

# Financial amounts, dates, percentages, names, and predicates are intentionally
# absent from opaque-resource masking: splitting those away from the sentence
# changed financial meaning. Exact five-year period terminology is handled
# separately below, with its ordinal derived directly from the source.
_OPAQUE = re.compile(
    r'(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)'
    r'|!\[(?:\\.|[^\]\\])*\]\((?:[^()\n]|\([^()\n]*\))*\)'
    r'|\[\[[A-Za-z0-9_:-]+\]\]'
    r'|(?<=\]\()(?:(?:[^()\n]|\([^()\n]*\))+)(?=\))'
    r'|(?<=\]\[)[^\]\n]+(?=\])'
    r'|(?i:<(?:script|style|pre|code)\b[^>]*>.*?</(?:script|style|pre|code)\s*>)'
    r'|\$\$.*?\$\$'
    r'|(?<![\\\w])\$(?=[A-Za-z\\])(?=[^$\n]*[=^_{}+*/\\])[^$\n]+\$'
    r'|<!--.*?-->|<(?:"[^"]*"|\x27[^\x27]*\x27|[^\x27">])*>'
    r'|(?:https?://|mailto:)(?:[^\s<>\[\]()]|\([^\s<>\[\]()]*\))+'
    r'|&(?:\#\d+|\#x[\da-fA-F]+|[A-Za-z]+);'
    r'|\\.', re.DOTALL)
_ENGINES: dict[str, object] = {}
_LOCK = threading.RLock()
# Finance vocabulary constrains individual concepts, never whole sentences.
# Rates must remain distinct from the corresponding absolute profit amounts.
_KOREAN_FINANCIAL_TERMS = (
    (r'毛(?:利润|利)率|\bgross(?:\s+profit)?\s+margin\b', '매출총이익률', True),
    (r'(?:营业|经营)利润率|\boperating(?:\s+profit)?\s+margin\b', '영업이익률', True),
    (r'净利润率|净利率|\bnet(?:\s+profit)?\s+margin\b', '순이익률', True),
    (r'毛利润(?!率)|毛利(?!润?率)|\bgross\s+profit\b(?!\s+margin)', '매출총이익', False),
    (r'(?:营业|经营)利润(?!率)|\boperating\s+profit\b(?!\s+margin)', '영업이익', False),
    (r'净利润(?!率)|\bnet\s+profit\b(?!\s+margin)', '순이익', False),
    (r'销售收入|营业收入|\bsales\s+revenue\b', '매출액', False),
)


def financial_glossary(text: str, target: str) -> str:
    if target != 'ko':
        return ''
    constraints = []
    for pattern, term, _is_rate in _KOREAN_FINANCIAL_TERMS:
        match = re.search(pattern, text, re.I)
        if match:
            constraints.append(f'{match.group()} = {term}')
    if not constraints:
        return ''
    return ('Use these Korean financial terms for the corresponding source concepts: '
            + '; '.join(constraints)
            + '. Keep gross, operating and net profit margins distinct from one another and from profit amounts. ')


def validate_financial_terms(source: str, translated: str, target: str) -> None:
    """Optional review diagnostic; never called by the production release gate."""
    if target != 'ko':
        return
    compact = re.sub(r'\s+', '', translated)
    expected = {term for pattern, term, is_rate in _KOREAN_FINANCIAL_TERMS
                if is_rate and re.search(pattern, source, re.I)}
    if any(term not in compact for term in expected):
        raise OfflineTranslationError('Hy-MT2 changed or omitted a Korean financial margin concept')
    # An isolated gross-margin assertion must not acquire an operating margin.
    if '매출총이익률' in expected and '영업이익률' not in expected and '영업이익률' in compact:
        raise OfflineTranslationError('Hy-MT2 confused gross margin with operating margin')

class OfflineTranslationError(RuntimeError):
    """Missing pinned runtime or an incomplete/structurally invalid translation."""

    def __init__(self, message: str, *, code: str = 'offline-runtime'):
        super().__init__(message)
        self.code = code


class TranslationBudgetExceeded(TimeoutError):
    """The whole run's monotonic deadline has elapsed, not one HTTP request."""


class OfflineTranslationValidationError(OfflineTranslationError):
    """A completed model response failed content validation, not runtime setup."""


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _checkpoint_digest(record: dict) -> str:
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _retained_reason(path: Path, event: dict) -> str | None:
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    reason = record.get('reason')
    if not isinstance(reason, str) or not reason:
        return None
    expected = {**event, 'context': path.parent.name, 'reason': reason}
    if record != {**expected, 'checksum': _checkpoint_digest(expected)}:
        return None
    return reason


def normalize_language(language: str) -> str:
    value = str(language).strip().lower().replace('_', '-')
    # Traditional Chinese must retain a distinct target/cache namespace.
    if value in {'zh-hant', 'zh-tw', 'zh-hk', 'zh-mo'} or value.startswith('zh-hant-'):
        return 'zh-Hant'
    code = value.split('-')[0]
    code = {'jp': 'ja', 'kr': 'ko', 'cn': 'zh', 'fil': 'tl'}.get(code, code)
    if code not in LANGUAGES:
        raise OfflineTranslationError(f'Unsupported offline language: {language}')
    return code


def _detect_source(text: str) -> str:
    clean = _PLACEHOLDERS.sub('', _OPAQUE.sub('', text))
    for language, pattern in (('ar', r'[\u0600-\u06ff]'), ('ko', r'[\uac00-\ud7af]'), ('ja', r'[\u3040-\u30ff]')):
        if re.search(pattern, clean):
            return language
    han = len(re.findall(r'[\u3400-\u9fff]', clean))
    words = re.findall(r'[A-Za-z]{2,}', clean)
    return 'zh' if han and not (len(words) >= 4 and sum(map(len, words)) > han * 2) else 'en'


def split_sentences(text: str, limit: int = 1800) -> list[str]:
    """Bound context only at sentence ends, never in a financial assertion."""
    parts = []
    while len(text) > limit:
        candidates = list(re.finditer(r'[。！？](?:\s*)|[.!?](?=\s|$)(?:\s*)', text[:limit + 1]))
        if not candidates:
            raise OfflineTranslationError('Single sentence exceeds offline context limit; source retained',
                                          code='offline-context-limit')
        end = candidates[-1].end()
        parts.append(text[:end])
        text = text[end:]
    if text:
        parts.append(text)
    return parts


def _mask(text: str, target: str) -> tuple[str, dict[str, str], dict[str, str]]:
    replacements: dict[str, str] = {}
    terms: dict[str, str] = {}
    def reserve(value: str, dictionary: dict[str, str]) -> str:
        index = len(replacements) + len(terms)
        token = f'__HYMTPH_{index:04d}__'
        while token in text or token in replacements or token in terms:
            index += 1
            token = f'__HYMTPH_{index:04d}__'
        dictionary[token] = value
        return token
    masked = _OPAQUE.sub(lambda match: reserve(match.group(), replacements), text)
    if target == 'zh':
        # The model can replace a current plan with the historically common
        # preceding plan (15th -> 14th). Treat this named planning period as a
        # controlled term, deriving its ordinal from the exact source digits.
        # All surrounding claims and amounts remain in the same model request.
        masked = FIVE_YEAR_PERIOD_RE.sub(
            lambda match: reserve(f'第{int(match[1])}个五年', terms), masked)
        # Keep the source innovation category visible instead of allowing the
        # model to collapse FIC Innovation into generic medical innovation.
        masked = re.sub(r'\bFIC\s+Innovation\b', lambda _match: reserve('FIC创新', terms), masked, flags=re.I)
    if target == 'ko':
        for pattern, term, _is_rate in _KOREAN_FINANCIAL_TERMS:
            masked = re.sub(pattern, lambda _match, term=term: reserve(term, terms), masked, flags=re.I)
    return masked, replacements, terms


def _english_quantity_fact(value: str) -> str:
    facts = quantities(value)
    if len(facts) != 1 or sum(facts.values()) != 1:
        return value
    (fact,) = facts
    kind = fact[0]
    def decimal_text(number, *, grouped=False):
        value = format(number, ',f' if grouped else 'f')
        return value.rstrip('0').rstrip('.') if '.' in value else value
    if kind == 'currency':
        return f'{fact[1]} {decimal_text(fact[2], grouped=True)}'
    if kind == 'percent':
        return f'{decimal_text(fact[1])}%'
    if kind in {'quarter', 'half'}:
        return ('Q' if kind == 'quarter' else 'H') + str(fact[2]) + (f' {fact[1]}' if fact[1] is not None else '')
    return value


def _mask_quantity_facts(text: str, start: int, *, target: str | None = None) -> tuple[str, dict[str, str]]:
    replacements: dict[str, str] = {}

    def reserve(match: re.Match[str]) -> str:
        index = start + len(replacements)
        token = f'__HYMTPH_{index:04d}__'
        # Existing caller tokens can have sparse identifiers, so the number
        # of adapter replacements is not the next unused token identifier.
        while token in text or token in replacements:
            index += 1
            token = f'__HYMTPH_{index:04d}__'
        original = match.group()
        replacements[token] = (_english_quantity_fact(original)
            if target == 'en' and match.groupdict().get('english_fact') else original)
        return token

    pattern = _ENGLISH_QUANTITY_FACT if target == 'en' else _QUANTITY_FACT
    return pattern.sub(reserve, text), replacements


def _quantity_retry_input(text: str, start: int, *, target: str) -> tuple[str, dict[str, str], dict[str, str]]:
    """Expose canonical English facts while retaining opaque resource tokens."""
    masked, replacements = _mask_quantity_facts(text, start, target=target)
    visible = {}
    if target == 'en':
        for token, value in list(replacements.items()):
            facts = quantities(value)
            if (len(facts) == 1 and sum(facts.values()) == 1
                    and next(iter(facts))[0] in {'currency', 'percent', 'quarter', 'half'}
                    and not re.search(r'[\u3400-\u9fff]', value)):
                # This spelling is derived from the source parser. The final
                # full-source quantity comparison still rejects any change.
                masked = masked.replace(token, ' ' + value + ' ')
                visible[token] = replacements.pop(token)
        if visible and quantities(text) != quantities(_restore_terms(masked, replacements)):
            raise OfflineTranslationValidationError('English retry quantity canonicalization changed a source fact')
    return masked, replacements, visible


def quantity_failure_diagnostics(source: str, response: str | None,
                                 source_language: str = "", target_language: str = "") -> dict:
    """Only bounded normalized numeric facts; never source or rejected prose."""
    def signature(counter):
        rows = []; truncated = len(counter) > 20
        for fact, count in list(counter.items())[:20]:
            values = [str(value) if value is not None else None for value in fact[1:]]
            truncated = truncated or any(value is not None and len(value) > 128 for value in values)
            rows.append({'kind': fact[0], 'values': [value[:128] if value is not None else None for value in values],
                         'count': count})
        return {'rows': rows, 'total_rows': len(counter), 'truncated': truncated}
    named_events = {source_language, target_language} == {"zh", "en"}
    before = quantities(source, named_events=named_events, language=source_language)
    after = None
    if isinstance(response, str):
        after = quantities(response, named_events=named_events, language=target_language)
        # Match the gate's context-sensitive month pass as well as its locale
        # and named-event grammar; diagnostics must describe the same facts.
        if any(key[0] == "month" and key[1] is None for key in before.keys() | after.keys()):
            before = quantities(source, bare_months=True, named_events=named_events, language=source_language)
            after = quantities(response, bare_months=True, named_events=named_events, language=target_language)
    result = {'source': signature(before), 'response_available': isinstance(response, str),
              'maximum_rows': 20, 'maximum_value_characters': 128}
    if after is not None:
        result.update(response=signature(after), missing=signature(before-after), extra=signature(after-before))
    return result


def placeholder_diagnostics(model_input: str, response: str | None) -> dict:
    """Content-free counts distinguish missing tokens from spelling damage."""
    expected = Counter(_PLACEHOLDERS.findall(model_input))
    def counts(value):
        actual = Counter(_PLACEHOLDERS.findall(value))
        missing, extra = expected - actual, actual - expected
        return {'found': sum(actual.values()), 'missing': sum(missing.values()),
                'extra': sum(extra.values()),
                'duplicate_expected': sum(max(actual[token] - count, 0) for token, count in expected.items())}
    result = {'expected': sum(expected.values()), 'response_available': isinstance(response, str)}
    if not isinstance(response, str):
        return result
    actual = Counter(_PLACEHOLDERS.findall(response)); missing = expected - actual
    compact = re.sub(r'\s+', '', response)
    nfkc = re.sub(r'\s+', '', unicodedata.normalize('NFKC', response))
    unescaped = nfkc.replace('\\_', '_')
    return {**result, 'canonical': counts(response), 'no_whitespace': counts(compact),
            'nfkc_no_whitespace': counts(nfkc), 'markdown_unescaped': counts(unescaped),
            'missing_token_sha256': [hashlib.sha256(token.encode()).hexdigest() for token in list(missing)[:20]],
            'maximum_reported_tokens': 20, 'missing_tokens_truncated': len(missing) > 20}


def _restore_terms(value: str, terms: dict[str, str]) -> str:
    for token, term in terms.items():
        value = value.replace(token, term)
    return value


def _restore_table_edges(source: str, result: str) -> str:
    """Restore optional row-edge pipes only when all data columns still match.

    Markdown permits a table row without its exterior pipes. The translation
    output keeps the source spelling, while dropped interior separators remain
    an error. Values and text are never split into separate model requests.
    """
    source = source.strip()
    if not (source.startswith('|') and source.endswith('|') and source.count('|') >= 2):
        return result
    inner = result.strip()
    if inner.startswith('|'):
        inner = inner[1:]
    if inner.endswith('|'):
        inner = inner[:-1]
    if len(inner.split('|')) != len(source[1:-1].split('|')):
        return result
    return '|' + inner + '|'


def validate_result(source: str, result: str, source_language: str, target: str,
                    *, markdown: bool = True, check_quantities: bool = True,
                    optional_placeholders: tuple[str, ...] = ()) -> None:
    if not result.strip():
        raise OfflineTranslationValidationError('Empty Hy-MT2 translation')
    if re.search(r'[\ufffd\ud800-\udfff]', result):
        raise OfflineTranslationValidationError('Invalid Unicode translation')
    expected, actual = _PLACEHOLDERS.findall(source), _PLACEHOLDERS.findall(result)
    optional = set(optional_placeholders)
    if (set(actual) - set(expected)
            or Counter(token for token in expected if token not in optional)
            != Counter(token for token in actual if token not in optional)):
        raise OfflineTranslationValidationError('Hy-MT2 changed, omitted, or duplicated a protected placeholder')
    # HTML titles and table cells are plain text too. Validate pipe boundaries
    # inside the model retry/cache boundary, not only in the page builder.
    if source.count('|') != result.count('|'):
        raise OfflineTranslationValidationError('Hy-MT2 changed Markdown structure: |')
    # Report/editorial callers retain strict quantities. Website SEO callers
    # explicitly select advisory quantities while retaining structural checks.
    if check_quantities:
        problems = quantity_issues(source, result, source_language, target)
        if problems:
            raise OfflineTranslationValidationError('Hy-MT2 quantity validation failed: ' + '; '.join(problems))
    # Catalog filenames are plain text: their ~ and _ characters are often
    # punctuation substitutions, not Markdown. The caller must opt in to that
    # format; report Markdown retains all existing structural checks.
    if markdown:
        # A site's numeric data token is presentation text, not Markdown
        # emphasis. Resource/code tokens remain mandatory above.
        format_source = _PLACEHOLDERS.sub(lambda match: '' if match[0] in optional else match[0], source)
        format_result = _PLACEHOLDERS.sub(lambda match: '' if match[0] in optional else match[0], result)
        for marker in ('|', '[', ']', '*', '_', '~', '`'):
            if format_source.count(marker) != format_result.count(marker):
                raise OfflineTranslationValidationError(f'Hy-MT2 changed Markdown structure: {marker}')
        destination_shape = r'\]\(__HYMTPH_\d+__\)|\]\[__HYMTPH_\d+__\]'
        if Counter(re.findall(destination_shape, source)) != Counter(re.findall(destination_shape, result)):
            raise OfflineTranslationValidationError('Hy-MT2 changed a Markdown link destination boundary')
    clean = _PLACEHOLDERS.sub('', result)
    if _LETTERS.search(_PLACEHOLDERS.sub('', source)):
        if target not in SCRIPT_PATTERNS or not re.search(SCRIPT_PATTERNS[target], clean):
            raise OfflineTranslationValidationError('Hy-MT2 target script missing')


class _HyMTEngine:
    def __init__(self, directory: Path):
        try:
            require_actions()
        except RuntimeError as error:
            raise OfflineTranslationError(str(error)) from error
        self.manifest = MANIFEST
        self.model = directory / MANIFEST['model']['filename']
        binary = Path(os.environ.get('HYMT_SERVER_BIN', ''))
        receipt_path = directory / 'hymt-model-provenance.json'
        try:
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            if receipt.get('runtime_revision') != MANIFEST['runtime']['revision'] or receipt.get('model_sha256') != MANIFEST['model']['sha256']:
                raise ValueError('Manifest identity mismatch')
            verify_model(self.model, MANIFEST)
            self.server_sha256 = receipt.get('server_sha256')
            if not binary.is_file() or file_sha256(binary) != receipt.get('server_sha256'):
                raise ValueError('Pinned runtime binary checksum mismatch')
        except (OSError, ValueError) as error:
            raise OfflineTranslationError(f'Missing or invalid Hy-MT2 provenance: {error}') from error
        threads = max(1, min(4, int(os.environ.get('PORTAL_OFFLINE_TRANSLATION_THREADS', '4'))))
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.port = probe.getsockname()[1]
        self.log = (Path(os.environ.get('RUNNER_TEMP', '.')) / f'hymt-server-{os.getpid()}.log').open('w')
        command = [str(binary), '--model', str(self.model), '--alias', 'hymt-offline',
                   '--host', '127.0.0.1', '--port', str(self.port), '--gpu-layers', '0', '--device', 'none',
                   '--threads', str(threads), '--threads-batch', str(threads), '--ctx-size', '8192',
                   '--parallel', '1', '--cache-ram', '0', '--jinja', '--offline']
        self.process = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT)
        atexit.register(self.close)
        start = time.monotonic()
        while time.monotonic() - start < 180:
            if self.process.poll() is not None:
                raise OfflineTranslationError('Hy-MT2 pinned runtime exited during startup')
            try:
                request_json(self.port, '/health', timeout=2)
                return
            except (OSError, RuntimeError, json.JSONDecodeError):
                time.sleep(1)
        self.close()
        raise OfflineTranslationError('Hy-MT2 pinned runtime startup timeout')

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.log.close()

    def translate(self, text: str, source: str, target: str, *, quality_retry: int = 0,
                  deadline: float | None = None, english_editorial: bool = False) -> str:
        prompt = (f'Translate the following text into {LANGUAGES[target]}. '
                  'Note that you should only output the translated result without any additional explanation. '
                  'Preserve all __KC_PH_...__ and __HYMTPH_...__ placeholders exactly, including their order. '
                  'Do not append inferred units or percent signs to placeholders. '
                  'Each __HYMTPH_...__ is an already translated noun or protected resource; integrate it without rewriting it. '
                  'Preserve Markdown formatting. Do not add Markdown table pipes, brackets, backticks, emphasis markers, or other formatting that is not present in the input. '
                  'Do not change financial facts, units, or comparisons. '
                  'Copy every source digit sequence, date, percentage, currency amount, and numeric unit exactly; '
                  'translate the surrounding words without normalizing, rounding, dropping, or inventing numeric facts. '
                  + financial_glossary(text, target) + '\n' + text)
        if quality_retry:
            prompt = (f'Quality retry {quality_retry}: the previous draft failed a strict structural or '
                      'financial-integrity check. Use the requested target script for all translatable words. '
                      'If the input is a short heading, still translate it; do not copy the source verbatim. '
                      + ('A short Hindi heading must contain Devanagari letters, not only Latin words or numbers. ' if target == 'hi' else '') +
                      'Copy each complete numeric expression, date, percentage, currency and unit exactly '
                      'from the input; do not convert its scale or currency. Preserve every placeholder and '
                      'Markdown delimiter exactly. Output only the corrected translation.\n' + prompt)
        if target == 'en' and quality_retry == 2:
            # The final English attempt may protect a whole financial fact.
            # Describe the actual tokens, not invented namespace examples or
            # only noun/resource semantics. Validation still requires every
            # original token and the fully restored source quantities.
            counts = Counter(_PLACEHOLDERS.findall(text))
            inventory = '; '.join(f'{token}: {count} occurrence(s)' for token, count in counts.items())
            protected_instruction = (
                'The input contains literal protected values. Each token represents one complete '
                'financial quantity (including its currency, scale, or unit), translated term, or resource. '
                f'These exact tokens must appear with these counts: {inventory}. '
                'Copy each token unchanged at its corresponding place in the translated sentence, '
                'in the same order. Do not translate, omit, duplicate, or explain a token. '
            ) if counts else ''
            prompt = (
                f'Translate the following {LANGUAGES[source]} text into English. '
                'Output only the translation, without explanation, commentary, or notes. '
                + protected_instruction +
                'Do not add numbers, units, or formatting. Preserve all other source figures and Markdown. '
                'Translate this source text only:\n' + text)
        grammar = UNICODE_TEXT_GRAMMAR
        if english_editorial and target == 'en':
            grammar = ENGLISH_EDITORIAL_GRAMMAR
            prompt = ('Write the entire translation in English. Use established English names or romanize '
                      'proper names. Translate parenthetical source text and omit bilingual glosses.\n' + prompt)
        sampling = dict(MANIFEST['sampling'])
        if quality_retry:
            # Keep the pinned model/runtime and all sampling bounds, while
            # making the bounded second attempt meaningfully independent.
            sampling['seed'] = int(sampling.get('seed', 0)) + quality_retry
        # A 240-second socket timeout used to escape as the whole four-hour
        # budget, abandoning the remaining pages after only minutes. Retry
        # transient runner-model requests with a larger bounded allowance;
        # every attempt still obeys the same run deadline and validation gates.
        for attempt, allowance in enumerate((240, 480, 720)):
            timeout = allowance if deadline is None else min(allowance, deadline - time.monotonic())
            if timeout <= 0:
                raise TranslationBudgetExceeded('Local translation time budget reached')
            try:
                payload = {
                    'model': 'hymt-offline', 'messages': [{'role': 'user', 'content': prompt}],
                    'stream': False, 'cache_prompt': False, 'grammar': grammar, **sampling,
                }
                self.last_request_sha256 = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                response = request_json(self.port, '/v1/chat/completions', payload, timeout=timeout)
                break
            except (OSError, http.client.HTTPException, ModelHTTPError, json.JSONDecodeError) as error:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TranslationBudgetExceeded('Local translation time budget reached') from None
                code = ('offline-request-timeout' if isinstance(error, TimeoutError) else
                        'offline-response-invalid' if isinstance(error, json.JSONDecodeError) else
                        f'offline-http-{error.status}' + (f'-{error.category}' if error.category else '') if isinstance(error, ModelHTTPError) else
                        'offline-transport')
                retryable = not isinstance(error, ModelHTTPError) or error.status in {408, 429, 500, 502, 503, 504}
                if not retryable or attempt == 2:
                    raise OfflineTranslationError('Pinned model request failed after bounded attempts', code=code) from None
        try:
            choice = response['choices'][0]
            content = choice['message'].get('content') or ''
        except (IndexError, KeyError, TypeError, AttributeError):
            raise OfflineTranslationError('Invalid model response envelope', code='offline-response-invalid') from None
        if choice.get('finish_reason') == 'length':
            raise OfflineTranslationValidationError('Hy-MT2 output reached token limit')
        if choice.get('finish_reason') != 'stop':
            raise OfflineTranslationError('Hy-MT2 output did not finish', code='offline-model-incomplete')
        return content


class HyMTOfflineTranslator:
    def __init__(self, cache_dir: str | Path | None = None, *, model_dir: str | Path | None = None,
                 engine_factory: Callable[[str, str], object] | None = None, batch_size: int = 1,
                 diagnostic_callback: Callable[[dict], None] | None = None,
                 validation_attempts: int = 3, quantity_policy: str = 'strict',
                 materialized_validator: Callable[[str], None] | None = None,
                 english_editorial: bool = False):
        self.cache_dir = Path(cache_dir or os.environ.get('HYMT_TRANSLATION_CACHE') or os.environ.get('PORTAL_OFFLINE_TRANSLATION_CACHE', '.cache/hymt-translation'))
        self.model_dir = Path(model_dir or os.environ.get('HYMT_MODEL_DIR', '.cache/hymt-model'))
        self._engine_factory = engine_factory
        # Explicit opt-in for the fixed public smoke corpus only; never printed or persisted here.
        self._diagnostic_callback = diagnostic_callback
        if materialized_validator is not None and not callable(materialized_validator):
            raise ValueError('materialized_validator must be callable')
        # A caller may tighten output acceptance inside the existing retry
        # bound. It must raise OfflineTranslationValidationError on rejection.
        # The complete-unit caller contract still runs after fragment assembly.
        self._materialized_validator = materialized_validator
        self._english_editorial = english_editorial
        if validation_attempts not in {1, 2, 3}:
            raise ValueError('validation_attempts must be 1..3')
        if quantity_policy not in {'strict', 'advisory'}:
            raise ValueError('quantity_policy must be strict or advisory')
        self.validation_attempts = validation_attempts
        self.quantity_policy = quantity_policy
        self.deadline = None
        self.model_id = MODEL_ID
        self.stats = {'cache_hits': 0, 'translated_fragments': 0, 'batch_requests': 0}
        self.failure_diagnostics: list[dict] = []
        self.validation_failure_count = 0
        self.quantity_warning_count = 0
        self.quantity_warning_diagnostics: list[dict] = []

    def _record_quantity_warning(self, source: str, translated: str, source_language: str, target: str,
                                 optional_placeholders: tuple[str, ...] = ()) -> None:
        """Bounded, content-free SEO diagnostics never drive retries or fallback."""
        try:
            problems = quantity_issues(source, translated, source_language, target)
        except Exception:
            # Optional diagnostics must not discard a structurally accepted
            # SEO translation. Strict callers invoke the parser separately.
            problems = ['quantity_diagnostic_unavailable']
        if any(source.count(token) != translated.count(token) for token in optional_placeholders):
            problems = [*problems, 'numeric_data_placeholder_changed']
        if not problems:
            return
        self.quantity_warning_count += 1
        if len(self.quantity_warning_diagnostics) < 20:
            known_codes = {'invalid_calendar_date', 'invalid_numeric_format',
                           'financial_quantity_changed_missing_or_added', 'quantity_diagnostic_unavailable',
                           'numeric_data_placeholder_changed'}
            self.quantity_warning_diagnostics.append({
                'source_sha256': hashlib.sha256(source.encode()).hexdigest(),
                'target_language': target,
                'codes': sorted({code if code in known_codes else 'quantity_diagnostic_unavailable'
                                 for code in problems}),
            })

    def set_deadline(self, deadline: float) -> None:
        self.deadline = deadline

    def _check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TranslationBudgetExceeded('Local translation time budget reached')

    def _engine(self, source: str, target: str):
        if self._engine_factory:
            return self._engine_factory(source, target)
        key = str(self.model_dir.resolve())
        if key not in _ENGINES:
            _ENGINES[key] = _HyMTEngine(self.model_dir)
        return _ENGINES[key]

    def _memo_identity(self, core: str, target: str, source: str, *, markdown: bool) -> tuple[dict, Path]:
        identity = {'provider': PROVIDER, 'model': MODEL_ID, 'source_language': source,
                    'target_language': target, 'source_sha256': hashlib.sha256(core.encode()).hexdigest()}
        if not markdown:
            identity['text_format'] = 'plain'
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        path = self.cache_dir / key[:2] / f'{key}.json'
        return identity, path

    def discard_translation(self, text: str, target: str, source: str | None = None, *, markdown: bool = True) -> None:
        """Retry this exact unit after a caller rejects its content quality."""
        target = normalize_language(target)
        source = normalize_language(source) if source else None
        for piece in split_sentences(text):
            core = piece.strip()
            _identity, path = self._memo_identity(core, target, source or _detect_source(core), markdown=markdown)
            path.unlink(missing_ok=True)

    def _translate_part(self, text: str, target: str, source: str | None, *, markdown: bool = True,
                        optional_placeholders: tuple[str, ...] = ()) -> str:
        leading, trailing = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
        core = text.strip()
        detected = source or _detect_source(core)
        if not core or detected == target or not _LETTERS.search(_PLACEHOLDERS.sub('', _OPAQUE.sub('', core))):
            return text
        identity, path = self._memo_identity(core, target, detected, markdown=markdown)
        masked, replacements, terms = _mask(core, target)
        active_replacements = replacements
        fresh_translation = False
        cache_value = None
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
            if all(cached.get(name) == value for name, value in identity.items()):
                value = cached['translation']
                # Cache stores the validated masked form, independent of source URLs.
                validate_result(masked, value, detected, target, markdown=markdown, check_quantities=False,
                                optional_placeholders=optional_placeholders)
                if self._materialized_validator is not None:
                    restored = _restore_terms(value, terms)
                    for token, original in replacements.items():
                        restored = restored.replace(token, original)
                    self._materialized_validator(restored)
                self.stats['cache_hits'] += 1
            else:
                raise ValueError('Cache identity changed')
        except (OSError, ValueError, KeyError, TypeError, OfflineTranslationError):
            try:
                self._check_deadline()
                engine = self._engine(detected, target)
                attempt_count = self.validation_attempts if isinstance(engine, _HyMTEngine) else 1
                max_attempts = attempt_count
                for attempt in range(max_attempts):
                    self._check_deadline()
                    model_input = masked
                    quantity_retry_replacements: dict[str, str] = {}
                    if attempt == 2 and isinstance(engine, _HyMTEngine) and self.quantity_policy == 'strict':
                        model_input, quantity_retry_replacements, _visible_facts = _quantity_retry_input(
                            masked, len(replacements) + len(terms), target=target)
                    value = None
                    try:
                        with _LOCK:
                            if isinstance(engine, _HyMTEngine):
                                budget = {'deadline': self.deadline} if self.deadline is not None else {}
                                if self._english_editorial and target == 'en':
                                    budget['english_editorial'] = True
                                value = engine.translate(model_input, detected, target, quality_retry=attempt, **budget)
                            else:
                                # Test doubles and future adapters retain the
                                # established three-argument contract.
                                value = engine.translate(model_input, detected, target)
                        if self._diagnostic_callback is not None:
                            self._diagnostic_callback({'model_input': model_input, 'raw_translation': value,
                                                       'source_language': detected, 'target_language': target,
                                                       'quality_retry': attempt,
                                                       'controlled_terms': dict(terms)})
                        if markdown:
                            value = _restore_table_edges(model_input, value)
                        validate_result(model_input, value, detected, target, markdown=markdown, check_quantities=False,
                                        optional_placeholders=optional_placeholders)
                        # Validate the materialized result inside the same
                        # bounded retry loop. Otherwise a quantity-protected
                        # third response could pass the masked check and only
                        # fail after the retry budget had already been spent.
                        cache_value = _restore_terms(value, quantity_retry_replacements)
                        materialized = _restore_terms(cache_value, terms)
                        for token, original in replacements.items():
                            materialized = materialized.replace(token, original)
                        validate_result(core, materialized, detected, target, markdown=markdown,
                                        check_quantities=self.quantity_policy == 'strict',
                                        optional_placeholders=optional_placeholders)
                        if self._materialized_validator is not None:
                            self._materialized_validator(materialized)
                        value = materialized
                        active_replacements = replacements
                        fresh_translation = True
                        break
                    except OfflineTranslationValidationError as error:
                        if attempt + 1 >= attempt_count:
                            self.validation_failure_count += 1
                            if len(self.failure_diagnostics) < 20:
                                self.failure_diagnostics.append({
                                    'source_sha256': hashlib.sha256(core.encode()).hexdigest(),
                                    'source_characters': len(core), 'target_language': target,
                                    'quality_retry': attempt,
                                    'model_input_sha256': hashlib.sha256(model_input.encode()).hexdigest(),
                                    'request_sha256': getattr(engine, 'last_request_sha256', None),
                                    'server_sha256': getattr(engine, 'server_sha256', None),
                                    'response_sha256': hashlib.sha256(value.encode(errors='surrogatepass')).hexdigest()
                                        if isinstance(value, str) else None,
                                    'response_characters': len(value) if isinstance(value, str) else None,
                                    'placeholders': placeholder_diagnostics(model_input, value),
                                    'quantities': quantity_failure_diagnostics(core,
                                        _restore_terms(_restore_terms(_restore_terms(value, quantity_retry_replacements), terms), replacements)
                                        if isinstance(value, str) else None, detected, target)})
                            raise
            except OfflineTranslationError:
                raise
            except TimeoutError:
                raise
            except Exception as error:
                raise OfflineTranslationError(f'Hy-MT2 translation failed: {error}') from error
        value = _restore_terms(value, terms)
        for token, original in active_replacements.items():
            value = value.replace(token, original)
        # Validate the materialized response as well as the masked response.
        # Both cache and new output pass the caller's current policy. Keep the
        # cache identity stable: advisory can reuse strict rows without new
        # inference, and strict callers still reject numeric drift in an
        # advisory-written row before returning it.
        validate_result(core, value, detected, target, markdown=markdown,
                        check_quantities=self.quantity_policy == 'strict',
                        optional_placeholders=optional_placeholders)
        if self._materialized_validator is not None:
            self._materialized_validator(value)
        if self.quantity_policy == 'advisory':
            self._record_quantity_warning(core, value, detected, target, optional_placeholders)
        if fresh_translation:
            atomic_json(path, {**identity, 'translation': cache_value, 'quantity_policy': self.quantity_policy,
                               'created_at': datetime.now(timezone.utc).isoformat()})
            self.stats['translated_fragments'] += 1
            self.stats['batch_requests'] += 1
        return leading + value.strip() + trailing

    def translate(self, text: str, target: str, source: str | None = None, *, markdown: bool = True) -> str:
        target = normalize_language(target)
        source = normalize_language(source) if source else None
        if not text or source == target:
            return text
        return ''.join(self._translate_part(piece, target, source, markdown=markdown) for piece in split_sentences(text))

    def translate_many(self, texts: Sequence[str], target: str, source: str | None = None) -> list[str]:
        return [self.translate(text, target, source) for text in texts]

    def translate_site_text(self, text: str, target: str, *, data_placeholders: tuple[str, ...] = ()) -> str:
        """Honor the page builder's exact numeric-token classification only."""
        if self.quantity_policy != 'advisory':
            raise ValueError('Site data placeholders require advisory quantity policy')
        if (not isinstance(data_placeholders, tuple)
                or any(not isinstance(token, str) or not re.fullmatch(r'__KC_PH_\d{3,}__', token)
                       or token not in _PLACEHOLDERS.findall(text) for token in data_placeholders)):
            raise ValueError('Invalid site numeric data placeholder')
        target = normalize_language(target)
        return ''.join(self._translate_part(piece, target, None, optional_placeholders=data_placeholders)
                       for piece in split_sentences(text))

    def _retained_directory(self, markdown: str, target: str, source: str | None) -> Path | None:
        # A retained line cannot be revalidated like an accepted translation.
        # Revisit it whenever the pinned model, validation code or input changes.
        if (os.environ.get('REPORT_REUSE_RETAINED_LINES') != '1'
                or self._materialized_validator is not None or self._diagnostic_callback is not None):
            return None
        policy_files = (Path(__file__), Path(__file__).with_name('financial_quantity_integrity.py'),
                        Path(__file__).with_name('compare_hymt_translation.py'))
        context = {
            'policy': [file_sha256(path) for path in policy_files],
            'provider': PROVIDER, 'model': self.model_id, 'source': source, 'target': target,
            'attempts': self.validation_attempts, 'quantity_policy': self.quantity_policy,
            'english_editorial': self._english_editorial,
            'document_sha256': hashlib.sha256(markdown.encode()).hexdigest(),
        }
        return self.cache_dir / 'retained-lines' / _checkpoint_digest(context)

    def translate_markdown(self, markdown: str, target: str = 'zh', source: str | None = None,
                           *, source_fallback: Callable[[dict], None] | None = None) -> str:
        retained = self._retained_directory(markdown, target, source) if source_fallback is not None else None
        result, fence, raw_end = [], None, None
        for line_number, line in enumerate(markdown.splitlines(keepends=True), start=1):
            marker = re.match(r'^\s*(`{3,}|~{3,})', line)
            if raw_end:
                result.append(line)
                if raw_end in line.lower(): raw_end = None
                continue
            if fence:
                result.append(line)
                if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence): fence = None
                continue
            if marker:
                fence = marker[1]
                result.append(line)
                continue
            raw_start = re.match(r'^\s*(<!--|<(script|style|pre|code)\b)', line, re.I)
            if raw_start:
                end = '-->' if raw_start[1] == '<!--' else '</' + raw_start[2].lower() + '>'
                result.append(line)
                raw_end = None if end in line.lower() else end
                continue
            if re.match(r'^(?: {4}|\t)|^\s*\[[^]]+\]:|^\s*\|?[\s:|\-]+\|?\s*$', line):
                result.append(line)
                continue
            prefix = re.match(r'^(?:\s*>\s*)*(?:\s{0,3}#{1,6}\s+|\s*[-+*]\s+(?:\[[ xX]\]\s+)?|\s*\d+[.)]\s+)?', line).group()
            if retained is not None:
                checkpoint = retained / f'{line_number}.json'
                event = {'line': line_number, 'source_sha256': hashlib.sha256(line.encode()).hexdigest()}
                reason = _retained_reason(checkpoint, event)
                if reason is not None:
                    source_fallback({**event, 'reason': reason})
                    self.stats['retained_line_hits'] = self.stats.get('retained_line_hits', 0) + 1
                    result.append(line)
                    continue
            try:
                translated = prefix + self.translate(line[len(prefix):], target, source)
            except OfflineTranslationError as error:
                # An unsplittable source sentence is a content limitation,
                # not a broken runtime. Reports already opt in to retaining
                # rejected units; use that same explicit, diagnosed path
                # instead of losing the whole report/shard. Strict callers
                # and all other runtime failures still stop here.
                retainable = (isinstance(error, OfflineTranslationValidationError)
                              or error.code == 'offline-context-limit')
                if source_fallback is None or not retainable:
                    raise
                # Preserve the complete source unit, including its exact
                # prefix, links, figures and line ending. Invalid model output
                # was never checkpointed by _translate_part.
                event = {'line': line_number, 'source_sha256': hashlib.sha256(line.encode()).hexdigest(),
                         'reason': str(error)}
                source_fallback(dict(event))
                if retained is not None:
                    # Persist only after the caller has recorded the fallback.
                    # The original line always comes from the current document.
                    record = {**event, 'context': retained.name}
                    atomic_json(checkpoint, {**record, 'checksum': _checkpoint_digest(record)})
                translated = line
            result.append(translated)
        return ''.join(result)

OfflineTranslator = HyMTOfflineTranslator
