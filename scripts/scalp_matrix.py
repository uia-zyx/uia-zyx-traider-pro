"""Replay every five-minute holding limit and the hourly portfolio independently."""

import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from intraday_matrix import load

from traider.research.scalp import signals, simulate


def grid(days, lots, minutes):
    sessions = [(a, signals(a)) for a in days]
    return {
        f"{t / 10:.1f}-{policy}": {
            str(n * minutes): simulate(sessions, lots, n, take=t / 1000, focus=policy == "focus")
            for n in range(1, 360 // minutes + 1)
        }
        for t in (5, 10, 20, 30, 50)
        for policy in ("focus", "spread")
    }


def main(root, file):
    dates, bars, cfg, hashes = load(root)
    series = {}
    for row in csv.DictReader(file.read_text().splitlines(), delimiter=";"):
        time = row["<TIME>"]
        if "10:00:00" < time <= "18:00:00":
            series.setdefault(row["<DATE>"], {})[time] = [
                float(row[f"<{k}>"]) for k in ("OPEN", "HIGH", "LOW", "CLOSE", "VOL")
            ]
    times = [f"{t // 60:02}:{t % 60:02}:00" for t in range(605, 1081, 5)]
    if not series or any(sorted(day) != times for day in series.values()):
        raise ValueError("incomplete five-minute tape")
    days = [np.array([d[t] for t in times])[:, None, :] for d in series.values()]
    print(
        json.dumps(
            dict(
                hashes=hashes,
                sber_sha256=hashlib.sha256(file.read_bytes()).hexdigest(),
                five=grid(days, [10], 5),
                hour=grid(bars[dates >= "2026-03"], cfg.lots, 60),
            ),
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
