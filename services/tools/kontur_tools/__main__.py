import asyncio
import os
import sys
from importlib import import_module


def main() -> int:
    try:
        import_module("._text", __package__)  # Проверяем сборку до открытия stdio.
    except ImportError:
        print(
            "kontur_tools._text: install the wheel built for this Python and OS",
            file=sys.stderr,
        )
        return 1

    from .server import run

    try:
        asyncio.run(run(os.getenv("AGENT_MODE", "demo")))
    except ValueError as error:
        print(f"kontur_tools: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
