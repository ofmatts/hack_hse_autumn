import asyncio
import json
import sys

from kontur.bootstrap.app import serve
from kontur.bootstrap.settings import Settings


def main():
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    try:
        settings = Settings.load()
        asyncio.run(serve(settings), loop_factory=factory)
    except ModuleNotFoundError as exc:
        print(json.dumps({"error": "MISSING_MODULE", "module": exc.name}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001 -- Process boundary emits only the exception type.
        print(json.dumps({"error": "SERVICE_STOPPED", "type": type(exc).__name__}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
