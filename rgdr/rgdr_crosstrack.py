"""Cross-track replication: re-run the mutation study on the Deep Learning
track, whose resources (rubric concepts, syllabus allocations, corpus) are
entirely disjoint from the Python track used in the core study.

Turns the paper's "cross-domain validation remains future work" into a
measured result. Note the DL track ships no forbidden-term lists, so D1
(scope violation via forbidden terms) is not applicable there; the remaining
five defect classes replicate.

Usage:
  python rgdr_crosstrack.py --repo <path-to-smartlearner2> --out crosstrack_results.json
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X

TRACK = "deep_learning"

_STEM_TEMPLATES_DL = (
    "In deep learning, which statement best describes {concept}?",
    "Which option correctly explains {concept}?",
    "A student is studying {concept}. Which answer is most accurate?",
    "When working with {concept}, which choice is correct?",
    "Your teammate asks about {concept} in a model review. What do you tell them?",
    "A model involving {concept} behaves unexpectedly. What is the most likely reason?",
    "To apply {concept} in a small experiment, what should a practitioner keep in mind?",
    "What role does {concept} play in a typical deep learning workflow?",
)
_DL_WRONG = (
    "It guarantees a model will never overfit its training data.",
    "It is only relevant when deploying models to mobile devices.",
    "It removes the need to hold out any validation data.",
    "It is unrelated to parameters, gradients, or loss.",
    "It replaces the need to evaluate a model at all.",
    "It applies only to unsupervised clustering methods.",
    "It is not used in introductory deep learning at all.",
)
_DL_CORRECT = (
    "It focuses on the concept and applying it correctly in small modelling tasks.",
    "It is a core idea used to train and reason about neural networks.",
    "It helps reason about the concept while avoiding common beginner mistakes.",
)


def load_dl_corpus(repo: Path) -> list[dict]:
    """Chunk the DL lecture slides with the platform's own parameters."""
    from pypdf import PdfReader
    corpus = []
    for f in sorted((repo / "backend" / "data" / "books" / "deep_learning").glob("dl_*.pdf")):
        try:
            reader = PdfReader(str(f))
        except Exception:
            continue
        text = " ".join((p.extract_text() or "").replace("\n", " ") for p in reader.pages)
        for c in X.chunk_words(text):
            corpus.append({"text": c, "tokens": set(X.TOKEN_RE.findall(c.lower())),
                           "source": f.stem})
    return corpus


def load_py_sentences(repo: Path, max_sentences: int = 4000) -> list[str]:
    """Python prose = the cross-domain ungrounded pool for the DL track."""
    sents: list[str] = []
    for f in sorted((repo / "backend" / "data" / "books" / "python").glob("py4e_*.txt")):
        text = f.read_text(encoding="utf-8", errors="ignore").replace("\n", " ")
        for s in re.split(r"(?<=[.!?])\s+", text):
            s = s.strip()
            if 60 <= len(s) <= 300 and len(X.TOKEN_RE.findall(s)) >= 8:
                sents.append(s)
        if len(sents) >= max_sentences:
            break
    return sents


def make_dl_question_set(rub, level, rng):
    concepts = list(rub.concepts_for_level(level, track=TRACK))
    templates = rng.sample(_STEM_TEMPLATES_DL, k=5)
    qs = []
    for i, concept in enumerate(concepts[:5]):
        correct = rng.choice(_DL_CORRECT)
        choices = rng.sample(_DL_WRONG, k=3) + [correct]
        rng.shuffle(choices)
        qs.append({"question": templates[i].format(concept=concept),
                   "choices": choices, "correct_answer": correct, "concept": concept})
    return qs


def make_dl_lesson(corpus, rng, n_chunks=3):
    sources = sorted({c["source"] for c in corpus})
    source = rng.choice(sources)
    chapter_chunks = [c for c in corpus if c["source"] == source]
    picked = rng.sample(chapter_chunks, k=min(n_chunks, len(chapter_chunks)))
    body = "\n\n".join(ch["text"] for ch in picked)
    md = (f"# Lesson ({source})\n\n## Overview\n\n{body}\n\n"
          f"```python\n# example\nprint('practice')\n```\n\n"
          f"Source: Deep Learning course notes.")
    return md, chapter_chunks, source


def dl_baseline_counts(rub, level):
    return dict(rub._DEEP_LEARNING_SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL[level])


def make_dl_syllabus(rub, level, weak, rng, adapt_fraction=1.0, invert=False):
    baseline = dl_baseline_counts(rub, level)
    counts = dict(baseline)

    def matches(concept, w):
        return (w.split(" (")[0].lower() in concept.lower()
                or concept.split(" (")[0].lower() in w.lower())

    weak_list = sorted(weak)
    honored = weak_list[: round(adapt_fraction * len(weak_list))]
    for c in counts:
        is_weak = any(matches(c, w) for w in weak_list)
        is_honored = any(matches(c, w) for w in honored)
        if invert:
            counts[c] = counts[c] + 2 if not is_weak else counts[c]
        elif is_honored:
            counts[c] = counts[c] + 2
    return {"level": level, "weak_concepts": weak_list,
            "concept_counts": counts, "baseline_counts": baseline}


def dl_mappable_weak(rub, level):
    pc = list(rub.concepts_for_level(level, track=TRACK))
    keys = list(dl_baseline_counts(rub, level))

    def m(c, w):
        return (w.split(" (")[0].lower() in c.lower()
                or c.split(" (")[0].lower() in w.lower())

    return [w for w in pc if any(m(c, w) for c in keys)]


def eval_rgdr_dl_questions(qs, rub, level) -> bool:
    if X.eval_schema_questions(qs):
        return True
    expected = list(rub.concepts_for_level(level, track=TRACK))
    stems = [q["question"] for q in qs]
    for i, q in enumerate(qs):
        if i < len(expected) and q.get("concept") != expected[i]:
            return True
    for i in range(len(stems)):
        cap = min(0.82, 0.72 + i * 0.025)
        for j in range(i):
            if len(stems[i]) >= 24 and X.stem_similarity(stems[i], stems[j]) > cap:
                return True
    return False


def eval_rgdr_dl_lesson(md, retrieval_set, tau, gf_min) -> bool:
    if X.eval_static_lesson(md):
        return True
    if "deep learning course notes" not in md.lower():
        return True
    return X.grounding_fidelity(md, retrieval_set, tau) < gf_min


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("crosstrack_results.json"))
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20260804)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    rub = X.load_rubric_module(args.repo)
    corpus = load_dl_corpus(args.repo)
    py_sents = load_py_sentences(args.repo)
    print(f"DL corpus chunks={len(corpus)}  python distractor sentences={len(py_sents)}")

    tau, calib = X.calibrate_tau(corpus, py_sents, rng)
    print(f"calibrated tau={tau} {calib}")
    GF_MIN = 0.85
    levels = list(rub.LEVEL_ORDER)

    by_source = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)

    def indomain_pool(src):
        return [u for s, us in by_source.items() if s != src for u in us]

    pool, fp = [], {"B1": 0, "B2": 0, "Bprod": 0, "B3": 0}
    gf_clean, sd_clean, aa_clean = [], [], []
    for t in range(args.n):
        level = levels[t % 4]
        qs = make_dl_question_set(rub, level, rng)
        lesson, rset, _ = make_dl_lesson(corpus, rng)
        mappable = dl_mappable_weak(rub, level)
        weak = set(rng.sample(mappable, min(2, len(mappable))))
        sy = make_dl_syllabus(rub, level, weak, rng)
        pool.append((level, qs, lesson, rset, sy))
        fp["B1"] += (X.eval_schema_questions(qs) or X.eval_schema_lesson(lesson)
                     or X.eval_schema_syllabus(sy))
        fp["B2"] += (X.eval_static_questions(qs) or X.eval_static_lesson(lesson)
                     or X.eval_static_syllabus(sy))
        fp["Bprod"] += (X.eval_prod_questions(qs, rub, level, track=TRACK)
                        or X.eval_prod_lesson(lesson) or X.eval_prod_syllabus(sy))
        fp["B3"] += (eval_rgdr_dl_questions(qs, rub, level)
                     or eval_rgdr_dl_lesson(lesson, rset, tau, GF_MIN)
                     or X.eval_rgdr_syllabus(sy))
        gf_clean.append(X.grounding_fidelity(lesson, rset, tau))
        sd_clean.append(X.set_diversity([q["question"] for q in qs]))
        aa_clean.append(X.adaptivity_alignment(sy))

    results = {"track": TRACK, "seed": args.seed, "n": args.n, "tau": tau,
               "corpus_chunks": len(corpus), "calibration": calib,
               "false_positives": {k: round(v / args.n, 4) for k, v in fp.items()},
               "clean_means": {"GF": round(statistics.mean(gf_clean), 3),
                               "SD": round(statistics.mean(sd_clean), 3),
                               "AA": round(statistics.mean(aa_clean), 3)},
               "detection": {}, "metric_auroc": {}}
    print(f"FPR {results['false_positives']}  clean {results['clean_means']}")

    for defect in ("D2", "D3x", "D3i", "D4", "D5", "D5inv", "D6"):
        det = {"B1": 0, "B2": 0, "Bprod": 0, "B3": 0}
        scores = []
        for level, qs, lesson, rset, sy in pool:
            if defect == "D2":
                order = levels
                other = order[(order.index(level) + 2) % len(order)]
                donor = make_dl_question_set(rub, other, rng)
                art = json.loads(json.dumps(qs))
                for i in range(len(art)):
                    art[i] = donor[i]
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level, track=TRACK)
                det["B3"] += eval_rgdr_dl_questions(art, rub, level)
            elif defect in ("D3x", "D3i"):
                p = py_sents if defect == "D3x" else indomain_pool(rset[0]["source"])
                art = X.mutate_ungrounded(lesson, p, rng, 1.0)
                det["B1"] += X.eval_schema_lesson(art)
                det["B2"] += X.eval_static_lesson(art)
                det["Bprod"] += X.eval_prod_lesson(art)
                det["B3"] += eval_rgdr_dl_lesson(art, rset, tau, GF_MIN)
                scores.append(X.grounding_fidelity(art, rset, tau))
            elif defect == "D4":
                art = X.mutate_duplication(qs, rng, 1.0)
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level, track=TRACK)
                det["B3"] += eval_rgdr_dl_questions(art, rub, level)
                scores.append(X.set_diversity([q["question"] for q in art]))
            elif defect in ("D5", "D5inv"):
                art = make_dl_syllabus(rub, sy["level"], set(sy["weak_concepts"]), rng,
                                       adapt_fraction=0.0, invert=(defect == "D5inv"))
                det["B1"] += X.eval_schema_syllabus(art)
                det["B2"] += X.eval_static_syllabus(art)
                det["Bprod"] += X.eval_prod_syllabus(art)
                det["B3"] += X.eval_rgdr_syllabus(art)
                scores.append(X.adaptivity_alignment(art))
            elif defect == "D6":
                art = X.mutate_structural(qs, rng, 1.0)
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level, track=TRACK)
                det["B3"] += eval_rgdr_dl_questions(art, rub, level)
        results["detection"][defect] = {k: round(v / args.n, 4) for k, v in det.items()}
        if scores:
            clean = {"D3x": gf_clean, "D3i": gf_clean, "D4": sd_clean,
                     "D5": aa_clean, "D5inv": aa_clean}[defect]
            results["metric_auroc"][defect] = round(X.auroc(clean, scores), 4)
        print(f"{defect}: {results['detection'][defect]}"
              + (f" AUROC={results['metric_auroc'][defect]}" if scores else ""))

    results["note"] = ("D1 (forbidden-term scope violation) is not applicable: the "
                       "deep_learning track ships no forbidden-term lists.")
    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
