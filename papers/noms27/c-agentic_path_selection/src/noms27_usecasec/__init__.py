"""NOMS 2027 Use Case C: Agentic Path Selection.

CLI dispatch:

    uv run noms27-usecasec runner --arm agentic ...
    uv run noms27-usecasec batch ...
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    modes = {"runner": "noms27_usecasec.runner", "batch": "noms27_usecasec.batch"}
    if not argv or argv[0] not in modes:
        raise SystemExit(
            f"usage: noms27-usecasec {{{'|'.join(modes)}}} [ARGS]"
        )
    from importlib import import_module

    module = import_module(modes[argv[0]])
    raise SystemExit(module.main(argv[1:]))
