"""Restore inherited navigation button fields lost by the PDFium page import."""
from __future__ import annotations

import hashlib
import re

POLICY = 'authenticated-pushbutton-field-restoration-v1'
MAX_PDF_BYTES = 512 * 1024 * 1024
MAX_APPEARANCE_BYTES = 4 * 1024 * 1024
PUSHBUTTON = 1 << 16
MISSING = ('null', 'null')
FIELD_TYPE = ('name', '/Btn')
FIELD_FLAGS = ('int', str(PUSHBUTTON))


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _reference(document, xref, key):
    kind, value = document.xref_get_key(xref, key)
    match = re.fullmatch(r'([1-9][0-9]*) 0 R', value) if kind == 'xref' else None
    if not match:
        raise ValueError('pushbutton_reference_required')
    return int(match[1])


def restore_pushbutton_fields(original, embedded, *, page_indices):
    """Return an owned temporary provider PDF for the exact RGB verifier.

    Copy only the known type and flags of a matching source pushbutton. The
    provider appearance streams, page objects and actions are never replaced.
    """
    import fitz

    restored_widgets = []
    with fitz.open(stream=original, filetype='pdf') as source, \
            fitz.open(stream=embedded, filetype='pdf') as provider:
        if (len(source) != len(provider)
                or source.xref_get_key(source.pdf_catalog(), 'AcroForm') == MISSING
                or provider.xref_get_key(provider.pdf_catalog(), 'AcroForm') != MISSING):
            raise ValueError('pushbutton_missing_form_required')
        for page_index in page_indices:
            source_page, provider_page = source[page_index], provider[page_index]
            source_widgets = list(source_page.widgets())
            provider_widgets = list(provider_page.widgets())
            if len(source_widgets) != len(provider_widgets):
                raise ValueError('pushbutton_inventory_changed')
            for index, (expected, candidate) in enumerate(zip(source_widgets, provider_widgets)):
                if (expected.field_type != fitz.PDF_WIDGET_TYPE_BUTTON
                        or expected.field_flags != PUSHBUTTON or candidate.field_flags == PUSHBUTTON):
                    continue
                if (candidate.field_type != fitz.PDF_WIDGET_TYPE_BUTTON or candidate.field_flags != 0
                        or candidate.rect != expected.rect):
                    raise ValueError('pushbutton_identity_changed')
                if any(document.xref_get_key(widget.xref, key) != MISSING
                       for document, widget in ((source, expected), (provider, candidate))
                       for key in ('FT', 'Ff')):
                    raise ValueError('pushbutton_inheritance_required')
                parent = _reference(source, expected.xref, 'Parent')
                if (source.xref_get_key(parent, 'FT') != FIELD_TYPE
                        or source.xref_get_key(parent, 'Ff') != FIELD_FLAGS):
                    raise ValueError('pushbutton_source_fields_changed')
                original_appearance = source.xref_stream(_reference(source, expected.xref, 'AP/N'))
                provider_appearance = provider.xref_stream(_reference(provider, candidate.xref, 'AP/N'))
                if (not original_appearance or len(original_appearance) > MAX_APPEARANCE_BYTES
                        or original_appearance != provider_appearance):
                    raise ValueError('pushbutton_appearance_changed')
                provider.xref_set_key(candidate.xref, 'FT', FIELD_TYPE[1])
                provider.xref_set_key(candidate.xref, 'Ff', FIELD_FLAGS[1])
                restored_widgets.append({'page_index': page_index, 'widget_index': index,
                                         'appearance_sha256': _digest(original_appearance)})
        if not restored_widgets:
            raise ValueError('pushbutton_no_lost_fields')
        restored_bytes = provider.tobytes(no_new_id=True)
    if not 0 < len(restored_bytes) <= MAX_PDF_BYTES:
        raise ValueError('pushbutton_output_bound')
    proof = {'schema': 1, 'policy': POLICY, 'original_pdf_sha256': _digest(original),
             'embedded_pdf_sha256': _digest(embedded), 'restored_pdf_sha256': _digest(restored_bytes),
             'restored_pdf_bytes': len(restored_bytes), 'restored_widgets': restored_widgets,
             'verified_page_indices': []}
    return fitz.open(stream=restored_bytes, filetype='pdf'), proof


def validate_restoration_receipt(value, *, original_sha256, embedded_sha256, page_indices):
    required = {'schema', 'policy', 'original_pdf_sha256', 'embedded_pdf_sha256',
                'restored_pdf_sha256', 'restored_pdf_bytes', 'restored_widgets', 'verified_page_indices'}
    if (not isinstance(value, dict) or set(value) != required or type(value['schema']) is not int
            or value['schema'] != 1 or value['policy'] != POLICY
            or value['original_pdf_sha256'] != original_sha256
            or value['embedded_pdf_sha256'] != embedded_sha256
            or not _is_sha256(value['restored_pdf_sha256'])
            or type(value['restored_pdf_bytes']) is not int
            or not 0 < value['restored_pdf_bytes'] <= MAX_PDF_BYTES
            or not isinstance(value['verified_page_indices'], list)
            or any(type(index) is not int for index in value['verified_page_indices'])
            or value['verified_page_indices'] != page_indices):
        raise ValueError('pushbutton_receipt_binding')
    rows = value['restored_widgets']
    if not isinstance(rows, list) or not rows:
        raise ValueError('pushbutton_receipt_widgets')
    positions = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'page_index', 'widget_index', 'appearance_sha256'}
                or type(row['page_index']) is not int or row['page_index'] not in page_indices
                or type(row['widget_index']) is not int or row['widget_index'] < 0
                or not _is_sha256(row['appearance_sha256'])):
            raise ValueError('pushbutton_receipt_widgets')
        positions.append((row['page_index'], row['widget_index']))
    if positions != sorted(set(positions)):
        raise ValueError('pushbutton_receipt_positions')
    return value
