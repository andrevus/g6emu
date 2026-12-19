"""Persistent state of the emulated device: identity, adoption and management credentials."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Ubiquiti OUIs (from Keystone's config.py). Protect 7.4.118+ refuses devices with other prefixes.
UBIQUITI_OUIS = (
    "00156D", "002722", "0418D6", "0CEA14", "18E829", "1C0B8B", "1C6A1B", "245A4C",
    "24A43C", "28704E", "2CE5BD", "44D9E7", "58D61F", "602232", "682E3C", "687251",
    "68D79A", "6C63F8", "70A741", "7483C2", "74ACB9", "74F92C", "74FA29", "784558",
    "788A20", "802AA8", "847848", "8C3066", "8CEDE1", "9041B2", "942A6F", "9C05D6",
    "A4F8FF", "A89C6C", "AC8BA9", "B4FBE4", "CC35D9", "D021F9", "D489C1", "D8B370",
    "D8C262", "DC9FDB", "E063DA", "E43883", "F09FC2", "F492BF", "F4E2C6", "FCECDA",
)
# Older cameras ship with ubnt/ubnt; Protect adopts current ones (G6 Entry, 5.6.x) as ui/ui.
FACTORY_CREDENTIALS = {("ubnt", "ubnt"), ("ui", "ui")}


@dataclass
class Identity:
    mac: str  # 12 uppercase hex chars
    guid: str
    adopted: bool = False
    # Set by Protect's POST /api/1.2/manage: adoption token and "host:port" list for the WSS link.
    token: str | None = None
    hosts: list[str] = field(default_factory=list)
    # Rotated by Protect's UpdateUsernamePassword; {"username", "salt", "hash"} (PBKDF2) or a raw crypt hash.
    credential: dict | None = None
    # consoleId/consoleName/nvr from /manage; consoleId is what adopted devices send as discovery 0x26.
    console: dict = field(default_factory=dict)
    # Firmware string installed by Protect's UpdateFirmwareRequest; survives a factory reset, like real firmware.
    firmware: str | None = None
    path: Path | None = field(default=None, repr=False, compare=False)

    def save(self) -> None:
        assert self.path is not None
        data = {k: v for k, v in asdict(self).items() if k != "path"}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def check_password(self, username: object, password: object) -> bool:
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        cred = self.credential
        if cred is None:
            # Factory credentials only work before adoption, like a real camera.
            return not self.adopted and (username, password) in FACTORY_CREDENTIALS
        if "salt" not in cred or not hmac.compare_digest(username, cred.get("username", "")):
            return False
        derived = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(cred["salt"]), 200_000)
        return hmac.compare_digest(derived.hex(), cred["hash"])

    def set_password(self, username: str, password: str) -> None:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
        self.credential = {"username": username, "salt": salt.hex(), "hash": digest.hex()}

    def reset(self) -> None:
        """Forget the controller, keep the MAC: what a factory reset does."""
        self.adopted, self.token, self.hosts, self.credential, self.console = False, None, [], None, {}


def load_or_create(state_dir: Path) -> Identity:
    path = state_dir / "identity.json"
    if path.is_file():
        ident = Identity(**json.loads(path.read_text()))
    else:
        state_dir.mkdir(parents=True, exist_ok=True)
        ident = Identity(
            mac=secrets.choice(UBIQUITI_OUIS) + secrets.token_bytes(3).hex().upper(),
            guid=str(uuid.uuid4()),
        )
    ident.path = path
    if not path.is_file():
        ident.save()
    return ident
