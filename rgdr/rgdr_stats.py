"""Wilson 95% confidence intervals for the detection/FPR rates in results.json.

Usage: python rgdr_stats.py --results results.json
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

Z = 1.959964  # 95%


def wilson(p: float, n: int) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    denom = 1 + Z * Z / n
    centre = (p + Z * Z / (2 * n)) / denom
    half = (Z / denom) * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n))
    return (max(0.0, centre - half), min(1.0, centre + half))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", type=Path, default=Path("results.json"))
    args = ap.parse_args()
    res = json.loads(args.results.read_text(encoding="utf-8"))

    print(f"{'condition':<16} {'rate':>6}   95% Wilson CI")
    worst_lo_for_one, worst_hi_for_zero = 1.0, 0.0
    for defect, by_s in res["detection"].items():
        for s, row in by_s.items():
            n = row["n"]
            for ev in (k for k in row if k != "n"):
                lo, hi = wilson(row[ev], n)
                if row[ev] == 1.0:
                    worst_lo_for_one = min(worst_lo_for_one, lo)
                if row[ev] == 0.0:
                    worst_hi_for_zero = max(worst_hi_for_zero, hi)
            lo3, hi3 = wilson(row["B3"], n)
            print(f"{defect+' s='+s:<16} {row['B3']:>6.3f}   [{lo3:.3f}, {hi3:.3f}]  (B3, n={n})")
    n_clean = res["n_per_condition"]
    for ev, fpr in res["false_positives"].items():
        lo, hi = wilson(fpr, n_clean)
        print(f"{'FPR '+ev:<16} {fpr:>6.3f}   [{lo:.3f}, {hi:.3f}]  (n={n_clean})")
    print(f"\nEvery rate of 1.00 has Wilson lower bound >= {worst_lo_for_one:.3f}")
    print(f"Every rate of 0.00 has Wilson upper bound <= {worst_hi_for_zero:.3f}")


if __name__ == "__main__":
    main()
