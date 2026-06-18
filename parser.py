"""
Парсер форума Majestic RP → JSON-база законов и правил.
v3: режим «раздел форума» — даёшь ссылку на форум, парсер сам обходит все темы.

Использование:
    python parser.py                                  # обходит ВСЁ из config.json по порядку
                                                      # laws/* → laws/<slug>.json, rules/* → rules/<slug>.json
    python parser.py portland-17 boston-12            # только указанные slug'и из config.json
    python parser.py https://forum.majestic-rp.ru/forums/...   # ad-hoc: один раздел
    python parser.py <thread_url>                     # ad-hoc: одна тема
    python parser.py <url> --server portland-17       # ad-hoc + явное имя выходного файла
    python parser.py <url> --kind rules               # сохранять в rules/, а не laws/
    python parser.py <url> --max-pages 3              # ограничить число страниц раздела
    python parser.py --headless                       # без видимого окна
    python parser.py --pause                          # пауза 15с после загрузки (ручная капча)
    python parser.py --all-laws                       # БЕЗ фильтра — парсит все темы из раздела

По умолчанию парсятся только Уголовный, Административный, Процессуальный,
Дорожный кодексы (УК / АК / ПК / ДК). Чтобы парсить все темы — `--all-laws`.

Формат config.json: каждое значение — URL форумной СЕКЦИИ (`/forums/<name>.<id>/`)
или одиночной ТЕМЫ (`/threads/<name>.<id>/`). Парсер сам определит, что это, и
соберёт законы в один файл `laws/<slug>.json` или `rules/<slug>.json`.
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
PROFILE_DIR = ROOT / ".browser_profile"  # постоянный профиль — куки CF переживают перезапуск

# Селекторы контента, по которым ясно что страница реально загрузилась
CONTENT_SELECTORS = (
    "article.message--post, .message--post, article.message, .message, "
    ".structItem--thread, .p-breadcrumbs, .block--threads"
)

# Сколько секунд максимум ждём прохождения Cloudflare на одной странице
CF_MAX_WAIT_SEC = 300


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
    r"(?P<prefix>Статья|Пункт|Параграф)?\s*"
    r"(?P<num>\d+(?:\.\d+)*)"
    r"\s*[.)]?\s+"
    r"(?P<body>.+?)"
    r"(?="
        # Следующая статья / пункт / параграф с цифровым номером
        r"\n\s*(?:Статья|Пункт|Параграф)\s*\d+(?:\.\d+)*\s*[.)]?\s+"
        # Любой заголовок главы / раздела / части (арабские или римские цифры)
        r"|\n\s*(?:Глава|РАЗДЕЛ|Раздел|Часть)\s+[IVXLCDM\d]"
        r"|\Z"
    r")",
    re.DOTALL | re.IGNORECASE,
)

# Часть статьи: "ч. 1", "ч.1", "ч 1", "Часть 1", "ч. 5.1"
PART_PATTERN = re.compile(
    r"(?:^|\n)\s*(?:ч(?:асть)?\.?)\s*(?P<num>\d+(?:\.\d+)?)\s*[.):]?\s+"
    r"(?P<body>.+?)"
    r"(?=\n\s*(?:ч(?:асть)?\.?)\s*\d+(?:\.\d+)?\s*[.):]?\s+|\Z)",
    re.DOTALL | re.IGNORECASE,
)

STARS_RE = re.compile(r"★+")
JURIS_RE = re.compile(r"\[([^\]]+)\]")
PENALTY_RE = re.compile(r"\bНаказани[ея]\s*:\s*", re.IGNORECASE)

JURIS_MAP = {
    "федеральная": "F",
    "региональная": "R",
    "финансовая": "Fin",
}

# Кириллица → латиница, только первая буква слова — нужно чтобы из «Уголовный кодекс» получить «UK»
RUS_TO_LAT = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "E",
    "Ж": "Zh", "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "H", "Ц": "Ts", "Ч": "Ch", "Ш": "Sh", "Щ": "Sch",
    "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "Yu", "Я": "Ya",
}

CODE_KEY_STOPWORDS = {
    "штата", "штат", "о", "об", "и", "на", "в", "для", "к", "с", "по", "от",
    "до", "при", "над", "под", "сан-андреас", "san-andreas",
    "приложение",
}


def derive_law_key(title: str) -> str:
    """Сокращение типа `UK`, `AK`, `K` по первому слову каждого значимого слова заголовка.

    «Уголовный кодекс штата San-Andreas» → `UK`,
    «Административный кодекс…» → `AK`,
    «Конституция…» → `K`,
    «Закон о деятельности …» → `Z…`.
    """
    words = re.findall(r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*", title)
    keep = [w for w in words if w.lower() not in CODE_KEY_STOPWORDS]
    if not keep:
        return "LAW"
    letters: list[str] = []
    for w in keep:
        first = w[0].upper()
        letters.append(RUS_TO_LAT.get(first, first))
    return "".join(letters)[:8] or "LAW"


def _clean(s: str) -> str:
    """Снимает zero-width spaces и схлопывает пробелы."""
    s = re.sub(r"[​‌﻿]", "", s)
    return s.strip()


def _parse_header(line: str) -> tuple[int, str | None, str]:
    """`★★★ [Федеральная/Региональная] Кража` → (3, 'F', 'Кража')."""
    stars = 0
    sm = STARS_RE.search(line)
    if sm:
        stars = len(sm.group(0))
        line = (line[: sm.start()] + line[sm.end():]).strip()
    juris: str | None = None
    jm = JURIS_RE.search(line)
    if jm:
        tags = [t.strip().lower() for t in jm.group(1).split("/") if t.strip()]
        if tags:
            juris = JURIS_MAP.get(tags[0], tags[0][:1].upper())
        line = (line[: jm.start()] + line[jm.end():]).strip()
    title = _clean(line).strip(" .,-—–")
    return stars, juris, title


def _split_text_penalty(body: str) -> tuple[str, str | None]:
    body = _clean(body)
    pm = PENALTY_RE.search(body)
    if not pm:
        return body, None
    text = body[: pm.start()].rstrip().rstrip(".,;:").strip()
    penalty = body[pm.end():].strip()
    # У части в наказании часто болтается "Примечания: ..." после — оставляем как есть
    return text, (penalty or None)


def _make_item(code: str, header_stars: int, header_juris: str | None,
               title: str, body: str) -> dict[str, Any]:
    text_body, penalty = _split_text_penalty(body)
    return {
        "code": code,
        "title": title,
        "text": text_body or title,
        "jurisdiction": header_juris,
        "penalty": penalty,
        "wanted_stars": header_stars,
    }


def parse_articles(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    items: list[dict[str, Any]] = []
    for m in ARTICLE_PATTERN.finditer(text):
        num_str = m.group("num")
        body = m.group("body").strip()
        lines = [_clean(ln) for ln in body.splitlines() if _clean(ln)]
        if not lines:
            continue
        stars, juris, title = _parse_header(lines[0])
        rest = "\n".join(lines[1:]).strip()

        if not rest:
            # Однострочная статья — текст и наказание ищем в самой шапке
            items.append(_make_item(num_str, stars, juris, title, title))
            continue

        part_matches = list(PART_PATTERN.finditer(rest))
        if not part_matches:
            items.append(_make_item(num_str, stars, juris, title, rest))
            continue

        preamble = rest[: part_matches[0].start()].strip()
        for i, pm in enumerate(part_matches):
            part_num = pm.group("num")
            part_body = _clean(pm.group("body"))
            if i == 0 and preamble:
                part_body = f"{preamble}\n{part_body}".strip()
            items.append(_make_item(f"{num_str} ч.{part_num}", stars, juris, title, part_body))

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


def _content_present(page: Page) -> bool:
    try:
        return page.evaluate(
            f"() => !!document.querySelector('{CONTENT_SELECTORS}')"
        )
    except Exception:
        return False


def open_page(page: Page, url: str, *, manual_pause: bool = False) -> None:
    """Открывает URL и ждёт, пока пройдёт Cloudflare и появится реальный контент форума.

    Логика: крутимся в едином цикле до CF_MAX_WAIT_SEC. Как только видим контент —
    сразу выходим. Если висит CF — продолжаем ждать. Это гораздо терпеливее старой
    схемы "60 сек на CF + 15 сек на контент" и работает с ручным проходом капчи.
    """
    print(f"  → GET {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)
    except Exception as exc:
        print(f"  ⚠ goto: {exc}")
    page.wait_for_timeout(1500)

    if manual_pause:
        print("  ⏸ Пауза 15 сек — пройди капчу руками если она есть...")
        page.wait_for_timeout(15_000)

    waited = 0
    cf_announced = False
    while waited < CF_MAX_WAIT_SEC:
        if _content_present(page):
            if cf_announced:
                print(f"  ✓ Cloudflare пройден за ~{waited} сек, контент появился")
            return
        if _looks_like_cloudflare(page):
            if not cf_announced:
                print(f"  ⏳ Cloudflare-челлендж, ждём (до {CF_MAX_WAIT_SEC} сек)...")
                print("     (если висит капча — пройди руками в открывшемся окне)")
                cf_announced = True
            page.wait_for_timeout(3000)
            waited += 3
        else:
            # ни CF, ни контента — даём странице ещё доехать
            page.wait_for_timeout(2000)
            waited += 2

    print(f"  ⚠ Контент не появился за {CF_MAX_WAIT_SEC} сек")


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


# ─────────────────────────── СБОР ТЕМ ИЗ РАЗДЕЛА ───────────────────────────

THREAD_LINKS_JS = r"""
() => {
    // XenForo: каждая тема — .structItem--thread, заголовок-ссылка внутри .structItem-title
    const items = Array.from(document.querySelectorAll('.structItem--thread'));
    const results = [];
    for (const it of items) {
        const a = it.querySelector('.structItem-title a[href*="/threads/"]');
        if (!a) continue;
        const href = a.getAttribute('href') || '';
        const title = (a.innerText || a.textContent || '').trim();
        results.push({ href, title });
    }
    // Fallback на случай нестандартной темы оформления
    if (results.length === 0) {
        const links = Array.from(document.querySelectorAll('a[href*="/threads/"]'));
        for (const a of links) {
            const href = a.getAttribute('href') || '';
            if (!/\/threads\/[^/]+\.\d+\/?$/.test(href)) continue;
            const title = (a.innerText || a.textContent || '').trim();
            if (title) results.push({ href, title });
        }
    }
    return results;
}
"""

NEXT_PAGE_JS = r"""
() => {
    const a = document.querySelector('.pageNav-jump--next, a.pageNav-jump[rel="next"]');
    return a ? a.getAttribute('href') : null;
}
"""


def _abs_url(page: Page, href: str) -> str:
    if href.startswith("http"):
        return href
    try:
        return page.evaluate("(h) => new URL(h, location.href).href", href)
    except Exception:
        from urllib.parse import urljoin
        return urljoin(page.url, href)


def slug_from_thread_url(url: str) -> str:
    """`/threads/ugolovnyi-kodeks-shtata-san-andreas.3263639/` → `ugolovnyi-kodeks-shtata-san-andreas-3263639`."""
    m = re.search(r"/threads/([^/]+?)\.(\d+)/?", url)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return re.sub(r"[^a-z0-9-]+", "-", url.lower()).strip("-") or "thread"


def thread_url_slug_part(url: str) -> str:
    """Извлекает «именную» часть URL темы: `/threads/<name>.<id>/` → `<name>`."""
    m = re.search(r"/threads/([^/]+?)\.\d+/?", url)
    return m.group(1).lower() if m else ""


def is_forum_section_url(url: str) -> bool:
    return bool(re.search(r"/forums/[^/]+\.\d+/?", url))


# ── Фильтр: парсим только УК, АК, ПК, ДК ──
DEFAULT_ALLOWED_LAW_PATTERNS = [
    re.compile(r"^ugolovnyi-kodeks"),                       # УК
    re.compile(r"^administrativnyi-kodeks"),                # АК
    re.compile(r"^kodeks-ob-administrativnykh"),            # АК (вариант — КоАП)
    re.compile(r"^protsessual-nyi-kodeks"),                 # ПК
    re.compile(r"^ugolovno-protsessual-nyi-kodeks"),        # УПК
    re.compile(r"^dorozhnyi-kodeks"),                       # ДК
]
LAW_EXCLUDE_PATTERNS = [
    re.compile(r"^prilozheniye"),  # Приложения к УК — не сам УК
    re.compile(r"^prilozhenie"),
]


def is_allowed_law(thread_url: str, title: str = "") -> bool:
    """True если тема — это УК/АК/ПК/ДК (по slug'у URL, fallback на заголовок)."""
    slug_part = thread_url_slug_part(thread_url)
    for pat in LAW_EXCLUDE_PATTERNS:
        if pat.search(slug_part):
            return False
    for pat in DEFAULT_ALLOWED_LAW_PATTERNS:
        if pat.search(slug_part):
            return True
    # Fallback: смотрим в заголовок темы (на случай нестандартного URL)
    title_low = title.lower()
    title_keywords = (
        "уголовный кодекс", "уголовно-процессуальный кодекс",
        "административный кодекс", "процессуальный кодекс",
        "дорожный кодекс", "кодекс об административных правонарушениях",
    )
    if any(kw in title_low for kw in title_keywords) and "приложен" not in title_low:
        return True
    return False


def collect_threads_from_forum(
    page: Page,
    forum_url: str,
    *,
    max_pages: int | None,
    manual_pause: bool,
) -> list[tuple[str, str, str]]:
    """Обходит страницы раздела форума и собирает список (slug, url, title) всех тем."""
    collected: dict[str, tuple[str, str]] = {}  # url → (slug, title)
    current = forum_url
    page_num = 0

    while current:
        page_num += 1
        if max_pages is not None and page_num > max_pages:
            print(f"  ⏹ Достигнут лимит --max-pages={max_pages}")
            break

        print(f"\n📑 Страница раздела #{page_num}: {current}")
        open_page(page, current, manual_pause=manual_pause)

        try:
            threads = page.evaluate(THREAD_LINKS_JS) or []
        except Exception as exc:
            print(f"  ⚠ Не удалось собрать темы: {exc}")
            threads = []

        new_on_page = 0
        for t in threads:
            href = t.get("href") or ""
            title = (t.get("title") or "").strip()
            if not href:
                continue
            abs_url = _abs_url(page, href).split("#")[0]
            # Нормализуем: убираем /page-N/, /unread, /latest и т.п. — оставляем чистый тред
            abs_url = re.sub(r"(/threads/[^/]+\.\d+)/.*$", r"\1/", abs_url)
            if abs_url in collected:
                continue
            slug = slug_from_thread_url(abs_url)
            collected[abs_url] = (slug, title)
            new_on_page += 1
        print(f"  ✓ найдено тем на странице: {len(threads)} (новых: {new_on_page}, всего: {len(collected)})")

        # Следующая страница
        try:
            next_href = page.evaluate(NEXT_PAGE_JS)
        except Exception:
            next_href = None
        if not next_href:
            print("  ⏹ Дальше страниц нет")
            break
        current = _abs_url(page, next_href)

    return [(slug, url, title) for url, (slug, title) in collected.items()]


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


def launch_browser(playwright, *, headless: bool):
    """Стартует Chromium с ПОСТОЯННЫМ профилем — куки CF выживают между запусками,
    после первого ручного прохода капчи следующие сессии летят без челленджа.
    Возвращает (context, page). Закрывать context.close().
    """
    PROFILE_DIR.mkdir(exist_ok=True)
    context = playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=headless,
        locale="ru-RU",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
        args=["--no-sandbox", "--disable-gpu", "--disable-extensions"],
    )
    page = context.pages[0] if context.pages else context.new_page()
    return context, page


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


def _parse_server_slug(slug: str) -> tuple[str, int | None]:
    """`portland-17` → ('portland', 17). Если без номера — (slug, None)."""
    m = re.match(r"^(.+)-(\d+)$", slug)
    if m:
        return m.group(1), int(m.group(2))
    return slug, None


def process_url(
    page: Page,
    url: str,
    *,
    item_kind: str,
    max_pages: int | None,
    manual_pause: bool,
    verbose_diag: bool,
    filter_codes: bool = True,
) -> list[dict[str, Any]]:
    """Парсит URL: если это раздел форума — обходит все темы; если тема — одну.
    При filter_codes=True (по умолчанию) парсит только УК/АК/ПК/ДК.
    Возвращает список словарей-законов."""
    laws: list[dict[str, Any]] = []

    if is_forum_section_url(url):
        threads = collect_threads_from_forum(
            page, url, max_pages=max_pages, manual_pause=manual_pause,
        )
        if not threads:
            print("  ⚠ В разделе не нашлось ни одной темы")
            return laws

        if filter_codes:
            kept: list[tuple[str, str, str]] = []
            skipped = 0
            for slug, t_url, t_title in threads:
                if is_allowed_law(t_url, t_title):
                    kept.append((slug, t_url, t_title))
                else:
                    skipped += 1
            print(f"  🎯 Тем в разделе: {len(threads)} (УК/АК/ПК/ДК: {len(kept)}, пропущено: {skipped})")
            threads = kept
        else:
            print(f"  🎯 Тем в разделе: {len(threads)} (без фильтра)")

        for i, (th_slug, th_url, th_title) in enumerate(threads, 1):
            print(f"\n  [{i}/{len(threads)}] {th_slug}")
            if th_title:
                print(f"    📝 {th_title}")
            try:
                data = scrape_one(
                    page, url=th_url, slug=th_slug, kind=item_kind,
                    verbose_diag=verbose_diag, manual_pause=manual_pause,
                )
                if data:
                    laws.append(data)
            except Exception as exc:
                print(f"    💥 Ошибка: {exc}")
                try:
                    save_debug(page, th_slug, f"exception:{exc}")
                except Exception:
                    pass
        return laws

    # Одиночная тема — фильтр применяем только если попросили
    th_slug = slug_from_thread_url(url)
    if filter_codes and not is_allowed_law(url):
        print(f"  ⏭ {th_slug}: тема не относится к УК/АК/ПК/ДК — пропускаю (--all-laws чтобы парсить)")
        return laws
    try:
        data = scrape_one(
            page, url=url, slug=th_slug, kind=item_kind,
            verbose_diag=verbose_diag, manual_pause=manual_pause,
        )
        if data:
            laws.append(data)
    except Exception as exc:
        print(f"  💥 Ошибка: {exc}")
        try:
            save_debug(page, th_slug, f"exception:{exc}")
        except Exception:
            pass
    return laws


def combine_to_data_block(laws: list[dict[str, Any]]) -> dict[str, Any]:
    """[{title, source_url, articles}, …] → {updatedAt, data: {UK: {url, articles}, …}}."""
    data_block: dict[str, Any] = {}
    for law in laws:
        key = derive_law_key(law.get("title", "") or law.get("slug", ""))
        base = key
        n = 2
        while key in data_block:
            key = f"{base}-{n}"
            n += 1
        data_block[key] = {
            "url": law.get("source_url", ""),
            "title": law.get("title", ""),
            "articles": law.get("articles", []),
        }
    return {
        "updatedAt": int(datetime.now(timezone.utc).timestamp() * 1000),
        "data": data_block,
    }


def run(
    args_positional: list[str] | None,
    headless: bool,
    verbose_diag: bool,
    manual_pause: bool,
    kind: str = "laws",
    max_pages: int | None = None,
    server_slug: str | None = None,
    all_laws: bool = False,
) -> None:
    LAWS_DIR.mkdir(exist_ok=True)
    RULES_DIR.mkdir(exist_ok=True)

    # Определяем режим запуска
    forum_url: str | None = None
    slugs_filter: list[str] | None = None
    if args_positional:
        first = args_positional[0]
        if first.startswith("http"):
            forum_url = first
        else:
            slugs_filter = args_positional

    # ── Режим 1: позиционный URL (одноразовый запуск без config.json) ──
    if forum_url:
        out_dir = RULES_DIR if kind == "rules" else LAWS_DIR
        item_kind = "rule" if kind == "rules" else "law"
        out_slug = server_slug or slug_from_thread_url(forum_url)
        out_path = out_dir / f"{out_slug}.json"
        print(f"\n🌐 URL-режим → {forum_url}")
        print(f"   Файл: {out_path.relative_to(ROOT)}")

        with sync_playwright() as p_inner:
            context, page = launch_browser(p_inner, headless=headless)
            try:
                laws = process_url(
                    page, forum_url,
                    item_kind=item_kind, max_pages=max_pages,
                    manual_pause=manual_pause, verbose_diag=verbose_diag,
                    filter_codes=not all_laws,
                )
            finally:
                try:
                    context.close()
                except Exception:
                    pass

        if laws:
            save_json(out_path, combine_to_data_block(laws))
        else:
            print(f"\n⚠ Ничего не спарсилось.")

        rebuild_structure()
        print("\n✅ Готово.\n")
        return

    # ── Режим 2: config.json — обходим всё по порядку, laws → laws/, rules → rules/ ──
    cfg = load_config()

    # Сохраняем исходный порядок: сперва все laws, потом все rules
    entries: list[tuple[str, str, str, Path]] = []  # (item_kind, slug, url, out_path)
    for slug, url in cfg["laws"].items():
        if slugs_filter and slug not in slugs_filter:
            continue
        if not url:
            print(f"  ⏭ laws/{slug}: URL пустой, пропуск")
            continue
        entries.append(("law", slug, url, LAWS_DIR / f"{slug}.json"))
    for slug, url in cfg["rules"].items():
        if slugs_filter and slug not in slugs_filter:
            continue
        if not url:
            print(f"  ⏭ rules/{slug}: URL пустой, пропуск")
            continue
        entries.append(("rule", slug, url, RULES_DIR / f"{slug}.json"))

    if not entries:
        print("\n⚠ Нечего парсить. Заполни config.json (или проверь фильтр).")
        return

    print(f"\n🎯 К обработке: {len(entries)} запис(и/ей) из config.json")

    with sync_playwright() as p:
        context, page = launch_browser(p, headless=headless)
        try:
            for i, (item_kind, slug, url, out_path) in enumerate(entries, 1):
                folder = "rules" if item_kind == "rule" else "laws"
                print(f"\n═══ [{i}/{len(entries)}] {folder}/{slug} ═══")
                print(f"  URL: {url}")
                try:
                    laws = process_url(
                        page, url,
                        item_kind=item_kind, max_pages=max_pages,
                        manual_pause=manual_pause, verbose_diag=verbose_diag,
                        filter_codes=not all_laws,
                    )
                except Exception as exc:
                    print(f"  💥 Ошибка обработки: {exc}")
                    continue

                if not laws:
                    print(f"  ⚠ {folder}/{slug}: ничего не спарсилось — файл не пишу")
                    continue

                save_json(out_path, combine_to_data_block(laws))
        finally:
            try:
                context.close()
            except Exception:
                pass

    rebuild_structure()
    print("\n✅ Готово. Теперь: git add . && git commit -m 'update' && git push\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Парсер форума Majestic RP → JSON")
    ap.add_argument(
        "args",
        nargs="*",
        help="URL раздела форума ИЛИ slug'и из config.json",
    )
    ap.add_argument("--headless", action="store_true", help="без видимого окна (CF чаще блокирует)")
    ap.add_argument("--verbose-diag", action="store_true", help="полная диагностика breadcrumbs")
    ap.add_argument("--pause", action="store_true", help="пауза 15 сек на каждом треде — пройти капчу руками")
    ap.add_argument("--kind", choices=("laws", "rules"), default="laws",
                    help="куда сохранять при режиме URL раздела (по умолчанию laws/)")
    ap.add_argument("--max-pages", type=int, default=None,
                    help="ограничить число страниц раздела при обходе (по умолчанию — все)")
    ap.add_argument("--server", default=None,
                    help="slug сервера (например portland-17) — все законы соберутся в один файл")
    ap.add_argument("--all-laws", action="store_true",
                    help="парсить ВСЕ темы из раздела, а не только УК/АК/ПК/ДК")
    args = ap.parse_args()
    run(
        args.args or None,
        args.headless,
        args.verbose_diag,
        args.pause,
        kind=args.kind,
        max_pages=args.max_pages,
        server_slug=args.server,
        all_laws=args.all_laws,
    )


if __name__ == "__main__":
    main()