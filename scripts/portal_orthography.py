"""Deterministic script conversion for editorial text, never URLs or amounts."""
from __future__ import annotations

from importlib.metadata import version
import re

from portal_extended_locales import ExpansionError

LOCALE = 'zh-Hant'
POLICY = 'opencc-s2t-1.4.2-v1'
HAN = re.compile(r'[\u3400-\u9fff\U00020000-\U000323af]')
LINK = re.compile(r'(https?://[^\s<>"\u3000-\u303f\uff00-\uffef]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)')


def convert_text(text, forward, reverse):
    parts = LINK.split(text)
    result = ''.join(part if i % 2 else forward(part) for i, part in enumerate(parts))
    if (HAN.sub('#', text) != HAN.sub('#', result) or LINK.findall(text) != LINK.findall(result)
            or reverse(result) != reverse(text)):
        raise ExpansionError('Non-reversible script conversion')
    return result


def converter():
    from opencc import OpenCC
    if version('opencc') != '1.4.2':
        raise ExpansionError('Unexpected script dictionary version')
    forward = OpenCC('s2t.json').convert
    reverse = OpenCC('t2s.json').convert
    return lambda text: convert_text(text, forward, reverse)
