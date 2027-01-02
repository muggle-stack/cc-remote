"""User service locations shared by the independent engine installers."""
import os
from pathlib import Path


def user_unit(name: str) -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME") or "")
    default = Path.home() / ".config"
    if not root.is_absolute():
        root = default
    return root / "systemd/user" / name
