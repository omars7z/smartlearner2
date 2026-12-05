"""Table II/III with judge repeats (reviewer request: intervals should carry
judge stochasticity, given the measured RCV).

Each arm of the judged-partition comparison is scored three times on the SAME
artifacts (same seed, so the RNG stream regenerates them identically):

  repeat 0      the original run       (judged_partition_results.json, ...)
  repeats 1, 2  a second run, --repeats 2 (or 4 for the 2-call ensemble)

For every arm and defect class this reports
  * the AUROC of each repeat on its own (how much one run can move),
  * a two-level bootstrap CI: resample artifacts with replacement in both
    groups AND draw one repeat per sampled artifact, so the interval carries
    judge variance as well as artifact sampling,
  * the AUROC of the 3-repeat mean score (what averaging repeats buys),
  * RCV: share of (artifact, criterion) cells whose three scores are identical.

  python rgdr_judged_repeats.py
"""
from __future__ import annotations

import json
import random
import statistics
from collections import defaultdict
from pathlib import Path

import rgdr_experiment as X

B = 10_000
SEED = 20260804
CONDS = ["D1", "D2", "D4", "D6"]
# Weights mirror judged_criteria() in rgdr_judged.py.
WEIGHTS = {"judge.scope_fit": 2.0, "judge.slot_alignment": 1.5,
           "judge.distinctness": 1.5, "judge.wellformed": 1.0}

ARMS = {
    "per_criterion": ("judged_partition_results.json", "judged_partition_repeats.json", 1),
    "holistic_x2":   ("judged_holistic_ensemble.json", "judged_holistic_ensemble_repeats.json", 2),
    "holistic_x1":   ("judged_holistic_control.json", "judged_holistic_control_repeats.json", 1),
}


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def calls_by_cell(*files):
    """(cond, trial, criterion) -> list of single-call scores, in run order.
    Also checks every file saw the same artifact level for each trial."""
    cells, levels = defaultdict(list), {}
    for f in files:
        for r in load(f)["records"]:
            key = (r["condition"], r["trial"])
            if levels.setdefault(key, r["level"]) != r["level"]:
                raise SystemExit(f"artifact mismatch at {key} in {f}")
            cells[(r["condition"], r["trial"], r["criterion"])].extend(r["scores"])
    return cells


def repeat_scores(cells, calls_per_repeat):
    """(cond, trial) -> [artifact score for repeat 0, 1, 2]."""
    by_art = defaultdict(dict)
    for (cond, trial, crit), scores in cells.items():
        k = calls_per_repeat
        reps = [statistics.mean(scores[i:i + k]) for i in range(0, len(scores), k)]
        by_art[(cond, trial)][crit] = reps
    out = {}
    for key, crits in by_art.items():
        n_rep = min(len(v) for v in crits.values())
        if crits.keys() == {"holistic"}:
            out[key] = crits["holistic"][:n_rep]
        else:
            den = sum(WEIGHTS[c] for c in crits)
            out[key] = [sum(WEIGHTS[c] * v[r] for c, v in crits.items()) / den
                        for r in range(n_rep)]
    return out


def rcv(cells, calls_per_repeat):
    same = []
    for scores in cells.values():
        k = calls_per_repeat
        reps = [round(statistics.mean(scores[i:i + k]), 6) for i in range(0, len(scores), k)]
        same.append(len(set(reps)) == 1)
    return round(statistics.mean(same), 3)


def group(scores, cond):
    return [v for (c, _), v in sorted(scores.items()) if c == cond]


def two_level_ci(clean, mut, rng):
    stats = []
    for _ in range(B):
        c = [rng.choice(rng.choice(clean)) for _ in clean]
        m = [rng.choice(rng.choice(mut)) for _ in mut]
        stats.append(X.auroc(c, m))
    stats.sort()
    return round(stats[int(0.025 * B)], 3), round(stats[int(0.975 * B) - 1], 3)


def main():
    out = {"bootstrap_reps": B, "seed": SEED, "repeats": 3, "arms": {}}
    for arm, (orig, rep, k) in ARMS.items():
        cells = calls_by_cell(orig, rep)
        scores = repeat_scores(cells, k)
        n_rep = min(len(v) for v in scores.values())
        clean = group(scores, "clean")
        arm_out = {"n_repeats": n_rep, "RCV": rcv(cells, k), "conditions": {}}
        print(f"\n{arm}: {n_rep} repeats, RCV {arm_out['RCV']}")
        for cond in CONDS:
            mut = group(scores, cond)
            per_rep = [round(X.auroc([s[r] for s in clean], [s[r] for s in mut]), 3)
                       for r in range(n_rep)]
            mean3 = round(X.auroc([statistics.mean(s) for s in clean],
                                  [statistics.mean(s) for s in mut]), 3)
            lo, hi = two_level_ci(clean, mut, random.Random(SEED))
            arm_out["conditions"][cond] = {
                "auroc_per_repeat": per_rep,
                "auroc_mean_over_repeats": round(statistics.mean(per_rep), 3),
                "ci95_two_level": [lo, hi],
                "auroc_of_3rep_mean_score": mean3}
            print(f"  {cond}: per-repeat {per_rep}  mean {statistics.mean(per_rep):.3f}  "
                  f"CI [{lo}, {hi}]  3-rep-mean AUROC {mean3}")
        out["arms"][arm] = arm_out
    Path("judged_repeats_results.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("\nwrote judged_repeats_results.json")


if __name__ == "__main__":
    main()
