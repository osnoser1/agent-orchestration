"""A disposable operator for real group signals, including fatal default dispositions."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from unittest.mock import patch


def run(module, checkout, base, head, phase, sig, disposition):
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    for each in signals:
        signal.signal(each, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
    received = []

    def custom(signum, _frame):
        received.append((signum, signal.getsignal(signum) is custom))
        if not phase.startswith("thread-"):
            assert not list(Path.cwd().glob("orch-merged-result-*"))

    if disposition == "custom":
        signal.signal(sig, custom)
    elif disposition == "keyboard":
        signal.signal(sig, signal.default_int_handler)
    previous = {each: signal.getsignal(each) for each in signals}
    tempfile.tempdir = os.getcwd()
    module.MERGED_RESULT_TIMEOUT = 0.5 if phase in ("cleanup", "thread-timeout") else 5
    program = "import time; time.sleep(30)"
    if phase in ("waiting", "thread-signal"):
        program = f"import os; os.killpg({os.getpgrp()}, {sig}); " + program
    elif phase == "restored":
        program = "pass"
    command = [sys.executable, "-c", program]

    def check():
        return module._merged_result_check(checkout, base, head, command)

    fired = False

    def inject(stage):
        nonlocal fired
        if phase == stage and not fired:
            fired = True
            os.killpg(os.getpgrp(), sig)

    real_killpg, real_waitid = os.killpg, os.waitid

    class CheckProcess(subprocess.Popen):
        def __init__(self, args, **kwargs):
            super().__init__(args, **kwargs)
            if args == command:
                Path("check.pid").write_text(str(self.pid))
                Path("group").write_text(str(os.getpgid(self.pid) == os.getpgrp()))
                inject("spawn")

    def waitid(*args):
        inject("bound")
        return real_waitid(*args)

    def killpg(pid, signum):
        if signum == signal.SIGKILL:
            inject("cleanup")
        real_killpg(pid, signum)

    with patch.object(subprocess, "Popen", CheckProcess), patch.object(os, "waitid", waitid), \
            patch.object(os, "killpg", killpg):
        if phase.startswith("thread-"):
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert not pool.submit(check).result()
        else:
            try:
                check()
            except KeyboardInterrupt:
                if disposition != "keyboard":
                    raise AssertionError("SIG_DFL must terminate by signal") from None
                print("KeyboardInterrupt")
            inject("restored")
    assert previous == {each: signal.getsignal(each) for each in signals}
    if disposition == "custom":
        assert received == ([] if phase == "thread-timeout" else [(sig, True)]), received


if __name__ == "__main__":
    scripts, checkout, base, head, phase, sig, disposition = sys.argv[1:]
    sys.path.insert(0, scripts)
    import orch_landing_preflight

    run(orch_landing_preflight, checkout, base, head, phase, int(sig), disposition)
