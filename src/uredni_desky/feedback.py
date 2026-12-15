"""What agents say about the tools: one JSON line per agent_feedback call.

Lines go to `feedback-YYYY-MM.jsonl` in UREDNI_DESKY_FEEDBACK_DIR (default: data/feedback; the
hosted server writes to a Modal volume). Nothing about the caller is stored: no headers, IPs or
tokens, only what the agent wrote.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)
_lock = threading.Lock()
MAX_CHARS = 2000


def folder(data: Path) -> Path:
    return Path(os.environ.get("UREDNI_DESKY_FEEDBACK_DIR", data / "feedback"))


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
