"""
Парсер форума Majestic RP → JSON-база законов и правил.

Что делает:
  1. Читает config.json со списком URL тредов
  2. Для каждого URL:
     - открывает страницу в Chromium (Playwright, видимый режим — для обхода Cloudflare)
     - запускает диагностику (не архивный ли это раздел)
     - вытаскивает HTML и текст первого поста
     - грубо парсит статьи (УК) или пункты (правила)
  3. Сохраняет:
     - laws/<slug>.json и rules/<slug>.json — структурированные данные
     - chunk_dumps_rules/<slug>.txt — сырой текст поста (для отладки)
  4. Перегенерирует repo_structure.json

Использование:
    python parser.py                # парсит всё из config.json
    python parser.py los\\ angeles-7  # только один слот
    python parser.py --headless     # без видимого окна (Cloudflare может ругаться)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from diagnose import diagnose_thread_location, print_diagnostic

# ─────────────────────────── ПУТИ ───────────────────────────

ROOT = Path(__file__).parent.resolve()
CONFIG_PATH = ROOT / "config.json"
LAWS_DIR = ROOT / "laws"
RULES_DIR = ROOT / "rules"
DUMPS_DIR = ROOT / "chunk_dumps_rules"
STRUCTURE_PATH = ROOT / "repo_structure.json"


# ─────────────────────────── ИЗВЛЕЧЕНИЕ ───────────────────────────

# JS для XenForo 2: вытаскивает первый пост треда (заголовок + HTML + текст)
FIRST_POST_JS = r"""
() => {
    const post = document.querySelector(
        'article.message--post, .message--post, article.message, .message'
    );
    if (!post) return null;

    const body = post.querySelector('.message-body .bbWrapper, .bbWrapper, .message-body');
    const titleEl = document.querySelector('.p-title-value, h1.p-title-value, h1');
    const authorEl = post.querySelector('.message-name a, .username');
    const dateEl = post.querySelector('time');

    return {
        title: titleEl ? titleEl.innerText.trim() : '',
        author: authorEl ? authorEl.innerText.trim() : '',
        post_date: dateEl ? (dateEl.getAttribute('datetime') || dateEl.innerText.trim()) : '',
        html: body ? body.innerHTML : '',
        text: body ? body.innerText : '',
    };
}
"""


def extract_first_post(page: Page) -> dict[str, str] | None:
    """Достаёт первый пост треда. Возвращает None если не нашли."""
    try:
        data = page.evaluate(FIRST_POST_JS)
        if not data or not data.get("text"):
            return None
        return data
    except Exception as exc:
        print(f"  ⚠ Не удалось извлечь пост: {exc}")
        return None


# ─────────────────────────── ПАРСИНГ СТАТЕЙ ───────────────────────────

# Паттерны вида "Статья 12.3", "Статья 12", "Глава 5", "12.", "12)"
ARTICLE_PATTERN = re.compile(
    r"(?:^|\n)\s*"
    r"(?P<prefix>Статья|Глава|Пункт|Параграф)?\s*"
    r"(?P<num>\d+(?:\.\d+)*)"
    r"\s*[.)]?\s+"
    r"(?P<body>.+?)"
    r"(?=\n\s*(?:Статья|Глава|Пункт|Параграф)?\s*\d+(?:\.\d+)*\s*[.)]?\s+|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def parse_articles(text: str) -> list[dict[str, Any]]:
    """Делит текст на статьи по эвристике.

    Подойдёт для типовых УК-тредов Majestic. Если структура поста другая —
    допишешь правила под себя; raw_text в JSON-е всё равно остаётся,
    так что данные не теряются.
    """
    if not text:
        return []

    items: list[dict[str, Any]] = []
    for m in ARTICLE_PATTERN.finditer(text):
        num_str = m.group("num")
        prefix = (m.group("prefix") or "").strip()
        body = m.group("body").strip()

        # Первая строка тела — обычно название/диспозиция
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        if not lines:
            continue
        title = lines[0][:300]
        rest = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""

        items.append(
            {
                "number": num_str,
                "prefix": prefix or None,
                "title": title,
                "body": rest or title,
            }
        )

    return items


# ─────────────────────────── СЕТЕВОЕ ───────────────────────────

def open_page(page: Page, url: str) -> None:
    """Открывает URL, ждёт прохождения Cloudflare-челленджа."""
    print(f"  → GET {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(2000)

    title = (page.title() or "").lower()
    if any(s in title for s in ("cloudflare", "just a moment", "checking")):
        print("  ⏳ Cloudflare-челлендж, ждём...")
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except Exception:
            pass
        page.wait_for_timeout(5000)


# ─────────────────────────── ОСНОВНОЙ ШАГ ───────────────────────────

def scrape_one(
    page: Page,
    *,
    url: str,
    slug: str,
    kind: str,
    verbose_diag: bool = False,
) -> dict[str, Any] | None:
    """Парсит один тред. kind = 'law' | 'rule'. Возвращает JSON-словарь или None."""
    open_page(page, url)

    diag = diagnose_thread_location(page)
    if verbose_diag:
        print_diagnostic(diag)
    else:
        path = diag.get("full_path") or "(нет breadcrumbs)"
        print(f"  📂 {path}")

    if diag["is_obsolete"]:
        print(f"  ⛔ SKIP: архив '{diag['obsolete_section']}'")
        return None

    post = extract_first_post(page)
    if not post:
        print("  ❌ Первый пост не найден — пропускаю")
        return None

    # Сырой дамп — на случай если структуру форума поменяют и парсер сломается
    DUMPS_DIR.mkdir(exist_ok=True)
    (DUMPS_DIR / f"{slug}.txt").write_text(post["text"], encoding="utf-8")

    articles = parse_articles(post["text"])

    return {
        "kind": kind,
        "slug": slug,
        "source_url": url,
        "title": post.get("title", ""),
        "author": post.get("author", ""),
        "post_date": post.get("post_date", ""),
        "last_updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "breadcrumbs": diag.get("sections", []),
        "articles_count": len(articles),
        "articles": articles,
        "raw_text": post["text"],
    }


# ─────────────────────────── ОРКЕСТРАЦИЯ ───────────────────────────

def load_config() -> dict[str, dict[str, str]]:
    if not CONFIG_PATH.exists():
        sys.exit(f"❌ Нет config.json в {ROOT}")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Уберём комментарии-ключи вида "_comment"
    return {
        "laws": {k: v for k, v in cfg.get("laws", {}).items() if not k.startswith("_")},
        "rules": {k: v for k, v in cfg.get("rules", {}).items() if not k.startswith("_")},
    }


def save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    print(f"  ✅ {rel}")


def rebuild_structure() -> None:
    """Перегенерирует repo_structure.json."""
    structure = {
        "laws": {"files": sorted(p.name for p in LAWS_DIR.glob("*.json"))},
        "rules": {"files": sorted(p.name for p in RULES_DIR.glob("*.json"))},
    }
    STRUCTURE_PATH.write_text(
        json.dumps(structure, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"\n📦 repo_structure.json: "
        f"laws={len(structure['laws']['files'])}, "
        f"rules={len(structure['rules']['files'])}"
    )


def run(slugs_filter: list[str] | None, headless: bool, verbose_diag: bool) -> None:
    cfg = load_config()
    LAWS_DIR.mkdir(exist_ok=True)
    RULES_DIR.mkdir(exist_ok=True)

    # План работы
    todo: list[tuple[str, str, str, Path]] = []  # (kind, slug, url, out_path)
    for slug, url in cfg["laws"].items():
        if slugs_filter and slug not in slugs_filter:
            continue
        if not url:
            print(f"  ⏭ laws/{slug}: URL пустой, пропуск")
            continue
        todo.append(("law", slug, url, LAWS_DIR / f"{slug}.json"))
    for slug, url in cfg["rules"].items():
        if slugs_filter and slug not in slugs_filter:
            continue
        if not url:
            print(f"  ⏭ rules/{slug}: URL пустой, пропуск")
            continue
        todo.append(("rule", slug, url, RULES_DIR / f"{slug}.json"))

    if not todo:
        print("\n⚠ Нечего парсить. Заполни config.json или проверь фильтр.")
        return

    print(f"\n🎯 К парсингу: {len(todo)} тред(ов)")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-gpu", "--disable-extensions"],
        )
        context = browser.new_context(locale="ru-RU")
        page = context.new_page()

        for i, (kind, slug, url, out_path) in enumerate(todo, 1):
            print(f"\n[{i}/{len(todo)}] {kind}: {slug}")
            try:
                data = scrape_one(
                    page,
                    url=url,
                    slug=slug,
                    kind=kind,
                    verbose_diag=verbose_diag,
                )
                if data:
                    save_json(out_path, data)
            except Exception as exc:
                print(f"  💥 Ошибка: {exc}")

        try:
            context.close()
            browser.close()
        except Exception:
            pass

    rebuild_structure()
    print("\n✅ Готово. Теперь: git add . && git commit -m 'update' && git push\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Парсер форума Majestic RP → JSON")
    ap.add_argument(
        "slugs",
        nargs="*",
        help="опционально: один или несколько slug'ов из config.json (напр. 'los angeles-7')",
    )
    ap.add_argument(
        "--headless",
        action="store_true",
        help="запустить браузер без UI (Cloudflare часто блокирует — не рекомендую)",
    )
    ap.add_argument(
        "--verbose-diag",
        action="store_true",
        help="печатать полную диагностику breadcrumbs для каждого треда",
    )
    args = ap.parse_args()
    run(args.slugs or None, args.headless, args.verbose_diag)


if __name__ == "__main__":
    main()
