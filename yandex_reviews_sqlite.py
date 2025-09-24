import asyncio
import json
import os
import re
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, List, Optional, Tuple, Dict

import aiosqlite
import orjson
from tenacity import retry, stop_after_attempt, wait_random_exponential
from playwright.async_api import (
    async_playwright,
    Page,
    TimeoutError as PwTimeout,
    BrowserContext,
    ElementHandle,
)

# ===================== CONFIG =====================

DB_PATH = os.getenv("DB_PATH", "./yandex_reviews.db")
SCRAPE_URL = os.getenv("SCRAPE_URL", "https://reviews.yandex.ru/shop/armtek.ru")

MAX_LOAD_MORE = int(os.getenv("MAX_LOAD_MORE", "5000"))  # поднимаем лимит
CLICK_TIMEOUT_MS = int(os.getenv("CLICK_TIMEOUT_MS", "25000"))
NETWORK_IDLE_MS = int(os.getenv("NETWORK_IDLE_MS", "1200"))
NAV_TIMEOUT_MS = int(os.getenv("NAV_TIMEOUT_MS", "90000"))
WAIT_CONTENT_MS = int(os.getenv("WAIT_CONTENT_MS", "45000"))

# Инкрементальная запись в БД каждые N кликов (0 = только в конце)
UPSERT_EVERY_N_CLICKS = int(os.getenv("UPSERT_EVERY_N_CLICKS", "20"))

# Не сохранять записи без текста
ALLOW_EMPTY_TEXT = os.getenv("ALLOW_EMPTY_TEXT", "0") == "1"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    force=True,
)
log = logging.getLogger("yandex_reviews")

# ===================== MODEL =====================

def _norm_text(s: Optional[str]) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", s.strip()).lower()

def _norm_date(d: Optional[datetime]) -> str:
    return (d.date().isoformat() if d else "")

@dataclass
class Review:
    user_name: Optional[str]
    rating: Optional[int]
    review_text: Optional[str]
    review_date: Optional[datetime]
    raw: dict

    def key(self) -> Tuple[str, str]:
        # ключ для инкрементального сбора и дедупа
        return (_norm_text(self.review_text), _norm_date(self.review_date))

    def fingerprint(self) -> str:
        s = f"{self.key()[0]}|{self.key()[1]}"
        return hashlib.md5(s.encode("utf-8")).hexdigest()

SCHEMA_SQL = """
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
"""

# ===================== UTILS =====================

async def safe_text(node: Any) -> Optional[str]:
    if not node:
        return None
    txt = await node.text_content()
    if txt is None:
        return None
    txt = txt.strip()
    return txt or None

async def ensure_schema(db: aiosqlite.Connection) -> None:
    log.info("Ensuring schema ...")
    await db.executescript(SCHEMA_SQL)
    await db.commit()
    log.info("Schema is ready.")

async def save_artifacts(page: Optional[Page], prefix: str) -> None:
    if page is None:
        return
    try:
        os.makedirs("artifacts", exist_ok=True)
        png_path = os.path.join("artifacts", f"{prefix}_screenshot.png")
        html_path = os.path.join("artifacts", f"{prefix}.html")
        await page.screenshot(path=png_path, full_page=True)
        html = await page.content()
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
        log.info("Artifacts saved: %s , %s", png_path, html_path)
    except Exception as e:
        log.warning("Artifacts save error: %s", e)

# ----- helpers: поиск во всех фреймах -----

async def frames_query_selector_all(page: Page, selector: str) -> List[ElementHandle]:
    out: List[ElementHandle] = []
    for fr in page.frames:
        try:
            out.extend(await fr.query_selector_all(selector))
        except Exception:
            continue
    return out

async def frames_query_selector(page: Page, selector: str) -> Optional[ElementHandle]:
    for fr in page.frames:
        try:
            el = await fr.query_selector(selector)
            if el:
                return el
        except Exception:
            continue
    return None

async def wait_for_any_in_frames(page: Page, selector: str, timeout_ms: int) -> None:
    step = 500
    loops = max(1, timeout_ms // step)
    for _ in range(loops):
        els = await frames_query_selector_all(page, selector)
        if els:
            return
        await page.wait_for_timeout(step)
    raise PwTimeout(f"wait_for_any_in_frames timeout for selector: {selector}")

# ===================== DATE PARSING =====================

_RU_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}

def parse_ru_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    t = s.strip().lower()
    if not t:
        return None

    now = datetime.now()

    # быстрые кейсы
    if t == "сегодня":
        return now
    if t == "вчера":
        return now - timedelta(days=1)

    # dd.mm[.yyyy]
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        y = int(y) if y else now.year
        if y < 100:
            y += 2000
        try:
            return datetime(y, mo, d)
        except ValueError:
            return None

    # dd <month> [yyyy]  — если года нет, подставляем текущий
    m = re.fullmatch(r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{2,4}))?", t)
    if m:
        d = int(m.group(1))
        mon_name = m.group(2)
        y = m.group(3)
        y = int(y) if y else now.year
        if y < 100:
            y += 2000
        mo = _RU_MONTHS.get(mon_name)
        if mo:
            try:
                return datetime(y, mo, d)
            except ValueError:
                return None

    return None

def parse_date_any(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    raw = s.strip()

    # Явно поддержим «23 сентября» → добавим текущий год для парсера ниже
    if re.fullmatch(r"\d{1,2}\s+[А-Яа-яЁё]+", raw):
        raw = f"{raw} {datetime.now().year}"

    # Основной разбор по русскому формату
    d = parse_ru_date(raw)
    if d:
        return d

    # ISO-подобные 'YYYY-MM-DD' (fallback)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    return None

# ===================== PARSING (DOM/LD+JSON) =====================

def coerce_int(v: Optional[str]) -> Optional[int]:
    if v is None:
        return None
    m = re.search(r"\d+", v)
    if not m:
        return None
    try:
        return int(m.group(0))
    except Exception:
        return None

def parse_reviews_from_ldjson(payload: Any) -> List[Review]:
    out: List[Review] = []
    arr: List[Any] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("review"), list):
            arr = payload["review"]
        elif payload.get("@type") == "Review":
            arr = [payload]
    elif isinstance(payload, list):
        arr = payload

    for item in arr:
        try:
            a = item.get("author")
            author = a.get("name") if isinstance(a, dict) else (a if isinstance(a, str) else None)
            rr = item.get("reviewRating")
            rating = coerce_int(rr.get("ratingValue")) if isinstance(rr, dict) else None
            body = item.get("reviewBody") or None
            if not ALLOW_EMPTY_TEXT and not _norm_text(body):
                continue
            d = parse_date_any(item.get("datePublished") or item.get("dateCreated"))
            out.append(Review(
                user_name=author or None,
                rating=rating,
                review_text=body,
                review_date=d,
                raw=item
            ))
        except Exception:
            continue
    return out

# --- селекторы карточек/кнопки ---
SEL_REVIEW_CARD = 'li.Review[role="listitem"]'
LOAD_MORE_SEL = (
    '.ReviewMoreButton-Button, div.ReviewMoreButton button, '
    'button:has-text("Показать ещё"), button:has-text("Показать еще")'
)
AUTHOR_SEL = '.ReviewAuthor-Name, [class*="ReviewAuthor-Name"]'
RATING_CONTAINER_SEL = '.Review-Rating, [aria-label*="оценка"]'
FULL_STAR_SEL = '.Review-RatingStar_view_full, [class*="RatingStar_view_full"]'
TEXT_SEL = '.Review-Text, .Review-Comment, [data-auto="review-text"], [class*="review-text"]'
DATE_SEL = 'a.Review-Date, time.Review-Date, [class*="Review-Date"]'

async def extract_one_card(card: ElementHandle) -> Optional[Review]:
    try:
        name_el = await card.query_selector(AUTHOR_SEL)
        user_name = await safe_text(name_el)

        rating_el = await card.query_selector(RATING_CONTAINER_SEL)
        rating = None
        if rating_el:
            aria = await rating_el.get_attribute("aria-label")
            rating = coerce_int(aria)
            if rating is None:
                stars = await card.query_selector_all(FULL_STAR_SEL)
                if stars:
                    rating = len(stars)

        txt_el = await card.query_selector(TEXT_SEL)
        review_text = await safe_text(txt_el)

        date_el = await card.query_selector(DATE_SEL)
        date_text = await safe_text(date_el)
        review_date = parse_date_any(date_text)

        if not review_text and not (user_name and rating is not None):
            return None

        raw_html = await card.inner_html()
        return Review(
            user_name=user_name,
            rating=rating,
            review_text=review_text,
            review_date=review_date,
            raw={"html": raw_html}
        )
    except Exception as e:
        log.debug("Card parse error: %s", e)
        return None

async def extract_cards_only(page: Page) -> List[Review]:
    cards = await frames_query_selector_all(page, SEL_REVIEW_CARD)
    results: List[Review] = []
    for c in cards:
        r = await extract_one_card(c)
        if r:
            results.append(r)
    return results

async def extract_ldjson_once(page: Page) -> List[Review]:
    results: List[Review] = []
    scripts = await frames_query_selector_all(page, 'script[type="application/ld+json"]')
    for s in scripts:
        try:
            txt = await s.text_content()
            if not txt:
                continue
            parsed_any = False
            try:
                data = json.loads(txt)
                chunk = parse_reviews_from_ldjson(data)
                if chunk:
                    results.extend(chunk); parsed_any = True
            except Exception:
                pass
            if not parsed_any:
                for raw_line in (l.strip() for l in (txt or "").splitlines()):
                    if not raw_line:
                        continue
                    try:
                        data = json.loads(raw_line)
                        chunk = parse_reviews_from_ldjson(data)
                        if chunk:
                            results.extend(chunk)
                            break
                    except Exception:
                        continue
        except Exception:
            continue
    return results

# ===================== HARVEST (инкрементальный сбор) =====================

def merge_into(acc: Dict[Tuple[str, str], Review], new_items: List[Review]) -> int:
    added = 0
    for r in new_items:
        key = r.key()
        if not ALLOW_EMPTY_TEXT and not key[0]:
            continue
        if key in acc:
            base = acc[key]
            if not base.user_name and r.user_name:
                base.user_name = r.user_name
            if base.rating is None and r.rating is not None:
                base.rating = r.rating
        else:
            acc[key] = r
            added += 1
    return added

async def harvest_visible(page: Page, acc: Dict[Tuple[str, str], Review]) -> int:
    dom_items = await extract_cards_only(page)
    added = merge_into(acc, dom_items)
    log.info("Harvest: +%d (unique so far: %d)", added, len(acc))
    return added

async def count_cards(page: Page) -> int:
    try:
        els = await frames_query_selector_all(page, SEL_REVIEW_CARD)
        return len(els)
    except Exception:
        return 0

async def wait_for_content(page: Page) -> None:
    log.info("Waiting for initial content (cards or load-more) ...")
    try:
        await wait_for_any_in_frames(page, SEL_REVIEW_CARD, WAIT_CONTENT_MS // 2)
        log.info("Cards detected.")
        return
    except PwTimeout:
        log.info("No cards in time; waiting for load-more btn ...")
    await wait_for_any_in_frames(page, LOAD_MORE_SEL, WAIT_CONTENT_MS // 2)
    log.info("Load-more button detected.")

# ===================== MAIN FLOW =====================

async def paginate_and_harvest(page: Page, db: Optional[aiosqlite.Connection]) -> Dict[Tuple[str, str], Review]:
    acc: Dict[Tuple[str, str], Review] = {}

    # 1) однократно подберём LD+JSON (часто первые 25)
    ldjson_items = await extract_ldjson_once(page)
    merge_into(acc, ldjson_items)
    if acc:
        log.info("LD+JSON bootstrap: %d", len(acc))

    # 2) стартовый «снимок» видимых карточек
    await harvest_visible(page, acc)

    clicks = 0
    stagnant = 0
    last_dom_count = await count_cards(page)
    log.info("Initial visible cards: %d", last_dom_count)

    for i in range(1, MAX_LOAD_MORE + 1):
        load_more = await frames_query_selector(page, LOAD_MORE_SEL)
        if not load_more:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(600)
            load_more = await frames_query_selector(page, LOAD_MORE_SEL)
            if not load_more:
                log.info("No more 'Показать ещё' button. Stop.")
                break

        try:
            await load_more.scroll_into_view_if_needed(timeout=CLICK_TIMEOUT_MS)
            await load_more.click(timeout=CLICK_TIMEOUT_MS)
            clicks += 1
            log.info("Clicked 'Показать ещё' #%d", clicks)

            try:
                await page.wait_for_load_state("networkidle", timeout=CLICK_TIMEOUT_MS)
            except PwTimeout:
                pass
            await page.wait_for_timeout(NETWORK_IDLE_MS)

            # лёгкий доскролл, чтобы дорисовались элементы
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(350)

            # собираем немедленно, пока ранние карточки ещё в DOM
            await harvest_visible(page, acc)

            # контроль прироста видимых карточек
            cur = await count_cards(page)
            if cur > last_dom_count:
                log.info("Visible cards grew: %d -> %d", last_dom_count, cur)
                last_dom_count = cur
                stagnant = 0
            else:
                stagnant += 1
                log.info("No visible growth (x%d). Current=%d", stagnant, cur)
                if stagnant >= 3:
                    log.info("Stop: no growth after %d checks.", stagnant)
                    break

            # периодически пишем в БД для надёжности
            if db and UPSERT_EVERY_N_CLICKS and (clicks % UPSERT_EVERY_N_CLICKS == 0):
                batch = list(acc.values())
                ins, sk = await upsert_reviews(db, SCRAPE_URL, batch)
                log.info("Periodic upsert: inserted=%d skipped=%d (acc=%d)", ins, sk, len(acc))

        except PwTimeout:
            log.info("Timeout on click — continue.")
            continue

    log.info("Pagination finished. Clicks=%d, unique collected=%d", clicks, len(acc))
    return acc

# ===================== DB I/O =====================

async def upsert_reviews(db: aiosqlite.Connection, source_url: str, reviews: List[Review]) -> Tuple[int, int]:
    if not reviews:
        return 0, 0
    sql = """
    INSERT OR IGNORE INTO yandex_reviews
      (source_url, user_name, rating, review_text, review_date, raw_json, fingerprint)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    inserted = 0
    skipped = 0
    total = 0
    for r in reviews:
        total += 1
        if not ALLOW_EMPTY_TEXT and not _norm_text(r.review_text):
            skipped += 1
            continue
        try:
            fp = r.fingerprint()
            raw_json = orjson.dumps(r.raw).decode("utf-8")
            date_iso = r.review_date.isoformat() if r.review_date else None

            before = db.total_changes
            await db.execute(sql, (source_url, r.user_name, r.rating, r.review_text, date_iso, raw_json, fp))
            await db.commit()
            after = db.total_changes

            if after - before == 1:
                inserted += 1
            else:
                skipped += 1

            if total % 100 == 0:
                log.info("Upsert progress: processed=%d, inserted=%d, skipped=%d", total, inserted, skipped)

        except Exception as e:
            log.warning("Insert error: %s", e)
            skipped += 1
    return inserted, skipped

# ===================== ENTRY =====================

@retry(wait=wait_random_exponential(min=1, max=5), stop=stop_after_attempt(3))
async def run_scrape_once() -> Tuple[int, int]:
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_schema(db)

        # Чистка старого мусора (можно убрать после первой прогонки)
        log.info("Sanity cleanup: removing rows with empty text ...")
        await db.execute("DELETE FROM yandex_reviews WHERE review_text IS NULL OR TRIM(review_text) = ''")
        await db.commit()

        async with async_playwright() as p:
            context: BrowserContext = await p.chromium.launch_persistent_context(
                user_data_dir=".pw_profile",
                headless=True,
                locale="ru-RU",
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
                viewport={"width": 1400, "height": 900},
                bypass_csp=True,
                accept_downloads=False,
                extra_http_headers={"Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"},
            )
            page: Optional[Page] = None
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                page.on("console", lambda msg: log.info("PAGE.CONSOLE: %s", msg.text))
                page.on("requestfailed", lambda req: log.warning("REQUEST FAILED: %s %s", req.method, req.url))

                log.info("Goto %s ...", SCRAPE_URL)
                page.set_default_timeout(NAV_TIMEOUT_MS)
                page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                await page.goto(SCRAPE_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)

                # небольшой стартовый скролл
                await page.evaluate("window.scrollTo(0, 400)")
                await page.wait_for_timeout(600)

                await wait_for_content(page)

                # Инкрементальная пагинация со сбором
                acc = await paginate_and_harvest(page, db)

                # Финальный upsert уникальных
                final_list = list(acc.values())
                log.info("Final unique reviews to upsert: %d", len(final_list))
                inserted, skipped = await upsert_reviews(db, SCRAPE_URL, final_list)
                log.info("Upsert done: inserted=%d, skipped=%d", inserted, skipped)
                return inserted, skipped

            except Exception as e:
                log.exception("Scrape failed: %s", e)
                await save_artifacts(page, "failure")
                raise
            finally:
                await context.close()

async def main():
    try:
        ins, skip = await run_scrape_once()
        log.info("DONE: Inserted=%s, Skipped/Dups=%s", ins, skip)
        log.info("DB Path: %s", os.path.abspath(DB_PATH))
    except Exception as e:
        log.exception("FATAL: %s", e)
        raise

if __name__ == "__main__":
    # Для немедленного вывода логов: $env:PYTHONUNBUFFERED="1"; python -u .\yandex_reviews_sqlite.py
    asyncio.run(main())
