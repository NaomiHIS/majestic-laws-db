"""
Перегенерирует repo_structure.json из текущего содержимого laws/ и rules/.

Запускай, если вручную добавил/удалил/переименовал JSON-файлы.
Парсер делает это сам в конце, отдельно дёргать не обязательно.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
LAWS_DIR = ROOT / "laws"
RULES_DIR = ROOT / "rules"
OUTPUT = ROOT / "repo_structure.json"


def build_structure() -> dict:
    structure = {
        "laws": {"files": sorted(p.name for p in LAWS_DIR.glob("*.json"))},
        "rules": {"files": sorted(p.name for p in RULES_DIR.glob("*.json"))},
    }
    OUTPUT.write_text(
        json.dumps(structure, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return structure


if __name__ == "__main__":
    s = build_structure()
    print(
        f"✓ repo_structure.json — "
        f"laws: {len(s['laws']['files'])}, rules: {len(s['rules']['files'])}"
    )
    for f in s["laws"]["files"]:
        print(f"   • laws/{f}")
    for f in s["rules"]["files"]:
        print(f"   • rules/{f}")
