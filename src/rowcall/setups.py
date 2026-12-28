"""Named setups saved from the page, kept in one JSON file in the user's settings folder.

A setup is everything on the page except the CSV files and the secrets typed in.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Mapping

KEPT = {"template": str, "header": bool, "duplicates": dict, "pace": dict}  # anything else is not saved
MAX_NAME = 80


class SetupError(Exception):
    """Raised when setups cannot be read or saved."""


def settings_folder(env: Mapping[str, str]) -> Path:
    if env.get("ROWCALL_HOME"):
        return Path(env["ROWCALL_HOME"])
    if sys.platform == "win32" and env.get("APPDATA"):
        return Path(env["APPDATA"]) / "rowcall"
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]) / "rowcall"
    return Path.home() / ".config" / "rowcall"


class Setups:
    def __init__(self, folder: Path):
        self.path = folder / "setups.json"
        self._lock = threading.Lock()

    def all(self) -> dict[str, dict]:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise SetupError(f"Cannot read the saved setups in {self.path}: {exc}") from None
        if not isinstance(saved, dict) or not all(isinstance(s, dict) for s in saved.values()):
            raise SetupError(f"The saved setups in {self.path} are not in a form rowcall knows.")
        return dict(sorted(saved.items(), key=lambda item: item[0].casefold()))

    def save(self, name: Any, setup: Any) -> str:
        name = " ".join(str(name or "").split())
        if not name:
            raise SetupError("Give the setup a name.")
        if len(name) > MAX_NAME:
            raise SetupError(f"Use a name of at most {MAX_NAME} characters.")
        if not isinstance(setup, dict):
            raise SetupError("There is nothing to save.")
        kept = {key: setup[key] for key, kind in KEPT.items() if isinstance(setup.get(key), kind)}
        with self._lock:
            self._write({**self.all(), name: kept})
        return name

    def delete(self, name: Any) -> None:
        with self._lock:
            saved = self.all()
            if saved.pop(str(name), None) is not None:
                self._write(saved)

    def _write(self, saved: dict[str, dict]) -> None:
        # Write beside the file and swap it in, so a crash cannot leave half a file.
        spare = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            spare.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(spare, self.path)
        except OSError as exc:
            raise SetupError(f"Cannot save to {self.path}: {exc}") from None
