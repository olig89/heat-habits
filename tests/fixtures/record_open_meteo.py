"""Record the Open-Meteo response the tests replay: ``tests/fixtures/open_meteo/basic.json``.

    python tests/fixtures/record_open_meteo.py [--today YYYY-MM-DD]

Fetches sunshine for ``snapshot_basic``'s made-up location (50.00 N,
10.00 E) and period, exactly as ``tools/replay.py --open-meteo`` would, and
saves the raw response. Run by hand only (needs the network); tests never
fetch. The recorded file is a real response, not generated: re-recording can
change it, so tests check its shape and derived facts, not exact values.
Weather data by Open-Meteo.com (CC BY 4.0).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from custom_components.heat_habits.core.open_meteo import url_for_period  # noqa: E402
from custom_components.heat_habits.core.snapshot import load_snapshot  # noqa: E402

OUT = Path(__file__).resolve().parent / "open_meteo" / "basic.json"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", type=date.fromisoformat, default=datetime.now(UTC).date())
    args = ap.parse_args()
    snap = load_snapshot(Path(__file__).resolve().parent / "snapshot_basic")
    url = url_for_period(snap.hub.latitude, snap.hub.longitude, snap.start, snap.end, today=args.today)
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 (fixed https URL)
        data = json.load(resp)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(url, "->", OUT)


if __name__ == "__main__":
    main()
