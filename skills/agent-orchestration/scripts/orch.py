#!/usr/bin/env python3
"""Launch the sibling implementation, including in Python isolated mode."""

from importlib.util import module_from_spec, spec_from_file_location
import os
import sys


def _load_implementation():
    name = "orch_core" if __name__ == "__main__" else __name__
    path = os.path.join(os.path.dirname(__file__), "orch_core.py")
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_implementation = _load_implementation()


def __getattr__(name):
    return getattr(_implementation, name)


if __name__ == "__main__":
    sys.exit(_implementation.main())

# A regular import exposes the implementation's own globals to Python callers.
if getattr(sys.modules.get(__name__), "__dict__", None) is globals():
    sys.modules[__name__] = _implementation
