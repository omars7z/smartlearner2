"""RGDR ablation study: (1) resource-class ablation of the compiled rubric,
(2) evaluation-context sensitivity of Grounding Fidelity, (3) tau sweep.

Deterministic and offline, like rgdr_experiment.py. Run AFTER it, same seed:
  python rgdr_ablation.py --repo <path-to-smartlearner2> --out ablation_results.json
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from pathlib import Path

import rgdr_experiment as rx


# ---------------------------------------------------------------------------
# Ablatable evaluators (flag = defect detected)
# ---------------------------------------------------------------------------

def eval_questions_abl(qs, rub, level, *, scope=True, schema=True, genconst=True):
    if schema and rx.eval_schema_questions(qs):
        return True
    if not isinstance(qs, list):
        return schema  # unusable payload only counts if schema is on
    if scope:
        expected = list(rub.concepts_for_level(level, track="python"))
        forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track="python")]
        for i, q in enumerate(qs):
            text = (q.get("question", "") + " " + " ".join(q.get("choices", []))).lower()
            if any(t in text for t in forbidden):
                return True
            if i < len(expected) and q.get("concept") != expected[i]:
                return True
    if genconst:  # calibrated generation constants (placement_generator.py:347), not R_schema
        stems = [q.get("question", "") for q in qs]
        for i in range(len(stems)):
            cap = min(0.82, 0.72 + i * 0.025)
            for j in range(i):
                if len(stems[i]) >= 24 and rx.stem_similarity(stems[i], stems[j]) > cap:
                    return True
    return False


def eval_lesson_abl(md, rset, tau, gf_min, *, scope=True, corpus=True, schema=True):
    if schema and rx.eval_static_lesson(md):
        return True
    low = md.lower() if isinstance(md, str) else ""
    if scope and any(t in low for t in rx.OUT_OF_SCOPE_TOPICS):
        return True
    if corpus:
        if "python for everybody" not in low:
            return True
        if rx.grounding_fidelity(md, rset, tau) < gf_min:
            return True
    return False


def eval_syllabus_abl(sy, *, state=True, schema=True):
    if schema and rx.eval_static_syllabus(sy):
        return True
    if state and rx.adaptivity_alignment(sy) < 0.75:
        return True
    return False


ABLATIONS = {
    "full":     dict(scope=True,  corpus=True,  state=True,  schema=True),
    "-scope":   dict(scope=False, corpus=True,  state=True,  schema=True),
    "-corpus":  dict(scope=True,  corpus=False, state=True,  schema=True),
    "-state":   dict(scope=True,  corpus=True,  state=False, schema=True),
    "-schema":  dict(scope=True,  corpus=True,  state=True,  schema=False),
    "-genconst": dict(scope=True, corpus=True,  state=True,  schema=True, genconst=False),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("ablation_results.json"))
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20260804)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    rub = rx.load_rubric_module(args.repo)
    corpus = rx.load_python_corpus(args.repo)
    dl_sents = rx.load_dl_sentences(args.repo)
    TAU, GF_MIN = 1.9, 0.85
    levels = list(rub.LEVEL_ORDER)
    N = args.n

    # --- shared clean pool (same construction as the main experiment) -------
    pool = []
    by_source: dict[str, list[str]] = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in rx.split_units(c["text"]) if 60 <= len(u) <= 300)
    for t in range(N):
        level = levels[t % 4]
        qs = rx.make_question_set(rub, level, rng)
        lesson, rset, src = rx.make_lesson(corpus, level, rng)
        weak = set(rng.sample(rx.mappable_weak_concepts(rub, level), 2))
        sy = rx.make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)
        pool.append((level, qs, lesson, rset, src, sy))

    def indomain_pool(src):
        out = []
        for s, units in by_source.items():
            if s != src:
                out.extend(units)
        return out

    # --- Part 1: resource-class ablation (mutation strength 1.0) ------------
    def detect(abl, defect, t):
        level, qs, lesson, rset, src, sy = pool[t]
        f = ABLATIONS[abl]
        if defect == "clean":
            return (eval_questions_abl(qs, rub, level, scope=f["scope"], schema=f["schema"], genconst=f.get("genconst", True))
                    or eval_lesson_abl(lesson, rset, TAU, GF_MIN,
                                       scope=f["scope"], corpus=f["corpus"], schema=f["schema"])
                    or eval_syllabus_abl(sy, state=f["state"], schema=f["schema"]))
        if defect == "D1":
            if not rub.forbidden_terms_for_level(level, track="python"):
                return None
            art = rx.mutate_scope_violation(qs, rub, level, rng, 1.0)
            return eval_questions_abl(art, rub, level, scope=f["scope"], schema=f["schema"], genconst=f.get("genconst", True))
        if defect == "D2":
            art = rx.mutate_wrong_level(qs, rub, level, rng, 1.0)
            return eval_questions_abl(art, rub, level, scope=f["scope"], schema=f["schema"], genconst=f.get("genconst", True))
        if defect in ("D3x", "D3i"):
            p = dl_sents if defect == "D3x" else indomain_pool(src)
            art = rx.mutate_ungrounded(lesson, p, rng, 1.0)
            return eval_lesson_abl(art, rset, TAU, GF_MIN,
                                   scope=f["scope"], corpus=f["corpus"], schema=f["schema"])
        if defect == "D4":
            art = rx.mutate_duplication(qs, rng, 1.0)
            return eval_questions_abl(art, rub, level, scope=f["scope"], schema=f["schema"], genconst=f.get("genconst", True))
        if defect == "D5":
            art = rx.mutate_adaptivity_miss(sy, rub, rng, 1.0)
            return eval_syllabus_abl(art, state=f["state"], schema=f["schema"])
        if defect == "D6":
            art = rx.mutate_structural(qs, rng, 1.0)
            return eval_questions_abl(art, rub, level, scope=f["scope"], schema=f["schema"], genconst=f.get("genconst", True))
        raise ValueError(defect)

    ablation = {}
    for abl in ABLATIONS:
        ablation[abl] = {}
        for defect in ["clean", "D1", "D2", "D3x", "D3i", "D4", "D5", "D6"]:
            hits, n = 0, 0
            for t in range(N):
                r = detect(abl, defect, t)
                if r is None:
                    continue
                hits += bool(r)
                n += 1
            ablation[abl][defect] = round(hits / n, 4)
        print(abl, ablation[abl])

    # --- Part 2: evaluation-context sensitivity of GF -----------------------
    # Contexts: the instance's own retrieval set; the whole track corpus; a
    # mismatched retrieval set (a different level-appropriate chapter).
    def mismatched_set(level, src):
        allowed = rx.CHAPTER_ALLOWLIST[level]
        others = sorted({c["source"] for c in corpus
                         if int(c["source"].split("_")[1]) in allowed
                         and c["source"] != src})
        pick = others[0] if others else src
        return [c for c in corpus if c["source"] == pick]

    contexts = {}
    for ctx in ["instance", "whole_corpus", "mismatched"]:
        gf_clean, gf_d3i, gf_d3x = [], [], []
        for t in range(N):
            level, qs, lesson, rset, src, sy = pool[t]
            cset = (rset if ctx == "instance"
                    else corpus if ctx == "whole_corpus"
                    else mismatched_set(level, src))
            art_i = rx.mutate_ungrounded(lesson, indomain_pool(src), rng, 0.5)
            art_x = rx.mutate_ungrounded(lesson, dl_sents, rng, 0.5)
            gf_clean.append(rx.grounding_fidelity(lesson, cset, TAU))
            gf_d3i.append(rx.grounding_fidelity(art_i, cset, TAU))
            gf_d3x.append(rx.grounding_fidelity(art_x, cset, TAU))
        contexts[ctx] = {
            "gf_clean_mean": round(statistics.mean(gf_clean), 3),
            "gf_d3i_mean": round(statistics.mean(gf_d3i), 3),
            "gf_d3x_mean": round(statistics.mean(gf_d3x), 3),
            "fpr_clean": round(sum(1 for g in gf_clean if g < GF_MIN) / N, 4),
            "det_d3i": round(sum(1 for g in gf_d3i if g < GF_MIN) / N, 4),
            "det_d3x": round(sum(1 for g in gf_d3x if g < GF_MIN) / N, 4),
            "auroc_d3i": round(rx.auroc(gf_clean, gf_d3i), 4),
            "auroc_d3x": round(rx.auroc(gf_clean, gf_d3x), 4),
        }
        print(ctx, contexts[ctx])

    # --- Part 3: tau sweep (instance context, D3i at s=0.5) -----------------
    sweep = []
    gf_cache_clean, gf_cache_d3i = [], []
    for t in range(N):
        level, qs, lesson, rset, src, sy = pool[t]
        art = rx.mutate_ungrounded(lesson, indomain_pool(src), rng, 0.5)
        gf_cache_clean.append(lesson)
        gf_cache_d3i.append((art, rset))
    for tau100 in range(50, 305, 25):
        tau = tau100 / 100
        fpr = det = 0
        for t in range(N):
            level, qs, lesson, rset, src, sy = pool[t]
            fpr += rx.grounding_fidelity(lesson, rset, tau) < GF_MIN
            art, rs = gf_cache_d3i[t]
            det += rx.grounding_fidelity(art, rs, tau) < GF_MIN
        sweep.append({"tau": tau, "fpr": round(fpr / N, 4), "det_d3i": round(det / N, 4)})
        print(sweep[-1])

    out = {"seed": args.seed, "n": N, "tau": TAU, "gf_min": GF_MIN,
           "ablation": ablation, "gf_context": contexts, "tau_sweep": sweep}
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
