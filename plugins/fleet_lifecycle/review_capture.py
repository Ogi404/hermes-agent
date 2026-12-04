"""Bounded private review evidence, independent of verdict and transport success."""
from __future__ import annotations

import os
from pathlib import Path

from plugins.fleet_lifecycle.controller import Halt, canonical, digest, read_regular, require, safe_path, strict_json


def evidence_unavailable(exc, sink_exc, phase):
    from plugins.fleet_lifecycle.review_failure import failure_metadata
    error = Halt(exc.code if isinstance(exc, Halt) else 'review_failed')
    error.review_failure = failure_metadata(exc)
    error.review_evidence_unavailable = {
        'status': 'unavailable', 'phase': phase, 'failure_type': type(sink_exc).__name__}
    return error


CAPTURE_LIMIT = 2 * 1024 * 1024


def write_private(directory, name, raw):
    """Exclusive, no-follow, durable files; never overwrite an earlier response."""
    directory = safe_path(Path(directory), directory=True, private=True)
    require(name in {'attempt.json', 'failure.json', 'receipt.json',
                     'native-response.bin', 'native-response.json',
                     'helper-response.bin', 'helper-response.json'}, 'review_failed')
    require(isinstance(raw, bytes) and len(raw) <= CAPTURE_LIMIT, 'review_failed')
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        offset = 0
        while offset < len(raw):
            count = os.write(fd, raw[offset:])
            require(count > 0, 'review_failed')
            offset += count
        os.fsync(fd)
    finally:
        os.close(fd)
    require(read_regular(safe_path(path, private=True), CAPTURE_LIMIT) == raw, 'review_failed')
    return path


def retain_response(directory, kind, raw, returncode, *, limit=CAPTURE_LIMIT):
    require(kind in {'native', 'helper'} and isinstance(raw, bytes), 'review_failed')
    require(type(limit) is int and 0 < limit <= CAPTURE_LIMIT, 'review_failed')
    require(returncode is None or type(returncode) is int, 'review_failed')
    retained = raw[:limit]
    write_private(directory, kind + '-response.bin', retained)
    record = {'bytes': len(raw), 'sha256': digest(raw), 'retained_bytes': len(retained),
              'retained_sha256': digest(retained), 'truncated': len(raw) > limit,
              'returncode': returncode, 'raw_disclosed': False}
    write_private(directory, kind + '-response.json', canonical(record))
    return record


def parent_failure(directory, phase, request_hash, exc):
    """First failure wins, including when later cleanup also fails."""
    from plugins.fleet_lifecycle.review_failure import failure_metadata
    path = Path(directory) / 'failure.json'
    if path.exists():
        prior = strict_json(read_regular(safe_path(path, private=True), 16 * 1024))
        require(prior['request_hash'] == request_hash and prior['phase'] == phase, 'review_failed')
        return
    write_private(directory, 'failure.json', canonical({
        'phase': phase, 'request_hash': request_hash,
        'failure': failure_metadata(exc), 'raw_disclosed': False}))
