# Majestic Laws DB

Статическая JSON-база УК и правил Majestic RP. Хостится бесплатно на **GitHub Pages**, обновляется парсером с форума `forum.majestic-rp.ru`. Архитектурно повторяет `alamantik/majestic-laws-db`, но с моим парсером и моей логикой обновления.

## Как это работает

```
forum.majestic-rp.ru ──[Playwright + обход Cloudflare]──┐
                                                         ↓
                                                    parser.py
                                                         ↓
                                       laws/*.json  +  rules/*.json
                                                         ↓
                                               repo_structure.json
                                                         ↓
                                       git push → GitHub Pages → CDN
```

Клиент (любое твоё приложение) дёргает JSON по URL вида:
```
https://<твой-username>.github.io/<имя-репы>/repo_structure.json
https://<твой-username>.github.io/<имя-репы>/laws/los%20angeles-7.json
https://<твой-username>.github.io/<имя-репы>/rules/general.json
```

## Структура репы

| Файл / папка          | Что это |
|-----------------------|---------|
| `parser.py`           | Основной парсер форума |
| `diagnose.py`         | Проверка треда на архивность по breadcrumbs |
| `build_structure.py`  | Регенератор `repo_structure.json` (парсер делает это сам) |
| `config.json`         | Список URL'ов тредов — **сюда вписываешь источники** |
| `laws/`               | Итоговые JSON по серверам |
| `rules/`              | Итоговые JSON по правилам |
| `chunk_dumps_rules/`  | Сырые текстовые дампы постов (на случай ребилда парсера) |
| `icons/`              | Иконки для клиента |
| `banner.json`         | Конфиг баннера/объявления |
| `index.html`          | Заглушка, чтобы GitHub Pages включился |
| `repo_structure.json` | Манифест: какие файлы есть в `laws/` и `rules/` |

## Установка (один раз)

Нужен **Python 3.10+** и Chromium через Playwright.

```bash
# 1. Клонируй свою репу (после создания на GitHub)
git clone https://github.com/<твой-username>/<имя-репы>.git
cd <имя-репы>

# 2. Виртуальное окружение
python3 -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate

# 3. Зависимости
pip install -r requirements.txt
playwright install chromium
```

## Заполнение `config.json`

Открываешь `config.json` и вписываешь URL форумных тредов:

```json
{
  "laws": {
    "los angeles-7": "https://forum.majestic-rp.ru/threads/...",
    "new york-1":    "https://forum.majestic-rp.ru/threads/...",
    "...":           ""
  },
  "rules": {
    "general":       "https://forum.majestic-rp.ru/threads/...",
    "events":        "",
    "organizations": ""
  }
}
```

Пустые слоты парсер пропустит, можно заполнять постепенно.

## Запуск парсера

```bash
# Спарсить всё
python parser.py

# Только конкретные слоты
python parser.py "los angeles-7" general

# С полной диагностикой breadcrumbs по каждому треду
python parser.py --verbose-diag
```

Браузер откроется **видимым окном** — это нужно для прохождения Cloudflare. Не трогай его, он сам отработает.

После парсинга:
```bash
git add .
git commit -m "update laws"
git push
```

GitHub Pages пересоберётся за ~40 секунд, клиенты увидят новые данные.

## Подключение GitHub Pages

1. Создай репу на GitHub и запушь содержимое
2. **Settings → Pages → Source → Deploy from a branch**
3. Branch: `main`, Folder: `/ (root)` → **Save**
4. Через минуту твоя база доступна по `https://<username>.github.io/<repo>/`

## Утилиты

```bash
# Проверить, не уехал ли тред в архив (без парсинга)
python diagnose.py
# (предварительно вписав URL в переменную THREAD_URL внутри файла)

# Перегенерировать repo_structure.json вручную
python build_structure.py
```

## Формат итогового JSON

```jsonc
{
  "kind": "law",
  "slug": "los angeles-7",
  "source_url": "https://forum.majestic-rp.ru/threads/...",
  "title": "Уголовный кодекс штата...",
  "author": "Имя модератора",
  "post_date": "2026-06-01T12:00:00Z",
  "last_updated": "2026-06-16T14:30:00+00:00",
  "breadcrumbs": ["Форум", "Игровой раздел", "Законы"],
  "articles_count": 87,
  "articles": [
    {
      "number": "1",
      "prefix": "Статья",
      "title": "Хулиганство",
      "body": "..."
    }
  ],
  "raw_text": "<полный текст поста для отладки>"
}
```

## Когда парсер не сработает

- Форум поменял вёрстку → допиши JS-селекторы в `FIRST_POST_JS` (`parser.py`) и `BREADCRUMB_JS` (`diagnose.py`)
- Cloudflare упорно блокирует → запусти **без** `--headless`, и сам пройди капчу один раз
- Структура статей нестандартная → парсер всё равно сохранит `raw_text` в JSON, статьи можно ре-извлечь оффлайн без перезахода на форум

## Лицензия

MIT. Используй как хочешь.
