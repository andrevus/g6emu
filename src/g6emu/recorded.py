"""Messages recorded from real devices (G6 Entry firmware 5.6.25, UA Hub Door Mini), with network and personal data removed."""

from __future__ import annotations

import json
from importlib import resources
from typing import Any


def load(name: str) -> dict[str, Any]:
    return json.loads((resources.files("g6emu") / "data" / name).read_text())


HELLO = load("g6_entry_hello.json")
# Its replies to Protect's RPCs. Change*Settings entries seed stateful config sections; the rest are fixed.
REPLIES = load("g6_entry_replies.json")
