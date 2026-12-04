"""Новости: RSS деловых СМИ и Google News по каждой компании, поиск упоминаний, отсев повторов."""
from __future__ import annotations

import calendar
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import feedparser
import httpx

from .config import MSK

UA = {"User-Agent": "Mozilla/5.0 (portfolio-advisor-bot/1.0)"}


def load_feeds(path: Path | None) -> dict:
    if path and path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    from .defaults import FEEDS

    return FEEDS


def feed_urls(feeds: dict, aliases: dict) -> list[dict]:
    """Список лент: общие деловые + поиск Google News по каждой компании."""
    out = [{"name": f["name"], "url": f["url"], "hint": None} for f in feeds.get("general", [])]
    if feeds.get("google_news", True):
        tmpl = feeds.get("google_news_template")
        for key, a in aliases.items():
            q = a.get("query")
            if q:
                out.append({"name": f"Google News: {q}", "url": tmpl.format(query=quote(q)), "hint": key})
    return out


_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


def clean(text: str) -> str:
    return _SPACE.sub(" ", html.unescape(_TAG.sub(" ", text or ""))).strip()


def normalize_entries(raw: bytes | str, source: str) -> list[dict]:
    parsed = feedparser.parse(raw)
    items = []
    for e in parsed.entries:
        title = clean(e.get("title", ""))
        if not title:
            continue
        src = source
        # у Google News заголовок вида «Новость - Источник»
        if source.startswith("Google News") and " - " in title:
            title, src_name = title.rsplit(" - ", 1)
            src = src_name.strip() or source
        link = e.get("link", "")
        tm = e.get("published_parsed") or e.get("updated_parsed")
        published = (
            datetime.fromtimestamp(calendar.timegm(tm), tz=timezone.utc).astimezone(MSK) if tm else datetime.now(MSK)
        )
        items.append(
            {
                "id": hashlib.sha1((e.get("id") or link or title).encode("utf-8")).hexdigest(),
                "title": title,
                "summary": clean(e.get("summary", ""))[:600],
                "link": link,
                "source": src,
                "published": published,
            }
        )
    return items


async def fetch_feed(client: httpx.AsyncClient, url: str) -> bytes:
    r = await client.get(url, headers=UA, timeout=20, follow_redirects=True)
    r.raise_for_status()
    return r.content


# --------------------------------------------------------------- поиск упоминаний
def _pattern(alias: str) -> str:
    return r"(?<!\w)" + re.escape(alias) + r"\w{0,3}(?!\w)"


class Matcher:
    """Находит, о каких компаниях новость. Окончания слов допускаются (до 3 букв)."""

    def __init__(self, aliases: dict):
        self.rules = []
        for key, a in aliases.items():
            ci = [_pattern(x) for x in a.get("aliases", [])]
            cs = [_pattern(x) for x in a.get("aliases_cs", [])]
            self.rules.append(
                (
                    key,
                    re.compile("|".join(ci), re.IGNORECASE) if ci else None,
                    re.compile("|".join(cs)) if cs else None,
                )
            )

    def match(self, text: str) -> list[str]:
        found = []
        for key, ci, cs in self.rules:
            if (ci and ci.search(text)) or (cs and cs.search(text)):
                found.append(key)
        return found


def dedup_key(ticker: str, title: str) -> str:
    norm = re.sub(r"[^\w]+", "", title.casefold().replace("ё", "е"))
    return f"{ticker}:{norm}"


_RATE = re.compile(r"ключев\w* ставк|ставк\w* (?:цб|банка россии)|набиуллин", re.I)
_DECISION = re.compile(
    r"(?:цб(?: рф)?|банк россии|регулятор)\s+(?:вновь\s+)?"
    r"(?:повысил|снизил|сохранил|оставил|пересмотрел|изменил|обновил|опубликовал прогноз)\b", re.I
)
_NOISE = re.compile(
    r"конкурс\w* (?:годовых |корпоративных )?отчетов|обзор графика|технический анализ акций|"
    r"как сделать путь атакующего|лучший годовой отчет", re.I
)
_MATERIAL = re.compile(
    r"(?:объявил|утвердил|рекомендовал|раскрыл|опубликовал|отменил|заключил|пересмотрел)\w*"
    r".{0,65}(?:дивиденд|сделк|контракт|результат|отчетность|прогноз)|"
    r"чистая прибыль|выручка (?:выросла|снизилась)|дефолт|делистинг|остановк\w* сервис", re.I
)


def prefilter(ticker: str, title: str, summary: str) -> int | None:
    """Отсечь очевидный шум до расходования лимита. None передаёт решение модели."""
    title = title.casefold().replace("ё", "е")
    text = f"{title} {summary.casefold()}".replace("ё", "е")
    if ticker == "GAZP":
        # Газпромбанк и Газпром нефть часто совпадают с названием материнской компании.
        remaining = re.sub(r"газпром\s*(?:банк\w*|нефт\w*)", "", text)
        if remaining != text and not re.search(r"\b(?:газпром\w*|gazp|сил[аы] сибири|миллер)\b", remaining):
            return 0
    if _MATERIAL.search(text) or _DECISION.search(text):
        return None
    if ticker == "YDEX" and "восстанов" in title and re.search(r"сервис|цод|сбо[яюйе]|атак", text):
        if not re.search(r"ущерб|убытк|нов\w* атак|повторн\w* атак|вновь|приостанов|остановк\w* сервис", text):
            return 1
    if _NOISE.search(title):
        return 0
    if ticker == "MACRO" and _RATE.search(text):
        if "?" in title or re.search(r"аналитик\w*|объяснил\w*|близится день|что ждет|допустил\w*|когда цб|сценарий снижения", title):
            return 1
    return None


def rate_comment(row) -> bool:
    return (row["ticker"] == "MACRO" and row["level"] == 1
            and bool(_RATE.search(row["title"])) and not _DECISION.search(row["title"]))


def same_event(first, second) -> bool:
    """Сравниваем факты внутри одного тикера. Числа и направление изменения существенны."""
    if first["ticker"] != second["ticker"]:
        return False
    left, right = first["title"].casefold(), second["title"].casefold()
    if left == right:
        return True
    numbers = r"\d+(?:[.,]\d+)?%?"
    if re.findall(numbers, left) != re.findall(numbers, right):
        return False
    if first["evidence"] and second["evidence"]:
        if re.findall(numbers, first["evidence"]) != re.findall(numbers, second["evidence"]):
            return False
    changes = r"\b(?:не|отказ\w*|сниз\w*|сократ\w*|повыс\w*|увелич\w*|отмен\w*|одобр\w*|утверд\w*|рекоменд\w*|опроверг\w*)\b"
    if set(re.findall(changes, left)) != set(re.findall(changes, right)):
        return False
    if len(first["evidence"].split()) >= 5 and first["evidence"].casefold() == second["evidence"].casefold():
        return True
    a, b = set(re.findall(r"\w+", left)), set(re.findall(r"\w+", right))
    return len(a & b) >= 4 and len(a & b) >= 0.84 * len(a | b)


def group_digest(rows) -> list[tuple[dict, int]]:
    # Важные сообщения идут первыми. Обзоры ставки занимают одну строку сводки.
    groups = []
    for raw in rows:
        row = dict(raw)
        if (row["reason"] or "").startswith("оценка по ключевым словам"):
            row["level"] = 1
        if prefilter(row["ticker"], row["title"], "") == 0 and not row["evidence"]:
            continue
        for group in groups:
            lead = group[0]
            if (rate_comment(lead) and rate_comment(row)) or same_event(lead, row):
                group[1] += 1
                if row["level"] > lead["level"]:
                    group[0] = row
                break
        else:
            groups.append([row, 1])
    groups.sort(key=lambda pair: (pair[0]["level"], pair[0]["published"]), reverse=True)
    return [(row, count) for row, count in groups]


# Ключевые слова задают очерёдность проверки, но не формируют срочный сигнал.
LEVEL3 = ["дефолт", "банкрот", "национализ", "арест актив", "отказ от дивиденд", "не будет выплачивать дивиденд",
          "приостанов", "делистинг", "уголовн", "атак", "авари", "пожар", "санкции против"]
LEVEL2 = ["дивиденд", "отчет", "отчёт", "мсфо", "рсбу", "прибыл", "выручк", "ebitda", "oibda", "гайденс", "прогноз",
          "допэмисс", "spo", "размещени", "выкуп", "байбек", "налог", "ндпи", "санкци", "сделк", "приобрет",
          "продаж", "ключев", "ставк", "контракт", "оферт", "мирн", "перемири", "сила байкала", "северный поток"]


def heuristic_level(text: str) -> int:
    t = text.lower()
    if any(w in t for w in LEVEL3):
        return 3
    if any(w in t for w in LEVEL2):
        return 2
    return 1
