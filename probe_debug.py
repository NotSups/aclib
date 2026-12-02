import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sniper

engine = sniper.SniperEngine(str(Path("data/deals.db").resolve()))
engine.config.update({"mode": "global", "catalog_id": "", "price_from": 0,
                      "price_to": 100, "min_profit": 8})
engine.client._bootstrap()

for iid, slug in [
    ("11027252308", "veste-gertrude"),
    ("11027251649", "k-way-vintage-taille-s"),
    ("11027234093", "new-balance"),
    ("11027233173", "nike-air-max-ltd-3-triple-black-taille-44"),
]:
    path = "/items/%s-%s" % (iid, slug)
    status, data = engine.client._request_retry(path)
    html = data.decode("utf-8", "replace")
    m = sniper._LD_RE.search(html)
    print("====", iid, "status", status, "ld", bool(m))
    age = sniper._upload_age_hours(html)
    print("age", age)
    if not m:
        continue
    obj = json.loads(m.group(1))
    offers = obj.get("offers") or {}
    brand = (obj.get("brand") or {}).get("name")
    print("brand", brand, "price", offers.get("price"), "avail", offers.get("availability"))
    comp, known = engine._brand_comp(brand or "")
    print("comp", comp, "known", known)
    if comp:
        profit = comp * sniper.RESALE_FACTOR - float(offers.get("price") or 0) - sniper.PACKAGING_EUR
        print("profit", round(profit, 2))
