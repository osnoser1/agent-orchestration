"""Private temporary storage for maintainer commands and test fixtures."""

from contextlib import contextmanager
import os
import tempfile


FAST_TEMP_ROOT = "/run/agent-test-tmp"


@contextmanager
def test_scratch():
    """Prefer local RAM for scratch unless the caller selected TMPDIR."""
    if "TMPDIR" in os.environ:
        yield
        return

    try:
        scratch = tempfile.TemporaryDirectory(prefix="ao-test-", dir=FAST_TEMP_ROOT)
    except OSError:
        yield
        return

    previous = tempfile.tempdir
    with scratch as path:
        try:
            tempfile.tempdir = path
            os.environ["TMPDIR"] = path
            yield
        finally:
            os.environ.pop("TMPDIR", None)
            tempfile.tempdir = previous
