# sniper.py — moteur de chasse Vinted, stdlib seule
# Vinted sert la recherche en SSR : on parse /catalog, pas d'API JSON.
# Turbo : gzip + keep-alive + pool de workers parallèles + cache comps 24 h.
import gzip
import html as html_lib
import http.client
import json
import queue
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
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.vinted.fr"
HOST = "www.vinted.fr"
RESALE_FACTOR = 0.72      # décote négociation + temps de vente
PACKAGING_EUR = 0.30

SITEMAP_PATH = "/sitemaps/fr/items.xml"
CATEGORY_LABELS = {"1904": "Femmes", "2050": "Hommes", "1198": "Enfants"}
OLD_MIN_AGE_H = 24        # une annonce "ancienne" a au moins 24 h
OLD_MAX_AGE_D = 30        # au-delà, trop vieux / souvent vendu
OLD_SCAN_GAP = 0.9        # respiration entre deux fiches produit
OLD_RESCAN_S = 6 * 3600   # nouvelle passe sitemap toutes les 6 h
OLD_MAX_STORED = 80       # on ne garde que les meilleures occasions anciennes
OLD_COMP_FLOOR = 20.0     # marque sous ce prix médian = pas la peine d'ouvrir

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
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
    "price_to": 40.0,
    "min_profit": 8.0,
    "poll_seconds": 30,
    "discord_webhook": "",
}

_PRICE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*€")
_LD_RE = re.compile(
    r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S
)
_SITEMAP_RE = re.compile(
    r"<url><loc>https://www\.vinted\.fr/items/(\d+)-([^<]*)</loc>"
    r"<lastmod>([^<]+)</lastmod>"
)
_UPLOAD_RE = re.compile(
    r'itemProp="upload_date"[^>]*>\s*<span[^>]*>([^<]+)</span>', re.I | re.S
)
_UPLOAD_JSON_RE = re.compile(
    r'"code":"upload_date","data":\{[^}]*?"value":"([^"]+)"'
)
_AGE_TEXT_RE = re.compile(
    r"il y a\s+(?:(\d+|un|une)\s*)?(minute|heure|jour|semaine|mois|an|année)s?", re.I
)


def _slug_tokens(value):
    return [t for t in re.split(r"[^a-z0-9]+", value.lower()) if t]


def _age_text_hours(text):
    """« Il y a 2 jours » -> 48.0 ; None si illisible."""
    m = _AGE_TEXT_RE.search(text or "")
    if not m:
        return None
    raw = (m.group(1) or "").lower()
    n = int(raw) if raw.isdigit() else 1
    mult = {
        "minute": 1 / 60, "heure": 1, "jour": 24,
        "semaine": 168, "mois": 720, "an": 8760, "année": 8760,
    }[m.group(2).lower()]
    return n * mult


def _upload_age_hours(html):
    """Lit la date d'ajout affichée sur la fiche produit (plus fiable que lastmod)."""
    m = _UPLOAD_RE.search(html)
    if m:
        hours = _age_text_hours(html_lib.unescape(m.group(1)))
        if hours is not None:
            return hours
    m = _UPLOAD_JSON_RE.search(html)
    if m:
        return _age_text_hours(m.group(1))
    return None


def _slug_brand(slug, brand_index):
    """Repère une marque connue dans le slug, la plus spécifique d'abord."""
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


class VintedClient:
    """Session HTTP : pool de connexions keep-alive, gzip, workers parallèles."""

    def __init__(self, workers=8):
        self.workers = workers
        self._pool = queue.LifoQueue()
        for _ in range(workers):
            self._pool.put(None)
        self._sem = threading.BoundedSemaphore(workers)
        self._rate_lock = threading.Lock()
        self._last = 0.0
        self._min_gap = 0.4
        self._cool_lock = threading.Lock()
        self._cooldown = 0.0
        self._cool_level = 0
        self._last_429 = 0.0
        self._cookie_lock = threading.Lock()
        self._cookies = {}
        self._boot_lock = threading.Lock()
        self._bootstrapped = False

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
    def _bootstrap(self):
        if self._bootstrapped:
            return
        with self._boot_lock:
            if self._bootstrapped:
                return
            conn = http.client.HTTPSConnection(HOST, timeout=20)
            try:
                path = "/"
                for _ in range(4):
                    conn.request("GET", path, headers=HEADERS)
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

    def _throttle(self):
        while True:
            with self._cool_lock:
                wait = self._cooldown - time.time()
            if wait <= 0:
                break
            time.sleep(min(wait, 0.5))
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

    def cooldown_left(self):
        with self._cool_lock:
            return max(0.0, self._cooldown - time.time())

    def _cool_level_reset(self):
        with self._cool_lock:
            if self._cool_level and time.time() - self._last_429 > 300:
                self._cool_level = 0

    def _request(self, path):
        self._throttle()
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

    def _request_retry(self, path, tries=3):
        last = None
        for attempt in range(tries):
            current = path
            try:
                for _ in range(6):
                    status, data, location = self._request(current)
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

    def fetch_items(self, params):
        self._bootstrap()
        self._sem.acquire()
        try:
            path = "/catalog?" + urllib.parse.urlencode(params)
            status, data = self._request_retry(path)
        finally:
            self._sem.release()

        if status != 200:
            raise RuntimeError("HTTP %s" % status)

        html = data.decode("utf-8", "replace")
        parser = ItemParser()
        parser.feed(html)
        parser.close()

        items = []
        for card in parser.items:
            parsed = _parse_card(card)
            if parsed:
                items.append(parsed)
        return items, html


class SniperEngine:
    WORKERS = 4          # connexions parallèles max
    FILLERS = 1          # threads de fond pour les médianes de marque
    MAX_PENDING = 6      # comps en file max, étale la charge
    COMP_DELAY = 3.0     # secondes entre deux comps de fond
    COMP_TTL = 24 * 3600
    NEG_TTL = 3600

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

        self.config = dict(DEFAULT_CONFIG)
        self.stats = {"scanned": 0, "deals": 0, "best": 0.0, "cycles": 0}
        self.recent = deque(maxlen=200)
        self.old_recent = deque(maxlen=120)
        self.old_stats = {"status": "idle", "scanned": 0, "total": 0,
                          "deals": 0, "best": 0.0, "error": ""}
        self.seen = set()
        self.comp_cache = {}
        self._seq = 0
        self._run_id = 0
        self._old_thread = None

        self.client = VintedClient(workers=self.WORKERS)
        self._comp_q = queue.Queue()
        self._pending = set()
        self._pending_lock = threading.Lock()
        for i in range(self.FILLERS):
            t = threading.Thread(target=self._comp_filler, daemon=True,
                                 name="comp-filler-%d" % i)
            t.start()
        self._init_db()
        self._load()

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
                CREATE TABLE IF NOT EXISTS seen (item_id TEXT PRIMARY KEY, ts REAL)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS comps (key TEXT PRIMARY KEY, med REAL, ts REAL)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL)
            """)

    @staticmethod
    def _row_deal(r):
        return {
            "seq": r[0], "ts": r[1], "id": r[2], "title": r[3],
            "brand": r[4], "size": r[5], "status": r[6], "price": r[7],
            "comp": r[8], "profit": r[9], "url": r[10], "photo": r[11],
            "mode": r[12], "section": r[13] or "live", "age_h": r[14],
        }

    def _load(self):
        with self._connect() as conn:
            for (iid,) in conn.execute("SELECT item_id FROM seen"):
                self.seen.add(iid)
            now = time.time()
            for key, med, ts in conn.execute("SELECT key, med, ts FROM comps"):
                ttl = self.COMP_TTL if med is not None else self.NEG_TTL
                if now - ts < ttl and ":" in key:
                    kind, value = key.split(":", 1)
                    self.comp_cache[(kind, value)] = (ts, med)
            live_rows = conn.execute("""
                SELECT seq, ts, item_id, title, brand, size, status, price,
                       comp, profit, url, photo, mode, section, age_h
                FROM deals WHERE COALESCE(section, 'live') = 'live'
                ORDER BY seq DESC LIMIT 200
            """).fetchall()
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
            scanned_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'scanned'"
            ).fetchone()
        for r in reversed(live_rows):
            self.recent.append(self._row_deal(r))
        for r in reversed(old_rows):
            self.old_recent.append(self._row_deal(r))
        self.stats["deals"] = int(live_count or 0)
        self.stats["best"] = float(live_best or 0.0)
        self.stats["scanned"] = max(
            int(scanned_row[0]) if scanned_row else 0, len(self.recent)
        )
        self.old_stats["deals"] = len(self.old_recent)
        self.old_stats["best"] = max((d["profit"] for d in self.old_recent), default=0.0)
        seqs = [d["seq"] for d in self.recent] + [d["seq"] for d in self.old_recent]
        if seqs:
            self._seq = max(seqs)

    # ---------- public ----------
    def start(self, cfg):
        if self.running:
            self.stop()

        mode = cfg.get("mode") if cfg.get("mode") in ("targeted", "global") else "targeted"
        try:
            price_from = max(0.0, float(cfg.get("price_from") or 0))
            price_to = max(price_from, float(cfg.get("price_to") or 40))
            min_profit = max(0.0, float(cfg.get("min_profit") or 8))
            poll = max(5, min(600, int(cfg.get("poll_seconds") or 30)))
        except (TypeError, ValueError):
            price_from, price_to, min_profit, poll = 0.0, 40.0, 8.0, 30

        self.config = {
            "mode": mode,
            "catalog_id": str(cfg.get("catalog_id") or "").strip(),
            "search_text": str(cfg.get("search_text") or "").strip(),
            "price_from": price_from,
            "price_to": price_to,
            "min_profit": min_profit,
            "poll_seconds": poll,
            "discord_webhook": str(cfg.get("discord_webhook") or "").strip(),
        }

        self.stop_event.clear()
        self._run_id += 1
        run_id = self._run_id
        self.last_error = ""
        self.running = True
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="vinted-sniper")
        self.thread.start()
        self._old_thread = threading.Thread(
            target=self._old_loop, args=(run_id,), daemon=True, name="old-scanner"
        )
        self._old_thread.start()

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
        with self.lock:
            return {
                "running": self.running,
                "config": dict(self.config),
                "stats": dict(self.stats),
                "old": dict(self.old_stats),
                "started_at": self.started_at,
                "uptime": (time.time() - self.started_at) if self.running and self.started_at else 0.0,
                "last_error": self.last_error,
                "last_poll": self.last_poll,
                "comp_cache": len(self.comp_cache),
                "cooldown": self.client.cooldown_left(),
            }

    def deals(self, limit=100, section="live"):
        limit = max(1, int(limit))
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

    def deals_since(self, seq):
        with self.lock:
            items = ([d for d in self.recent if d["seq"] > seq] +
                     [d for d in self.old_recent if d["seq"] > seq])
        items.sort(key=lambda d: d["seq"])
        return items

    def latest_seq(self):
        with self.lock:
            return self._seq

    # ---------- comps ----------
    def _comp_fresh(self, key, now):
        cached = self.comp_cache.get(key)
        if not cached:
            return False
        ttl = self.COMP_TTL if cached[1] is not None else self.NEG_TTL
        return now - cached[0] < ttl

    def _fetch_median(self, params):
        items, _ = self.client.fetch_items(params)
        prices = [x["price"] for x in items if x["price"] > 0]
        if len(prices) < 5:
            return None
        return statistics.median(prices)

    def _comp_filler(self):
        while True:
            key, params = self._comp_q.get()
            try:
                med = self._fetch_median(params)
            except Exception:
                med = None
            self.comp_cache[key] = (time.time(), med)
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT INTO comps (key, med, ts) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET med=excluded.med, ts=excluded.ts",
                        ("%s:%s" % (key[0], key[1]), med, time.time()),
                    )
            except sqlite3.Error:
                pass
            with self._pending_lock:
                self._pending.discard(key)
            self._comp_q.task_done()
            time.sleep(self.COMP_DELAY)

    def _enqueue_comps(self, items):
        cfg = self.config
        now = time.time()
        for it in items:
            brand = it["brand"]
            if cfg["mode"] == "global" and not brand:
                continue
            if brand:
                key = ("brand", brand)
                params = {"search_text": brand, "order": "relevance", "currency": "EUR"}
            elif cfg["catalog_id"]:
                key = ("cat", cfg["catalog_id"])
                params = {"catalog_ids": cfg["catalog_id"], "order": "relevance",
                          "currency": "EUR"}
            else:
                continue
            if self._comp_fresh(key, now):
                continue
            with self._pending_lock:
                if key in self._pending:
                    continue
                if len(self._pending) >= self.MAX_PENDING:
                    continue
                self._pending.add(key)
            self._comp_q.put((key, params))

    def _median_cached(self, brand, catalog_id):
        now = time.time()
        if brand:
            key = ("brand", brand)
            if self._comp_fresh(key, now):
                return self.comp_cache[key][1], True
        if catalog_id:
            key = ("cat", catalog_id)
            if self._comp_fresh(key, now):
                return self.comp_cache[key][1], True
        return None, False

    # ---------- loop ----------
    def _loop(self):
        while not self.stop_event.is_set():
            started = time.time()
            try:
                self._poll()
                self.last_poll = time.time()
                with self.lock:
                    self.last_error = ""
            except Exception as e:
                msg = str(e)
                if "429" in msg:
                    msg = "Vinted temporise (429) — reprise auto"
                with self.lock:
                    self.last_error = msg
            elapsed = time.time() - started
            self.stop_event.wait(max(0.2, self.config["poll_seconds"] - elapsed))

    def _poll(self):
        cfg = self.config
        params = {
            "page": 1,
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

        items, html = self.client.fetch_items(params)
        if not items:
            hint = "page vide ou structure changee"
            if "captcha" in html.lower() or "challenge" in html.lower():
                hint = "challenge/captcha Vinted"
            raise RuntimeError("aucun item parse — " + hint)

        with self.lock:
            self.stats["cycles"] += 1

        new_items = [it for it in items if it["id"] not in self.seen]
        if not new_items:
            return

        self._enqueue_comps(new_items)

        for it in new_items:
            if self.stop_event.is_set():
                break
            self._process(it)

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
                    (float(value),),
                )
        except sqlite3.Error:
            pass

    def _process(self, it):
        iid = it["id"]
        if not iid or iid in self.seen:
            return
        price = it["price"]
        if price <= 0:
            self._mark_seen(iid)
            return

        cfg = self.config
        brand = it["brand"]
        if cfg["mode"] == "global" and not brand:
            self._mark_seen(iid)
            return

        catalog_for_comp = cfg["catalog_id"] if cfg["mode"] == "targeted" else ""
        comp, known = self._median_cached(brand, catalog_for_comp)

        if not known:
            return   # comp pas encore en cache, on le reprend au prochain cycle

        self._mark_seen(iid)
        with self.lock:
            self.stats["scanned"] += 1
            scanned = self.stats["scanned"]
        if scanned % 25 == 0:
            self._save_scanned(scanned)

        if comp is None:
            return

        est_sale = comp * RESALE_FACTOR
        profit = est_sale - price - PACKAGING_EUR
        if profit >= cfg["min_profit"]:
            self._emit(it, comp, profit)

    def _emit(self, it, comp, profit, section="live", age_h=None):
        ts = time.time()
        row = (
            ts, it["id"], it["title"], it["brand"], it["size"],
            it["status"], it["price"], comp, profit, it["url"], it["photo"],
            self.config["mode"], section, age_h,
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

        deal = {
            "seq": seq, "ts": ts, "id": row[1], "title": row[2],
            "brand": row[3], "size": row[4], "status": row[5],
            "price": row[6], "comp": row[7], "profit": row[8],
            "url": row[9], "photo": row[10], "mode": row[11],
            "section": section, "age_h": age_h,
        }
        with self.lock:
            self._seq = max(self._seq, seq)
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

    # ---------- annonces anciennes (>= 24 h) ----------
    def _alive(self, run_id):
        return not self.stop_event.is_set() and self._run_id == run_id

    def _brand_comp(self, brand):
        now = time.time()
        key = ("brand", brand)
        if self._comp_fresh(key, now):
            return self.comp_cache[key][1], True
        low = brand.lower()
        for (kind, value), (ts, med) in list(self.comp_cache.items()):
            if kind != "brand" or value.lower() != low:
                continue
            ttl = self.COMP_TTL if med is not None else self.NEG_TTL
            if now - ts < ttl:
                return med, True
        return None, False

    def _old_brand_index(self, cfg):
        try:
            min_profit = float(cfg.get("min_profit") or 0)
        except (TypeError, ValueError):
            min_profit = 8.0
        min_comp = max(OLD_COMP_FLOOR,
                       (min_profit + PACKAGING_EUR) / RESALE_FACTOR)
        index = {}
        for (kind, value), (_ts, med) in list(self.comp_cache.items()):
            if kind != "brand" or med is None or med < min_comp:
                continue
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
        if not brand:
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
        profit = comp * RESALE_FACTOR - price - PACKAGING_EUR
        if profit < cfg["min_profit"]:
            return

        photo = obj.get("image") or ""
        if isinstance(photo, list):
            photo = photo[0] if photo else ""
        it = {
            "id": iid,
            "title": title[:250],
            "brand": brand,
            "size": "",
            "status": "",
            "price": price,
            "url": BASE + path,
            "photo": str(photo),
        }
        self._emit(it, comp, profit, section="old", age_h=age_h)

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
