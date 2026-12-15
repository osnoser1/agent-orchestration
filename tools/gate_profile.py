"""Record modules reached by real imports and calls in a gate story prefix."""

import pathlib
import runpy
import sys


def main(target, report, *args):
    sys.argv = [target, *args]
    prefix = str(pathlib.Path(target).parents[1]) + "/"
    seen = set()

    def record(frame, event, arg):
        if event == "call":
            name = frame.f_code.co_filename
            if name.startswith(prefix):
                seen.add(name[len(prefix):])

    sys.setprofile(record)
    try:
        runpy.run_path(target, run_name="__main__")
    finally:
        sys.setprofile(None)
        pathlib.Path(report).write_text("\n".join(sorted(seen)))


if __name__ == "__main__":
    main(*sys.argv[1:])
