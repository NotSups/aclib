# sniper.py — moteur de chasse Vinted, stdlib seule
# Vinted sert la recherche en SSR : on parse /catalog, pas d'API JSON.
# Flux principal : pages newest_first, listings stockés au fil de l'eau,
# comps de marque/catégorie en tâche de fond, score puis alerte.
import gzip
import html as html_lib
import http.client
import json
import os
import queue
import random
import re
import sqlite3
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.vinted.fr"
HOST = "www.vinted.fr"
PACKAGING_EUR = 0.30
SITEMAP_PATH = "/sitemaps/fr/items.xml"
CATEGORY_LABELS = {"1904": "Femmes", "2050": "Hommes", "1198": "Enfants"}
OLD_MIN_AGE_H = 24
OLD_MAX_AGE_D = 30
OLD_SCAN_GAP = 0.9
OLD_RESCAN_S = 6 * 3600
OLD_MAX_STORED = 80
OLD_COMP_FLOOR = 20.0
COMP_PRICE_FLOOR = 15.0

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")

try:
    DEFAULT_RPM = max(4.0, min(60.0, float(os.environ.get("ACLIB_RPM", "20"))))
except ValueError:
    DEFAULT_RPM = 20.0

HEADERS = {
    "User-Agent": os.environ.get("ACLIB_UA") or DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Referer": BASE + "/",
}

DEFAULT_CONFIG = {
    "mode": "targeted",
    "catalog_id": "1904",
    "search_text": "",
    "price_from": 0.0,
    "price_to": 60.0,
    "min_profit": 8.0,
    "poll_seconds": 5,
    "pages": 1,
    "rpm": DEFAULT_RPM,
    "resale_factor": 0.85,
    "fee_pct": 0.05,
    "fee_fixed": 0.70,
    "discord_webhook": "",
    "scan_old": False,
    "autostart": True,
}

BOGUS_BRANDS = {
    "", "autre", "autres", "noir", "blanc", "beige", "gris", "bleu", "rouge",
    "vert", "rose", "jaune", "marron", "multicolore", "sans marque",
    "non renseignee", "non renseigné", "inconnue", "inconnu", "vintage",
    "y2k", "uniqlo", "divers",
}

STOP_TOKENS = {
    "the", "and", "les", "des", "une", "pour", "avec", "sans", "sur", "dans",
    "taille", "size", "femme", "homme", "enfant", "fille", "garcon", "garçon",
    "neuf", "neuve", "etat", "état", "bon", "tres", "très", "comme", "new",
    "used", "occasion", "vintage", "mode", "look", "style", "piece", "pièce",
    "vetement", "vêtement", "article", "vente", "lot", "pack", "set",
}

_PRICE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*€")
_LD_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_SITEMAP_RE = re.compile(
    r"<url><loc>https://www\.vinted\.fr/items/(\d+)-([^<]*)</loc>"
    r"<lastmod>([^<]+)</lastmod>"
)
_UPLOAD_RE = re.compile(
    r'itemProp="upload_date"[^>]*>\s*<span[^>]*>([^<]+)</span>', re.I | re.S
)
_UPLOAD_JSON_RE = re.compile(
    r'"code":"upload_date".{0,400}?"value":"([^"]+)"', re.S
)
_AGE_TEXT_RE = re.compile(
    r"il y a\s+(?:(\d+|un|une)\s*)?(minute|heure|jour|semaine|mois|an|année)s?",
    re.I,
)
_ABS_DATE_RE = re.compile(
    r"(\d{1,2})\s+(janv|févr|fevr|mars|avr|mai|juin|juil|août|aout|sept|oct|nov|déc|dec)"
    r"[a-z.]*\s*(\d{4})?",
    re.I,
)
_MONTHS = {
    "janv": 1, "févr": 2, "fevr": 2, "mars": 3, "avr": 4, "mai": 5, "juin": 6,
    "juil": 7, "août": 8, "aout": 8, "sept": 9, "oct": 10, "nov": 11,
    "déc": 12, "dec": 12,
}


def _slug_tokens(value):
    return [t for t in re.split(r"[^a-z0-9]+", value.lower()) if t]


def _brand_norm(value):
    return (value or "").strip().lower().replace("’", "'")


def _is_bogus_brand(value):
    return _brand_norm(value) in BOGUS_BRANDS


def _comp_tokens(title, brand):
    btoks = set(_slug_tokens(brand))
    out = []
    for t in _slug_tokens(title):
        if len(t) < 3 or t.isdigit() or t in STOP_TOKENS or t in btoks:
            continue
        if t not in out:
            out.append(t)
        if len(out) == 2:
            break
    return out


def _age_text_hours(text):
    """« A l'instant », « Il y a 2 jours », « 12 nov. » -> heures ; None sinon."""
    raw = html_lib.unescape(text or "").strip().lower()
    if not raw:
        return None
    if "instant" in raw or "just now" in raw or "à l'instant" in raw:
        return 0.0
    if "aujourd" in raw:
        return 6.0
    if "hier" in raw:
        return 24.0
    m = _AGE_TEXT_RE.search(raw)
    if m:
        token = (m.group(1) or "").lower()
        n = int(token) if token.isdigit() else 1
        mult = {
            "minute": 1 / 60, "heure": 1, "jour": 24,
            "semaine": 168, "mois": 720, "an": 8760, "année": 8760,
        }[m.group(2).lower()]
        return n * mult
    m = _ABS_DATE_RE.search(raw)
    if m:
        day = int(m.group(1))
        month = _MONTHS.get(m.group(2).lower()[:4], 0)
        year = int(m.group(3)) if m.group(3) else datetime.now().year
        if month:
            try:
                dt = datetime(year, month, day, tzinfo=timezone.utc)
                hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
                if hours >= -24:
                    return max(0.0, hours)
            except ValueError:
                return None
    return None


def _upload_age_hours(html):
    """Lit la date d'ajout dans la fiche produit (JSON embarqué puis fallback DOM)."""
    m = _UPLOAD_JSON_RE.search(html)
    if m:
        hours = _age_text_hours(m.group(1))
        if hours is not None:
            return hours
    m = _UPLOAD_RE.search(html)
    if m:
        hours = _age_text_hours(m.group(1))
        if hours is not None:
            return hours
    return None


def _slug_brand(slug, brand_index):
    toks = _slug_tokens(slug)
    best = None
    for i, tok in enumerate(toks):
        for btoks, med, name in brand_index.get(tok, ()):
            n = len(btoks)
            if toks[i:i + n] == btoks:
                score = (n, med)
                if best is None or score > best[0]:
                    best = (score, name, med)
    return best


class ItemParser(HTMLParser):
    """Extrait les cartes produit du HTML SSR de /catalog."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.depth = 0
        self.current = None
        self.current_depth = 0

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, True)

    def _start(self, tag, attrs, self_closing):
        a = dict(attrs)
        tid = a.get("data-testid") or ""

        if tag == "div" and tid.startswith("product-item-id-") and "--" not in tid:
            if self.current is None:
                self.current = {"id": tid[len("product-item-id-"):], "img": None,
                                "href": None, "alt": None}
                self.current_depth = self.depth

        if self.current is not None:
            if tag == "img" and tid.endswith("--image--img"):
                self.current["img"] = a.get("src") or a.get("data-src")
                if a.get("alt"):
                    self.current["alt"] = a["alt"]
            elif tag == "a" and tid.endswith("--overlay-link"):
                self.current["href"] = a.get("href")

        if not self_closing:
            self.depth += 1

    def handle_endtag(self, tag):
        self.depth -= 1
        if self.current is not None and self.depth == self.current_depth:
            self.items.append(self.current)
            self.current = None


def _parse_card(card):
    alt = card.get("alt") or ""
    href = card.get("href") or ""
    if not alt or not href:
        return None

    prices = _PRICE_RE.findall(alt)
    if not prices:
        return None
    try:
        price = float(prices[0].replace(",", "."))
    except ValueError:
        return None

    m = re.search(r"^(.*?)(?:, marque: |, état: |, taille: |, \d)", alt)
    title = (m.group(1) if m else alt).strip()
    if not title:
        return None

    brand = re.search(r"marque: ([^,]+)", alt)
    status = re.search(r"état: ([^,]+)", alt)
    size = re.search(r"taille: ([^,]+)", alt)

    url = href if href.startswith("http") else BASE + href
    url = url.split("?")[0]

    return {
        "id": card["id"],
        "title": title[:250],
        "brand": (brand.group(1).strip() if brand else ""),
        "size": (size.group(1).strip() if size else ""),
        "status": (status.group(1).strip() if status else ""),
        "price": price,
        "url": url,
        "photo": card.get("img") or "",
    }


def _parse_cookie_header(raw):
    jar = {}
    for part in (raw or "").split(";"):
        first = part.strip()
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        jar[name.strip()] = value.strip()
    return jar


class VintedBlocked(RuntimeError):
    pass


def looks_blocked(status, html):
    if status in (403, 429, 503):
        return True
    head = (html or "")[:300000].lower()
    return ("captcha-delivery" in head
            or "geo.captcha-delivery" in head
            or "enable javascript and cookies" in head)


class RequestBudget:
    """Débit global lissé, priorité aux scans.

    Vinted/DataDome ne bloque pas un débit régulier modéré, mais flague les
    rafales. On garde donc un seul robinet pour toutes les requêtes, avec un
    jeton réservé aux scans pour qu'une file de comps ne retarde jamais la
    détection des nouvelles annonces.
    """

    def __init__(self, rpm):
        self.lock = threading.Lock()
        self.max_rpm = max(4.0, min(60.0, float(rpm)))
        self.rpm = self.max_rpm
        self.rate = self.rpm / 60.0
        self.capacity = 2.0
        self.tokens = 1.0
        self.last = time.monotonic()
        self.high_waiting = 0
        self.issued = 0

    def set_rpm(self, rpm):
        with self.lock:
            self.max_rpm = max(4.0, min(60.0, float(rpm)))
            self.rpm = self.max_rpm
            self.rate = self.rpm / 60.0
            self.tokens = max(self.tokens, 1.0)

    def acquire(self, high=False):
        if high:
            with self.lock:
                self.high_waiting += 1
        try:
            while True:
                with self.lock:
                    now = time.monotonic()
                    self.tokens = min(
                        self.capacity,
                        self.tokens + (now - self.last) * self.rate,
                    )
                    self.last = now
                    if self.tokens >= 1.0 and (high or self.high_waiting == 0):
                        self.tokens -= 1.0
                        self.issued += 1
                        return
                    wait = (1.0 - self.tokens) / self.rate if self.tokens < 1.0 else 0.08
                # jitter léger : un rythme parfaitement robotique se repère aussi
                time.sleep(max(0.04, wait) * random.uniform(0.85, 1.15))
        finally:
            if high:
                with self.lock:
                    self.high_waiting -= 1

    def penalize(self):
        """Un 429 => on baisse le débit pour ne pas escalader le blocage."""
        with self.lock:
            self.rpm = max(8.0, self.rpm * 0.6)
            self.rate = self.rpm / 60.0
            self.tokens = 0.0

    def snapshot(self):
        with self.lock:
            return round(self.rpm, 1), round(self.max_rpm, 1)


class VintedClient:
    """Session HTTP : pool keep-alive, gzip, workers parallèles, cooldown 429."""

    def __init__(self, workers=5):
        self.workers = workers
        self._pool = queue.LifoQueue()
        for _ in range(workers):
            self._pool.put(None)
        self._sem = threading.BoundedSemaphore(workers)
        self._rate_lock = threading.Lock()
        self._last = 0.0
        try:
            self._min_gap = max(0.05, float(os.environ.get("ACLIB_MIN_GAP", "0.7")))
        except ValueError:
            self._min_gap = 0.7
        self._cool_lock = threading.Lock()
        self._cooldown = 0.0
        self._cool_level = 0
        self._last_429 = 0.0
        self._cookie_lock = threading.Lock()
        self._cookies = _parse_cookie_header(os.environ.get("ACLIB_COOKIE", ""))
        self._boot_lock = threading.Lock()
        self._bootstrapped = False
        self._budget = RequestBudget(DEFAULT_RPM)

    # ---------- cookies ----------
    def _absorb(self, raw):
        if not raw:
            return
        with self._cookie_lock:
            for c in raw:
                first = c.split(";", 1)[0]
                if "=" not in first:
                    continue
                name, value = first.split("=", 1)
                name = name.strip()
                value = value.strip()
                low = c.lower()
                if "max-age=0" in low or "expires=thu, 01 jan 1970" in low:
                    self._cookies.pop(name, None)
                else:
                    self._cookies[name] = value

    def _cookie_header(self):
        with self._cookie_lock:
            return "; ".join("%s=%s" % (k, v) for k, v in self._cookies.items())

    # ---------- http ----------
    def _bootstrap(self, priority=False):
        if self._bootstrapped:
            return
        with self._boot_lock:
            if self._bootstrapped:
                return
            conn = http.client.HTTPSConnection(HOST, timeout=20)
            try:
                path = "/"
                for _ in range(4):
                    self._throttle(priority)
                    h = dict(HEADERS)
                    cookie = self._cookie_header()
                    if cookie:
                        h["Cookie"] = cookie
                    conn.request("GET", path, headers=h)
                    resp = conn.getresponse()
                    resp.read()
                    self._absorb(resp.msg.get_all("Set-Cookie"))
                    loc = resp.getheader("Location")
                    if resp.status in (301, 302, 303, 307, 308) and loc:
                        u = urllib.parse.urlsplit(urllib.parse.urljoin(BASE + path, loc))
                        path = u.path + ("?" + u.query if u.query else "")
                        continue
                    break
            finally:
                conn.close()
            self._bootstrapped = True

    def _throttle(self, priority=False):
        while True:
            with self._cool_lock:
                wait = self._cooldown - time.time()
            if wait <= 0:
                break
            time.sleep(min(wait, 0.5))
        self._budget.acquire(high=priority)
        with self._rate_lock:
            wait = self._min_gap - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()

    def _cool(self, seconds=8):
        with self._cool_lock:
            self._cool_level = min(self._cool_level + 1, 5)
            delay = min(120, seconds * (2 ** (self._cool_level - 1)))
            self._cooldown = max(self._cooldown, time.time() + delay)
            self._last_429 = time.time()
        self._budget.penalize()

    def cooldown_left(self):
        with self._cool_lock:
            return max(0.0, self._cooldown - time.time())

    def set_budget(self, rpm):
        self._budget.set_rpm(rpm)

    def budget_rpm(self):
        return self._budget.snapshot()[0]

    def request_count(self):
        with self._budget.lock:
            return self._budget.issued

    def _cool_level_reset(self):
        with self._cool_lock:
            if self._cool_level and time.time() - self._last_429 > 300:
                self._cool_level = 0

    def _request(self, path, priority=False):
        self._throttle(priority)
        h = dict(HEADERS)
        cookie = self._cookie_header()
        if cookie:
            h["Cookie"] = cookie
        conn = self._pool.get()
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(HOST, timeout=30)
            conn.request("GET", path, headers=h)
            resp = conn.getresponse()
            data = resp.read()
            self._absorb(resp.msg.get_all("Set-Cookie"))
            enc = (resp.getheader("Content-Encoding") or "").lower()
            if "gzip" in enc:
                data = gzip.decompress(data)
            elif "deflate" in enc:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
            status = resp.status
            location = resp.getheader("Location")
            if resp.will_close:
                conn.close()
                conn = None
            return status, data, location
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = None
            raise
        finally:
            self._pool.put(conn)

    def _request_retry(self, path, tries=3, priority=False):
        last = None
        status = 0
        data = b""
        for attempt in range(tries):
            current = path
            try:
                for _ in range(6):
                    status, data, location = self._request(current, priority)
                    if status in (301, 302, 303, 307, 308) and location:
                        u = urllib.parse.urlsplit(
                            urllib.parse.urljoin(BASE + current, location)
                        )
                        current = u.path + ("?" + u.query if u.query else "")
                        continue
                    break
            except Exception as e:
                last = e
                time.sleep(0.25 * (attempt + 1))
                continue
            if status == 200:
                self._cool_level_reset()
                return status, data
            if status in (403, 429):
                self._cool(8)
                last = RuntimeError("HTTP %s" % status)
                time.sleep(0.4 * (2 ** attempt))
                continue
            if status in (500, 502, 503, 504):
                last = RuntimeError("HTTP %s" % status)
                time.sleep(0.4 * (2 ** attempt))
                continue
            return status, data
        raise RuntimeError("requete echouee: %s" % last)

    def fetch_items(self, params, priority=False):
        self._bootstrap(priority)
        self._sem.acquire()
        try:
            path = "/catalog?" + urllib.parse.urlencode(params)
            status, data = self._request_retry(path, priority=priority)
        finally:
            self._sem.release()

        if status != 200:
            raise RuntimeError("HTTP %s" % status)

        text = data.decode("utf-8", "replace")
        if looks_blocked(status, text):
            raise VintedBlocked("challenge Vinted (DataDome)")

        parser = ItemParser()
        parser.feed(text)
        parser.close()

        items = []
        for card in parser.items:
            parsed = _parse_card(card)
            if parsed:
                items.append(parsed)
        return items, text


class SniperEngine:
    WORKERS = 4            # connexions parallèles max
    COMP_WORKERS = 1       # workers de fond pour les médianes
    MAX_PENDING = 8        # comps en file max
    COMP_DELAY = 2.5       # respiration entre deux comps
    COMP_TTL = 12 * 3600
    NEG_TTL = 1800
    LISTING_MEM = 500
    DEAL_MEM = 250

    LISTING_COLS = ("seq, item_id, first_seen, updated, title, brand, size, status, "
                    "price, comp, profit, url, photo, mode, comp_key, scored, "
                    "deal_sent, age_h")

    def __init__(self, db_path="data/deals.db"):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self.started_at = None
        self.last_error = ""
        self.last_poll = 0.0
        self.last_cycle_ms = 0
        self.cycle_pages = 0

        self.config = dict(DEFAULT_CONFIG)
        self.stats = {"scanned": 0, "deals": 0, "best": 0.0, "cycles": 0,
                      "new_min": 0, "queue": 0}
        self.listing_buf = deque(maxlen=self.LISTING_MEM)
        self.recent = deque(maxlen=self.DEAL_MEM)
        self.old_recent = deque(maxlen=120)
        self.old_stats = {"status": "idle", "scanned": 0, "total": 0,
                          "deals": 0, "best": 0.0, "error": ""}
        self.seen = set()
        self.comp_cache = {}
        self._local_med = {}
        self._new_ts = deque(maxlen=4000)
        self._seq = 0
        self._deal_seq = 0
        self._run_id = 0
        self._old_thread = None

        self.client = VintedClient(workers=self.WORKERS)
        self._comp_q = queue.Queue()
        self._pending = set()
        self._pending_lock = threading.Lock()
        for i in range(self.COMP_WORKERS):
            t = threading.Thread(target=self._comp_worker, daemon=True,
                                 name="comp-worker-%d" % i)
            t.start()
        sweeper = threading.Thread(target=self._comp_sweeper, daemon=True,
                                   name="comp-sweeper")
        sweeper.start()
        self._init_db()
        self._load()
        self.client.set_budget(self.config.get("rpm", DEFAULT_RPM))

    # ---------- db ----------
    def _connect(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS deals (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL, item_id TEXT UNIQUE, title TEXT, brand TEXT,
                    size TEXT, status TEXT, price REAL, comp REAL, profit REAL,
                    url TEXT, photo TEXT, mode TEXT,
                    section TEXT DEFAULT 'live', age_h REAL
                )
            """)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(deals)")}
            if "section" not in cols:
                conn.execute("ALTER TABLE deals ADD COLUMN section TEXT DEFAULT 'live'")
            if "age_h" not in cols:
                conn.execute("ALTER TABLE deals ADD COLUMN age_h REAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS listings (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id TEXT UNIQUE, first_seen REAL, updated REAL,
                    title TEXT, brand TEXT, size TEXT, status TEXT,
                    price REAL, comp REAL, profit REAL,
                    url TEXT, photo TEXT, mode TEXT,
                    comp_key TEXT, scored INTEGER DEFAULT 0,
                    deal_sent INTEGER DEFAULT 0, age_h REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_seen ON listings(first_seen)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_comp ON listings(comp_key, scored)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_brand ON listings(brand)")
            conn.execute("CREATE TABLE IF NOT EXISTS seen (item_id TEXT PRIMARY KEY, ts REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS comps (key TEXT PRIMARY KEY, med REAL, ts REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")

    @staticmethod
    def _row_deal(r):
        return {
            "seq": r[0], "ts": r[1], "id": r[2], "title": r[3],
            "brand": r[4], "size": r[5], "status": r[6], "price": r[7],
            "comp": r[8], "profit": r[9], "url": r[10], "photo": r[11],
            "mode": r[12], "section": r[13] or "live", "age_h": r[14],
        }

    @staticmethod
    def _row_listing(r):
        return {
            "seq": r[0], "id": r[1], "ts": r[2], "updated": r[3],
            "title": r[4], "brand": r[5], "size": r[6], "status": r[7],
            "price": r[8], "comp": r[9], "profit": r[10], "url": r[11],
            "photo": r[12], "mode": r[13], "comp_key": r[14],
            "scored": bool(r[15]), "deal": bool(r[16]), "age_h": r[17],
            "age_s": max(0.0, time.time() - (r[2] or time.time())),
        }

    def _load(self):
        with self._connect() as conn:
            for (iid,) in conn.execute("SELECT item_id FROM seen"):
                self.seen.add(iid)
            now = time.time()
            for key, med, ts in conn.execute("SELECT key, med, ts FROM comps"):
                ttl = self.COMP_TTL if med is not None else self.NEG_TTL
                if now - ts < ttl:
                    self.comp_cache[key] = (ts, med)
            listing_rows = conn.execute(
                "SELECT %s FROM listings ORDER BY seq DESC LIMIT ?" % self.LISTING_COLS,
                (self.LISTING_MEM,)
            ).fetchall()
            live_rows = conn.execute("""
                SELECT seq, ts, item_id, title, brand, size, status, price,
                       comp, profit, url, photo, mode, section, age_h
                FROM deals WHERE COALESCE(section, 'live') = 'live'
                ORDER BY seq DESC LIMIT ?
            """, (self.DEAL_MEM,)).fetchall()
            old_rows = conn.execute("""
                SELECT seq, ts, item_id, title, brand, size, status, price,
                       comp, profit, url, photo, mode, section, age_h
                FROM deals WHERE section = 'old'
                ORDER BY seq DESC LIMIT 120
            """).fetchall()
            live_count, live_best = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(profit), 0) FROM deals "
                "WHERE COALESCE(section, 'live') = 'live'"
            ).fetchone()
            scan_row = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(profit), 0) FROM listings"
            ).fetchone()
            saved = conn.execute(
                "SELECT value FROM meta WHERE key = 'config'"
            ).fetchone()
        for r in reversed(listing_rows):
            self.listing_buf.append(self._row_listing(r))
        for r in reversed(live_rows):
            self.recent.append(self._row_deal(r))
        for r in reversed(old_rows):
            self.old_recent.append(self._row_deal(r))
        self.stats["deals"] = int(live_count or 0)
        self.stats["best"] = float(live_best or 0.0)
        self.stats["scanned"] = int(scan_row[0] or 0)
        self.old_stats["deals"] = len(self.old_recent)
        self.old_stats["best"] = max((d["profit"] for d in self.old_recent), default=0.0)
        seqs = [d["seq"] for d in self.recent] + [d["seq"] for d in self.old_recent]
        if seqs:
            self._deal_seq = max(seqs)
        if listing_rows:
            self._seq = max(r[0] for r in listing_rows)
        if saved:
            try:
                cfg = json.loads(saved[0])
                if isinstance(cfg, dict):
                    self.config.update(self._norm_config(cfg))
            except (ValueError, TypeError):
                pass

    # ---------- config ----------
    @staticmethod
    def _norm_config(cfg):
        def num(key, default, lo, hi, cast=float):
            try:
                return max(lo, min(hi, cast(cfg.get(key, default))))
            except (TypeError, ValueError):
                return default

        mode = cfg.get("mode") if cfg.get("mode") in ("targeted", "global") else "targeted"
        return {
            "mode": mode,
            "catalog_id": str(cfg.get("catalog_id") or "").strip()[:20],
            "search_text": str(cfg.get("search_text") or "").strip()[:120],
            "price_from": num("price_from", 0.0, 0.0, 100000.0),
            "price_to": num("price_to", 60.0, 0.0, 100000.0),
            "min_profit": num("min_profit", 8.0, 0.0, 100000.0),
            "poll_seconds": num("poll_seconds", 5, 3, 600, int),
            "pages": num("pages", 1, 1, 10, int),
            "rpm": num("rpm", DEFAULT_RPM, 4, 60),
            "resale_factor": num("resale_factor", 0.85, 0.3, 1.2),
            "fee_pct": num("fee_pct", 0.05, 0.0, 0.5),
            "fee_fixed": num("fee_fixed", 0.70, 0.0, 20.0),
            "discord_webhook": str(cfg.get("discord_webhook") or "").strip()[:500],
            "scan_old": bool(cfg.get("scan_old")),
            "autostart": bool(cfg.get("autostart", True)),
        }

    def _save_config(self):
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('config', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(self.config, ensure_ascii=False),),
                )
        except sqlite3.Error:
            pass

    # ---------- public ----------
    def start(self, cfg):
        if self.running:
            self.stop()

        new_cfg = self._norm_config(cfg or {})
        if new_cfg["price_to"] < new_cfg["price_from"]:
            new_cfg["price_to"] = new_cfg["price_from"]
        self.config = new_cfg
        self._save_config()
        self.client.set_budget(new_cfg["rpm"])

        self.stop_event.clear()
        self._run_id += 1
        run_id = self._run_id
        self.last_error = ""
        self.running = True
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="vinted-sniper")
        self.thread.start()
        self._old_thread = None
        if self.config["scan_old"]:
            self._old_thread = threading.Thread(
                target=self._old_loop, args=(run_id,), daemon=True, name="old-scanner"
            )
            self._old_thread.start()
        self._warm_category()

    def autostart(self):
        if os.environ.get("ACLIB_AUTOSTART", "1") == "0":
            return False
        if not self.config.get("autostart"):
            return False
        self.start(self.config)
        return True

    def stop(self):
        self._run_id += 1
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=6)
        with self.lock:
            scanned = self.stats["scanned"]
        self._save_scanned(scanned)
        self.running = False

    def state(self):
        now = time.time()
        while self._new_ts and now - self._new_ts[0] > 60:
            self._new_ts.popleft()
        with self.lock:
            return {
                "running": self.running,
                "config": dict(self.config),
                "stats": dict(self.stats, new_min=len(self._new_ts)),
                "old": dict(self.old_stats),
                "started_at": self.started_at,
                "uptime": (now - self.started_at) if self.running and self.started_at else 0.0,
                "last_error": self.last_error,
                "last_poll": self.last_poll,
                "last_cycle_ms": self.last_cycle_ms,
                "cycle_pages": self.cycle_pages,
                "comp_cache": len(self.comp_cache),
                "queue": self._comp_q.qsize(),
                "rpm": self.client.budget_rpm(),
                "requests": self.client.request_count(),
                "cooldown": self.client.cooldown_left(),
            }

    def deals(self, limit=100, section="live"):
        limit = max(1, min(500, int(limit)))
        if section == "old":
            with self._connect() as conn:
                rows = conn.execute("""
                    SELECT seq, ts, item_id, title, brand, size, status, price,
                           comp, profit, url, photo, mode, section, age_h
                    FROM deals WHERE section = 'old'
                    ORDER BY profit DESC LIMIT ?
                """, (limit,)).fetchall()
            return [self._row_deal(r) for r in rows]
        with self.lock:
            items = list(self.recent)
        return list(reversed(items))[:limit]

    def listings(self, limit=200):
        limit = max(1, min(500, int(limit)))
        with self.lock:
            items = list(self.listing_buf)
        return list(reversed(items))[:limit]

    def listings_since(self, seq):
        with self.lock:
            items = [d for d in self.listing_buf if d["seq"] > seq]
        items.sort(key=lambda d: d["seq"])
        return items

    def deals_since(self, seq):
        with self.lock:
            items = ([d for d in self.recent if d["seq"] > seq] +
                     [d for d in self.old_recent if d["seq"] > seq])
        items.sort(key=lambda d: d["seq"])
        return items

    def latest_seq(self):
        with self.lock:
            return self._seq

    def latest_deal_seq(self):
        with self.lock:
            return self._deal_seq

    # ---------- comps ----------
    def _cat_key(self):
        cat = self.config.get("catalog_id") or ""
        return "cat:%s" % cat if cat else ""

    def _brand_key(self, brand):
        return "brand:%s:%s" % (self.config.get("catalog_id") or "*", _brand_norm(brand))

    def _local_brand_median(self, brand):
        norm = _brand_norm(brand)
        if not norm:
            return None, 0
        now = time.time()
        hit = self._local_med.get(norm)
        if hit and now - hit[0] < 20:
            return hit[1], hit[2]
        prices = []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT price FROM listings WHERE brand=? COLLATE NOCASE AND price>0 "
                    "ORDER BY seq DESC LIMIT 150",
                    (brand,),
                ).fetchall()
            prices = [r[0] for r in rows]
        except sqlite3.Error:
            pass
        n = len(prices)
        med = None
        if n >= 4:
            prices.sort()
            if n >= 12:
                cut = max(1, n // 10)
                prices = prices[cut:-cut]
            med = round(float(statistics.median(prices)), 2)
        self._local_med[norm] = (now, med, n)
        return med, n

    def _comp_fresh(self, key):
        cached = self.comp_cache.get(key)
        if not cached:
            return False
        ttl = self.COMP_TTL if cached[1] is not None else self.NEG_TTL
        return time.time() - cached[0] < ttl

    def _cached_comp(self, key):
        cached = self.comp_cache.get(key)
        if not cached:
            return None
        ttl = self.COMP_TTL if cached[1] is not None else self.NEG_TTL
        if time.time() - cached[0] < ttl:
            return cached[1]
        return None

    def _comp_params(self, key):
        cat = self.config.get("catalog_id") or ""
        if key.startswith("brand:"):
            brand = key.split(":", 2)[2]
            params = {"search_text": brand, "order": "relevance", "currency": "EUR"}
            if cat:
                params["catalog_ids"] = cat
            return params, brand
        if key.startswith("cat:"):
            params = {"order": "relevance", "currency": "EUR"}
            if cat:
                params["catalog_ids"] = cat
            return params, ""
        return None, ""

    def _fetch_median(self, params, brand=""):
        items, _ = self.client.fetch_items(params)
        prices = []
        norm = _brand_norm(brand)
        for x in items:
            price = x["price"]
            if price <= 0:
                continue
            if norm and _brand_norm(x["brand"]) != norm:
                continue
            prices.append(price)
        if len(prices) < 4:
            return None
        prices.sort()
        if len(prices) >= 12:
            cut = max(1, len(prices) // 10)
            prices = prices[cut:-cut]
        med = statistics.median(prices)
        if med <= 0 or med > 20000:
            return None
        return round(float(med), 2)

    def _enqueue_comp(self, key):
        if not key or self._comp_fresh(key):
            return
        with self._pending_lock:
            if key in self._pending:
                return
            if len(self._pending) >= self.MAX_PENDING:
                return
            self._pending.add(key)
        params, brand = self._comp_params(key)
        if not params:
            return
        self._comp_q.put((key, params, brand))

    def _comp_worker(self):
        while True:
            key, params, brand = self._comp_q.get()
            try:
                med = self._fetch_median(params, brand)
            except Exception:
                med = None
            self.comp_cache[key] = (time.time(), med)
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT INTO comps (key, med, ts) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET med=excluded.med, ts=excluded.ts",
                        (key, med, time.time()),
                    )
            except sqlite3.Error:
                pass
            with self._pending_lock:
                self._pending.discard(key)
            self._comp_q.task_done()
            try:
                self._rescore_key(key, med)
            except Exception:
                pass
            time.sleep(self.COMP_DELAY)

    def _comp_sweeper(self):
        # rattrape les clés jamais passées (plafond de file atteint à l'ingestion)
        while True:
            time.sleep(20)
            if not self.running:
                continue
            try:
                with self._connect() as conn:
                    keys = [r[0] for r in conn.execute(
                        "SELECT comp_key, COUNT(*) FROM listings "
                        "WHERE scored=0 AND comp_key IS NOT NULL "
                        "GROUP BY comp_key "
                        "HAVING COUNT(*) >= 3 OR MAX(price) >= ? "
                        "ORDER BY MAX(price) DESC LIMIT 8",
                        (COMP_PRICE_FLOOR,),
                    )]
                for key in keys:
                    self._enqueue_comp(key)
            except sqlite3.Error:
                continue

    def _warm_category(self):
        key = self._cat_key()
        if key and not self._comp_fresh(key):
            self._enqueue_comp(key)

    def _best_comp(self, brand, cat):
        if brand and not _is_bogus_brand(brand):
            key = self._brand_key(brand)
            med = self._cached_comp(key)
            if med is not None:
                return med, key
        if cat:
            key = "cat:%s" % cat
            med = self._cached_comp(key)
            if med is not None:
                return med, key
        return None, None

    def _listing_comp_key(self, brand):
        if brand and not _is_bogus_brand(brand):
            return self._brand_key(brand)
        return self._cat_key()

    # ---------- scoring ----------
    def _calc_profit(self, price, comp):
        sale = comp * self.config["resale_factor"]
        fee = sale * self.config["fee_pct"] + self.config["fee_fixed"]
        return round(sale - price - fee - PACKAGING_EUR, 2)

    def _score_listing(self, listing, comp, provisional=False):
        if not comp or comp <= 0:
            return
        profit = self._calc_profit(listing["price"], comp)
        with self._connect() as conn:
            conn.execute(
                "UPDATE listings SET comp=?, profit=?, scored=?, updated=? WHERE item_id=?",
                (comp, profit, 0 if provisional else 1, time.time(), listing["id"]),
            )
        listing["comp"] = comp
        listing["profit"] = profit
        if not provisional:
            listing["scored"] = True
        if not provisional and profit >= self.config["min_profit"] and not listing.get("deal"):
            self._emit_deal(listing, comp, profit)
        with self.lock:
            if profit > self.stats["best"] and listing.get("deal"):
                self.stats["best"] = profit

    def _rescore_key(self, key, med=None):
        if med is None:
            med = self._cached_comp(key)
        if med is None:
            # pas de médiane fiable : on laisse l'annonce non notée
            return

        rows = []
        with self._connect() as conn:
            for r in conn.execute(
                "SELECT %s FROM listings WHERE comp_key=? AND scored=0 "
                "ORDER BY seq DESC LIMIT 400" % self.LISTING_COLS,
                (key,),
            ):
                rows.append(self._row_listing(r))

        for listing in rows:
            profit = self._calc_profit(listing["price"], med)
            deal = profit >= self.config["min_profit"]
            with self._connect() as conn:
                conn.execute(
                    "UPDATE listings SET comp=?, profit=?, scored=1, updated=? WHERE item_id=?",
                    (med, profit, time.time(), listing["id"]),
                )
                if deal:
                    conn.execute("UPDATE listings SET deal_sent=1 WHERE item_id=?",
                                 (listing["id"],))
            listing["comp"] = med
            listing["profit"] = profit
            listing["scored"] = True
            with self.lock:
                for d in self.listing_buf:
                    if d["id"] == listing["id"]:
                        d["comp"] = med
                        d["profit"] = profit
                        d["scored"] = True
                        break
            if deal:
                self._emit_deal(listing, med, profit)

    # ---------- loop ----------
    def _loop(self):
        while not self.stop_event.is_set():
            started = time.time()
            try:
                self._poll()
                self.last_poll = time.time()
                with self.lock:
                    self.last_error = ""
                # comp médian de catégorie en veille permanente
                self._warm_category()
            except VintedBlocked as e:
                with self.lock:
                    self.last_error = "%s — ajoute un cookie ACLIB_COOKIE si ça dure" % e
            except Exception as e:
                msg = str(e)
                if "429" in msg:
                    msg = "Vinted temporise (429) — reprise auto"
                with self.lock:
                    self.last_error = msg
            self.last_cycle_ms = int((time.time() - started) * 1000)
            self.stop_event.wait(max(0.2, self.config["poll_seconds"] - (time.time() - started)))

    def _catalog_params(self, page):
        cfg = self.config
        params = {
            "page": page,
            "order": "newest_first",
            "currency": "EUR",
        }
        if cfg["price_from"] > 0:
            params["price_from"] = cfg["price_from"]
        if cfg["price_to"] > 0:
            params["price_to"] = cfg["price_to"]
        if cfg["mode"] == "targeted":
            if cfg["catalog_id"]:
                params["catalog_ids"] = cfg["catalog_id"]
            if cfg["search_text"]:
                params["search_text"] = cfg["search_text"]
        elif cfg["search_text"]:
            params["search_text"] = cfg["search_text"]
        return params

    def _fetch_page(self, page):
        items, _html = self.client.fetch_items(self._catalog_params(page), priority=True)
        return page, items

    def _fetch_cycle(self):
        pages = self.config["pages"]
        results = []
        with ThreadPoolExecutor(max_workers=min(pages, 4)) as pool:
            futures = [pool.submit(self._fetch_page, p) for p in range(1, pages + 1)]
            for fut in futures:
                try:
                    results.append(fut.result())
                except Exception:
                    continue
        results.sort(key=lambda x: x[0])
        merged = []
        seen = set()
        for _page, items in results:
            for it in items:
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                merged.append(it)
        if not merged:
            raise RuntimeError("aucun item parse — structure ou blocage")
        self.cycle_pages = len(results)
        return merged

    def _poll(self):
        items = self._fetch_cycle()
        with self.lock:
            self.stats["cycles"] += 1
        self._ingest(items)

    def _ingest(self, items):
        now = time.time()
        cfg = self.config
        fresh = []
        with self._connect() as conn:
            for it in items:
                iid = it["id"]
                if iid in self.seen:
                    continue
                cur = conn.execute("""
                    INSERT OR IGNORE INTO listings
                    (item_id, first_seen, updated, title, brand, size, status,
                     price, comp, profit, url, photo, mode, comp_key, scored)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, 0)
                """, (iid, now, now, it["title"], it["brand"], it["size"],
                      it["status"], it["price"], it["url"], it["photo"],
                      cfg["mode"], self._listing_comp_key(it["brand"])))
                if cur.rowcount == 0:
                    self.seen.add(iid)
                    continue
                conn.execute("INSERT OR IGNORE INTO seen (item_id, ts) VALUES (?, ?)",
                             (iid, now))
                self.seen.add(iid)
                row = conn.execute(
                    "SELECT %s FROM listings WHERE item_id=?" % self.LISTING_COLS, (iid,)
                ).fetchone()
                listing = self._row_listing(row)
                fresh.append(listing)

        if not fresh:
            return

        with self.lock:
            for listing in fresh:
                self.listing_buf.append(listing)
                self._seq = max(self._seq, listing["seq"])
                self._new_ts.append(now)
                self.stats["scanned"] += 1
                self.stats["queue"] = self._comp_q.qsize()

        cat_key = self._cat_key()
        for listing in fresh:
            key = listing["comp_key"]
            if not key:
                continue
            comp = self._cached_comp(key)
            provisional = False
            local_med, local_n = self._local_brand_median(listing["brand"])

            if comp is not None:
                pass
            elif local_med is not None and local_n >= 8:
                # échantillon local suffisant : estimation directe, zéro requête
                comp = local_med
            elif local_med is not None:
                comp = local_med
                provisional = True
                self._enqueue_comp(key)
            elif not listing["brand"] or _is_bogus_brand(listing["brand"]):
                comp = self._cached_comp(cat_key) if cat_key else None
                self._enqueue_comp(cat_key)
            elif local_n >= 3 or listing["price"] >= COMP_PRICE_FLOOR:
                # marque qui revient, ou annonce assez chère pour valoir une comp
                self._enqueue_comp(key)
            # sinon : marque vue 1-2 fois, on attend d'avoir un échantillon local

            if comp is not None:
                self._score_listing(listing, comp, provisional=provisional)

    # ---------- annonces anciennes (>= 24 h) ----------
    def _alive(self, run_id):
        return not self.stop_event.is_set() and self._run_id == run_id

    def _brand_comp(self, brand):
        want = _brand_norm(brand)
        if not want:
            return None, False
        for key, (ts, med) in list(self.comp_cache.items()):
            if not key.startswith("brand:") or not key.endswith(":" + want):
                continue
            ttl = self.COMP_TTL if med is not None else self.NEG_TTL
            if time.time() - ts < ttl:
                return med, True
        return None, False

    def _old_brand_index(self, cfg):
        try:
            min_profit = float(cfg.get("min_profit") or 0)
        except (TypeError, ValueError):
            min_profit = 8.0
        min_comp = max(OLD_COMP_FLOOR,
                       (min_profit + PACKAGING_EUR + 0.70) / max(0.3, self.config["resale_factor"]))
        index = {}
        for key, (_ts, med) in list(self.comp_cache.items()):
            if not key.startswith("brand:") or med is None or med < min_comp:
                continue
            value = key.split(":", 2)[2]
            toks = _slug_tokens(value)
            if toks:
                index.setdefault(toks[0], []).append((toks, med, value))
        return index

    def _old_loop(self, run_id):
        if self.stop_event.wait(2.0):
            return
        while self._alive(run_id):
            try:
                self._old_pass(run_id)
            except Exception as e:
                with self.lock:
                    self.old_stats["status"] = "erreur"
                    self.old_stats["error"] = str(e)[:160]
                if self.stop_event.wait(600):
                    return
                continue
            with self.lock:
                self.old_stats["status"] = "veille"
                self.old_stats["error"] = ""
            if self.stop_event.wait(OLD_RESCAN_S):
                return

    def _old_pass(self, run_id):
        cfg = self.config
        with self.lock:
            self.old_stats.update({"status": "sitemap", "scanned": 0,
                                   "total": 0, "error": ""})
        self.client._bootstrap()
        status, data = self.client._request_retry(SITEMAP_PATH)
        if status != 200:
            raise RuntimeError("sitemap HTTP %s" % status)
        xml = data.decode("utf-8", "replace")
        now = datetime.now(timezone.utc)
        entries = []
        for iid, slug, lm in _SITEMAP_RE.findall(xml):
            if iid in self.seen:
                continue
            try:
                dt = datetime.fromisoformat(lm)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_h = (now - dt).total_seconds() / 3600.0
            if age_h < OLD_MIN_AGE_H or age_h > OLD_MAX_AGE_D * 24:
                continue
            entries.append((iid, slug, age_h))
        if not self._alive(run_id):
            return

        index = self._old_brand_index(cfg)
        candidates = [(iid, slug, age_h) for iid, slug, age_h in entries
                      if _slug_brand(slug, index)]

        with self.lock:
            self.old_stats["total"] = len(candidates)
            self.old_stats["status"] = "scan"
        if not candidates:
            return

        for n, (iid, slug, age_h) in enumerate(candidates, 1):
            if not self._alive(run_id):
                return
            try:
                self._scan_old_item(iid, slug, age_h, run_id)
            except Exception:
                pass
            with self.lock:
                self.old_stats["scanned"] = n
            if self.stop_event.wait(OLD_SCAN_GAP):
                return

    def _scan_old_item(self, iid, slug, sitemap_age_h, run_id):
        path = "/items/%s-%s" % (iid, slug)
        status, data = self.client._request_retry(path)
        if status != 200:
            if status in (404, 410):
                self._mark_seen(iid)
            return
        self._mark_seen(iid)
        if not self._alive(run_id):
            return

        html = data.decode("utf-8", "replace")
        m = _LD_RE.search(html)
        if not m:
            return
        try:
            obj = json.loads(m.group(1))
        except (ValueError, TypeError):
            return

        offers = obj.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            return
        if offers.get("availability") != "InStock":
            return
        try:
            price = float(str(offers.get("price", "")).replace(",", "."))
        except ValueError:
            return

        cfg = self.config
        if price <= 0 or price < cfg["price_from"] or price > cfg["price_to"]:
            return

        brand = obj.get("brand") or {}
        if isinstance(brand, dict):
            brand = brand.get("name") or ""
        brand = html_lib.unescape(str(brand)).strip()
        if not brand or _is_bogus_brand(brand):
            return

        title = html_lib.unescape(
            str(obj.get("name") or slug.replace("-", " "))
        ).strip()
        if not title:
            return
        if cfg["search_text"] and cfg["search_text"].lower() not in title.lower():
            return

        if cfg["mode"] == "targeted":
            label = CATEGORY_LABELS.get(cfg["catalog_id"])
            if label:
                cat = obj.get("category") or ""
                if isinstance(cat, dict):
                    cat = cat.get("name") or ""
                if not str(cat).lower().startswith(label.lower()):
                    return

        age_h = _upload_age_hours(html)
        if age_h is None:
            age_h = sitemap_age_h
        if age_h < OLD_MIN_AGE_H:
            return

        comp, known = self._brand_comp(brand)
        if not known or comp is None:
            return
        profit = self._calc_profit(price, comp)
        if profit < cfg["min_profit"]:
            return

        photo = obj.get("image") or ""
        if isinstance(photo, list):
            photo = photo[0] if photo else ""
        it = {
            "id": iid, "title": title[:250], "brand": brand, "size": "",
            "status": "", "price": price, "url": BASE + path, "photo": str(photo),
        }
        self._emit_deal(it, comp, profit, section="old", age_h=age_h)

    # ---------- emits ----------
    def _emit_deal(self, listing, comp, profit, section="live", age_h=None):
        ts = time.time()
        row = (
            ts, listing["id"], listing["title"], listing["brand"], listing["size"],
            listing["status"], listing["price"], comp, profit, listing["url"],
            listing["photo"], self.config["mode"], section, age_h,
        )
        with self._connect() as conn:
            if section == "old":
                count, floor = conn.execute(
                    "SELECT COUNT(*), MIN(profit) FROM deals WHERE section = 'old'"
                ).fetchone()
                if count >= OLD_MAX_STORED and profit <= (floor or 0):
                    return
            cur = conn.execute("""
                INSERT OR IGNORE INTO deals
                (ts, item_id, title, brand, size, status, price, comp, profit,
                 url, photo, mode, section, age_h)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, row)
            if cur.rowcount == 0:
                return
            seq = cur.lastrowid
            if section == "old":
                conn.execute("""
                    DELETE FROM deals
                    WHERE section = 'old' AND seq NOT IN (
                        SELECT seq FROM deals WHERE section = 'old'
                        ORDER BY profit DESC LIMIT ?
                    )
                """, (OLD_MAX_STORED,))
            if section == "live":
                conn.execute("UPDATE listings SET deal_sent=1 WHERE item_id=?",
                             (listing["id"],))

        deal = {
            "seq": seq, "ts": ts, "id": row[1], "title": row[2],
            "brand": row[3], "size": row[4], "status": row[5],
            "price": row[6], "comp": row[7], "profit": row[8],
            "url": row[9], "photo": row[10], "mode": row[11],
            "section": section, "age_h": age_h,
        }
        with self.lock:
            self._deal_seq = max(self._deal_seq, seq)
            if section == "old":
                self.old_recent.append(deal)
                self.old_stats["deals"] += 1
                self.old_stats["best"] = max(self.old_stats["best"], profit)
            else:
                self.recent.append(deal)
                self.stats["deals"] += 1
                self.stats["best"] = max(self.stats["best"], profit)
        if section == "live":
            self._notify_discord(deal)

    def _mark_seen(self, iid):
        self.seen.add(iid)
        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO seen (item_id, ts) VALUES (?, ?)",
                         (iid, time.time()))

    def _save_scanned(self, value):
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('scanned', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(int(value)),),
                )
        except sqlite3.Error:
            pass

    # ---------- diag ----------
    def diagnose(self):
        params = self._catalog_params(1)
        t0 = time.time()
        try:
            status, data = self.client._request_retry(
                "/catalog?" + urllib.parse.urlencode(params), tries=1, priority=True
            )
        except Exception as e:
            return {"ok": False, "error": str(e)[:300], "params": params}
        text = data.decode("utf-8", "replace")
        parser = ItemParser()
        parser.feed(text)
        parser.close()
        items = [x for x in (_parse_card(c) for c in parser.items) if x]
        return {
            "ok": status == 200 and bool(items) and not looks_blocked(status, text),
            "status": status,
            "bytes": len(data),
            "cards": len(parser.items),
            "items": len(items),
            "blocked": looks_blocked(status, text),
            "datadome": "datadome" in text.lower(),
            "first_items": [
                {"price": x["price"], "title": x["title"][:60], "brand": x["brand"]}
                for x in items[:5]
            ],
            "params": params,
            "ms": int((time.time() - t0) * 1000),
        }

    # ---------- discord ----------
    def _notify_discord(self, d):
        hook = self.config.get("discord_webhook") or ""
        if not hook:
            return
        embed = {
            "title": d["title"][:250],
            "url": d["url"],
            "color": 0x7CFFB2 if d["profit"] >= 20 else 0xF1C40F,
            "fields": [
                {"name": "Prix demande", "value": "%.2f EUR" % d["price"], "inline": True},
                {"name": "Profit estime", "value": "%.2f EUR" % d["profit"], "inline": True},
                {"name": "Mediane", "value": "%.2f EUR" % d["comp"], "inline": True},
                {"name": "Marque", "value": d["brand"] or "—", "inline": True},
                {"name": "Taille", "value": d["size"] or "—", "inline": True},
                {"name": "Etat", "value": d["status"] or "—", "inline": True},
            ],
            "footer": {"text": "vinted bench"},
        }
        if d["photo"]:
            embed["thumbnail"] = {"url": d["photo"]}
        data = json.dumps({"embeds": [embed]}).encode("utf-8")
        req = urllib.request.Request(
            hook, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass
        except Exception:
            pass
