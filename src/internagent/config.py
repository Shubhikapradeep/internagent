"""Load YAML config files. All paths are relative to the project root (cwd) unless absolute."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(os.environ.get("INTERNAGENT_HOME", Path.cwd()))


def expand(p: str | Path) -> Path:
    p = Path(os.path.expanduser(str(p)))
    return p if p.is_absolute() else ROOT / p


def _load(name: str, fallback_example: bool = True) -> dict[str, Any]:
    path = ROOT / "config" / name
    if not path.exists() and fallback_example:
        ex = ROOT / "config" / name.replace(".yaml", ".example.yaml")
        if ex.exists():
            path = ex
    if not path.exists():
        raise FileNotFoundError(f"Missing config file: {path}")
    with open(path) as f:
        return yaml.safe_load(f) or {}


@dataclass
class Config:
    settings: dict[str, Any]
    profile: dict[str, Any]
    weights: dict[str, Any]
    companies: list[dict[str, Any]]

    @property
    def data_dir(self) -> Path:
        d = expand(self.settings.get("data_dir", "data"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent.db"

    def sheet_map(self) -> dict[str, Any]:
        path = expand(self.settings.get("sheets", {}).get("map_file", "config/sheet_map.yaml"))
        if not path.exists():
            path = ROOT / "config" / "sheet_map.example.yaml"
        with open(path) as f:
            return yaml.safe_load(f)


def load() -> Config:
    settings = _load("settings.yaml")
    profile = _load("profile.yaml")
    weights = _load("weights.yaml")
    comp_file = expand(settings.get("ats", {}).get("companies_file", "config/companies.yaml"))
    companies = (yaml.safe_load(open(comp_file)) or {}).get("companies", []) if comp_file.exists() else []
    total = sum(weights[k] for k in ("role", "skills", "learning", "experience", "location", "stipend", "duration_type", "credibility"))
    if total != 100:
        raise ValueError(f"weights.yaml components must sum to 100 (got {total})")
    return Config(settings=settings, profile=profile, weights=weights, companies=companies)
