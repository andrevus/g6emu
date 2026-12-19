"""Append every exchange with Protect to a JSONL file, so its expectations can be studied later."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

# Any field whose name contains one of these is masked: passwords, tokens and the UniFi Access
# secrets (nfc_app_key, bt_key, qr_code_auth_secret, wallet keys, ...) Protect sends to an entry device.
_SECRET_PARTS = ("password", "token", "secret", "key", "salt", "_pk", "authorization", "cookie")


def _is_secret(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _SECRET_PARTS)


_path: Path | None = None


def open_trace(path: Path) -> None:
    global _path
    path.parent.mkdir(parents=True, exist_ok=True)
    _path = path


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "<redacted>" if _is_secret(k) and v else _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def scrub_file(path: Path) -> None:
    """Re-mask an existing trace with the current rules."""
    lines = [json.dumps(_scrub(json.loads(line)), ensure_ascii=False, default=str) for line in path.open()]
    path.write_text("\n".join(lines) + "\n")


def record(kind: str, **data: Any) -> None:
    if _path is None:
        return
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, **_scrub(data)}
    with _path.open("a") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
