"""
Диагностика местоположения треда на форуме Majestic RP.

Проверяет breadcrumbs (хлебные крошки) страницы и определяет, не уехал ли тред
в архивный/отменённый подраздел. Если уехал — парсить такие данные нельзя,
они устарели.

Использование:
    1. Отредактируй THREAD_URL ниже
    2. python diagnose.py

Либо импортируй функции diagnose_thread_location / print_diagnostic из parser.py.
"""

from __future__ import annotations

import re
from typing import Any

from playwright.sync_api import sync_playwright

# ─────────────────────────── НАСТРОЙКИ ───────────────────────────

THREAD_URL = "https://forum.majestic-rp.ru/threads/ugolovnyi-kodeks-shtata-san-andreas.2247404/"

# Слова, по которым определяем архивный/устаревший раздел
OBSOLETE_KEYWORDS = (
    "отменен",
    "отменён",
    "устарел",
    "устаревш",
    "недейств",
    "архив",
    "старые",
    "старая",
)

# JS-селекторы breadcrumbs для разных версий XenForo и кастомных тем
BREADCRUMB_JS = r"""
() => {
    const selectors = [
        '.p-breadcrumbs li',
        '.breadcrumb li',
        '.breadcrumbs li',
        'nav[aria-label="Breadcrumb"] li',
    ];
    let items = [];
    for (const sel of selectors) {
        items = Array.from(document.querySelectorAll(sel));
        if (items.length > 0) break;
    }
    return items.map(el => {
        const link = el.querySelector('a');
        const span = el.querySelector('span');
        let text = '';
        let url = '';
        if (link) {
            text = (link.innerText || link.textContent || '').trim();
            url = link.getAttribute('href') || '';
        } else if (span) {
            text = (span.innerText || span.textContent || '').trim();
        } else {
            text = (el.innerText || el.textContent || '').trim();
        }
        return { text, url };
    }).filter(it => it.text && it.text !== '…');
}
"""


# ───────────────────── ЛОГИКА ДИАГНОСТИКИ ─────────────────────

def extract_breadcrumbs(page) -> list[dict[str, str]]:
    """Вытаскивает breadcrumbs со страницы в виде [{text, url}, ...]."""
    try:
        return page.evaluate(BREADCRUMB_JS) or []
    except Exception as exc:
        print(f"[breadcrumbs] ошибка: {exc}")
        return []


def _find_obsolete(sections: list[str]) -> tuple[str | None, int | None]:
    """Возвращает (название_архивного_раздела, индекс) или (None, None)."""
    for i, section in enumerate(sections):
        low = section.lower()
        for kw in OBSOLETE_KEYWORDS:
            if kw in low:
                return section, i
    return None, None


def diagnose_thread_location(page) -> dict[str, Any]:
    """Полная диагностика треда: где он лежит и стоит ли его парсить."""
    breadcrumbs = extract_breadcrumbs(page)

    if not breadcrumbs:
        return {
            "breadcrumbs_found": False,
            "breadcrumbs_count": 0,
            "full_path": "",
            "sections": [],
            "is_obsolete": False,
            "obsolete_section": None,
            "obsolete_index": None,
            "active_path": "",
            "breadcrumbs_raw": [],
            "recommendation": "UNKNOWN — breadcrumbs не найдены",
        }

    sections = [it["text"] for it in breadcrumbs]
    full_path = " > ".join(sections)
    obsolete_section, obsolete_index = _find_obsolete(sections)
    is_obsolete = obsolete_section is not None
    active_path = " > ".join(sections[:obsolete_index]) if obsolete_index else full_path

    if is_obsolete:
        recommendation = f"SKIP — тред в архиве '{obsolete_section}'"
    else:
        recommendation = "PARSE — раздел актуальный"

    return {
        "breadcrumbs_found": True,
        "breadcrumbs_count": len(breadcrumbs),
        "full_path": full_path,
        "sections": sections,
        "is_obsolete": is_obsolete,
        "obsolete_section": obsolete_section,
        "obsolete_index": obsolete_index,
        "active_path": active_path,
        "breadcrumbs_raw": breadcrumbs,
        "recommendation": recommendation,
    }


def print_diagnostic(d: dict[str, Any]) -> None:
    """Красивый вывод результата в консоль."""
    print("\n" + "═" * 78)
    print("  ДИАГНОСТИКА ТРЕДА")
    print("═" * 78)

    if not d["breadcrumbs_found"]:
        print("  ❌ Breadcrumbs не найдены")
        print(f"  Рекомендация: {d['recommendation']}")
        return

    print(f"  ✓ Уровней навигации: {d['breadcrumbs_count']}\n")
    print(f"  📍 Путь: {d['full_path']}\n")

    print("  📂 Уровни:")
    for i, section in enumerate(d["sections"], 1):
        is_obs_here = d["is_obsolete"] and section == d["obsolete_section"]
        marker = "⚠" if is_obs_here else "•"
        suffix = "  ← АРХИВНЫЙ" if is_obs_here else ""
        print(f"     {marker} {i}. {section}{suffix}")
    print()

    if d["is_obsolete"]:
        print(f"  ❌ Тред в АРХИВНОМ разделе '{d['obsolete_section']}'")
        print(f"     Актуальный путь до архива: {d['active_path']}")
    else:
        print("  ✅ Тред в актуальном разделе")

    print(f"\n  💡 {d['recommendation']}")
    print("═" * 78)


# ───────────────────────── ЗАПУСК ─────────────────────────

def run_diagnostic(url: str, *, headless: bool = False) -> dict[str, Any] | None:
    """Открывает Chromium, ждёт Cloudflare и прогоняет диагностику."""
    print(f"[diagnose] URL: {url}\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-gpu", "--disable-extensions"],
        )
        context = browser.new_context(locale="ru-RU")
        page = context.new_page()

        try:
            print("[1/3] Загрузка...")
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            page.wait_for_timeout(2000)

            title = page.title().lower()
            if "cloudflare" in title or "just a moment" in title or "checking" in title:
                print("[2/3] Обход Cloudflare...")
                try:
                    page.wait_for_load_state("networkidle", timeout=30_000)
                except Exception:
                    pass
                page.wait_for_timeout(5000)
            else:
                print("[2/3] Страница загружена")

            print("[3/3] Анализ breadcrumbs...")
            result = diagnose_thread_location(page)
            print_diagnostic(result)

            print("\n" + "─" * 78)
            print(
                "ИТОГ: ❌ архив — парсить не надо"
                if result["is_obsolete"]
                else "ИТОГ: ✅ можно парсить"
            )
            print("─" * 78 + "\n")
            return result

        except Exception as exc:
            print(f"\n💥 Ошибка: {exc}\n")
            return None
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    print("\n" + "═" * 78)
    print("  ДИАГНОСТИКА ФОРУМНОГО ТРЕДА (Majestic RP)")
    print("═" * 78)

    if not THREAD_URL:
        print("\n⚠ Не указан THREAD_URL. Открой файл diagnose.py и впиши URL.\n")
    else:
        run_diagnostic(THREAD_URL, headless=False)
