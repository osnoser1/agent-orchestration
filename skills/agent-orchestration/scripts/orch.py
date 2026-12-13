#!/usr/bin/env python3
"""Launch the sibling implementation, including in Python isolated mode."""

import os
import sys


def _load_sibling(name, filename):
    from importlib.util import module_from_spec, spec_from_file_location

    path = os.path.join(os.path.dirname(__file__), filename)
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    if not sys.dont_write_bytecode and spec.cached and os.path.isfile(spec.cached):
        try:
            with open(os.path.join(os.path.dirname(spec.cached), ".gitignore"), "x", encoding="utf-8") as ignore:
                ignore.write("*\n")
        except OSError:
            pass
    return module


if __name__ == "__main__":
    if sys.argv[1:2] == ["hook"]:
        sys.dont_write_bytecode = True
        try:
            from orch_hook import main
        except ModuleNotFoundError:
            main = _load_sibling("orch_hook", "orch_hook.py").main
        sys.exit(main(sys.argv[2:]))
    if sys.argv[1:] in (["-h"], ["--help"]):
        _load_sibling("orch_cli", "orch_cli.py").build_parser(lazy=True).print_help()
        sys.exit(0)


_implementation = _load_sibling("orch_core" if __name__ == "__main__" else __name__, "orch_core.py")


def __getattr__(name):
    return getattr(_implementation, name)


if __name__ == "__main__":
    sys.exit(_implementation.main())

# A regular import exposes the implementation's own globals to Python callers.
if getattr(sys.modules.get(__name__), "__dict__", None) is globals():
    sys.modules[__name__] = _implementation
