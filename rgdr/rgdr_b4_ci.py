"""Bootstrap 95% confidence intervals for judge AUROCs.

Works on any results file shaped {"conditions": {"clean": {"scores": [...]},
"<cond>": {"scores": [...], ...}}} -- i.e. judge_baseline_results.json (B4),
judged_partition_results.json, and judged_holistic_control.json.

Reproduces the bracketed intervals reported in the paper's B4 section from
judge_baseline_results.json: nonparametric bootstrap (resample both score
groups with replacement), percentile interval, fixed seed. Also reports an
approximate post-hoc power note: with n=20 per condition the AUROC standard
error under H0 is ~0.092 (Hanley-McNeil), so only large separations
(AUROC >~ 0.75) are reliably detectable -- the basis for the paper's
"not shown to separate" (rather than "cannot separate") wording.

Usage: python rgdr_b4_ci.py --results judge_baseline_results.json
"""
from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path

import rgdr_experiment as X

B = 10_000
SEED = 20260804


def bootstrap_ci(clean: list[float], mut: list[float], rng: random.Random,
                 b: int = B) -> tuple[float, float]:
    stats = []
    for _ in range(b):
        c = [rng.choice(clean) for _ in clean]
        m = [rng.choice(mut) for _ in mut]
        stats.append(X.auroc(c, m))
    stats.sort()
    return stats[int(0.025 * b)], stats[int(0.975 * b) - 1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", type=Path, default=Path("judge_baseline_results.json"))
    args = ap.parse_args()
    res = json.loads(args.results.read_text(encoding="utf-8"))
    clean = res["conditions"]["clean"]["scores"]
    n = len(clean)
    se_h0 = math.sqrt((2 * n + 1) / (12 * n * n))
    print(f"n={n} per condition; AUROC SE under H0 ~ {se_h0:.3f} (Hanley-McNeil)")
    out = {}
    for cond, d in res["conditions"].items():
        if cond == "clean":
            continue
        rng = random.Random(SEED)  # same stream per condition -> order-independent
        lo, hi = bootstrap_ci(clean, d["scores"], rng)
        point = d["auroc_vs_clean"]
        sig = "excludes 0.5" if (lo > 0.5 or hi < 0.5) else "includes 0.5"
        out[cond] = {"auroc": point, "ci95": [round(lo, 3), round(hi, 3)]}
        print(f"{cond}: AUROC {point:.3f}  95% CI [{lo:.3f}, {hi:.3f}]  ({sig})")
    ci_path = args.results.with_name(args.results.stem + "_ci.json")
    ci_path.write_text(json.dumps({"bootstrap_reps": B, "seed": SEED,
                                   "se_h0_hanley_mcneil": round(se_h0, 4),
                                   "conditions": out}, indent=2), encoding="utf-8")
    print(f"wrote {ci_path}")


if __name__ == "__main__":
    main()
