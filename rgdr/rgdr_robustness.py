"""Robustness checks for the mutation study: multi-seed stability and a
low-strength detection-floor probe.

(i)  Re-runs the full detection matrix under several different random seeds;
     if the paper's claims are seed-luck, this exposes it.
(ii) Probes weaker corruption than the paper's s=0.25 (single-unit swaps,
     s in {0.05, 0.1}) to report where thresholded detection starts to miss
     -- the honest floor of the method.

Usage: python rgdr_robustness.py --repo <path-to-smartlearner2> --out robustness_results.json
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X


def build_pool(rub, corpus, rng, n):
    pool = []
    levels = list(rub.LEVEL_ORDER)
    for t in range(n):
        level = levels[t % 4]
        qs = X.make_question_set(rub, level, rng)
        lesson, rset, _ = X.make_lesson(corpus, level, rng)
        weak = set(rng.sample(X.mappable_weak_concepts(rub, level), 2))
        sy = X.make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)
        pool.append((level, qs, lesson, rset, sy))
    return pool


def detection_matrix(rub, corpus, dl_sents, rng, pool, tau, gf_min):
    by_source = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)

    def indomain_pool(src):
        return [u for s, us in by_source.items() if s != src for u in us]

    out = {}
    plan = {"D1": 1.0, "D2": 1.0, "D3x": 1.0, "D3i": 1.0, "D4": 1.0,
            "D5": 1.0, "D6": 1.0}
    fp = 0
    for level, qs, lesson, rset, sy in pool:
        fp += (X.eval_rgdr_questions(qs, rub, level)
               or X.eval_rgdr_lesson(lesson, rub, level, rset, tau, gf_min)
               or X.eval_rgdr_syllabus(sy))
    out["FPR"] = fp / len(pool)
    for defect, strength in plan.items():
        det, n_valid = 0, 0
        for level, qs, lesson, rset, sy in pool:
            if defect == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    continue
                art = X.mutate_scope_violation(qs, rub, level, rng, strength)
                det += X.eval_rgdr_questions(art, rub, level)
            elif defect == "D2":
                art = X.mutate_wrong_level(qs, rub, level, rng, strength)
                det += X.eval_rgdr_questions(art, rub, level)
            elif defect in ("D3x", "D3i"):
                p = dl_sents if defect == "D3x" else indomain_pool(rset[0]["source"])
                art = X.mutate_ungrounded(lesson, p, rng, strength)
                det += X.eval_rgdr_lesson(art, rub, level, rset, tau, gf_min)
            elif defect == "D4":
                art = X.mutate_duplication(qs, rng, strength)
                det += X.eval_rgdr_questions(art, rub, level)
            elif defect == "D5":
                art = X.mutate_adaptivity_miss(sy, rub, rng, strength)
                det += X.eval_rgdr_syllabus(art)
            elif defect == "D6":
                art = X.mutate_structural(qs, rng, strength)
                det += X.eval_rgdr_questions(art, rub, level)
            n_valid += 1
        out[defect] = round(det / n_valid, 4)
    return out


def low_strength_probe(rub, corpus, dl_sents, rng, pool, tau, gf_min,
                       strengths=(0.05, 0.1, 0.25)):
    """Single-unit-scale corruption: where does thresholded detection miss?"""
    by_source = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)

    def indomain_pool(src):
        return [u for s, us in by_source.items() if s != src for u in us]

    probe = {}
    for s in strengths:
        row = {}
        for defect in ("D3x", "D3i", "D4"):
            det, scores_clean, scores_mut = 0, [], []
            for level, qs, lesson, rset, sy in pool:
                if defect in ("D3x", "D3i"):
                    p = dl_sents if defect == "D3x" else indomain_pool(rset[0]["source"])
                    art = X.mutate_ungrounded(lesson, p, rng, s)
                    det += X.eval_rgdr_lesson(art, rub, level, rset, tau, gf_min)
                    scores_clean.append(X.grounding_fidelity(lesson, rset, tau))
                    scores_mut.append(X.grounding_fidelity(art, rset, tau))
                else:
                    art = X.mutate_duplication(qs, rng, s)
                    det += X.eval_rgdr_questions(art, rub, level)
                    scores_clean.append(X.set_diversity([q["question"] for q in qs]))
                    scores_mut.append(X.set_diversity([q["question"] for q in art]))
            row[defect] = {"det": round(det / len(pool), 4),
                           "auroc": round(X.auroc(scores_clean, scores_mut), 4),
                           "mean_metric": round(statistics.mean(scores_mut), 3)}
        probe[str(s)] = row
    return probe


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("robustness_results.json"))
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seeds", type=int, nargs="+",
                    default=[20260804, 1, 42, 777, 20261119])
    args = ap.parse_args()

    rub = X.load_rubric_module(args.repo)
    corpus = X.load_python_corpus(args.repo)
    dl_sents = X.load_dl_sentences(args.repo)

    results = {"seeds": args.seeds, "n": args.n, "per_seed": {}, "probe": None}
    for seed in args.seeds:
        rng = random.Random(seed)
        tau, _ = X.calibrate_tau(corpus, dl_sents, rng)
        pool = build_pool(rub, corpus, rng, args.n)
        mat = detection_matrix(rub, corpus, dl_sents, rng, pool, tau, 0.85)
        results["per_seed"][str(seed)] = {"tau": tau, **mat}
        print(f"seed {seed}: tau={tau} {mat}")

    rng = random.Random(args.seeds[0])
    tau, _ = X.calibrate_tau(corpus, dl_sents, rng)
    pool = build_pool(rub, corpus, rng, args.n)
    results["probe"] = low_strength_probe(rub, corpus, dl_sents, rng, pool, tau, 0.85)
    print("low-strength probe:", json.dumps(results["probe"], indent=1))

    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
