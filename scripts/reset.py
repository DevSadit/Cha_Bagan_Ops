"""Reset demo data: deletes the local SQLite store (fixtures are untouched). Optionally seeds A-H.

    python scripts/reset.py            # empty store
    python scripts/reset.py --seed     # empty store, then replay scenarios A-H (Part I readings)
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ap = argparse.ArgumentParser()
ap.add_argument("--seed", action="store_true")
ap.add_argument("--reading", default="part1", choices=["part1", "corrected"])
args = ap.parse_args()
for suffix in ("", "-wal", "-shm"):
    p = ROOT / "data" / f"platform.db{suffix}"
    if p.exists():
        p.unlink()
print("store reset")
if args.seed:
    from chabagan.bootstrap import build
    app = build()
    for s in "ABCDEFGH":
        ds = app.service.load_fixture(s, args.reading)
        r = app.service.replay(ds.id)
        print(s, r.get("incident_id"), r.get("severity"), r.get("status"), "" if r["detected"] else r.get("reason"))
