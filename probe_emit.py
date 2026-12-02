import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sniper

db = os.path.join(tempfile.gettempdir(), "bench_test.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(db + suffix)
    except OSError:
        pass

engine = sniper.SniperEngine(db)
engine.config.update({"mode": "global", "catalog_id": "", "price_from": 0,
                      "price_to": 100, "min_profit": 8})
it = {
    "id": "test-old-1", "title": "Veste test", "brand": "TestBrand",
    "size": "", "status": "", "price": 10.0,
    "url": "https://www.vinted.fr/items/test-old-1", "photo": "",
}
engine._emit(it, 50.0, 20.0, section="old", age_h=50.0)
engine._emit(it, 50.0, 20.0, section="old", age_h=50.0)
print("old recent", len(engine.old_recent), "api", len(engine.deals(10, "old")))
print("state old", engine.state()["old"])

live = dict(it, id="test-live-1", title="Live test")
engine._emit(live, 40.0, 12.0)
print("live recent", len(engine.recent), "api", len(engine.deals(10)))
print("since", [d["id"] for d in engine.deals_since(0)])

# prune: fill 85 old deals, check stored count stays at 80 and best survive
for n in range(85):
    item = dict(it, id="bulk-%d" % n, title="Bulk %d" % n)
    engine._emit(item, 50.0, 10.0 + n, section="old", age_h=30.0)
with engine._connect() as conn:
    count, best, worst = conn.execute(
        "SELECT COUNT(*), MAX(profit), MIN(profit) FROM deals WHERE section='old'"
    ).fetchone()
print("db old count", count, "best", best, "worst", worst)
print("api old top", [round(d["profit"], 1) for d in engine.deals(5, "old")])

for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(db + suffix)
    except OSError:
        pass
