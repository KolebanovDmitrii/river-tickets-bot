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


# Public summaries use a more detailed, deliberately conservative analysis.
# Keep the exact eligibility wording rather than guessing who may buy.
AUDIENCE_PATTERNS = [
    ("socios_sin_tlm", r"\bsocios?\s+sin\s+(?:tu lugar en el monumental|tlm|tum)\b"),
    ("socios_con_tlm", r"\bsocios?\s+con\s+(?:tu lugar en el monumental|tlm|tum)\b"),
    ("somos_river", r"\b(?:somos river|socios? comunitarios?)\b"),
    ("general", r"\b(?:no socios|publico general|publico en general|no asociados)\b"),
    ("vitalicios", r"\bvitalici[oa]s?\b"),
]
AUDIENCE_HEAD = re.compile(
    r"^(?:(?:para|los|las|aquellos|aquellas|todos los|todos las|solamente|solo|"
    r"exclusiv[oa] para|exclusivamente para|destinad[oa]s? a)\s+)*"
    r"(?:socios?\b|socias?\b|somos river\b|no socios\b|publico\b|vitalici[oa]s?\b)"
)
AUDIENCE_CUE = re.compile(
    r"\b(?:destinad[oa]s? a|habilitad[oa]s? (?:a|para)|exclusiv[oa] para|"
    r"podran (?:comprar|adquirir|reservar|canjear)|podran acceder|"
    r"tendran acceso|podran realizar (?:la compra|el canje)|"
    r"quienes podran (?:comprar|adquirir))\b"
)
SALE_DATE = re.compile(
    r"(?<!\d)(?P<day>\d{1,2})(?:\s+de\s+(?P<month>" +
    "|".join(MONTHS) + r")(?:\s+de(?:l)?\s+(?P<year>20\d{2}))?"
    r"|[/-](?P<num_month>\d{1,2})(?:[/-](?P<num_year>20\d{2}|\d{2}))?)"
    r"\s*,?\s*(?:a partir de las|desde las|a las|de las|a partir de|desde|a)?"
    r"\s*(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2}))?"
    r"\s*(?:h(?:s|oras)?\b\.?)?(?![\d/:]|\.\d)"
)
# Require time evidence, not just a bare date followed by a number.
TIME_EVIDENCE = re.compile(r"(?:a las|desde las|de las|a partir de|\d[:.]\d{2}|\d\s*h(?:s|oras)?\b)")
OPEN_CUE = re.compile(
    r"\b(?:a partir de(?:l)?|desde(?: el| las)?|comenzara[n]?|comienza[n]?|"
    r"iniciara[n]?|inicia[n]?|se habilitara[n]?|se habilita[n]?|"
    r"se pondr[ae]n? a la venta|se abrira[n]?|se abre[n]?|"
    r"abrira[n]?|podran (?:comprar|adquirir|reservar|canjear|acceder)|"
    r"(?:venta|preventa|canje|reserva|adquisicion)\s*(?:[:–-]|el\b|sera\b)|"
    r"inicio(?: de (?:la )?(?:venta|preventa|canje|reserva))?\s*[:–-])\b|"
    r"\b(?:inicio|comienzo|venta|preventa|canje|reserva|remanentes)\s*:"
)
CLOSE_CUE = re.compile(
    r"\b(?:hasta|finaliza(?:ra)?[n]?|termina(?:ra)?[n]?|"
    r"conclu(?:ye|ira)[n]?|cierra[n]?|cerrara[n]?|"
    r"vencimiento|cierre|fecha limite|ultimo dia)\b"
)
NEGATED_OPEN = re.compile(r"\b(?:no (?:podran|pueden|estaran habilitad[oa]s?|"
                          r"se habilitara[n]?|se abrira[n]?|habra|comenzara[n]?)|"
                          r"no estara disponible|sin posibilidad de comprar)\b")
REVERSED_TIME = re.compile(
    r"(?P<cue>a partir de las|desde las|a las)\s+(?P<time>\d{1,2}(?:[:.]\d{2})?)"
    r"(?:\s*h(?:s|oras)?\.?)?\s+(?:del|el)\s+"
    r"(?P<date>(?:(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)\s+)?"
    r"\d{1,2}(?:\s+de\s+(?:" + "|".join(MONTHS) +
    r")(?:\s+de(?:l)?\s+20\d{2})?|[/-]\d{1,2}(?:[/-](?:20\d{2}|\d{2}))?))"
)


def normalize_time_order(text):
    return REVERSED_TIME.sub(lambda m:
        ("desde " if m["cue"] != "a las" else "") + m["date"] + " a las " + m["time"], text)


OTHER_TIME = re.compile(r"\b(?:partido|encuentro|estadio|portones|estacionamiento)\s+(?:se (?:juega|jugara|disputara|abre|abrira)|abre|abrira|sera)\b")
CANCEL_CUE = re.compile(
    r"\b(?:se (?:suspende|suspendio|suspendera|cancela|cancelo|cancelara|"
    r"posterga|postergo|postergara|reprograma|reprogramo|reprogramara)\s+(?:la\s+|el\s+)?(?:venta|preventa|canje|reserva)|"
    r"(?:venta|preventa|canje|reserva)\s+(?:(?:queda|quedo|fue|sera|ha sido|esta)\s+)?"
    r"(?:suspendid[oa]|cancelad[oa]|postergad[oa]|reprogramad[oa]))\b"
)


def public_audience(line):
    """Identify the audience kind while retaining the source qualifications."""
    x = folded(line).strip(" :.-")
    if not (AUDIENCE_HEAD.search(x) or AUDIENCE_CUE.search(x)) or NEGATED_OPEN.search(x):
        return None
    # Descriptive sentences about future phases are not eligibility rules.
    if re.search(r"\b(?:nuevas|proximas|otras|siguientes) etapas\b", x):
        return None
    matches = [key for key, pat in AUDIENCE_PATTERNS if re.search(pat, x)]
    if len(matches) == 1:
        category = matches[0]
    elif len(matches) > 1:
        category = "etapa"
    elif re.search(r"\b(?:socios?|socias?)\b", x):
        category = "socios"
    else:
        return None
    return category, normalized(line)


def date_at(match, reference):
    try:
        explicit = match["year"] or match["num_year"]
        year = int(explicit or reference.year)
        if year < 100:
            year += 2000
        month = MONTHS[match["month"]] if match["month"] else int(match["num_month"])
        dt = datetime(year, month, int(match["day"]), int(match["hour"]),
                      int(match["minute"] or 0), tzinfo=BA)
        if not explicit and dt.date() < reference - timedelta(days=180):
            dt = dt.replace(year=year+1)
        if reference - timedelta(days=2) <= dt.date() <= reference + timedelta(days=120):
            return dt
    except (KeyError, ValueError):
        pass
    return None


def sale_action(title, line):
    x = folded(line)
    t = folded(title)
    for label, pattern in (("Canje", r"\bcanje\b"),
                           ("Venta de remanentes", r"\bremanentes?\b"),
                           ("Preventa", r"\bpreventa\b"),
                           ("Reserva", r"\breserva\b")):
        if re.search(pattern, x):
            return label
    for label, pattern in (("Canje", r"\bcanje\b"),
                           ("Venta de remanentes", r"\bremanentes?\b"),
                           ("Preventa", r"\bpreventa\b"),
                           ("Reserva", r"\breserva\b")):
        if re.search(pattern, t):
            return label
    return "Venta"



# Articles can put the beneficiaries in a section after the date, rather
# than in the same paragraph. A guaranteed place is not the same as
# exclusive eligibility: keep this distinction in public messages.
GUARANTEE_HEADING = re.compile(r"^lugar(?:es)? garantizad[oa]s?\s*:?$")
GUARANTEE_LEAD = re.compile(r"\b(?:tendran|tienen|tendra|tiene)\s+(?:(?:su|un|el|la)\s+)?"
                            r"(?:lugar(?:es)?|ubicacion(?:es)?)\s+garantizad[oa]s?\b")
GUARANTEE_AUDIENCE = re.compile(
    r"^(?:(?:los|las|titulares de|titulares del|titulares de los|"
    r"titulares de las|propietarios de)\s+)*"
    r"(?:socios?\b|socias?\b|abonos?\b|abonados?\b|abonadas?\b|"
    r"somos river\b|no socios\b|vitalici[oa]s?\b|publico\b)"
)


def bullet_text(line):
    return normalized(re.sub(r"^\s*(?:[•●▪*–—-]|\d+[.)])\s*", "", line))


def guaranteed_blocks(rows):
    """Extract explicit guarantee lists and their boundaries."""
    blocks = []
    excluded = set()
    i = 0
    while i < len(rows):
        x = folded(bullet_text(rows[i])).strip()
        if not (GUARANTEE_HEADING.fullmatch(x) or GUARANTEE_LEAD.search(x)):
            i += 1
            continue
        start = i
        i += 1
        # The introductory sentence is often its own bullet inside the list.
        while i < len(rows) and GUARANTEE_LEAD.search(folded(bullet_text(rows[i]))):
            i += 1
        audiences = []
        while i < len(rows):
            line = bullet_text(rows[i])
            x = folded(line)
            if (not GUARANTEE_AUDIENCE.search(x) or NEGATED_OPEN.search(x)
                    or SALE_DATE.search(normalize_time_order(x))):
                break
            # Stop before an audience heading immediately followed by a new
            # explicitly dated opening, even when markup lost the boundary.
            following = normalize_time_order(folded(rows[i+1])) if i+1 < len(rows) else ""
            if public_audience(line) and OPEN_CUE.search(following) and SALE_DATE.search(following):
                break
            audiences.append(line)
            i += 1
        if audiences:
            blocks.append((start, audiences))
            excluded.update(range(start, i))
    return blocks, excluded

def stage_analysis(article):
    """Extract explicitly stated starts, closing times and eligibility.
    
    An ambiguous date or audience is never promoted to confirmed eligibility.
    Stages are re-derived from freshly fetched text, so removed dates do not
    continue generating reminders. Text without a supported format falls back
    to the source rather than inventing a date.
    """
    reference = article["published"] or article.get("reference")
    rows = article["lines"]
    cancelled = bool(CANCEL_CUE.search(folded(" ".join([article["title"], *rows]))))
    if not reference:
        return [], cancelled
    events = []
    prior = None
    guarantees, guarantee_rows = guaranteed_blocks(rows)
    for index, line in enumerate(rows):
        if index in guarantee_rows:
            prior = None
            continue
        x = normalize_time_order(folded(line))
        audience = public_audience(line)
        matches = [m for m in SALE_DATE.finditer(x) if TIME_EVIDENCE.search(m[0])]
        if not matches:
            # One explicitly identified audience immediately before a date.
            prior = audience
            # A standalone relevant eligibility sentence immediately after an
            # unlabelled start belongs to that stage, if no later stage begins
            # on the next line. Keep the full source sentence.
            if audience and events and events[-1]["_line"] == index-1 and not events[-1]["eligibility"]:
                next_line = folded(rows[index+1]) if index+1 < len(rows) else ""
                if not SALE_DATE.search(normalize_time_order(next_line)):
                    events[-1]["category"], events[-1]["eligibility"] = audience
                    prior = None
            continue
        cursor = 0
        recent_event = None
        for m in matches:
            context = x[cursor:m.start()]
            cursor = m.end()
            dt = date_at(m, reference)
            if dt is None:
                continue
            starts = list(OPEN_CUE.finditer(context))
            closes = list(CLOSE_CUE.finditer(context))
            is_close = bool(closes and (not starts or closes[-1].start() > starts[-1].start()))
            if is_close:
                target = recent_event
                if target is None and events and events[-1]["_line"] == index-1 and not audience:
                    target = events[-1]
                if target and dt > datetime.fromisoformat(target["at"]):
                    target["end"] = dt.isoformat()
                continue
            if OTHER_TIME.search(context) or NEGATED_OPEN.search(context):
                continue
            # A naked time in an article may be the match time. Require an
            # opening verb, or an explicit category heading with a date.
            if not starts:
                # A category followed by a colon and a date is a common
                # schedule-list format; a mere reference to a date is not.
                prefix = context.strip()
                if not (audience and ":" in prefix and
                        re.search(r":\s*(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo)?\s*$", prefix)):
                    continue
            a = audience or prior
            category, eligibility = a if a else ("etapa", "")
            recent_event = {"category": category, "at": dt.isoformat(), "end": None,
                            "eligibility": eligibility, "action": sale_action(article["title"], line),
                            "_line": index}
            events.append(recent_event)
        prior = None
    # Bind a guarantee section only to a uniquely identified nearby stage.
    # If several starts share the same paragraph, no guess is made.
    for index, audiences in guarantees:
        candidates = [event for event in events if 0 < index - event["_line"] <= 4]
        if candidates:
            latest_line = max(e["_line"] for e in candidates)
            nearest = [e for e in candidates if e["_line"] == latest_line]
            if len(nearest) == 1:
                event = nearest[0]
                event["guaranteed"] = list(dict.fromkeys(event.get("guaranteed", []) + audiences))
    # Date + category is the legacy reminder identity. Consolidate duplicate
    # mentions and retain their eligibility wording without broadening it.
    unique = {}
    for event in events:
        event.pop("_line", None)
        key = (event["category"], event["at"])
        if key not in unique:
            unique[key] = event
            continue
        old = unique[key]
        if event.get("guaranteed"):
            old["guaranteed"] = list(dict.fromkeys(old.get("guaranteed", []) + event["guaranteed"]))
        if event["eligibility"] and event["eligibility"] not in old["eligibility"]:
            old["eligibility"] = " / ".join(filter(None, [old["eligibility"], event["eligibility"]]))
        if old["end"] is None:
            old["end"] = event["end"]
        elif event["end"] and old["end"] != event["end"]:
            old["end"] = None
    return sorted(unique.values(), key=lambda e: e["at"]), cancelled


def event_audience(event):
    eligibility = event.get("eligibility", "")
    simple = category_heading(eligibility) if eligibility else None
    # Parentheses can contain important restrictions; don't strip them.
    qualified = "(" in eligibility and folded(eligibility).strip() != "socios comunitarios (somos river)"
    if eligibility and (not simple or qualified):
        return eligibility
    return PUBLIC_CATEGORIES.get(
        event["category"], "Etapa anunciada (consultá quiénes están habilitados)")


def format_time(iso):
    return datetime.fromisoformat(iso).astimezone(BA).strftime("%d/%m/%Y a las %H:%M")


def limited_source(text, limit=750):
    # Preserve the fact that this is an excerpt, not the entire set of rules.
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "… (ver comunicado)"



def audience_lines(event):
    lines = []
    guaranteed = event.get("guaranteed", [])
    if event.get("eligibility") or not guaranteed:
        lines.append("👥 " + limited_source(event_audience(event)))
    if guaranteed:
        lines.append("👥 Lugar garantizado durante esta etapa:")
        lines.extend("• " + limited_source(row, 350) for row in guaranteed[:6])
        if len(guaranteed) > 6:
            lines.append("Más condiciones en el comunicado oficial.")
    return lines

def public_message(url, article, kind, now=None):
    now = now or datetime.now(BA)
    lines = [kind, "", "⚪🔴 " + article["title"]]
    if article["published"]:
        lines.append(f"📅 Publicado: {article['published']:%d/%m/%Y}")
    events, cancelled = stage_analysis(article)
    if cancelled:
        lines += ["", "⚠️ El comunicado menciona una suspensión, cancelación o reprogramación. "
                  "Consultá el cambio oficial antes de comprar."]
    if events:
        lines += ["", "🕒 Etapas anunciadas (hora argentina):"]
        for i, event in enumerate(events[:6]):
            start = datetime.fromisoformat(event["at"])
            end = datetime.fromisoformat(event["end"]) if event["end"] else None
            if cancelled:
                status = "Horario publicado — requiere verificación"
            elif now < start:
                status = "Próxima etapa"
            elif end and now >= end:
                status = "Plazo anunciado finalizado"
            elif end:
                status = "Dentro del plazo anunciado"
            else:
                status = "Horario anunciado ya alcanzado"
            block = ["", f"{i+1}. {event['action']} · {status}",
                     *audience_lines(event),
                     "▶️ Inicio: " + format_time(event["at"])]
            if event["end"]:
                block.append("⏳ Cierre: " + format_time(event["end"]))
            if len("\n".join(lines + block)) > 3250:
                lines.append("Consultá las demás etapas en el comunicado.")
                break
            lines.extend(block)
        if len(events) > 6:
            lines.append("Consultá las demás etapas en el comunicado.")
    else:
        lines += ["", "No pudimos identificar un horario de inicio con suficiente certeza."]
        qualifications = [line for line in article["lines"] if public_audience(line)]
        if qualifications:
            lines.append("👥 Condiciones mencionadas por el Club:")
            lines.extend("• " + limited_source(line, 350) for line in qualifications[:3])
        # A dated source fragment is useful even when its format is unfamiliar.
        excerpts = [line for line in article["lines"] if re.search(
            r"\b(?:venta|preventa|canje|reserva|remanentes)\b", folded(line)) and line not in qualifications]
        if excerpts:
            lines.append("Del comunicado: " + limited_source(excerpts[0], 400))
    # Don't hide an explicit guarantee list when its stage is ambiguous:
    # show it separately, without suggesting which opening it belongs to.
    assigned_guarantees = {row for event in events for row in event.get("guaranteed", [])}
    unassigned = list(dict.fromkeys(row for _, block in guaranteed_blocks(article["lines"])[0]
                                    for row in block if row not in assigned_guarantees))
    if unassigned:
        heading = ["", "👥 El Club menciona lugares garantizados (verificá la etapa correspondiente):"]
        if len("\n".join(lines + heading)) < 3250:
            lines.extend(heading)
            for row in unassigned[:4]:
                bullet = "• " + limited_source(row, 250)
                if len("\n".join(lines + [bullet])) > 3250:
                    break
                lines.append(bullet)
        else:
            lines.append("Consultá también los lugares garantizados en el comunicado.")
    if any(re.search(r"\b(?:nuevas|proximas|otras|siguientes) etapas\b", folded(x))
           for x in article["lines"]):
        lines.append("El comunicado menciona otras etapas; verificá las fechas en el comunicado.")
    lines += ["", "La disponibilidad no está confirmada en tiempo real. Verificá requisitos en River ID.",
              "", "🔗 Comunicado oficial:", url, "🎟️ River ID: " + RIVER_ID,
              "", "Entradas | Ruso Millonario · Canal independiente"]
    return "\n".join(lines)


def public_due_reminder(event, now, sent):
    """Only the current window is eligible; missed windows are not replayed."""
    mins = (datetime.fromisoformat(event["at"]) - now).total_seconds() / 60
    if event.get("end") and now >= datetime.fromisoformat(event["end"]):
        return None
    if -60 <= mins <= 0:
        stage = "open"
    elif 0 < mins <= 15:
        stage = "15m"
    elif 15 < mins <= 60:
        stage = "1h"
    elif 60 < mins <= 1440:
        stage = "24h"
    else:
        return None
    prefix = event["category"] + "|" + event["at"] + "|"
    key = prefix + stage
    if key in sent or (stage == "15m" and prefix + "10m" in sent):
        return None
    return key


def public_reminder(url, article, event, key):
    stage = key.rsplit("|", 1)[-1]
    label = {
        "24h": "📅 Falta menos de un día para el inicio anunciado",
        "1h": "⏰ Falta menos de una hora para el inicio anunciado",
        "15m": "⏰ Faltan 15 minutos o menos para el inicio anunciado",
        "open": "🚨 Llegó el horario anunciado",
    }[stage]
    lines = [label, "", "⚪🔴 " + article["title"], "🎟️ " + event.get("action", "Venta"),
             *audience_lines(event), "▶️ Inicio: " + format_time(event["at"])]
    if event.get("end"):
        lines.append("⏳ Cierre: " + format_time(event["end"]))
    lines.extend(["", "Verificá requisitos y disponibilidad en River ID.", RIVER_ID,
                  "🔗 " + url, "", "Entradas | Ruso Millonario · Canal independiente"])
    return "\n".join(lines)

# Russian public feed: use the same structured facts and schedule as Spanish,
# with a separate delivery history. No paid translation API or new dependency.
RU_CATEGORIES = {
    "socios_sin_tlm": "Члены клуба (socios) без TLM",
    "socios_con_tlm": "Члены клуба (socios) с TLM",
    "socios": "Члены клуба (socios)",
    "somos_river": "Участники Somos River",
    "general": "Не члены клуба (с учётом условий и наличия мест)",
    "vitalicios": "Пожизненные члены клуба (vitalicios)",
    "etapa": "Категория покупателей не определена автоматически",
}
RU_ACTIONS = {"Preventa": "Предпродажа", "Venta": "Продажа",
              "Canje": "Бронирование/получение билетов (canje)",
              "Venta de remanentes": "Продажа оставшихся билетов",
              "Reserva": "Бронирование"}


def ru_condition(text):
    """Translate only complete, recognized conditions. Preserve all others.

    Full-match rules avoid dropping a restriction merely because a familiar
    category name was seen inside a longer sentence. Unknown text is marked
    as a source excerpt, not passed off as a full Russian translation.
    """
    x = folded(bullet_text(text)).strip(" .:;-")
    match = re.fullmatch(
        r"socios que (?:tuvieron|contaban con) tu lugar en el monumental (?:en el|durante el) clausura (20\d{2})", x)
    if match:
        return f"Члены клуба, у которых был TLM (Tu Lugar en el Monumental) в Клаусуре {match[1]}."
    match = re.fullmatch(
        r"socios sin tlm en el clausura (20\d{2}) (?:que adquirieron su ubicacion anual para|con ubicacion anual)"
        r" (20\d{2})(?: adquirida)? por asistencia y antiguedad", x)
    if match:
        return (f"Члены клуба без TLM в Клаусуре {match[1]}, которые приобрели годовое место "
                f"на {match[2]} по посещаемости и стажу членства.")
    if re.fullmatch(r"abonos corporativos (?:en|de) plateas laterales inferiores y cabeceras medias", x):
        return "Корпоративные абонементы на нижние боковые трибуны и средние ярусы трибун за воротами."
    match = re.fullmatch(r"(socios? (?:sin|con) (?:tlm|tum|tu lugar en el monumental))"
                         r"\s*\((?:solo )?quienes tengan cuota al dia\)", x)
    if match:
        label = RU_CATEGORIES[category_heading(match[1])]
        return label + " — только с оплаченными членскими взносами."
    simple = category_heading(x)
    if simple and ("(" not in x or x == "socios comunitarios (somos river)"):
        return RU_CATEGORIES[simple]
    # Recognize exact alternate simple headings, but do not ignore words
    # appended to them (such as exclusions or separate deadlines).
    if x in ("publico en general", "no asociados"):
        return RU_CATEGORIES["general"]
    if x in ("abonos corporativos", "abonados corporativos"):
        return "Корпоративные абонементы."
    return None


def ru_condition_line(text):
    translated = ru_condition(text)
    if translated:
        return translated
    return "Условие из объявления (ES): " + limited_source(text, 350)


def ru_title(title):
    x = normalized(title)
    rules = (
        (r"^preventa de (?:entradas|localidades)\s*[-–—:]\s*", "Предпродажа билетов — "),
        (r"^venta de (?:entradas|localidades)\s*[-–—:]\s*", "Продажа билетов — "),
        (r"^canje de entradas\s*[-–—:]\s*", "Получение билетов (canje) — "),
    )
    for pattern, prefix in rules:
        match = re.match(pattern, x, flags=re.I)
        if match:
            subject = x[match.end():]
            subject = re.sub(r"\bRiver(?: Plate)?\b", "Ривер Плейт", subject, flags=re.I)
            subject = re.sub(r"\bvs\.?\s*", "— ", subject, flags=re.I)
            subject = re.sub(r"\bInter Miami(?: CF)?\b", "Интер Майами", subject, flags=re.I)
            return prefix + subject
    return "Билеты River Plate\nТема объявления (ES): " + x


def ru_format_time(iso):
    return datetime.fromisoformat(iso).astimezone(BA).strftime("%d.%m.%Y в %H:%M")


def ru_audience_lines(event):
    lines = []
    guaranteed = event.get("guaranteed", [])
    eligibility = event.get("eligibility", "")
    if eligibility:
        translated = ru_condition(eligibility)
        if translated:
            lines.append("👥 " + translated)
        else:
            # The broad label is only a description. The source restriction
            # is retained explicitly; don't represent an incomplete
            # translation as proof of eligibility.
            if event["category"] != "etapa":
                lines.append("👥 Упомянута категория: " + RU_CATEGORIES[event["category"]])
            lines.append(ru_condition_line(eligibility))
    elif not guaranteed:
        lines.append("👥 " + RU_CATEGORIES.get(event["category"], RU_CATEGORIES["etapa"]))
    if guaranteed:
        lines.append("👥 Кому клуб гарантирует место на этом этапе:")
        lines.extend("• " + ru_condition_line(row) for row in guaranteed[:6])
        if len(guaranteed) > 6:
            lines.append("Остальные условия — в официальном объявлении.")
    return lines


def ru_public_message(url, article, kind, now=None):
    now = now or datetime.now(BA)
    lines = [kind, "", "⚪🔴 " + ru_title(article["title"])]
    if article["published"]:
        lines.append(f"📅 Публикация: {article['published']:%d.%m.%Y}")
    events, cancelled = stage_analysis(article)
    if cancelled:
        lines += ["", "⚠️ Клуб сообщил об отмене, приостановке или переносе продаж. "
                  "Обязательно проверь актуальные условия."]
    if events:
        lines += ["", "🕒 Этапы продаж (время Аргентины):"]
        for i, event in enumerate(events[:6]):
            start = datetime.fromisoformat(event["at"])
            end = datetime.fromisoformat(event["end"]) if event["end"] else None
            if cancelled:
                status = "Объявленное время требует проверки"
            elif now < start:
                status = "Предстоящий этап"
            elif end and now >= end:
                status = "Объявленный срок завершён"
            elif end:
                status = "Объявленный период продажи"
            else:
                status = "Объявленное время старта уже наступило"
            block = ["", f"{i+1}. {RU_ACTIONS.get(event['action'], 'Продажа')} · {status}",
                     *ru_audience_lines(event),
                     "▶️ Начало: " + ru_format_time(event["at"])]
            if event["end"]:
                block.append("⏳ Окончание: " + ru_format_time(event["end"]))
            if len("\n".join(lines + block)) > 3150:
                lines.append("Остальные этапы — в официальном объявлении.")
                break
            lines.extend(block)
        if len(events) > 6:
            lines.append("Остальные этапы — в официальном объявлении.")
    else:
        lines += ["", "Не удалось надёжно определить время начала продаж."]
        qualifications = [line for line in article["lines"] if public_audience(line)]
        if qualifications:
            lines.append("👥 Категории и условия из объявления:")
            lines.extend("• " + ru_condition_line(line) for line in qualifications[:3])
        excerpts = [line for line in article["lines"] if re.search(
            r"\b(?:venta|preventa|canje|reserva|remanentes)\b", folded(line)) and line not in qualifications]
        if excerpts:
            lines.append("Из объявления (ES): " + limited_source(excerpts[0], 400))
    assigned = {row for event in events for row in event.get("guaranteed", [])}
    unassigned = list(dict.fromkeys(row for _, block in guaranteed_blocks(article["lines"])[0]
                                    for row in block if row not in assigned))
    if unassigned:
        heading = ["", "👥 Клуб упоминает гарантированные места (уточни, к какому этапу они относятся):"]
        if len("\n".join(lines + heading)) < 3150:
            lines.extend(heading)
            for row in unassigned[:4]:
                bullet = "• " + ru_condition_line(row)
                if len("\n".join(lines + [bullet])) > 3150:
                    break
                lines.append(bullet)
    if any(re.search(r"\b(?:nuevas|proximas|otras|siguientes) etapas\b", folded(x))
           for x in article["lines"]):
        lines.append("Клуб упоминает другие этапы продажи. Уточняй их даты в официальном объявлении.")
    lines += ["", "Наличие билетов в реальном времени не проверяется. Условия покупки — в River ID.",
              "", "🔗 Официальное объявление:", url, "🎟️ River ID: " + RIVER_ID,
              "", "Билеты River | Ruso Millonario · Независимый канал"]
    return "\n".join(lines)


def ru_public_reminder(url, article, event, key):
    label = {
        "24h": "📅 До объявленного старта продажи осталось менее суток",
        "1h": "⏰ До объявленного старта продажи осталось менее часа",
        "15m": "⏰ До объявленного старта продажи осталось не более 15 минут",
        "open": "🚨 Наступило объявленное время старта продажи",
    }[key.rsplit("|", 1)[-1]]
    lines = [label, "", "⚪🔴 " + ru_title(article["title"]),
             "🎟️ " + RU_ACTIONS.get(event.get("action"), "Продажа"),
             *ru_audience_lines(event), "▶️ Начало: " + ru_format_time(event["at"])]
    if event.get("end"):
        lines.append("⏳ Окончание: " + ru_format_time(event["end"]))
    lines += ["", "Проверь условия и наличие билетов в River ID.", RIVER_ID, "🔗 " + url,
              "", "Билеты River | Ruso Millonario · Независимый канал"]
    return "\n".join(lines)


def send_channel_ru(text, dry=False):
    return send_to_channel("TELEGRAM_CHANNEL_RU", text, dry)

def send_channel(text, dry=False):
    return send_to_channel("TELEGRAM_CHANNEL", text, dry)


def send_to_channel(secret, text, dry=False):
    channel = os.environ.get(secret, "").strip()
    if not re.fullmatch(r"(?:@[A-Za-z0-9_]{5,32}|-100\d+)", channel):
        raise MonitorError(secret + ": укажи @username публичного канала или его числовой ID")
    if dry:
        print("\n--- CHANNEL DRY RUN (" + secret + ") ---\n" + text)
        return
    api("sendMessage", {"chat_id": channel, "text": text[:4096],
                        "link_preview_options": {"is_disabled": True}})


def monitor_channel(state, loaded, now, dry, language="es"):
    """Each channel has its own delivery ledger; failures are independent."""
    russian = language == "ru"
    secret = "TELEGRAM_CHANNEL_RU" if russian else "TELEGRAM_CHANNEL"
    channel = os.environ.get(secret, "").strip()
    if not channel or not loaded:
        return
    if russian and channel.lower() == os.environ.get("TELEGRAM_CHANNEL", "").strip().lower():
        raise MonitorError("Для русского и испанского каналов укажи разные адреса")
    key_name = "channel_ru" if russian else "channel"
    sender = send_channel_ru if russian else send_channel
    message = ru_public_message if russian else public_message
    reminder = ru_public_reminder if russian else public_reminder
    ch = state.setdefault(key_name, {"initialized": False, "articles": {}})
    first = not ch["initialized"]
    history = ch["articles"]
    errors = []
    # First public run posts only the most recent announcement. No backfill spam.
    for index, (url, article) in enumerate(loaded):
        old = history.get(url)
        sig = digest(article)
        if (not old and (not first or index == 0)) or (old and old["hash"] != sig):
            if russian:
                kind = ("🔔 Последняя новость о билетах" if first else
                        "🔄 Обновление информации о билетах" if old else "🚨 Новая информация о билетах")
            else:
                kind = ("🔔 Última novedad sobre entradas" if first else
                        "🔄 Actualización de entradas" if old else "🚨 Nueva información de entradas")
            try:
                sender(message(url, article, kind, now), dry)
            except MonitorError as exc:
                errors.append(str(exc))
                if first:
                    # Do not silently seed the history if the first delivery failed.
                    break
                continue
        stages, cancelled = stage_analysis(article)
        sent = list(old.get("sent", [])) if old else []
        # The old parser could label a stage "etapa". Preserve delivered
        # reminders if the new parser resolves that same unique start.
        for event in stages:
            if sum(e["at"] == event["at"] for e in stages) == 1:
                old_prefix = "etapa|" + event["at"] + "|"
                for key in list(sent):
                    if key.startswith(old_prefix):
                        migrated = event["category"] + "|" + event["at"] + "|" + key.rsplit("|", 1)[-1]
                        if migrated not in sent:
                            sent.append(migrated)
        history[url] = {"hash": sig, "published": str(article["reference"]),
                        "events": [] if cancelled else stages, "sent": sent}
        save(state, dry)
    if not errors:
        ch["initialized"] = True
    # Use only currently fetched announcements. Do not claim seats are available.
    for url, article in loaded:
        item = history.get(url)
        if not item or item["hash"] != digest(article):
            continue
        for event in item["events"]:
            key = public_due_reminder(event, now, item["sent"])
            if not key:
                continue
            try:
                sender(reminder(url, article, event, key), dry)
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
        raise MonitorError("Канал Telegram (" + language.upper() + "): " + "; ".join(dict.fromkeys(errors)))
    print("Публичный канал (" + language.upper() + "): проверка публикаций завершена.")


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
    channel_specs = [("TELEGRAM_CHANNEL", "channel"), ("TELEGRAM_CHANNEL_RU", "channel_ru")]
    new_channel = any(os.environ.get(secret, "").strip() and not state.get(key, {}).get("initialized")
                      for secret, key in channel_specs)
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
    for secret, key in channel_specs:
        if os.environ.get(secret, "").strip():
            histories.append(state.get(key, {}).get("articles", {}))
    for history in histories:
        for url, item in history.items():
            if any(now - timedelta(minutes=90) <= datetime.fromisoformat(e["at"]) <= now + timedelta(days=2)
                   for e in item.get("events", [])):
                pending.append(url)
    # Fresh news remains first, but impending stages are revisited even off
    # the front page. The hourly sitemap/dispatch scan also discovers new URLs.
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
    channel_errors = []
    try:
        monitor_channel(state, loaded, now, dry)
    except MonitorError as exc:
        channel_errors.append(str(exc))
    try:
        monitor_channel(state, loaded, now, dry, language="ru")
    except MonitorError as exc:
        channel_errors.append(str(exc))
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
    if channel_errors:
        raise MonitorError("; ".join(channel_errors))
    if errors:
        raise MonitorError("Проверка завершилась с ошибками; см. лог")
    print(f"Проверка завершена: {len(loaded)} объявлений.")



def test_preview(dry=False, both=False):
    now = datetime.now(BA)
    urls = parse_news(fetch(NEWS))
    try:
        extra = parse_sitemap(fetch(SITEMAP), now.date())
    except (MonitorError, ValueError, ElementTree.ParseError):
        extra = {}
    articles = []
    for url in list(dict.fromkeys(urls + list(extra)))[:MAX_SCAN]:
        try:
            article = parse_article(fetch(url))
            article["reference"] = article["published"] or extra.get(url) or now.date()
            if relevant(article):
                articles.append((url, article))
        except (MonitorError, ValueError):
            continue
    if not articles:
        raise MonitorError("Не удалось получить новость для предварительного просмотра")
    url, article = max(articles, key=lambda row: row[1]["reference"])
    send("✅ Тест нового формата (только личный чат, не канал)\n\n" +
         public_message(url, article, "🔔 Última novedad sobre entradas", now), dry)
    if both:
        send("✅ Тест русского канала (только личный чат, не канал)\n\n" +
             ru_public_message(url, article, "🔔 Последняя новость о билетах", now), dry)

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
            test_preview(args.dry_run, both=True)
        else:
            monitor(args.dry_run, args.sitemap)
    except (MonitorError, OSError, ValueError, KeyError) as exc:
        print(f"Ошибка: {exc if isinstance(exc, MonitorError) else type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
