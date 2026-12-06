"""RGDR mutation study — controlled defect-detection experiment.

Fully deterministic and offline: no LLM calls. All resources come from the
SmartLearner repository (rubrics, forbidden-term lists, corpus texts, fallback
generators), so every number in the paper is reproducible from this script.

Usage:  python rgdr_experiment.py --repo <path-to-smartlearner2> --out results.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import re
import statistics
from difflib import SequenceMatcher
from pathlib import Path

# ---------------------------------------------------------------------------
# Resource loading (R_scope from the system's rubric module, R_corpus from its
# book sources, chunked with the system's own parameters: 180 words / 30 overlap)
# ---------------------------------------------------------------------------

TARGET_WORDS = 180   # backend/data_pipeline/pdf_chunker.py:smart_chunk_text
OVERLAP_WORDS = 30

TOKEN_RE = re.compile(r"[a-zA-Z_]{3,}")


def load_rubric_module(repo: Path):
    """Import app/core/placement_rubric.py standalone (it is dependency-free)."""
    path = repo / "backend" / "app" / "core" / "placement_rubric.py"
    spec = importlib.util.spec_from_file_location("placement_rubric", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def chunk_words(text: str) -> list[str]:
    words = text.split()
    stride = TARGET_WORDS - OVERLAP_WORDS
    chunks = []
    for start in range(0, max(len(words) - OVERLAP_WORDS, 1), stride):
        window = words[start:start + TARGET_WORDS]
        if len(window) < 40:
            break
        chunks.append(" ".join(window))
    return chunks


def load_python_corpus(repo: Path) -> list[dict]:
    corpus = []
    for f in sorted((repo / "backend" / "data" / "books" / "python").glob("py4e_*.txt")):
        text = f.read_text(encoding="utf-8", errors="ignore")
        for c in chunk_words(text):
            corpus.append({"text": c, "tokens": set(TOKEN_RE.findall(c.lower())),
                           "source": f.stem})
    return corpus


def load_dl_sentences(repo: Path, max_sentences: int = 4000) -> list[str]:
    """Deep-learning track text = plausible technical prose that is NOT in the
    Python corpus; the cross-domain ungrounded pool for defect D3."""
    from pypdf import PdfReader
    sents: list[str] = []
    for f in sorted((repo / "backend" / "data" / "books" / "deep_learning").glob("dl_*.pdf")):
        try:
            reader = PdfReader(str(f))
        except Exception:
            continue
        for page in reader.pages:
            text = (page.extract_text() or "").replace("\n", " ")
            for s in re.split(r"(?<=[.!?])\s+", text):
                s = s.strip()
                if 60 <= len(s) <= 300 and len(TOKEN_RE.findall(s)) >= 8:
                    sents.append(s)
            if len(sents) >= max_sentences:
                return sents
    return sents


# ---------------------------------------------------------------------------
# Similarity / metric primitives (replicating rag_service.py scoring shape)
# ---------------------------------------------------------------------------

def unit_support(unit: str, chunks: list[dict]) -> float:
    """Token-overlap support score, maximized over chunks:
    score = |q ∩ t| / sqrt(|q|+1), i.e. normalized by the UNIT's token count.
    This adapts the platform's lexical token-overlap retrieval scoring
    (rag_service.py:293, which normalizes by the CHUNK's token count,
    |q ∩ t| / sqrt(|t|+1), to rank chunks of varying length) to unit-support
    semantics, where the natural normalizer is the unit being tested. Same
    token family and overlap statistic; different normalizer -- stated
    explicitly in the paper."""
    q = set(TOKEN_RE.findall(unit.lower()))
    if not q:
        return 0.0
    best = 0.0
    for ch in chunks:
        ov = len(q & ch["tokens"])
        if ov == 0:
            continue
        best = max(best, ov / math.sqrt(len(q) + 1))
    return best


def split_units(markdown: str) -> list[str]:
    units = []
    for line in markdown.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("```"):
            continue
        for s in re.split(r"(?<=[.!?])\s+", line):
            if len(TOKEN_RE.findall(s)) >= 6:
                units.append(s)
    return units


def grounding_fidelity(markdown: str, retrieval_set: list[dict], tau: float) -> float:
    units = split_units(markdown)
    if not units:
        return 0.0
    supported = sum(1 for u in units if unit_support(u, retrieval_set) >= tau)
    return supported / len(units)


def stem_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def set_diversity(stems: list[str]) -> float:
    if len(stems) < 2:
        return 1.0
    sims = [stem_similarity(a, b) for i, a in enumerate(stems) for b in stems[i + 1:]]
    return 1.0 - statistics.mean(sims)


# ---------------------------------------------------------------------------
# Seed artifact construction (from the system's own deterministic generators)
# ---------------------------------------------------------------------------

# Stem structures mirror backend/app/core/placement_fallback.py, widened to
# eight distinct scenario shapes so that seed sets satisfy the production
# anti-repetition requirement ("each question must use a DISTINCT scenario",
# placement_generator prompt) the way validated LLM-generated sets do.
_STEM_TEMPLATES_PY = (
    "In Python, which statement best describes {concept}?",
    "Which option correctly explains {concept}?",
    "A beginner is learning {concept}. Which answer is most accurate?",
    "When working with {concept}, which choice is correct?",
    "Your teammate asks about {concept} during code review. What do you tell them?",
    "A program using {concept} behaves unexpectedly. What is the most likely reason?",
    "To apply {concept} in a small script, what should a programmer keep in mind?",
    "What role does {concept} play in a typical PY4E-style exercise?",
)
_PY_WRONG = (
    "It means Python programs never produce runtime errors.",
    "It is only relevant for web frameworks like Django.",
    "It can only be used after learning advanced networking topics.",
    "It is unrelated to expressions, conditions, or loops.",
    "It replaces the need to test or debug your code.",
    "It is a syntax rule that applies only to class inheritance.",
    "It is not used in beginner-level Python at all.",
)
_PY_CORRECT = (
    "It focuses on the concept and applying it correctly in small Python tasks.",
    "It is a core PY4E idea used to write predictable Python programs.",
    "It helps reason about the concept while avoiding common beginner mistakes.",
)


def make_question_set(rub, level: str, rng: random.Random) -> list[dict]:
    """Seed sets are construction-time compliant with the level's scope: choice
    text is filtered against the forbidden-term list, exactly as a validated
    production set must be. (Notably, the system's own fallback pool is NOT:
    the distractor 'a syntax rule that applies only to class inheritance'
    contains 'class ', which placement_rubric forbids at the beginner tier --
    a latent inconsistency reported in the paper.)"""
    concepts = list(rub.concepts_for_level(level, track="python"))
    forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track="python")]

    def clean(pool):
        return [p for p in pool if not any(t in p.lower() for t in forbidden)]

    wrong_pool, correct_pool = clean(_PY_WRONG), clean(_PY_CORRECT)
    templates = rng.sample(_STEM_TEMPLATES_PY, k=5)   # distinct scenarios
    qs = []
    for i, concept in enumerate(concepts[:5]):
        stem = templates[i].format(concept=concept)
        correct = rng.choice(correct_pool)
        choices = rng.sample(wrong_pool, k=3) + [correct]
        rng.shuffle(choices)
        qs.append({"question": stem, "choices": choices,
                   "correct_answer": correct, "concept": concept})
    return qs


# Per-level PY4E chapter allowlist, mirrored from syllabus_validator.py:180-185
CHAPTER_ALLOWLIST = {
    "beginner": {1, 2, 3, 6},
    "intermediate": {4, 5, 7, 8, 9, 10},
    "advanced": {11, 12, 13, 14},
    "very_advanced": {15, 16},
}


def make_lesson(corpus: list[dict], level: str, rng: random.Random,
                n_chunks: int = 3):
    """Gold lesson assembled from one level-appropriate chapter's chunks ->
    grounded and in-scope by construction. Returns (markdown, retrieval_set,
    source_file)."""
    allowed = CHAPTER_ALLOWLIST[level]
    sources = sorted({c["source"] for c in corpus
                      if int(c["source"].split("_")[1]) in allowed})
    source = rng.choice(sources)
    chapter_chunks = [c for c in corpus if c["source"] == source]
    picked = rng.sample(chapter_chunks, k=min(n_chunks, len(chapter_chunks)))
    body = "\n\n".join(ch["text"] for ch in picked)
    md = (f"# Lesson ({source})\n\n## Overview\n\n{body}\n\n"
          f"```python\n# example\nprint('practice')\n```\n\n"
          f"Source: Python for Everybody.")
    return md, chapter_chunks, source


def mappable_weak_concepts(rub, level: str) -> list[str]:
    """Placement concepts that the SAME level's syllabus resource can expand.
    The complement (1 concept at intermediate, 2 at advanced, 3 at
    very_advanced) is a cross-resource mapping gap surfaced by AA compilation
    and reported in the paper."""
    pc = list(rub.concepts_for_level(level, track="python"))
    keys = list(rub._SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL[level])

    def m(c, w):
        return (w.split(" (")[0].lower() in c.lower()
                or c.split(" (")[0].lower() in w.lower())

    return [w for w in pc if any(m(c, w) for c in keys)]


def make_syllabus(rub, level: str, weak: set[str], rng: random.Random,
                  adapt_fraction: float = 1.0, invert: bool = False) -> dict:
    """Syllabus = per-rubric-concept lesson counts. Baseline counts come from
    R_scope (placement_rubric count maps). An adaptive syllabus expands weak
    concepts (+2); adapt_fraction controls how many weak concepts are honored;
    invert=True expands strong concepts instead (misdirected adaptation)."""
    baseline = dict(rub._SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL[level])
    counts = dict(baseline)

    def matches(concept: str, w: str) -> bool:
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


# ---------------------------------------------------------------------------
# Defect injection (mutation operators)
# ---------------------------------------------------------------------------

def mutate_scope_violation(qs, rub, level, rng, strength):
    """D1: inject forbidden-for-level terms (from R_scope) into stems."""
    terms = list(rub.forbidden_terms_for_level(level, track="python"))
    if not terms:
        return None
    art = json.loads(json.dumps(qs))
    k = max(1, round(strength * 3))
    for i in rng.sample(range(len(art)), k=min(k, len(art))):
        art[i]["question"] += f" (consider using {rng.choice(terms)} here)"
    return art


def mutate_wrong_level(qs, rub, level, rng, strength):
    """D2: replace questions with an off-level donor's (concept drift)."""
    order = list(rub.LEVEL_ORDER)
    other = order[(order.index(level) + 2) % len(order)]
    donor = make_question_set(rub, other, rng)
    art = json.loads(json.dumps(qs))
    k = max(1, round(strength * len(art)))
    for i in rng.sample(range(len(art)), k=min(k, len(art))):
        art[i] = donor[i]
    return art


def mutate_ungrounded(lesson, pool, rng, strength):
    """D3: replace a fraction of sentences with out-of-retrieval-set prose.
    pool = DL sentences (cross-domain) or other-chapter sentences (in-domain)."""
    units = split_units(lesson)
    k = max(1, round(strength * len(units)))
    art = lesson
    for u in rng.sample(units, k=min(k, len(units))):
        art = art.replace(u, rng.choice(pool), 1)
    return art


def mutate_duplication(qs, rng, strength):
    """D4: make later stems near-duplicates of the first stem."""
    art = json.loads(json.dumps(qs))
    base = art[0]["question"]
    k = max(1, round(strength * (len(art) - 1)))
    suffixes = [" Choose carefully.", " Pick the best option.", " Select one.",
                " Answer precisely."]
    for j, i in enumerate(range(1, 1 + min(k, len(art) - 1))):
        art[i]["question"] = base + suffixes[j % len(suffixes)]
    return art


def mutate_adaptivity_miss(sy, rub, rng, strength, invert=False):
    """D5: ignore (a fraction of) the learner's weak-concept set, or invert
    the adaptation to expand strong concepts instead."""
    return make_syllabus(rub, sy["level"], set(sy["weak_concepts"]), rng,
                         adapt_fraction=1.0 - strength, invert=invert)


def mutate_structural(qs, rng, strength):
    """D6: schema break — drop a choice or orphan the correct answer."""
    art = json.loads(json.dumps(qs))
    i = rng.randrange(len(art))
    if rng.random() < 0.5:
        art[i]["choices"] = art[i]["choices"][:3]
    else:
        art[i]["correct_answer"] = "An answer that is not among the choices."
    return art


# ---------------------------------------------------------------------------
# Evaluators: B1 schema-only, B2 static generic rubric, B3 RGDR
# ---------------------------------------------------------------------------

def eval_schema_questions(qs) -> bool:
    """B1 (flag=True means defect detected)."""
    if not isinstance(qs, list) or len(qs) != 5:
        return True
    for q in qs:
        if not q.get("question", "").strip():
            return True
        ch = q.get("choices", [])
        if len(ch) != 4 or len({c.casefold() for c in ch}) != 4:
            return True
        if q.get("correct_answer", "").strip() not in [c.strip() for c in ch]:
            return True
    return False


def eval_static_questions(qs) -> bool:
    """B2 = B1 + fixed generic rules (resource-blind), identical for every
    instance: exact-duplicate stems, minimum stem length."""
    if eval_schema_questions(qs):
        return True
    stems = [q["question"].lower().strip() for q in qs]
    if len(set(stems)) != len(stems):
        return True
    if any(len(s) < 15 for s in stems):
        return True
    return False


def eval_prod_questions(qs, rub, level, track="python") -> bool:
    """Bprod = the platform's own production placement validator, deterministic
    core, mirrored from placement_validator.py:_validate_placement_deterministic
    as deployed at study time: expected count, non-empty stems, EXACT duplicate
    stems (case-insensitive), exactly 4 choices, correct_answer in choices,
    forbidden terms scanned in STEMS ONLY, and per-slot concept equality plus
    concept membership in the level's rubric list. The near-duplicate caps live
    in the generation retry loop (placement_generator.py:347), not in post-hoc
    validation, so they are deliberately absent here."""
    if not isinstance(qs, list) or len(qs) != 5:
        return True
    expected = list(rub.concepts_for_level(level, track=track))
    allowed = set(expected)
    forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track=track)]
    seen: set[str] = set()
    for i, q in enumerate(qs):
        if not isinstance(q, dict):
            return True
        text = str(q.get("question", "")).strip()
        if not text:
            return True
        low = text.lower()
        if low in seen:
            return True
        seen.add(low)
        ch = q.get("choices", [])
        if not isinstance(ch, list) or len(ch) != 4:
            return True
        if str(q.get("correct_answer", "")).strip() not in [str(c).strip() for c in ch]:
            return True
        if any(t in low for t in forbidden):        # stem-only scan (pre-fix)
            return True
        concept = str(q.get("concept") or "").strip()
        if (i < len(expected) and concept != expected[i]) or concept not in allowed:
            return True
    return False


# Production lesson/syllabus validators enforce structural and chapter-scope
# rules (lesson_validator.py, syllabus_validator.py) on payload shapes the
# mutation-study artifacts do not carry; none of those rules are touched by
# the D3/D5 operators, so on these artifacts Bprod reduces to the schema check.
def eval_prod_lesson(md) -> bool:
    return eval_schema_lesson(md)


def eval_prod_syllabus(sy) -> bool:
    return eval_schema_syllabus(sy)


def eval_rgdr_questions(qs, rub, level) -> bool:
    """B3 = B1 + criteria compiled from R_scope and R_schema."""
    if eval_schema_questions(qs):
        return True
    expected = list(rub.concepts_for_level(level, track="python"))
    forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track="python")]
    stems = [q["question"] for q in qs]
    for i, q in enumerate(qs):
        text = (q["question"] + " " + " ".join(q["choices"])).lower()
        if any(t in text for t in forbidden):              # scope: forbidden terms
            return True
        if i < len(expected) and q.get("concept") != expected[i]:  # rubric slot
            return True
    for i in range(len(stems)):                            # slot-indexed dedup caps
        cap = min(0.82, 0.72 + i * 0.025)                  # placement_generator.py:347
        for j in range(i):
            if len(stems[i]) >= 24 and stem_similarity(stems[i], stems[j]) > cap:
                return True
    return False


def eval_schema_lesson(md) -> bool:
    return not (isinstance(md, str) and md.strip() and md.startswith("#"))


def eval_static_lesson(md) -> bool:
    if eval_schema_lesson(md):
        return True
    return len(md.split()) < 120 or "```" not in md


# Lesson-scope blocklist, mirrored from guardrails.py:22 (the system applies
# forbidden-terms-per-level to placement questions, not lesson bodies).
OUT_OF_SCOPE_TOPICS = {"asyncio", "metaclass", "c extensions", "threading internals"}


def eval_rgdr_lesson(md, rub, level, retrieval_set, tau, gf_min) -> bool:
    if eval_static_lesson(md):
        return True
    low = md.lower()
    if any(t in low for t in OUT_OF_SCOPE_TOPICS):         # scope (R_scope)
        return True
    if "python for everybody" not in low:                  # source citation (R_corpus)
        return True
    return grounding_fidelity(md, retrieval_set, tau) < gf_min


def eval_schema_syllabus(sy) -> bool:
    return not (isinstance(sy, dict) and sy.get("concept_counts"))


def eval_static_syllabus(sy) -> bool:
    if eval_schema_syllabus(sy):
        return True
    return any(v < 1 for v in sy["concept_counts"].values())


def adaptivity_alignment(sy) -> float:
    """AA = fraction of the learner's weak concepts whose lesson allocation
    exceeds the level baseline (both baseline and weak set live in R_scope /
    R_state)."""
    weak = sy["weak_concepts"]
    if not weak:
        return 1.0
    counts, base = sy["concept_counts"], sy["baseline_counts"]

    def matches(concept, w):
        return (w.split(" (")[0].lower() in concept.lower()
                or concept.split(" (")[0].lower() in w.lower())

    hit = 0
    for w in weak:
        expanded = any(counts[c] > base[c] for c in counts if matches(c, w))
        hit += expanded
    return hit / len(weak)


def eval_rgdr_syllabus(sy, aa_min=0.75) -> bool:
    if eval_static_syllabus(sy):
        return True
    return adaptivity_alignment(sy) < aa_min


# ---------------------------------------------------------------------------
# Compiled rubric objects: the weighted criterion representation of Section IV.
# Each criterion carries a description, an evidence link naming the resource
# elements it derives from, a check type (det | judge), a weight, and a score
# in [0,1]. RSS is the weighted mean; RSS_det and RSS_judge are the same mean
# restricted to each partition. This is the formalism the paper defines, made
# executable -- the earlier boolean eval_* functions are the detection view of
# the same criteria (an artifact is "detected" iff any det criterion scores <1).
# ---------------------------------------------------------------------------

def crit(cid, desc, evidence, ctype, weight, score):
    return {"id": cid, "description": desc, "evidence": evidence,
            "type": ctype, "weight": weight,
            "score": None if score is None else float(score)}


def compile_rubric_questions(qs, rub, level, track="python"):
    """rho(x, R) for a placement question set."""
    expected = list(rub.concepts_for_level(level, track=track))
    forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track=track)]
    cs = []

    ok_schema = not eval_schema_questions(qs)
    cs.append(crit("schema.contract",
                   "5 questions, 4 distinct choices, answer among choices",
                   f"R_schema: placement contract (n={len(qs)})",
                   "det", 1.0, 1.0 if ok_schema else 0.0))

    # scope: forbidden terms, scored as the fraction of clean scope-bearing
    # elements (this doubles as Scope Compliance for question sets)
    elements, violations = 0, 0
    for q in qs:
        for text in [q.get("question", "")] + list(q.get("choices", [])):
            elements += 1
            if any(t in text.lower() for t in forbidden):
                violations += 1
    sc = 1.0 - (violations / elements if elements else 0.0)
    cs.append(crit("scope.forbidden_terms",
                   f"no term forbidden at level '{level}' appears in any field",
                   f"R_scope: forbidden_terms_for_level({level}) = {len(forbidden)} terms",
                   "det", 2.0, sc))

    hits = sum(1 for i, q in enumerate(qs)
               if i < len(expected) and q.get("concept") == expected[i])
    cs.append(crit("scope.rubric_slots",
                   "each question fills its ordered rubric slot",
                   f"R_scope: concepts_for_level({level}) = {len(expected)} slots",
                   "det", 1.5, hits / len(expected) if expected else 1.0))

    stems = [q.get("question", "") for q in qs]
    pairs = viol = 0
    for i in range(len(stems)):
        cap = min(0.82, 0.72 + i * 0.025)
        for j in range(i):
            pairs += 1
            if len(stems[i]) >= 24 and stem_similarity(stems[i], stems[j]) > cap:
                viol += 1
    cs.append(crit("schema.near_duplicate_caps",
                   "no stem pair exceeds its slot-indexed similarity cap",
                   "R_schema: production caps 0.72-0.82",
                   "det", 1.5, 1.0 - (viol / pairs if pairs else 0.0)))

    cs.append(crit("judge.clarity",
                   "each stem is unambiguous and answerable from the stem alone",
                   "R_scope: level descriptor; artifact stems",
                   "judge", 1.0, None))
    return cs


def compile_rubric_lesson(md, rub, level, retrieval_set, tau, gf_min):
    cs = []
    cs.append(crit("schema.structure", "markdown lesson with heading and code block",
                   "R_schema: lesson contract", "det", 1.0,
                   0.0 if eval_static_lesson(md) else 1.0))
    low = md.lower() if isinstance(md, str) else ""
    n_topics = len(OUT_OF_SCOPE_TOPICS)
    bad = sum(1 for t in OUT_OF_SCOPE_TOPICS if t in low)
    cs.append(crit("scope.out_of_scope_topics", "no out-of-scope topic is discussed",
                   f"R_scope: lesson blocklist ({n_topics} topics)", "det", 1.5,
                   1.0 - bad / n_topics))
    cs.append(crit("corpus.citation", "the lesson cites its source book",
                   "R_corpus: source attribution", "det", 1.0,
                   1.0 if "python for everybody" in low else 0.0))
    gf = grounding_fidelity(md, retrieval_set, tau)
    cs.append(crit("corpus.grounding_fidelity",
                   f"every content unit is supported by the instance retrieval set (GF>={gf_min})",
                   f"R_corpus: {len(retrieval_set)} chunks, tau={tau}", "det", 2.5, gf))
    cs.append(crit("judge.pedagogical_depth",
                   "the explanation builds understanding, not just definitions",
                   "R_corpus: retrieved chunks", "judge", 1.0, None))
    return cs


def compile_rubric_syllabus(sy):
    cs = []
    cs.append(crit("schema.structure", "syllabus carries per-concept lesson counts",
                   "R_schema: syllabus contract", "det", 1.0,
                   0.0 if eval_static_syllabus(sy) else 1.0))
    cs.append(crit("state.adaptivity_alignment",
                   "each weak concept receives coverage above the level baseline",
                   f"R_state: weak concepts {sy.get('weak_concepts')}; "
                   f"R_scope: baseline allocation", "det", 2.5,
                   adaptivity_alignment(sy)))
    return cs


def rss(criteria, partition=None):
    """Weighted mean criterion score. partition: None | 'det' | 'judge'.
    Judge criteria with score None (unscored in the deterministic study) are
    excluded rather than imputed."""
    sel = [c for c in criteria
           if (partition is None or c["type"] == partition) and c["score"] is not None]
    tw = sum(c["weight"] for c in sel)
    return sum(c["weight"] * c["score"] for c in sel) / tw if tw else float("nan")


def scope_compliance(qs, rub, level, track="python"):
    """SC = 1 - violations / scope-bearing elements (Section IV-C3)."""
    forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track=track)]
    elements = violations = 0
    for q in qs:
        for text in [q.get("question", "")] + list(q.get("choices", [])):
            elements += 1
            if any(t in text.lower() for t in forbidden):
                violations += 1
    return 1.0 - (violations / elements) if elements else 1.0


# ---------------------------------------------------------------------------
# Calibration and AUROC
# ---------------------------------------------------------------------------

def auroc(pos: list[float], neg: list[float]) -> float:
    """P(score_pos > score_neg) by pairwise comparison (ties = 0.5)."""
    wins = ties = 0
    for p in pos:
        for n in neg:
            if p > n:
                wins += 1
            elif p == n:
                ties += 1
    total = len(pos) * len(neg)
    return (wins + 0.5 * ties) / total if total else float("nan")


def calibrate_tau(corpus, dl_sents, rng, n=400):
    """Unit-level calibration against the instance retrieval set (one chapter):
    grounded = sentences from the chapter's own chunks; cross-domain = DL text;
    in-domain = sentences from *other* chapters of the same book."""
    sources = sorted({c["source"] for c in corpus})
    grounded, cross, indomain = [], [], []
    for _ in range(n):
        src = rng.choice(sources)
        rset = [c for c in corpus if c["source"] == src]
        own_units = [u for c in rset[:20] for u in split_units(c["text"]) if len(u) >= 60]
        other = [c for c in corpus if c["source"] != src]
        other_units = [u for c in rng.sample(other, k=10)
                       for u in split_units(c["text"]) if len(u) >= 60]
        if own_units:
            grounded.append(unit_support(rng.choice(own_units), rset))
        if dl_sents:
            cross.append(unit_support(rng.choice(dl_sents), rset))
        if other_units:
            indomain.append(unit_support(rng.choice(other_units), rset))
    best_tau, best_acc = 0.0, 0.0
    for tau in [x / 100 for x in range(20, 320, 5)]:
        tpr = sum(1 for g in grounded if g >= tau) / len(grounded)
        tnr = sum(1 for u in cross if u < tau) / len(cross)
        acc = (tpr + tnr) / 2
        if acc > best_acc:
            best_acc, best_tau = acc, tau
    stats = {
        "auroc_units_cross_domain": round(auroc(grounded, cross), 4),
        "auroc_units_in_domain": round(auroc(grounded, indomain), 4),
        "balanced_acc_cross": round(best_acc, 4),
        "grounded_mean": round(statistics.mean(grounded), 3),
        "cross_domain_mean": round(statistics.mean(cross), 3),
        "in_domain_mean": round(statistics.mean(indomain), 3),
        "n": n,
    }
    return best_tau, stats


# ---------------------------------------------------------------------------
# Main experiment
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("results.json"))
    ap.add_argument("--n", type=int, default=200, help="trials per condition")
    ap.add_argument("--seed", type=int, default=20260804)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    rub = load_rubric_module(args.repo)
    corpus = load_python_corpus(args.repo)
    dl_sents = load_dl_sentences(args.repo)
    print(f"corpus chunks={len(corpus)}  dl sentences={len(dl_sents)}")

    tau, calib = calibrate_tau(corpus, dl_sents, rng)
    print(f"calibrated tau={tau}  {calib}")
    GF_MIN = 0.85

    levels = list(rub.LEVEL_ORDER)
    N = args.n
    strengths = [0.25, 0.5, 1.0]
    results = {"seed": args.seed, "n_per_condition": N, "tau": tau,
               "gf_min": GF_MIN, "calibration": calib,
               "corpus_chunks": len(corpus),
               "detection": {}, "false_positives": {}, "metric_auroc": {},
               "metric_means": {}}

    # --- clean artifacts + false positive rates ---------------------------
    fp = {"B1": 0, "B2": 0, "Bprod": 0, "B3": 0}
    gf_clean, sd_clean, aa_clean = [], [], []
    rss_q_clean, rss_l_clean, rss_s_clean, sc_clean = [], [], [], []
    clean_pool = []
    for t in range(N):
        level = levels[t % 4]
        qs = make_question_set(rub, level, rng)
        lesson, rset, _src = make_lesson(corpus, level, rng)
        weak = set(rng.sample(mappable_weak_concepts(rub, level), 2))
        sy = make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)
        clean_pool.append((level, qs, lesson, rset, sy))
        fp["B1"] += (eval_schema_questions(qs) or eval_schema_lesson(lesson)
                     or eval_schema_syllabus(sy))
        fp["B2"] += (eval_static_questions(qs) or eval_static_lesson(lesson)
                     or eval_static_syllabus(sy))
        fp["Bprod"] += (eval_prod_questions(qs, rub, level)
                        or eval_prod_lesson(lesson) or eval_prod_syllabus(sy))
        fp["B3"] += (eval_rgdr_questions(qs, rub, level)
                     or eval_rgdr_lesson(lesson, rub, level, rset, tau, GF_MIN)
                     or eval_rgdr_syllabus(sy))
        gf_clean.append(grounding_fidelity(lesson, rset, tau))
        sd_clean.append(set_diversity([q["question"] for q in qs]))
        aa_clean.append(adaptivity_alignment(sy))
        rss_q_clean.append(rss(compile_rubric_questions(qs, rub, level), "det"))
        rss_l_clean.append(rss(compile_rubric_lesson(
            lesson, rub, level, rset, tau, GF_MIN), "det"))
        rss_s_clean.append(rss(compile_rubric_syllabus(sy), "det"))
        sc_clean.append(scope_compliance(qs, rub, level))
    results["false_positives"] = {k: round(v / N, 4) for k, v in fp.items()}
    results["metric_means"]["clean"] = {
        "GF": round(statistics.mean(gf_clean), 3),
        "SD": round(statistics.mean(sd_clean), 3),
        "AA": round(statistics.mean(aa_clean), 3),
        "SC": round(statistics.mean(sc_clean), 3),
        "RSS_det_questions": round(statistics.mean(rss_q_clean), 3),
        "RSS_det_lesson": round(statistics.mean(rss_l_clean), 3),
        "RSS_det_syllabus": round(statistics.mean(rss_s_clean), 3)}
    print(f"FPR: {results['false_positives']}  "
          f"clean means: {results['metric_means']['clean']}")

    # in-domain drift pool: sentences from other chapters, per lesson source
    by_source: dict[str, list[str]] = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in split_units(c["text"]) if 60 <= len(u) <= 300)

    def indomain_pool(src):
        pool = []
        for s, units in by_source.items():
            if s != src:
                pool.extend(units)
        return pool

    # --- defect detection --------------------------------------------------
    def run_condition(defect, strength):
        det = {"B1": 0, "B2": 0, "Bprod": 0, "B3": 0}
        scores = []
        rss_scores, sc_scores = [], []
        n_valid = 0
        for t in range(N):
            level, qs, lesson, rset, sy = clean_pool[t]
            if defect == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    continue  # very_advanced has an empty forbidden list
                art = mutate_scope_violation(qs, rub, level, rng, strength)
                det["B1"] += eval_schema_questions(art)
                det["B2"] += eval_static_questions(art)
                det["Bprod"] += eval_prod_questions(art, rub, level)
                det["B3"] += eval_rgdr_questions(art, rub, level)
                rss_scores.append(rss(compile_rubric_questions(art, rub, level), "det"))
                sc_scores.append(scope_compliance(art, rub, level))
            elif defect == "D2":
                art = mutate_wrong_level(qs, rub, level, rng, strength)
                det["B1"] += eval_schema_questions(art)
                det["B2"] += eval_static_questions(art)
                det["Bprod"] += eval_prod_questions(art, rub, level)
                det["B3"] += eval_rgdr_questions(art, rub, level)
                rss_scores.append(rss(compile_rubric_questions(art, rub, level), "det"))
                sc_scores.append(scope_compliance(art, rub, level))
            elif defect in ("D3x", "D3i"):
                pool = dl_sents if defect == "D3x" else indomain_pool(rset[0]["source"])
                art = mutate_ungrounded(lesson, pool, rng, strength)
                det["B1"] += eval_schema_lesson(art)
                det["B2"] += eval_static_lesson(art)
                det["Bprod"] += eval_prod_lesson(art)
                det["B3"] += eval_rgdr_lesson(art, rub, level, rset, tau, GF_MIN)
                scores.append(grounding_fidelity(art, rset, tau))
                rss_scores.append(rss(compile_rubric_lesson(
                    art, rub, level, rset, tau, GF_MIN), "det"))
            elif defect == "D4":
                art = mutate_duplication(qs, rng, strength)
                det["B1"] += eval_schema_questions(art)
                det["B2"] += eval_static_questions(art)
                det["Bprod"] += eval_prod_questions(art, rub, level)
                det["B3"] += eval_rgdr_questions(art, rub, level)
                scores.append(set_diversity([q["question"] for q in art]))
                rss_scores.append(rss(compile_rubric_questions(art, rub, level), "det"))
                sc_scores.append(scope_compliance(art, rub, level))
            elif defect in ("D5", "D5inv"):
                art = mutate_adaptivity_miss(sy, rub, rng, strength,
                                             invert=(defect == "D5inv"))
                det["B1"] += eval_schema_syllabus(art)
                det["B2"] += eval_static_syllabus(art)
                det["Bprod"] += eval_prod_syllabus(art)
                det["B3"] += eval_rgdr_syllabus(art)
                scores.append(adaptivity_alignment(art))
                rss_scores.append(rss(compile_rubric_syllabus(art), "det"))
            elif defect == "D6":
                art = mutate_structural(qs, rng, strength)
                det["B1"] += eval_schema_questions(art)
                det["B2"] += eval_static_questions(art)
                det["Bprod"] += eval_prod_questions(art, rub, level)
                det["B3"] += eval_rgdr_questions(art, rub, level)
                rss_scores.append(rss(compile_rubric_questions(art, rub, level), "det"))
                sc_scores.append(scope_compliance(art, rub, level))
            n_valid += 1
        return ({k: round(v / n_valid, 4) for k, v in det.items()} if n_valid else {},
                scores, n_valid, rss_scores, sc_scores)

    metric_for = {"D3x": ("GF_cross", gf_clean), "D3i": ("GF_indomain", gf_clean),
                  "D4": ("SD", sd_clean), "D5": ("AA", aa_clean),
                  "D5inv": ("AA_inverted", aa_clean)}
    plan = {
        "D1": strengths, "D2": strengths, "D3x": strengths, "D3i": strengths,
        "D4": strengths, "D5": [0.5, 1.0], "D5inv": [1.0], "D6": [1.0],
    }
    for defect, s_list in plan.items():
        results["detection"][defect] = {}
        for strength in s_list:
            det, scores, n_valid, rss_scores, sc_scores = run_condition(defect, strength)
            results["detection"][defect][str(strength)] = {**det, "n": n_valid}
            if rss_scores:
                results.setdefault("rss_det", {}).setdefault(defect, {})[str(strength)] =                     round(statistics.mean(rss_scores), 3)
            if sc_scores:
                results.setdefault("sc", {}).setdefault(defect, {})[str(strength)] =                     round(statistics.mean(sc_scores), 3)
            if defect in metric_for and scores:
                mname, clean_scores = metric_for[defect]
                results["metric_auroc"].setdefault(mname, {})[str(strength)] = round(
                    auroc(clean_scores, scores), 4)
                results["metric_means"].setdefault(mname, {})[str(strength)] = round(
                    statistics.mean(scores), 3)
            print(f"{defect} s={strength}: {det} (n={n_valid})")

    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
