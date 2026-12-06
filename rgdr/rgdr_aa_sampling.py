"""What does the cross-resource mapping gap cost AA on real learner states?

The core study (rgdr_experiment.py) draws each instance's two weak concepts from
`mappable_weak_concepts(...)`: the placement concepts whose SAME-tier syllabus
resource actually carries an allocation key. That is required for the seed
syllabi to be correct *by construction* -- a syllabus cannot expand a concept
its allocation map has no key for, so an artifact built on an unmappable weak
concept is not a clean artifact in the first place.

But production placement can diagnose ANY of its five rubric slots as weak, and
the join fails for 1/5 concepts at intermediate, 2/5 at advanced and 3/5 at the
top tier (the mapping gap reported in Section VI-H(ii)). So the honest question
is: if weak concepts are drawn from all five slots, what happens to AA and to
RGDR's false-positive rate on syllabi that are otherwise correct?

This script answers it by re-running the clean-syllabus arm of the core study
under both sampling regimes. It touches nothing else: results.json is unchanged.

  python rgdr_aa_sampling.py --repo <smartlearner2> --out aa_sampling_results.json
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
from pathlib import Path

import rgdr_experiment as X


def arm(rub, mode: str, n: int, seed: int) -> dict:
    """Build n clean syllabi (level round-robin) and score them."""
    rng = random.Random(seed)
    levels = list(rub.LEVEL_ORDER)
    aa_vals: list[float] = []
    flagged = 0
    per_level: dict[str, list] = {lv: [0, 0] for lv in levels}   # [flagged, n]

    for t in range(n):
        level = levels[t % len(levels)]
        pool = (X.mappable_weak_concepts(rub, level) if mode == "mappable"
                else list(rub.concepts_for_level(level, track="python")))
        weak = set(rng.sample(pool, 2))
        sy = X.make_syllabus(rub, level, weak, rng)
        aa_vals.append(X.adaptivity_alignment(sy))
        hit = X.eval_rgdr_syllabus(sy)
        flagged += hit
        per_level[level][0] += hit
        per_level[level][1] += 1

    return {
        "weak_concept_pool": ("syllabus-mappable concepts only (core study)"
                              if mode == "mappable"
                              else "all five placement rubric slots"),
        "n": n,
        "AA_clean_mean": round(statistics.mean(aa_vals), 3),
        "AA_below_1_fraction": round(
            sum(1 for a in aa_vals if a < 1.0) / len(aa_vals), 3),
        "syllabus_FPR": round(flagged / n, 3),
        "syllabus_FPR_by_level": {
            lv: round(f / m, 3) for lv, (f, m) in per_level.items()},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("aa_sampling_results.json"))
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20260804)
    args = ap.parse_args()

    rub = X.load_rubric_module(args.repo)

    out = {
        "seed": args.seed,
        "aa_threshold": 0.75,
        "mapping_gap_unmappable_concepts_per_level": {
            lv: len(list(rub.concepts_for_level(lv, track="python")))
                - len(X.mappable_weak_concepts(rub, lv))
            for lv in rub.LEVEL_ORDER
        },
        "arms": {
            "mappable": arm(rub, "mappable", args.n, args.seed),
            "all_slots": arm(rub, "all_slots", args.n, args.seed),
        },
    }
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=1))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
