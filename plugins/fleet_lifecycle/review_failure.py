"""Durable, safe exception-class evidence for operational review attempts."""
from pathlib import Path
import datetime
import json
import os
import re

from plugins.fleet_lifecycle.controller import Halt, canonical, fields, read_regular, require, safe_path, strict_json


def _safe_reason(exc):
    try:
        reason = exc.code if isinstance(exc, Halt) else getattr(exc, 'reason', None)
    except Exception:  # health: allow BLE001 -- An arbitrary exception reason property can fail; discard it without rendering private output.
        return None
    allowed = {'cli_exit_failure', 'review_failed', 'review_rejected'}
    return reason if isinstance(reason, str) and reason in allowed else None


def _validated_failure(value):
    fields(value, 'type reason')
    require(isinstance(value['type'], str)
            and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,63}', value['type']) is not None,
            'review_failed')
    require(value['reason'] is None or (isinstance(value['reason'], str)
            and value['reason'] in {'cli_exit_failure', 'review_failed', 'review_rejected'}),
            'review_failed')
    return dict(value)


def failure_metadata(exc):
    """Only exception type and enumerated reason; never render an exception."""
    if isinstance(exc, Halt) and hasattr(exc, 'review_failure'):
        return _validated_failure(exc.review_failure)
    return {'type': type(exc).__name__, 'reason': _safe_reason(exc)}


def review_failure_from_output(raw):
    """A failed helper cannot approve anything, including with malformed metadata."""
    try:
        response = strict_json(raw)
        fields(response, 'error failure')
        require(response['error'] == 'review_failed', 'review_failed')
        failure = _validated_failure(response['failure'])
    except (Halt, ValueError, TypeError):
        return Halt('review_failed')
    error = Halt('review_cli_exit_failure' if failure['reason'] == 'cli_exit_failure' else 'review_failed')
    error.review_failure = failure
    return error


def record_review_failure(policy, state, phase, exc):
    """Persist one bounded evidence record; never expose raw output or repr(exc)."""
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    safe_path(root, directory=True, private=True)
    directory = root / 'review-events'
    directory.mkdir(mode=0o700, exist_ok=True)
    safe_path(directory, directory=True, private=True)
    path = directory / (state['flow_key'] + '.jsonl')
    record = {
        'at': datetime.datetime.now(datetime.UTC).isoformat(),
        'flow_key': state['flow_key'],
        'phase': phase,
        'failure': failure_metadata(exc),
        'raw_disclosed': False,
    }
    line = canonical(record) + b'\n'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    rows = read_regular(safe_path(path, private=True), 4 * 1024 * 1024).splitlines()
    require(json.loads(rows[-1]) == record, 'review_failure_record_invalid')
    return record
