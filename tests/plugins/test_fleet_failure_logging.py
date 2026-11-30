"""Unexpected failure diagnostics must not disclose exception data or raw traces."""
import importlib.util


def factory():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.failure_logging') is not None, 'missing bounded safe exception diagnostics'
    from plugins.fleet_lifecycle.failure_logging import failure_logger
    return failure_logger


def test_failure_logging_keeps_type_and_callsite_without_exception_values(capsys):
    logger = factory()('fixture.lifecycle')
    try:
        raise ValueError('SYNTHETIC_PRIVATE_FIXTURE_MARKER')
    except ValueError:
        logger.exception('fixture_stage_failed')
    out = capsys.readouterr()
    assert out.out == '' and 'ValueError' in out.err and 'fixture_stage_failed' in out.err
    assert 'test_failure_logging_keeps_type_and_callsite' in out.err
    assert 'SYNTHETIC_PRIVATE_FIXTURE_MARKER' not in out.err and 'Traceback' not in out.err


def test_failure_logging_does_not_evaluate_exception_string_or_interrupt_typed_return(capsys):
    class UnrenderableFixtureError(Exception):
        def __str__(self): raise RuntimeError('fixture exception string must not execute')
    logger = factory()('fixture.lifecycle')
    try:
        raise UnrenderableFixtureError()
    except UnrenderableFixtureError:
        logger.exception('fixture_failure')
        result = {'stage': 'halted', 'reason': 'fixture_failure'}
    out = capsys.readouterr()
    assert result == {'stage': 'halted', 'reason': 'fixture_failure'}
    assert 'UnrenderableFixtureError' in out.err and 'Traceback' not in out.err
    assert 'fixture exception string must not execute' not in out.err
