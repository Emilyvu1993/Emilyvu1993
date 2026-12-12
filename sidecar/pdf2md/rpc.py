"""JSON-lines RPC over stdio. One request per line, one response per line.

Request : {"id": <any>, "method": str, "params": {...}}
Response: {"id": <same>, "result": {...}} | {"id": <same>, "error": {"code","message","detail?"}}
stdout is reserved for protocol; diagnostics go to stderr.
"""
from __future__ import annotations

import json
import sys
import time
import traceback

from . import __version__, engine
from .errors import INTERNAL, RPC_BAD_REQUEST, ConvertError

PROGRESS_INTERVAL = 0.25   # seconds between progress lines (the last one, done == total, is always sent)

METHODS = {
    "ping": lambda p, prog=None: {"pong": True, "version": __version__},
    "inspect": lambda p, prog=None: engine.inspect(
        p["pdf_path"], p.get("max_pages", 5), p.get("sample_rows", 3), p.get("table_strategy", "auto")),
    "match_pattern": lambda p, prog=None: engine.match_pattern(p["pdf_path"], p["pattern"], p.get("pages"), p.get("limit", 20)),
    "outline": lambda p, prog=None: engine.outline(p["pdf_path"], p["rule"], p.get("limit", 60), p.get("max_pages", 30)),
    "validate_config": lambda p, prog=None: engine.validate_config(p["config"]),
    "convert": lambda p, prog=None: engine.convert(p["pdf_path"], p["config"], p["out_tmp_path"], p.get("preview_n", 3), prog),
}


def _throttled(emit, rid):
    last = [float("-inf")]

    def cb(done: int, total: int) -> None:
        now = time.monotonic()
        if done >= total or now - last[0] >= PROGRESS_INTERVAL:
            last[0] = now
            emit({"id": rid, "progress": {"done": done, "total": total}})
    return cb


def handle(line: str, emit=None) -> dict:
    """Handle one request line. `emit(obj)` (optional) receives intermediate {"id", "progress"} messages."""
    rid = None
    try:
        req = json.loads(line)
        rid = req.get("id")
        method = req.get("method")
        if method not in METHODS:
            raise ConvertError(RPC_BAD_REQUEST, f"Unknown method '{method}'")
        params = req.get("params") or {}
        try:
            return {"id": rid, "result": METHODS[method](params, _throttled(emit, rid) if emit else None)}
        except KeyError as e:
            raise ConvertError(RPC_BAD_REQUEST, f"Missing param {e}") from e
    except ConvertError as e:
        return {"id": rid, "error": e.to_dict()}
    except json.JSONDecodeError as e:
        return {"id": rid, "error": {"code": RPC_BAD_REQUEST, "message": f"Invalid JSON: {e}"}}
    except Exception as e:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        return {"id": rid, "error": {"code": INTERNAL, "message": f"{type(e).__name__}: {e}"}}


def main() -> None:
    # Never depend on the host locale / env vars (Windows pipes default to a legacy code page, which would
    # corrupt non-ASCII paths and configs): the protocol is UTF-8 in both directions.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    def emit(obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        if not line.strip():
            continue
        emit(handle(line, emit))


if __name__ == "__main__":
    main()
