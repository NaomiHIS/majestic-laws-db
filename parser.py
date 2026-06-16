"""
Парсер форума Majestic RP → JSON-база законов и правил.
v2: терпеливое ожидание Cloudflare, дамп HTML/скриншота при сбое.

Использование:
    python parser.py                    # парсит всё из config.json
    python parser.py los\\ angeles-7      # только один слот
    python parser.py --headless         # без видимого окна
    python parser.py --pause            # пауза 15с после загрузки (ручная капча)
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
DEBUG_DIR = ROOT / "debug"
STRUCTURE_PATH = ROOT / "repo_structure.json"


# ─────────────────────────── ИЗВЛЕЧЕНИЕ ───────────────────────────

FIRST_POST_JS = r"""
() => {
    const selectors = [
        'article.message--post',
        '.message--post',
        'article.message',
        '.message',
        '[data-author]',
        '.post',
        '.messageInfo',
    ];
    let post = null;
    for (const sel of selectors) {
        post = document.querySelector(sel);
        if (post) break;
    }
    if (!post) return null;

    const bodySelectors = [
        '.message-body .bbWrapper',
        '.bbWrapper',
        '.message-body',
        '.messageContent .bbWrapper',
        '.messageContent',
        '.postBody',
    ];
    let body = null;
    for (const sel of bodySelectors) {
        body = post.querySelector(sel);
        if (body) break;
    }
    if (!body) body = post;

    const titleEl = document.querySelector('.p-title-value, h1.p-title-value, h1');
    const authorEl = post.querySelector('.message-name a, .username, [data-author]');
    const dateEl = post.querySelector('time');

    return {
        title: titleEl ? titleEl.innerText.trim() : '',
        author: authorEl ? (authorEl.innerText.trim() || authorEl.getAttribute('data-author') || '') : '',
        post_date: dateEl ? (dateEl.getAttribute('datetime') || dateEl.innerText.trim()) : '',
        html: body.innerHTML || '',
        text: body.innerText || '',
        page_title: document.title,
        url: location.href,
    };
}
"""


def extract_first_post(page: Page) -> dict[str, str] | None:
    try:
        data = page.evaluate(FIRST_POST_JS)
        if not data or not (data.get("text") or "").strip():
            return None
        return data
    except Exception as exc:
        print(f"  ⚠ extract_first_post: {exc}")
        return None


# ─────────────────────────── ПАРСИНГ СТАТЕЙ ───────────────────────────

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
    if not text:
        return []
    items: list[dict[str, Any]] = []
    for m in ARTICLE_PATTERN.finditer(text):
        num_str = m.group("num")
        prefix = (m.group("prefix") or "").strip()
        body = m.group("body").strip()
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        if not lines:
            continue
        items.append({
            "number": num_str,
            "prefix": prefix or None,
            "title": lines[0][:300],
            "body": "\n".join(lines[1:]).strip() or lines[0],
        })
    return items


# ─────────────────────────── СЕТЕВОЕ ───────────────────────────

CF_TITLE_MARKERS = ("cloudflare", "just a moment", "checking", "проверка", "attention")


def _looks_like_cloudflare(page: Page) -> bool:
    title = (page.title() or "").lower()
    if any(m in title for m in CF_TITLE_MARKERS):
        return True
    # Cloudflare-iframe / стандартный челлендж
    try:
        return page.evaluate(
            "() => !!document.querySelector('#challenge-form, iframe[src*=\"challenges.cloudflare.com\"], #cf-challenge-running')"
        )
    except Exception:
        return False


def open_page(page: Page, url: str, *, manual_pause: bool = False) -> None:
    """Открывает URL и терпеливо ждёт прохождения Cloudflare + появления контента."""
    print(f"  → GET {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=120_000)
    page.wait_for_timeout(2000)

    # Ждём, пока Cloudflare пропустит (до 60 сек)
    deadline = 60
    waited = 0
    while _looks_like_cloudflare(page) and waited < deadline:
        if waited == 0:
            print("  ⏳ Cloudflare-челлендж, ждём (до 60 сек)...")
        page.wait_for_timeout(3000)
        waited += 3
    if waited >= deadline:
        print("  ⚠ Cloudflare не пропустил за 60 сек")

    # Пауза для ручного прохождения капчи
    if manual_pause:
        print("  ⏸ Пауза 15 сек — пройди капчу руками если она есть...")
        page.wait_for_timeout(15_000)

    # Ждём появления реального контента (любой из known-селекторов)
    try:
        page.wait_for_selector(
            "article.message--post, .message--post, article.message, .message, .p-breadcrumbs",
            timeout=15_000,
        )
    except Exception:
        print("  ⚠ Контент форума так и не появился")


def save_debug(page: Page, slug: str, reason: str) -> None:
    """Скрин + HTML страницы в debug/ для разбора что увидел браузер."""
    DEBUG_DIR.mkdir(exist_ok=True)
    safe_slug = slug.replace(" ", "_")
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{safe_slug}.png"), full_page=True)
        (DEBUG_DIR / f"{safe_slug}.html").write_text(page.content(), encoding="utf-8")
        print(f"  📸 debug/{safe_slug}.png + debug/{safe_slug}.html (причина: {reason})")
    except Exception as exc:
        print(f"  ⚠ save_debug: {exc}")


# ─────────────────────────── ОСНОВНОЙ ШАГ ───────────────────────────

def scrape_one(
    page: Page,
    *,
    url: str,
    slug: str,
    kind: str,
    verbose_diag: bool = False,
    manual_pause: bool = False,
) -> dict[str, Any] | None:
    open_page(page, url, manual_pause=manual_pause)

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
        save_debug(page, slug, "no_post")
        return None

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
    return {
        "laws": {k: v for k, v in cfg.get("laws", {}).items() if not k.startswith("_")},
        "rules": {k: v for k, v in cfg.get("rules", {}).items() if not k.startswith("_")},
    }


def save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    print(f"  ✅ {rel}")


def rebuild_structure() -> None:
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


def run(
    slugs_filter: list[str] | None,
    headless: bool,
    verbose_diag: bool,
    manual_pause: bool,
) -> None:
    cfg = load_config()
    LAWS_DIR.mkdir(exist_ok=True)
    RULES_DIR.mkdir(exist_ok=True)

    todo: list[tuple[str, str, str, Path]] = []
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
        context = browser.new_context(
            locale="ru-RU",
            # Реалистичный User-Agent — Cloudflare охотнее пропускает
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
        )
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
                    manual_pause=manual_pause,
                )
                if data:
                    save_json(out_path, data)
            except Exception as exc:
                print(f"  💥 Ошибка: {exc}")
                try:
                    save_debug(page, slug, f"exception:{exc}")
                except Exception:
                    pass

        try:
            context.close()
            browser.close()
        except Exception:
            pass

    rebuild_structure()
    print("\n✅ Готово. Теперь: git add . && git commit -m 'update' && git push\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Парсер форума Majestic RP → JSON")
    ap.add_argument("slugs", nargs="*", help="опционально: slug'и из config.json")
    ap.add_argument("--headless", action="store_true", help="без видимого окна (CF чаще блокирует)")
    ap.add_argument("--verbose-diag", action="store_true", help="полная диагностика breadcrumbs")
    ap.add_argument("--pause", action="store_true", help="пауза 15 сек на каждом треде — пройти капчу руками")
    args = ap.parse_args()
    run(args.slugs or None, args.headless, args.verbose_diag, args.pause)


if __name__ == "__main__":
    main()