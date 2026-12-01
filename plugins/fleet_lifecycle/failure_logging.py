"""Bounded operational diagnostics without exception values or absolute paths."""
import logging
import traceback


class _SafeFailureFormatter(logging.Formatter):
    def formatException(self, exc_info):
        kind, _error, trace = exc_info
        frames = traceback.extract_tb(trace, limit=-6)
        sites = ' -> '.join('{}:{}'.format(frame.name, frame.lineno) for frame in frames)
        return '{} [{}]'.format(kind.__name__, sites)


def failure_logger(name):
    # An independent logger avoids modifying shared profile/root handlers.
    # Exception strings can contain credentials and must never be evaluated.
    logger = logging.Logger(name, level=logging.ERROR)
    logger.propagate = False
    handler = logging.StreamHandler()
    handler.setFormatter(_SafeFailureFormatter('%(levelname)s %(name)s: %(message)s'))
    logger.addHandler(handler)
    return logger
