"""Accept only verified Linear issue-link rendering of literal source text."""
from __future__ import annotations

import re

from plugins.fleet_lifecycle.controller import Halt, require


_ISSUE_LINK = re.compile(
    r'<issue id="([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})" '
    r'label="([A-Z][A-Z0-9]*-[1-9][0-9]*)" href="(https://linear\.app/[^\s"<>]+)" />'
)


def _same_description(actual, expected):
    if actual == expected:
        return True
    # Retain the existing source-trailing LF tolerance, only before exact provenance.
    footer = re.search(r'(\n\n<!-- fleet-brief-source:[0-9a-f]{64} -->)\Z', expected)
    return footer is not None and actual == expected[:footer.start()].rstrip('\n') + footer.group(0)


def _restore_issue_links(actual):
    parts, references, positions = [], {}, []
    cursor = size = 0
    for match in _ISSUE_LINK.finditer(actual):
        prefix = actual[cursor:match.start()]
        parts.append(prefix)
        size += len(prefix)
        uuid, label, url = match.groups()
        identity = (uuid, url)
        require(label not in references or references[label] == identity, 'brief_readback_invalid')
        references[label] = identity
        require(len(references) <= 32, 'brief_readback_invalid')
        positions.append((size, label))
        parts.append(label)
        size += len(label)
        cursor = match.end()
    parts.append(actual[cursor:])
    return ''.join(parts), references, positions


def _whole_label(text, offset, label):
    before = text[offset - 1] if offset else ''
    end = offset + len(label)
    after = text[end] if end < len(text) else ''
    return not ((before and (before.isalnum() or before in '_-'))
                or (after and (after.isalnum() or after in '_-')))


def verify_description(actual, expected, call_linear):
    """No writes; at most 32 unique, fixed get_issue reads after exact round-trip."""
    if _same_description(actual, expected):
        return
    require(isinstance(actual, str) and callable(call_linear), 'brief_readback_invalid')
    restored, references, positions = _restore_issue_links(actual)
    require(references and _same_description(restored, expected), 'brief_readback_invalid')
    require(all(_whole_label(restored, offset, label) for offset, label in positions),
            'brief_readback_invalid')
    for label, (uuid, url) in references.items():
        try:
            reference = call_linear('get_issue', {'id': label, 'fields': ['id', 'uuid', 'url']})
        except Exception:  # health: allow BLE001 -- Untrusted read failures reject without exposing provider errors or weakening source identity.
            raise Halt('brief_readback_invalid') from None
        require(isinstance(reference, dict) and reference.get('id') == label
                and reference.get('uuid') == uuid and reference.get('url') == url,
                'brief_readback_invalid')
