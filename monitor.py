"""River Tickets Monitor — standard-library-only, public news, no login."""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.json"
SITE = "https://www.riverplate.com"
NEWS = SITE + "/noticias"
SITEMAP = SITE + "/sitemap.xml"
RIVER_ID = "https://www.riverid.com.ar/"
BA = ZoneInfo("America/Argentina/Buenos_Aires")
USER_AGENT = "RiverTicketsMonitor/1.0 (public club news monitor)"
MONTHS = {m: i for i, m in enumerate(
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(), 1)}
MAX_SCAN = 8


class MonitorError(Exception):
    pass


def normalized(s):
    return " ".join(s.split())


def folded(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower())
                   if not unicodedata.combining(c))


def ticket_url(url):
    p = urlsplit(url)
    return (p.scheme == "https" and p.netloc == "www.riverplate.com"
            and bool(re.fullmatch(r"/noticias/entradas/[a-zA-Z0-9_-]+/?", p.path)))


def canonical(url):
    p = urlsplit(urljoin(SITE, url))
    return SITE + p.path.rstrip("/") if p.netloc == "www.riverplate.com" else ""


def fetch(url, max_bytes=6_000_000):
    try:
        req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urlopen(req, timeout=15) as response:
            if urlsplit(response.geturl()).netloc != "www.riverplate.com":
                raise MonitorError("Неожиданное перенаправление источника")
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise MonitorError("Источник слишком большой")
            return data.decode("utf-8", errors="replace")
    except (OSError, ValueError) as exc:
        status = getattr(exc, "code", None)
        raise MonitorError(f"Источник недоступен ({status or type(exc).__name__})") from None


class NewsLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls = []
        self.news_count = 0

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        url = canonical(dict(attrs).get("href", ""))
        if re.fullmatch(r"/noticias/[^/]+/[^/]+", urlsplit(url).path):
            self.news_count += 1
        if ticket_url(url) and url not in self.urls:
            self.urls.append(url)


class ArticleParser(HTMLParser):
    """Extract only article main; exclude site nav and related stories."""
    BLOCKS = {"p", "div", "br", "hr", "li", "h1", "h2", "h3", "h4", "section", "ul", "ol"}
    IGNORED = {"script", "style", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.main = False
        self.h1 = False
        self.skip = 0
        self.title = []
        self.buffer = []
        self.lines = []

    def flush(self):
        line = normalized("".join(self.buffer))
        if line:
            self.lines.append(line)
        self.buffer.clear()

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.main = True
        if not self.main:
            return
        if tag in self.IGNORED:
            self.skip += 1
        if self.skip:
            return
        if tag in self.BLOCKS:
            self.flush()
        if tag == "h1":
            self.h1 = True

    def handle_endtag(self, tag):
        if not self.main:
            return
        if tag in self.IGNORED:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in self.BLOCKS:
            self.flush()
        if tag == "h1":
            self.h1 = False
        if tag == "main":
            self.flush()
            self.main = False

    def handle_data(self, data):
        if self.main and not self.skip:
            self.buffer.append(data)
            if self.h1:
                self.title.append(data)


def parse_news(raw):
    p = NewsLinks()
    p.feed(raw)
    if not p.news_count:
        raise MonitorError("В ленте не найдены новости: возможно, изменилась верстка")
    return p.urls


def parse_sitemap(raw, today):
    root = ElementTree.fromstring(raw)
    recent = []
    for entry in root.findall("{*}url"):
        url = canonical(entry.findtext("{*}loc") or "")
        modified = entry.findtext("{*}lastmod") or ""
        if not ticket_url(url):
            continue
        try:
            changed = date.fromisoformat(modified[:10])
        except ValueError:
            continue
        if today - timedelta(days=30) <= changed <= today + timedelta(days=1):
            recent.append((changed, url))
    if not root.findall("{*}url"):
        raise MonitorError("Неожиданный формат карты сайта")
    recent.sort(key=lambda row: row[0], reverse=True)
    return {url: changed for changed, url in recent[:MAX_SCAN]}


def parse_article(raw):
    p = ArticleParser()
    p.feed(raw)
    title = normalized("".join(p.title))
    lines = [x for x in p.lines if x != title]
    if not title or len(" ".join(lines)) < 60:
        raise MonitorError("Не удалось извлечь текст новости")
    # Dates in the visible header before the article (not in scripts).
    published = None
    prefix = raw.split("<main", 1)[0]
    for d, m, y in reversed(re.findall(r">\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*<", prefix)):
        try:
            published = date(int(y), int(m), int(d))
            break
        except ValueError:
            pass
    return {"title": title, "lines": lines, "published": published}


def relevant(article):
    t = folded(article["title"])
    return any(x in t for x in ("venta", "preventa", "entradas", "localidades", "remanente",
                                "tu lugar en el monumental", "abono"))


def category_heading(line):
    x = folded(line).strip(" :.-")
    if len(x) > 100 or len(x.split()) > 14:
        return None
    if re.fullmatch(r"socios? sin (?:tu lugar en el monumental|tlm|tum)(?:\s*\([^)]*\))?", x):
        return "socios_sin_tlm"
    if re.fullmatch(r"socios? con (?:tu lugar en el monumental|tlm|tum)(?:\s*\([^)]*\))?", x):
        return "socios_con_tlm"
    if re.fullmatch(r"(?:socios? comunitarios?(?:\s*\(somos river\))?|somos river)", x):
        return "somos_river"
    if re.fullmatch(r"(?:no socios|hinchas|publico general)", x):
        return "general"
    if re.fullmatch(r"socios?(?: y socias)?", x):
        return "socios"
    if re.fullmatch(r"vitalicios(?: y vitalicias)?", x):
        return "vitalicios"
    return None


DATE_TIME = re.compile(
    r"(?P<day>\d{1,2})\s+de\s+(?P<month>" + "|".join(MONTHS) +
    r")(?:\s+de(?:l)?\s+(?P<year>20\d{2}))?\s*,?\s+a\s+las\s+(?P<hour>\d{1,2})"
    r"(?:[:.](?P<minute>\d{2}))?\b", re.I)
START_WORDS = re.compile(r"(?:a partir del?|desde el?|comenzar[aá]|iniciar[aá]|se pondr[aá] a la venta|se habilitar[aá]|venta se abrir[aá])", re.I)


def parse_openings(article, public=False):
    """Conservative extraction: only explicit dates and times inside category blocks.
    Never assumes a public/general sale or stock availability.
    """
    published = article["published"] or article.get("reference")
    if not published:
        return []
    category = None
    openings = {}
    for line in article["lines"]:
        heading = category_heading(line)
        if heading:
            category = heading
            continue
        # Scope ends at the next standalone short title or the parking/access block.
        x = folded(line)
        if x in ("importante", "acceso al estadio", "estacionamientos", "lugar garantizado",
                 "plateas numeradas - sector asegurado"):
            category = None
        audience = category
        if public and not audience:
            # A general announcement of a sale stage is NOT proof that everyone can buy.
            if re.search(r"\b(?:preventa|venta)\s+(?:comenzara|iniciara|se habilitara|se abrira)\b", x):
                audience = "etapa"
        if not audience or (not public and audience not in ("socios_sin_tlm", "socios")):
            continue
        for match in DATE_TIME.finditer(x):
            before = x[max(0, match.start()-100):match.start()]
            # A closing time alone is not a sale opening.
            if re.search(r"hasta(?: el| las| la)?\s*(?:\w+\s+)?$", before):
                continue
            if not START_WORDS.search(before):
                continue
            year = int(match["year"] or published.year)
            month = MONTHS[match["month"].lower()]
            try:
                when = datetime(year, month, int(match["day"]), int(match["hour"]),
                                int(match["minute"] or 0), tzinfo=BA)
                if not match["year"] and when.date() < published - timedelta(days=180):
                    when = when.replace(year=year+1)
            except ValueError:
                continue
            if published - timedelta(days=2) <= when.date() <= published + timedelta(days=120):
                openings[(audience, when.isoformat())] = {"category": audience, "at": when.isoformat()}
                # Only first clearly stated opening in a paragraph.
                break
    return list(openings.values())


def digest(article):
    raw = "\n".join([article["title"], *article["lines"]])
    return hashlib.sha256(raw.encode()).hexdigest()


def article_message(url, article, kind):
    title = article["title"]
    rows = article["lines"]
    chosen = []
    # Keep the most useful relevant category and wording near the top.
    for idx, row in enumerate(rows):
        if category_heading(row) == "socios_sin_tlm" and idx+1 < len(rows):
            chosen.append(row + ": " + rows[idx+1])
    for row in rows:
        if any(x in folded(row) for x in ("preventa comenz", "nuevas etapas", "socios sin tlm", "remanente")):
            if row not in chosen and not any(row in c for c in chosen):
                chosen.append(row)
    chosen = chosen[:3]
    if not chosen and rows:
        chosen = [rows[0]]
    chosen = [c[:500] + ("…" if len(c) > 500 else "") for c in chosen]
    # Text is explicitly marked as excerpts, not an inference of availability.
    text = f"{kind}\n\n⚽ {title}\n"
    if article["published"]:
        text += f"Публикация: {article['published']:%d.%m.%Y}\n"
    for event in parse_openings(article):
        dt = datetime.fromisoformat(event["at"])
        label = "Socios без TLM" if event["category"] == "socios_sin_tlm" else "Socios (условия в статье)"
        text += f"📅 Объявленный старт — {label}: {dt:%d.%m.%Y %H:%M} (ART)\n"
    if chosen:
        text += "\nИз официального объявления (ES):\n" + "\n\n".join(chosen)
    text = text[:3100]
    return (text + "\n\nПроверь свою категорию и наличие мест:\n" + url +
            "\nRiver ID: " + RIVER_ID)


# Public channel messages contain only factual information from the club's
# announcement, never the owner's chat ID, private alerts, or diagnostics.
PUBLIC_CATEGORIES = {
    "socios_sin_tlm": "Socios sin TLM",
    "socios_con_tlm": "Socios con TLM",
    "socios": "Socios",
    "somos_river": "Somos River",
    "general": "No socios (según disponibilidad y condiciones)",
    "vitalicios": "Vitalicios",
    "etapa": "Etapa anunciada (consultá quiénes están habilitados)",
}


def public_message(url, article, kind):
    lines = [kind, "", "⚪🔴 " + article["title"]]
    if article["published"]:
        lines.append(f"📅 Publicado: {article['published']:%d/%m/%Y}")
    events = parse_openings(article, public=True)
    if events:
        lines += ["", "🕒 Horarios de inicio anunciados (hora argentina):"]
        for event in events[:10]:
            dt = datetime.fromisoformat(event["at"])
            lines.append(f"• {PUBLIC_CATEGORIES[event['category']]}: {dt:%d/%m/%Y a las %H:%M}")
    else:
        lines += ["", "Consultá las fechas, categorías habilitadas y condiciones en el comunicado del Club."]
    if any("nuevas etapas" in folded(x) for x in article["lines"]):
        lines.append("El Club informa que habrá nuevas etapas de venta; consultá el comunicado.")
    lines += ["", "La disponibilidad y los requisitos deben verificarse en River ID.",
              "", "🔗 Comunicado oficial:", url, "🎟️ River ID: " + RIVER_ID,
              "", "Entradas | Ruso Millonario · Canal independiente"]
    return "\n".join(lines)


def send_channel(text, dry=False):
    channel = os.environ.get("TELEGRAM_CHANNEL", "").strip()
    if not re.fullmatch(r"(?:@[A-Za-z0-9_]{5,32}|-100\d+)", channel):
        raise MonitorError("TELEGRAM_CHANNEL: укажи @username публичного канала или его числовой ID")
    if dry:
        print("\n--- CHANNEL DRY RUN ---\n" + text)
        return
    api("sendMessage", {"chat_id": channel, "text": text[:4096],
                        "link_preview_options": {"is_disabled": True}})


def monitor_channel(state, loaded, now, dry):
    """A separate delivery history means channel failures never reset private alerts."""
    if not os.environ.get("TELEGRAM_CHANNEL", "").strip() or not loaded:
        return
    ch = state.setdefault("channel", {"initialized": False, "articles": {}})
    first = not ch["initialized"]
    history = ch["articles"]
    errors = []
    # First public run posts only the most recent announcement. No backfill spam.
    for index, (url, article) in enumerate(loaded):
        old = history.get(url)
        sig = digest(article)
        if (not old and (not first or index == 0)) or (old and old["hash"] != sig):
            kind = ("🔔 Última novedad sobre entradas" if first else
                    "🔄 Actualización de entradas" if old else "🚨 Nueva información de entradas")
            try:
                send_channel(public_message(url, article, kind), dry)
            except MonitorError as exc:
                errors.append(str(exc))
                if first:
                    # Do not silently seed the history if the first delivery failed.
                    break
                continue
        history[url] = {"hash": sig, "published": str(article["reference"]),
                        "events": parse_openings(article, public=True),
                        "sent": old.get("sent", []) if old else []}
        save(state, dry)
    if not errors:
        ch["initialized"] = True
    # Use only currently fetched announcements. Do not claim seats are available.
    for url, article in loaded:
        item = history.get(url)
        if not item or item["hash"] != digest(article):
            continue
        for event in item["events"]:
            due = due_reminder(event, now, item["sent"])
            if not due:
                continue
            key, _ = due
            stage = key.rsplit("|", 1)[-1]
            label = {
                "24h": "📅 Falta menos de un día para el horario anunciado.",
                "1h": "⏰ Falta menos de una hora para el horario anunciado.",
                "10m": "⏰ Faltan 10 minutos o menos para el horario anunciado.",
                "open": "🔴 Llegó el horario anunciado. Disponibilidad no confirmada.",
            }[stage]
            dt = datetime.fromisoformat(event["at"])
            try:
                send_channel(f"{label}\n\n⚪🔴 {article['title']}\n"
                             f"👥 {PUBLIC_CATEGORIES[event['category']]}\n"
                             f"🕒 {dt:%d/%m/%Y a las %H:%M} (ART)\n\n"
                             f"Revisá requisitos y disponibilidad.\n{url}\nRiver ID: {RIVER_ID}"
                             "\n\nEntradas | Ruso Millonario · Canal independiente", dry)
            except MonitorError as exc:
                errors.append(str(exc))
                continue
            item["sent"].append(key)
            save(state, dry)
    cutoff = now.date() - timedelta(days=90)
    ch["articles"] = {url: item for url, item in history.items()
                      if date.fromisoformat(item["published"]) >= cutoff}
    save(state, dry)
    if errors:
        # The private notification path already ran, and its progress is saved.
        raise MonitorError("Канал Telegram: " + "; ".join(dict.fromkeys(errors)))
    print("Публичный канал: проверка публикаций завершена.")


def api(method, payload=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise MonitorError("Добавь корректный TELEGRAM_BOT_TOKEN в GitHub Secrets")
    try:
        req = Request(f"https://api.telegram.org/bot{token}/{method}",
                      data=json.dumps(payload or {}).encode(),
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=15) as response:
            body = json.load(response)
        if not body.get("ok"):
            raise MonitorError("Telegram отклонил запрос")
        return body["result"]
    except (OSError, ValueError, KeyError) as exc:
        # Never leak URL/token in tracebacks or GitHub logs.
        raise MonitorError(f"Ошибка Telegram API ({getattr(exc, 'code', None) or type(exc).__name__})") from None


def send(text, dry=False, chat_id=None):
    if dry:
        print("\n--- DRY RUN ---\n" + text)
        return
    chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not re.fullmatch(r"-?\d+", str(chat_id)):
        raise MonitorError("Добавь TELEGRAM_CHAT_ID в GitHub Secrets")
    api("sendMessage", {"chat_id": chat_id, "text": text[:4096],
                        "link_preview_options": {"is_disabled": True}})


def connect():
    updates = api("getUpdates", {"limit": 100, "timeout": 0, "allowed_updates": ["message"]})
    ids = {u["message"]["chat"]["id"] for u in updates if
           u.get("message", {}).get("chat", {}).get("type") == "private" and
           u.get("message", {}).get("text", "").split("@")[0].strip() == "/start"}
    if len(ids) != 1:
        raise MonitorError("Нужен ровно один новый личный чат с /start. Открой бота и отправь /start.")
    chat = ids.pop()
    send(f"✅ River Tickets Bot подключён!\nТвой TELEGRAM_CHAT_ID: {chat}\n"
         "Добавь это число в GitHub Secrets (не в код).", chat_id=chat)
    print("Код чата отправлен в Telegram (не выводится в логах).")


def blank():
    return {"version": 1, "initialized": False, "articles": {}, "errors": 0, "health_alerted": False}


def read_state():
    if not STATE.exists():
        return blank()
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state.get("version") != 1 or not isinstance(state.get("articles"), dict):
        raise MonitorError("Некорректный state.json; не сбрасываем историю автоматически")
    return state


def save(state, dry):
    if dry:
        return
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(STATE)


def due_reminder(event, now, sent):
    """Deliver the closest unsent reminder during its actual window."""
    when = datetime.fromisoformat(event["at"])
    mins = (when - now).total_seconds()/60
    if -90 <= mins <= 0:
        stage, label = "open", "🔴 Наступило объявленное время продажи. Наличие не подтверждено."
    elif 0 < mins <= 10:
        stage, label = "10m", "⏰ До объявленного старта осталось не более 10 минут."
    elif 10 < mins <= 60:
        stage, label = "1h", "⏰ До объявленного старта осталось не более часа."
    elif 60 < mins <= 1440:
        stage, label = "24h", "📅 До объявленного старта осталось менее суток."
    else:
        return None
    key = event["category"] + "|" + event["at"] + "|" + stage
    return (key, label) if key not in sent else None


def monitor(dry=False, sitemap=False):
    now = datetime.now(BA)
    state = read_state()
    errors = []
    urls = []
    dates = {}
    try:
        urls = parse_news(fetch(NEWS))
        print(f"Лента: {len(urls)} ссылок категории Entradas")
    except Exception as exc:
        errors.append(f"Лента: {type(exc).__name__}")
    new_channel = bool(os.environ.get("TELEGRAM_CHANNEL", "").strip()) and not state.get("channel", {}).get("initialized")
    if sitemap or not state["initialized"] or new_channel or errors:
        try:
            dates = parse_sitemap(fetch(SITEMAP), now.date())
            extras = list(dates)
            urls = list(dict.fromkeys(urls + extras))
            print(f"Проверена карта сайта: {len(extras)} недавних ссылок")
        except Exception as exc:
            errors.append(f"Карта сайта: {type(exc).__name__}")
    # Keep impending sales under observation even if their news scrolls off the front page.
    pending = []
    histories = [state["articles"]]
    if os.environ.get("TELEGRAM_CHANNEL", "").strip():
        histories.append(state.get("channel", {}).get("articles", {}))
    for history in histories:
        for url, item in history.items():
            if any(now - timedelta(minutes=90) <= datetime.fromisoformat(e["at"]) <= now + timedelta(days=2)
                   for e in item.get("events", [])):
                pending.append(url)
    urls = list(dict.fromkeys(urls[:4] + pending + urls[4:])) if pending else urls
    first = not state["initialized"]
    loaded = []
    for url in urls[:MAX_SCAN]:
        try:
            time.sleep(0.5)
            article = parse_article(fetch(url))
            old = state["articles"].get(url, {})
            # The sitemap date is a modification date, not necessarily publication.
            # If no date exists, use the first-observed day only as a year reference.
            article["reference"] = (article["published"] or dates.get(url) or
                                     (date.fromisoformat(old["published"]) if old.get("published") else now.date()))
            if relevant(article) and article["reference"] >= now.date() - timedelta(days=90):
                loaded.append((url, article))
        except Exception as exc:
            errors.append(f"Статья: {type(exc).__name__}")
    loaded.sort(key=lambda x: x[1]["reference"], reverse=True)
    if not loaded and not state["initialized"]:
        errors.append("Первый запуск: не найдены подходящие новости")
    # Delivery histories are independent. A channel failure must not prevent
    # private notifications, and a private failure must not block channel posting.
    channel_error = None
    try:
        monitor_channel(state, loaded, now, dry)
    except MonitorError as exc:
        channel_error = exc
    # Initial run sends only the newest article, never a flood of old articles.
    for index, (url, article) in enumerate(loaded):
        old = state["articles"].get(url)
        sig = digest(article)
        if (not old and (not first or index == 0)) or (old and old["hash"] != sig):
            kind = ("✅ Мониторинг запущен — последняя найденная новость" if first else
                    "🔄 Изменение ранее опубликованного объявления" if old else
                    "🚨 Новое официальное объявление о билетах")
            send(article_message(url, article, kind), dry)
        state["articles"][url] = {"hash": sig, "title": article["title"],
                                   "events": parse_openings(article),
                                   "sent": old.get("sent", []) if old else [],
                                   "published": str(article["reference"])}
        save(state, dry)
    if loaded:
        state["initialized"] = True
    # Reminders are stored between schedules. Only remind about freshly fetched
    # articles, to avoid stale/cancelled schedules if the source is inaccessible.
    for url, article in loaded:
        item = state["articles"][url]
        for event in item["events"]:
            due = due_reminder(event, now, item["sent"])
            if due:
                key, label = due
                when = datetime.fromisoformat(event["at"])
                audience = "Socios без TLM" if event["category"] == "socios_sin_tlm" else "Socios"
                send(f"{label}\n⚽ {item['title']}\n👥 {audience}\n"
                     f"🕒 {when:%d.%m.%Y %H:%M} (ART)\n{url}\n{RIVER_ID}", dry)
                item["sent"].append(key)
                save(state, dry)
    if errors:
        state["errors"] += 1
        print("Проблемы источников: " + "; ".join(errors))
        if state["errors"] >= 3 and not state["health_alerted"]:
            send("⚠️ River Tickets Monitor: несколько проверок завершились с ошибками. "
                 "Открой GitHub Actions. Не считаем отсутствие данных отсутствием продаж.", dry)
            state["health_alerted"] = True
    else:
        if state["health_alerted"]:
            send("✅ River Tickets Monitor: доступ к источникам восстановлен.", dry)
        state["errors"] = 0
        state["health_alerted"] = False
        state["last_success_day"] = str(now.date())
    # Retain 90 days of public fingerprints, nothing from the Telegram chat.
    cutoff = now.date() - timedelta(days=90)
    state["articles"] = {url: item for url, item in state["articles"].items()
                         if date.fromisoformat(item["published"]) >= cutoff}
    save(state, dry)
    if channel_error:
        raise channel_error
    if errors:
        raise MonitorError("Проверка завершилась с ошибками; см. лог")
    print(f"Проверка завершена: {len(loaded)} объявлений.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Публичные источники, без отправки и записи")
    parser.add_argument("--sitemap", action="store_true", help="Дополнительная проверка карты сайта")
    parser.add_argument("--connect", action="store_true", help="Получить chat ID в личном Telegram")
    parser.add_argument("--test", action="store_true", help="Тестовая отправка")
    args = parser.parse_args()
    try:
        if args.connect:
            connect()
        elif args.test:
            send("✅ River Tickets Bot: тестовое сообщение. Telegram работает.", args.dry_run)
        else:
            monitor(args.dry_run, args.sitemap)
    except (MonitorError, OSError, ValueError, KeyError) as exc:
        print(f"Ошибка: {exc if isinstance(exc, MonitorError) else type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
