"""Private temporary storage for maintainer commands and test fixtures."""

from contextlib import contextmanager
import os
import signal
import tempfile
import threading


FAST_TEMP_ROOT = "/run/agent-test-tmp"


def _exit_on_sigterm(signum, _frame):
    raise SystemExit(128 + signum)


@contextmanager
def test_scratch():
    """Prefer local RAM for scratch unless the caller selected TMPDIR."""
    previous_tmpdir = os.environ.get("TMPDIR")
    if previous_tmpdir:
        yield
        return

    scratch = None
    try:
        scratch = tempfile.TemporaryDirectory(prefix="ao-test-", dir=FAST_TEMP_ROOT)
    except OSError:
        pass
    if scratch is None:
        yield
        return

    previous = tempfile.tempdir
    restore_sigterm = (threading.current_thread() is threading.main_thread()
                       and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL)
    with scratch as path:
        try:
            if restore_sigterm:
                signal.signal(signal.SIGTERM, _exit_on_sigterm)
            tempfile.tempdir = path
            os.environ["TMPDIR"] = path
            yield
        finally:
            if previous_tmpdir is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = previous_tmpdir
            tempfile.tempdir = previous
            if restore_sigterm:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
