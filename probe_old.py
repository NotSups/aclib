import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sniper

engine = sniper.SniperEngine(str(Path("data/deals.db").resolve()))
engine.config = dict(sniper.DEFAULT_CONFIG)
engine.config.update({"mode": "global", "catalog_id": "", "price_from": 0,
                      "price_to": 100, "min_profit": 8, "poll_seconds": 5})

engine.client._bootstrap()
t0 = time.time()
status, data = engine.client._request_retry(sniper.SITEMAP_PATH)
print("sitemap", status, len(data), "%.1fs" % (time.time() - t0))
xml = data.decode("utf-8", "replace")
now = datetime.now(timezone.utc)
entries = []
for iid, slug, lm in sniper._SITEMAP_RE.findall(xml):
    if iid in engine.seen:
        continue
    try:
        dt = datetime.fromisoformat(lm)
    except ValueError:
        continue
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_h = (now - dt).total_seconds() / 3600
    if age_h < sniper.OLD_MIN_AGE_H or age_h > sniper.OLD_MAX_AGE_D * 24:
        continue
    entries.append((iid, slug, age_h))
print("entries", len(entries))

t0 = time.time()
index = engine._old_brand_index(engine.config)
candidates = [(i, s, a) for i, s, a in entries if sniper._slug_brand(s, index)]
print("brands", len(index), "candidates", len(candidates), "%.1fs" % (time.time() - t0))

for iid, slug, age_h in candidates[:40]:
    t0 = time.time()
    before = len(engine.old_recent)
    try:
        engine._scan_old_item(iid, slug, age_h, engine._run_id)
    except Exception as e:
        print(iid, "ERR", str(e)[:80])
        continue
    added = len(engine.old_recent) - before
    print("%s %.1fs +%d %s" % (iid, time.time() - t0, added, slug[:60]))
    time.sleep(0.4)

print("old deals:", len(engine.old_recent), "stats:", engine.old_stats)
for d in list(engine.old_recent)[-6:]:
    print("  %.1fEUR profit=%.1f age=%.0fh %s" % (
        d["price"], d["profit"], d["age_h"] or 0,
        d["title"][:50].encode("ascii", "replace").decode()))
