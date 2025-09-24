# Yandex Reviews Scraper → SQLite (armtek.ru)

Скрипт собирает отзывы с страницы [https://reviews.yandex.ru/shop/armtek.ru](https://reviews.yandex.ru/shop/armtek.ru) и сохраняет их в SQLite.
Работает по инкрементальной схеме: после каждого клика по «Показать ещё» сразу забирает видимые карточки, чтобы не терять ранние отзывы (виртуализированный список Яндекса).

## Что собирается

- **Имя пользователя** (`user_name`)
- **Оценка** (`rating`, 1–5; сначала из `aria-label`, иначе по числу заполненных звёзд)
- **Текст отзыва** (`review_text`)
- **Дата** (`review_date`, ISO; русские даты без года нормализуются с подстановкой текущего года)
- Сырьё (`raw_json`) — HTML карточки или фрагмент JSON‑LD

## Дедупликация

Дубликаты отбрасываются по **отпечатку**: `md5(normalized_text + '|' + date)`.  
Нормализация текста: `strip + схлопывание пробелов + lower`.  
В БД есть уникальный индекс `ux_yandex_reviews_fingerprint` — защищает от повторной записи.

---

## Требования

- Python **3.10–3.12** (Windows/Linux/macOS)
- Браузеры Playwright (устанавливаются отдельной командой)
- Пакеты Python:
  - `playwright`
  - `aiosqlite`
  - `orjson`
  - `tenacity`

### requirements.txt

```bash
playwright>=1.41,<2.0
aiosqlite>=0.19
orjson>=3.9
tenacity>=8.2
```

## Установка (Windows PowerShell / Bash)

````bash
# 1) Создать и активировать venv (по желанию)
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
# source .venv/bin/activate

# 2) Зависимости
pip install -r requirements.txt

# 3) Установить браузеры Playwright
playwright install
# (Linux CI/сервер) при необходимости:
# playwright install --with-deps

# 4) Запуск
python -u yandex_reviews_sqlite.py

```bash
Флаг `-u` полезен для немедленного вывода логов в консоль.

---

## Переменные окружения (опционально)
Можно переопределять поведение без правки кода.

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `DB_PATH` | `./yandex_reviews.db` | Путь к SQLite‑файлу |
| `SCRAPE_URL` | `https://reviews.yandex.ru/shop/armtek.ru` | URL страницы отзывов |
| `MAX_LOAD_MORE` | `5000` | Макс. число кликов «Показать ещё» |
| `CLICK_TIMEOUT_MS` | `25000` | Таймаут клика, мс |
| `NETWORK_IDLE_MS` | `1200` | Пауза после клика, мс |
| `NAV_TIMEOUT_MS` | `90000` | Таймаут навигации, мс |
| `WAIT_CONTENT_MS` | `45000` | Ожидание появления контента, мс |
| `UPSERT_EVERY_N_CLICKS` | `20` | Периодичность промежуточной записи в БД (0 — только в конце) |
| `ALLOW_EMPTY_TEXT` | `0` | `1` — позволять записи без текста, `0` — отбрасывать |

**Примеры (PowerShell):**
```powershell
$env:MAX_LOAD_MORE="8000"
$env:UPSERT_EVERY_N_CLICKS="10"
python -u yandex_reviews_sqlite.py
````

---

## Как это работает (вкратце)

1. Открываем страницу в Playwright, ждём появление карточек/кнопки.
2. Один раз читаем JSON‑LD (обычно ~25 отзывов на первую страницу).
3. Сразу парсим **все видимые карточки** (`li.Review[role="listitem"]`).
4. Цикл пагинации: кликаем «Показать ещё» → ждём → **снимаем текущие карточки** → добавляем в набор, пока растёт.
5. Периодически (и в конце) пишем всё уникальное в SQLite (`INSERT OR IGNORE`).

Это позволяет собрать больше ~1000 отзывов, несмотря на «виртуализированный» список (старые карточки выгружаются из DOM). Мы успеваем сохранить их при каждом клике.

---

## Структура БД

Таблица: `yandex_reviews`

```sql
CREATE TABLE IF NOT EXISTS yandex_reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_url TEXT NOT NULL,
  user_name TEXT,
  rating INTEGER,
  review_text TEXT,
  review_date TEXT, -- ISO8601
  raw_json TEXT,
  fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_yandex_reviews_fingerprint
  ON yandex_reviews(fingerprint);
```

### Полезные запросы

```sql
-- всего отзывов
SELECT COUNT(*) FROM yandex_reviews;

-- последние 20
SELECT user_name, rating, substr(review_text,1,120) AS preview, review_date
FROM yandex_reviews
ORDER BY datetime(review_date) DESC NULLS LAST, id DESC
LIMIT 20;

-- выборка по дате
SELECT * FROM yandex_reviews WHERE date(review_date) >= date('2024-01-01');
```

### Экспорт в CSV (через sqlite3 CLI)

```bash
sqlite3 yandex_reviews.db -header -csv \
"SELECT user_name,rating,review_text,review_date FROM yandex_reviews" > reviews.csv
```

---

## Логи и артефакты

- **Консоль**: детальные логи всех шагов (клики, прирост карточек, инкрементальные сборы).
- **artifacts/** — сохраняется `failure.html` и `failure_screenshot.png` при ошибках.
- Для «живых» логов используйте `python -u` или переменную `PYTHONUNBUFFERED=1`.

---

## Частые вопросы / Траблшутинг

### Собирается только ~1000 отзывов

Это ожидание DOM‑виртуализации. В нашем сценарии сбор идёт **после каждого клика**, так что лимит снимается. Если прироста карточек нет — поднимите `MAX_LOAD_MORE`, `NETWORK_IDLE_MS`, убедитесь, что кнопка «Показать ещё» кликается (смотрите логи).

### Прироста нет, хотя кликаем

На некоторых сессиях Яндекс лениво дорисовывает список. Решения:

- Увеличьте `NETWORK_IDLE_MS` и/или `CLICK_TIMEOUT_MS`.
- Увеличьте `MAX_LOAD_MORE`.
- Запустите без headless (подправьте код, если нужно) и убедитесь, что кнопка реально нажимается.

### Капча/блокировки

Скрипт не обходит капчу. Помогает повтор через время, смена сети, аккуратные тайминги. Не злоупотребляйте частотой запусков.

### Появились пустые строки

По умолчанию пустые отзывы отбрасываются (`ALLOW_EMPTY_TEXT=0`). Если в базе есть старый мусор:

```sql
DELETE FROM yandex_reviews WHERE review_text IS NULL OR TRIM(review_text) = '';
VACUUM;
```

### Обновились классы на странице

Подправьте селекторы в коде:

- Кнопка: `.ReviewMoreButton-Button`
- Карточка: `li.Review[role="listitem"]`
- Автор: `.ReviewAuthor-Name`
- Рейтинг: `.Review-Rating` (+ `.Review-RatingStar_view_full`)
- Текст: `.Review-Text`
- Дата: `a.Review-Date`

---
