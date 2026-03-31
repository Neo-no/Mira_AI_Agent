from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
DOCS_DIR = PROJECT_ROOT / "docs"
ASSETS_DIR = PROJECT_ROOT / "assets"
LOCAL_DIR = PROJECT_ROOT / ".local"
GOOGLE_DIR = LOCAL_DIR / "google"
MODELS_DIR = LOCAL_DIR / "models"


def ensure_runtime_dirs() -> None:
    for path in (CONFIG_DIR, DATA_DIR, DOCS_DIR, ASSETS_DIR, LOCAL_DIR, GOOGLE_DIR, MODELS_DIR):
        path.mkdir(parents=True, exist_ok=True)


def resolve_credentials_path(explicit_path: str | os.PathLike[str] | None = None) -> Path:
    if explicit_path:
        return Path(explicit_path).expanduser().resolve()

    env_path = os.getenv("MIRA_CREDENTIALS_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()

    return LOCAL_DIR / "credentials.json"


def load_json_file(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    with file_path.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)
