"""Conservative evidence from existing allowed read requests; never initiate a probe."""
import errno
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

_current = ContextVar('kkm_poll_evidence', default=None)
_NETWORK_ERRORS = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH}


def _network_failure(exc):
    if isinstance(exc, (httpx.ConnectTimeout, httpx.ReadTimeout)):
        return True
    # A TLS certificate or authentication failure is not a network outage.
    if not isinstance(exc, httpx.ConnectError):
        return False
    for _ in range(8):
        if isinstance(exc, OSError) and exc.errno in _NETWORK_ERRORS:
            return True
        exc = exc.__cause__
        if exc is None:
            break
    return False


class Evidence:
    def __init__(self):
        self.failures = 0
        self.other = False
        self.valid = False

    @property
    def state(self):
        if self.valid:
            return 'up'
        if self.failures and not self.other:
            return 'down'
        return 'unknown'


@contextmanager
def observe():
    evidence = Evidence()
    token = _current.set(evidence)
    try:
        yield evidence
    finally:
        _current.reset(token)


def read(call, *args, **kwargs):
    evidence = _current.get()
    try:
        result = call(*args, **kwargs)
    except Exception as exc:
        if evidence is not None:
            if _network_failure(exc):
                evidence.failures += 1
            else:
                evidence.other = True
        raise
    if evidence is not None:
        # Even an HTTP error or unexpected page means the destination responded.
        # It is neither evidence of loss of network response nor healthy KKM API.
        evidence.other = True
    return result


def valid_reply():
    evidence = _current.get()
    if evidence is not None:
        evidence.valid = True
