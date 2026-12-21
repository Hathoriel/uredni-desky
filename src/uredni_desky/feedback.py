"""What agents say about the tools: one JSON line per agent_feedback call.

Lines go to `feedback-YYYY-MM.jsonl` in UREDNI_DESKY_FEEDBACK_DIR (default: data/feedback; the
hosted server writes to a Modal volume). Besides what the agent wrote, a line has the name of the
client program (e.g. claude-code/2.1.350) and the server's commit; no IPs, tokens or other headers.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
_lock = threading.Lock()
MAX_CHARS = 2000


def folder(data: Path) -> Path:
    return Path(os.environ.get("UREDNI_DESKY_FEEDBACK_DIR", data / "feedback"))


def code_version() -> str | None:
    """The commit the hosted server runs, so that feedback can be told apart from what a later
    version already fixed."""
    return (os.environ.get("UREDNI_DESKY_CODE_REF") or "")[:12] or None


def client_name(ctx: Any) -> str | None:
    """The calling program: from the MCP handshake, or its User-Agent over stateless HTTP."""
    try:
        request = ctx.request_context
    except (AttributeError, ValueError):  # called outside of a request
        return None
    params = getattr(request.session, "client_params", None)
    if info := getattr(params, "client_info", None):
        return f"{info.name}/{info.version}"[:100]
    headers = getattr(request.request, "headers", None) or {}
    return (headers.get("user-agent") or "")[:100] or None


def record(data: Path, entry: dict) -> bool:
    entry = {"ts": datetime.now(UTC).isoformat(timespec="seconds"),
             **{k: v[:MAX_CHARS] if isinstance(v, str) else v for k, v in entry.items()}}
    try:
        target = folder(data)
        target.mkdir(parents=True, exist_ok=True)
        with _lock, (target / f"feedback-{entry['ts'][:7]}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except OSError as error:  # feedback must never break a task
        log.warning("feedback write failed: %s", error)
        return False


def read(data: Path) -> list[dict]:
    out = []
    for path in sorted(folder(data).glob("feedback-*.jsonl")):
        out.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                   if line.strip())
    return out
