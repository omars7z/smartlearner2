"""Compare the three judged arms on identical artifacts (same model, seed, n).

  per-criterion + evidence   judged_partition_results.json      (4 calls/artifact)
  holistic, single call      judged_holistic_control.json       (1 call/artifact)
  holistic, k-call ensemble  judged_holistic_ensemble.json      (k calls/artifact)

The ensemble arm exists to answer one objection to Section VI-E: the treatment
issues several calls per artifact and averages them, so part of its advantage
could be variance reduction and finer score granularity rather than the
evidence links. Averaging the control over the same kind of repeated sampling
removes that explanation if the gap survives.

Reports AUROC (clean = positive class, as in rgdr_judged.py), the bootstrap
95% CI, and the fraction of tied clean-vs-mutated pairs each arm produces.

  python rgdr_judged_compare.py --out judged_compare_results.json
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from pathlib import Path

import rgdr_experiment as X

ARMS = [
    ("per_criterion", "judged_partition_results.json"),
    ("holistic_single", "judged_holistic_control.json"),
    ("holistic_ensemble", "judged_holistic_ensemble.json"),
]


def tie_fraction(pos: list[float], neg: list[float]) -> float:
    pairs = len(pos) * len(neg)
    ties = sum(1 for a in pos for b in neg if a == b)
    return round(ties / pairs, 4) if pairs else 0.0


def boot_ci(pos, neg, reps=10000, seed=20260804):
    rng = random.Random(seed)
    vals = []
    for _ in range(reps):
        p = [rng.choice(pos) for _ in pos]
        n = [rng.choice(neg) for _ in neg]
        vals.append(X.auroc(p, n))
    vals.sort()
    return [round(vals[int(0.025 * reps)], 3), round(vals[int(0.975 * reps)], 3)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, default=Path("."))
    ap.add_argument("--out", type=Path, default=Path("judged_compare_results.json"))
    ap.add_argument("--conditions", default="D1,D2,D4,D6")
    args = ap.parse_args()

    conds = args.conditions.split(",")
    out = {"bootstrap_reps": 10000, "seed": 20260804, "arms": {}}

    for arm, fname in ARMS:
        path = args.dir / fname
        if not path.exists():
            print(f"skip {arm}: {fname} not found")
            continue
        d = json.loads(path.read_text(encoding="utf-8"))
        clean = d["conditions"]["clean"]["scores"]
        row = {
            "file": fname,
            "model": d.get("model"),
            "protocol": d.get("protocol"),
            "n_per_condition": d.get("n_per_condition"),
            "calls_per_artifact": (4 if arm == "per_criterion" else 1) * d.get("repeats", 1),
            "clean_mean": round(statistics.mean(clean), 3),
            "conditions": {},
        }
        if "RCV" in d:
            row["RCV"] = d["RCV"]
        for c in conds:
            if c not in d["conditions"]:
                continue
            mut = d["conditions"][c]["scores"]
            row["conditions"][c] = {
                "auroc": round(X.auroc(clean, mut), 4),
                "ci95": boot_ci(clean, mut),
                "tie_fraction": tie_fraction(clean, mut),
            }
        out["arms"][arm] = row

    # deltas against each holistic arm
    if "per_criterion" in out["arms"]:
        treat = out["arms"]["per_criterion"]["conditions"]
        for arm in ("holistic_single", "holistic_ensemble"):
            if arm not in out["arms"]:
                continue
            ctrl = out["arms"][arm]["conditions"]
            out.setdefault("delta_per_criterion_minus", {})[arm] = {
                c: round(treat[c]["auroc"] - ctrl[c]["auroc"], 3)
                for c in treat if c in ctrl
            }

    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=1))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
