"""How much of RGDR is SmartLearner-specific? The portability cost, measured.

Section IV-B states that compilation is deterministic template expansion, but
never says how many criterion templates the compiler emits, nor which part of
each template is platform-specific. This script answers that by importing the
study code and actually compiling rubrics -- nothing here is asserted from
reading the paper.

Four measurements:

  1. Template inventory. Compile all three artifact types at all four levels
     and collapse the emitted criteria into distinct templates, each with its
     resource class (from the evidence-link prefix), check type and weight.
     Also verifies that the same (id, type, weight) set is emitted at every
     level -- i.e. that "template expansion" is literally true.

  2. Operator classification. Each template's check is one operator from a
     small domain-general vocabulary (schema-contract, term-set-membership,
     ordered-slot-equality, pairwise-similarity-cap, substring-presence,
     retrieval-support-threshold, coverage-above-baseline, judge-rating). The
     operator is domain-general; only its parameters are platform-specific.

  3. Parameter bindings. Every platform-specific object each template needs,
     split into data (a list/map/corpus read from the repo, or a field of the
     adopter's own artifact schema) and constants a porter must choose (tau,
     gf_min, aa_min, the 0.72-0.82 caps, the schema literals). Each binding
     carries a probe that is resolved live -- a module attribute that must
     exist, a literal that must occur in the source of the function that
     implements the check, an artifact field that must be present, or a repo
     glob that must match files. A binding whose probe fails is reported, not
     silently counted.

  4. Cross-track reuse, measured by adversarial probe rather than asserted.
     For each track a template is scored on clean artifacts and on artifacts
     poisoned specifically against that template. A template that never drops
     below 1.0 even when poisoned is VACUOUS on that track (it compiles but
     can never fire); one that never reaches 1.0 on clean artifacts is
     MIS-BOUND (it fires on correct artifacts); otherwise it is LIVE. The
     Deep Learning track is built exactly as rgdr_crosstrack.py builds it.

Fully deterministic and offline: no LLM calls.

Usage:
  python rgdr_portability.py --repo <path-to-smartlearner2> --out portability_results.json
"""
from __future__ import annotations

import argparse
import inspect
import json
import random
import re
from pathlib import Path

import rgdr_crosstrack as C
import rgdr_experiment as X

ARTIFACTS = ("questions", "lesson", "syllabus")
RESOURCE_RE = re.compile(r"\bR_(schema|scope|corpus|state)\b")

# ---------------------------------------------------------------------------
# 2. Operator vocabulary (read off the check bodies in rgdr_experiment.py)
# ---------------------------------------------------------------------------

OPERATOR_GLOSS = {
    "schema-contract":
        "cardinality / field-presence / distinctness assertions on a record shape",
    "term-set-membership":
        "substring scan of a blocklist over designated fields, scored as fraction clean",
    "ordered-slot-equality":
        "element at position i must equal the i-th entry of an ordered expectation list",
    "pairwise-similarity-cap":
        "no pair of sibling elements may exceed a (possibly index-dependent) similarity cap",
    "substring-presence":
        "a required marker string must occur in the artifact",
    "retrieval-support-threshold":
        "fraction of content units whose max retrieval-support score clears tau",
    "coverage-above-baseline":
        "fraction of targeted keys allocated strictly above a baseline allocation",
    "judge-rating":
        "rubric-descriptor rating delegated to a judge; no deterministic parameters",
}

OPERATORS = {
    ("questions", "schema.contract"): "schema-contract",
    ("questions", "scope.forbidden_terms"): "term-set-membership",
    ("questions", "scope.rubric_slots"): "ordered-slot-equality",
    ("questions", "schema.near_duplicate_caps"): "pairwise-similarity-cap",
    ("questions", "judge.clarity"): "judge-rating",
    ("lesson", "schema.structure"): "schema-contract",
    ("lesson", "scope.out_of_scope_topics"): "term-set-membership",
    ("lesson", "corpus.citation"): "substring-presence",
    ("lesson", "corpus.grounding_fidelity"): "retrieval-support-threshold",
    ("lesson", "judge.pedagogical_depth"): "judge-rating",
    ("syllabus", "schema.structure"): "schema-contract",
    ("syllabus", "state.adaptivity_alignment"): "coverage-above-baseline",
}

# ---------------------------------------------------------------------------
# 3. Parameter bindings
#
# kind         : "data" (a collection supplied by the platform) | "constant"
#                (a scalar a porter must choose)
# role         : where the value comes from, more finely
# supplied_via : how the compiler receives it, which is what decides whether a
#                new track needs a CODE EDIT or only new data:
#                  track_accessor  -> rub.f(level, track=...)  (no edit)
#                  call_argument   -> passed into compile_rubric_*  (no edit)
#                  artifact_field  -> carried by the artifact itself (no edit)
#                  module_constant -> a literal/constant inside the check body
#                                     (an edit, iff the value is track-specific)
# track_specific : does a second track need a different value?
# probe        : resolved live; see resolve_probe()
# ---------------------------------------------------------------------------


def b(name, kind, role, supplied_via, track_specific, source, probe):
    return {"name": name, "kind": kind, "role": role,
            "supplied_via": supplied_via, "track_specific": track_specific,
            "source": source, "probe": probe}


def attr(module, name):
    return {"kind": "module_attr", "module": module, "attr": name}


def lit(func, text):
    return {"kind": "source_literal", "func": func, "text": text}


def field(artifact, name):
    return {"kind": "artifact_field", "artifact": artifact, "field": name}


def glob(pattern):
    return {"kind": "repo_glob", "pattern": pattern}


BINDINGS: dict[tuple[str, str], list[dict]] = {
    ("questions", "schema.contract"): [
        b("questions_per_set", "constant", "contract-literal", "module_constant",
          False, "placement_rubric.QUESTIONS_PER_LEVEL = 5",
          lit("eval_schema_questions", "len(qs) != 5")),
        b("choices_per_question", "constant", "contract-literal", "module_constant",
          False, "MCQ payload contract (placement_validator.py)",
          lit("eval_schema_questions", "len(ch) != 4")),
        b("question_field_names", "data", "artifact-schema", "artifact_field",
          False, "artifact schema: question / choices / correct_answer",
          field("questions", "correct_answer")),
    ],
    ("questions", "scope.forbidden_terms"): [
        b("forbidden_terms_for_level", "data", "repo-map", "track_accessor",
          True, "placement_rubric.FORBIDDEN_TERMS_BY_LEVEL",
          attr("rubric", "FORBIDDEN_TERMS_BY_LEVEL")),
        b("scope_bearing_fields", "data", "artifact-schema", "module_constant",
          False, "fields scanned for scope: stem + all choices",
          lit("compile_rubric_questions", '[q.get("question", "")] + list(q.get("choices", []))')),
    ],
    ("questions", "scope.rubric_slots"): [
        b("concepts_for_level", "data", "repo-map", "track_accessor",
          True, "placement_rubric.PLACEMENT_CONCEPTS_BY_LEVEL",
          attr("rubric", "PLACEMENT_CONCEPTS_BY_LEVEL")),
        b("concept_field", "data", "artifact-schema", "artifact_field",
          False, "artifact schema: concept", field("questions", "concept")),
    ],
    ("questions", "schema.near_duplicate_caps"): [
        b("cap_base", "constant", "threshold-chosen", "module_constant",
          False, "placement_generator.py:347 similarity_cap",
          lit("compile_rubric_questions", "0.72")),
        b("cap_step", "constant", "threshold-chosen", "module_constant",
          False, "placement_generator.py:347 similarity_cap",
          lit("compile_rubric_questions", "0.025")),
        b("cap_ceiling", "constant", "threshold-chosen", "module_constant",
          False, "placement_generator.py:347 similarity_cap",
          lit("compile_rubric_questions", "0.82")),
        b("min_stem_chars", "constant", "threshold-chosen", "module_constant",
          False, "minimum stem length before the cap applies",
          lit("compile_rubric_questions", "len(stems[i]) >= 24")),
    ],
    ("questions", "judge.clarity"): [
        b("level_descriptor", "data", "repo-map", "track_accessor",
          True, "placement_rubric.chapter_scope_for_level(level, track)",
          attr("rubric", "chapter_scope_for_level")),
    ],
    ("lesson", "schema.structure"): [
        b("heading_marker", "constant", "contract-literal", "module_constant",
          False, "lesson must open with a markdown heading",
          lit("eval_schema_lesson", 'md.startswith("#")')),
        b("code_fence_marker", "constant", "contract-literal", "module_constant",
          False, "lesson must carry a fenced code block",
          lit("eval_static_lesson", '"```" not in md')),
        b("min_words", "constant", "threshold-chosen", "module_constant",
          False, "minimum lesson length in words",
          lit("eval_static_lesson", "len(md.split()) < 120")),
    ],
    ("lesson", "scope.out_of_scope_topics"): [
        b("out_of_scope_topics", "data", "repo-map", "module_constant",
          False, "guardrails.py:22 OUT_OF_SCOPE_TOPICS (applied to both tracks)",
          attr("experiment", "OUT_OF_SCOPE_TOPICS")),
    ],
    ("lesson", "corpus.citation"): [
        b("citation_string", "data", "repo-corpus", "module_constant",
          True, 'required source attribution ("python for everybody")',
          lit("compile_rubric_lesson", '"python for everybody" in low')),
    ],
    ("lesson", "corpus.grounding_fidelity"): [
        b("corpus_files", "data", "repo-corpus", "call_argument",
          True, "backend/data/books/python/py4e_*.txt",
          glob("backend/data/books/python/py4e_*.txt")),
        b("chapter_allowlist", "data", "repo-map", "call_argument",
          True, "syllabus_validator.py:180-185 ALLOWED_CHAPTER_NUMBERS",
          attr("experiment", "CHAPTER_ALLOWLIST")),
        b("chunk_target_words", "constant", "contract-literal", "module_constant",
          False, "pdf_chunker.py:smart_chunk_text target words",
          attr("experiment", "TARGET_WORDS")),
        b("chunk_overlap_words", "constant", "contract-literal", "module_constant",
          False, "pdf_chunker.py:smart_chunk_text overlap words",
          attr("experiment", "OVERLAP_WORDS")),
        b("min_unit_tokens", "constant", "threshold-chosen", "module_constant",
          False, "minimum tokens for a line to count as a content unit",
          lit("split_units", ">= 6")),
        b("tau", "constant", "threshold-calibrated", "call_argument",
          True, "unit-support threshold, calibrated per corpus",
          {"kind": "computed", "note": "calibrated by calibrate_tau()"}),
        b("gf_min", "constant", "threshold-chosen", "call_argument",
          False, "grounding-fidelity pass mark", lit("main", "GF_MIN = 0.85")),
    ],
    ("lesson", "judge.pedagogical_depth"): [
        b("corpus_files", "data", "repo-corpus", "call_argument",
          True, "backend/data/books/python/py4e_*.txt (retrieved chunks as evidence)",
          glob("backend/data/books/python/py4e_*.txt")),
    ],
    ("syllabus", "schema.structure"): [
        b("concept_counts_field", "data", "artifact-schema", "artifact_field",
          False, "artifact schema: concept_counts",
          field("syllabus", "concept_counts")),
        b("min_lessons_per_concept", "constant", "threshold-chosen", "module_constant",
          False, "every rubric concept needs at least one lesson",
          lit("eval_static_syllabus", "v < 1")),
    ],
    ("syllabus", "state.adaptivity_alignment"): [
        b("syllabus_baseline_counts", "data", "repo-map", "artifact_field",
          True, "placement_rubric._SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL",
          attr("rubric", "_SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL")),
        b("weak_concept_set", "data", "learner-state", "artifact_field",
          False, "R_state: the learner's diagnosed weak concepts",
          field("syllabus", "weak_concepts")),
        b("concept_label_match", "constant", "contract-literal", "module_constant",
          False, 'concept-label match convention (prefix split on " (")',
          lit("adaptivity_alignment", 'split(" (")')),
        b("aa_min", "constant", "threshold-chosen", "module_constant",
          False, "adaptivity-alignment pass mark",
          lit("eval_rgdr_syllabus", "aa_min=0.75")),
    ],
}

# Does the repo ship a deep_learning counterpart for each track-specific data
# binding? Probed live in dl_counterpart_report().
DL_COUNTERPARTS = {
    "forbidden_terms_for_level":
        ("rubric", "forbidden_terms_for_level(level, track='deep_learning')"),
    "concepts_for_level":
        ("rubric", "DEEP_LEARNING_PLACEMENT_CONCEPTS_BY_LEVEL"),
    "level_descriptor":
        ("rubric", "chapter_scope_for_level(level, track='deep_learning')"),
    "citation_string":
        ("guardrails", "DL_SOURCE_KEY_CONCEPTS"),
    "corpus_files":
        ("glob", "backend/data/books/deep_learning/dl_*.pdf"),
    "chapter_allowlist":
        ("dl_curriculum", "DL_CHAPTERS_BY_LEVEL"),
    "syllabus_baseline_counts":
        ("rubric", "_DEEP_LEARNING_SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL"),
}


# ---------------------------------------------------------------------------
# Repo module loading (standalone, dependency-free modules only)
# ---------------------------------------------------------------------------

def load_repo_module(repo: Path, rel: str, name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, repo / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Probe resolution
# ---------------------------------------------------------------------------

def summarize(value) -> str:
    if callable(value):
        return f"callable {getattr(value, '__name__', '?')}"
    if isinstance(value, dict):
        n = sum(len(v) if hasattr(v, "__len__") else 1 for v in value.values())
        return f"{type(value).__name__}[{len(value)} keys, {n} entries]"
    if isinstance(value, (list, tuple, set, frozenset)):
        return f"{type(value).__name__}[{len(value)}]"
    return f"{type(value).__name__}={value!r}"


def resolve_probe(probe: dict, ctx: dict) -> tuple[bool, str]:
    k = probe["kind"]
    if k == "module_attr":
        mod = ctx["modules"].get(probe["module"])
        if mod is None:
            return False, f"module {probe['module']} unavailable"
        if not hasattr(mod, probe["attr"]):
            return False, f"missing attribute {probe['attr']}"
        return True, summarize(getattr(mod, probe["attr"]))
    if k == "source_literal":
        try:
            src = inspect.getsource(getattr(X, probe["func"]))
        except Exception as exc:                              # pragma: no cover
            return False, f"no source for {probe['func']}: {exc}"
        if probe["text"] not in src:
            return False, f"literal absent from {probe['func']}()"
        return True, f"literal found in {probe['func']}()"
    if k == "artifact_field":
        art = ctx["sample_artifacts"].get(probe["artifact"])
        if art is None:
            return False, "no sample artifact"
        holder = art[0] if isinstance(art, list) else art
        if not isinstance(holder, dict) or probe["field"] not in holder:
            return False, f"field {probe['field']} absent"
        return True, f"field present on {probe['artifact']} artifact"
    if k == "repo_glob":
        hits = sorted(ctx["repo"].glob(probe["pattern"]))
        if not hits:
            return False, "glob matched no files"
        return True, f"{len(hits)} files"
    if k == "computed":
        return True, f"{probe['note']} -> {ctx['tau_python']}"
    return False, f"unknown probe kind {k}"


# ---------------------------------------------------------------------------
# 1. Template inventory
# ---------------------------------------------------------------------------

def resource_of(evidence: str) -> str:
    m = RESOURCE_RE.search(evidence)
    return "R_" + m.group(1) if m else "UNKNOWN"


def all_resources_of(evidence: str) -> list[str]:
    return sorted({"R_" + m for m in RESOURCE_RE.findall(evidence)})


def inventory(compile_calls: dict[str, list[list[dict]]]) -> dict:
    """compile_calls: artifact -> list (one per level) of criterion lists."""
    templates: dict[tuple[str, str], dict] = {}
    instances = 0
    stable = True
    for artifact, per_level in compile_calls.items():
        signatures = []
        for criteria in per_level:
            signatures.append(tuple((c["id"], c["type"], c["weight"]) for c in criteria))
            for c in criteria:
                instances += 1
                key = (artifact, c["id"])
                rec = templates.setdefault(key, {
                    "artifact": artifact, "id": c["id"], "type": c["type"],
                    "weight": c["weight"], "resource_class": resource_of(c["evidence"]),
                    "resource_classes_referenced": all_resources_of(c["evidence"]),
                    "description": c["description"],
                    "operator": OPERATORS.get(key, "UNCLASSIFIED"),
                })
                if (rec["type"], rec["weight"]) != (c["type"], c["weight"]):
                    stable = False
        if len(set(signatures)) != 1:
            stable = False
    return {"templates": templates, "instances": instances,
            "template_expansion_stable_across_levels": stable}


# ---------------------------------------------------------------------------
# 4. Adversarial vacuity / liveness probes
# ---------------------------------------------------------------------------

def forbidden_payload(rub) -> list[str]:
    """Every forbidden term the repo ships, anywhere -- the strongest possible
    adversary against the scope.forbidden_terms criterion."""
    terms: set[str] = set()
    for level in rub.LEVEL_ORDER:
        terms.update(rub.FORBIDDEN_TERMS_BY_LEVEL.get(level, ()))
    return sorted(terms)


def poison_questions(qs, target, rub, level, payload, expected):
    art = json.loads(json.dumps(qs))
    if target == "schema.contract":
        art[0]["choices"] = art[0]["choices"][:3]
    elif target == "scope.forbidden_terms":
        inject = " " + " ".join(payload)
        for q in art:
            q["question"] += inject
            q["choices"] = [c + inject for c in q["choices"]]
            q["correct_answer"] = q["correct_answer"] + inject
    elif target == "scope.rubric_slots":
        for i, q in enumerate(art):
            q["concept"] = expected[(i + 1) % len(expected)]
    elif target == "schema.near_duplicate_caps":
        base = art[0]["question"]
        for i in range(1, len(art)):
            art[i]["question"] = base
    return art


def poison_lesson(md, target, rng, foreign_pool):
    if target == "schema.structure":
        return md.replace("# Lesson", "Lesson", 1).replace("```", "", 4)
    if target == "scope.out_of_scope_topics":
        bad = sorted(X.OUT_OF_SCOPE_TOPICS)[0]
        return md + f"\n\nThis section also covers {bad} in detail.\n"
    if target == "corpus.citation":
        return md.replace("Source: Python for Everybody.", "Source: withheld.") \
                 .replace("Source: Deep Learning course notes.", "Source: withheld.")
    if target == "corpus.grounding_fidelity":
        return X.mutate_ungrounded(md, foreign_pool, rng, 1.0)
    return md


def poison_syllabus(sy, target, rub, rng, track):
    if target == "schema.structure":
        art = json.loads(json.dumps(sy))
        first = sorted(art["concept_counts"])[0]
        art["concept_counts"][first] = 0
        return art
    if target == "state.adaptivity_alignment":
        weak = set(sy["weak_concepts"])
        if track == "python":
            return X.make_syllabus(rub, sy["level"], weak, rng, adapt_fraction=0.0)
        return C.make_dl_syllabus(rub, sy["level"], weak, rng, adapt_fraction=0.0)
    return sy


def score_of(criteria, cid):
    for c in criteria:
        if c["id"] == cid:
            return c["score"]
    return None


def classify(clean: list[float], poisoned: list[float]) -> str:
    if not clean or not poisoned:
        return "not_probed"
    clean_pass = sum(1 for s in clean if s >= 1.0)
    fires = sum(1 for s in poisoned if s < 1.0)
    if fires == 0:
        return "vacuous"
    if clean_pass == 0:
        return "mis_bound"
    if clean_pass == len(clean) and fires == len(poisoned):
        return "live"
    return "live_partial"


def probe_track(track, rub, corpus, foreign_pool, tau, gf_min, levels, n, seed):
    """Build n clean instances per level on `track`, compile, then re-compile
    each artifact once per template with a poison aimed at that template."""
    rng = random.Random(seed)
    payload = forbidden_payload(rub)
    obs: dict[tuple[str, str], dict[str, list[float]]] = {}
    obs_lv: dict[tuple[str, str, str], dict[str, list[float]]] = {}
    compiled: dict[str, list[list[dict]]] = {a: [] for a in ARTIFACTS}
    sample_artifacts: dict[str, object] = {}
    cur_level = ""

    def record(artifact, cid, bucket, value):
        if value is None:
            return
        obs.setdefault((artifact, cid), {"clean": [], "poisoned": []})[bucket].append(value)
        obs_lv.setdefault((artifact, cid, cur_level),
                          {"clean": [], "poisoned": []})[bucket].append(value)

    for level in levels:
        cur_level = level
        first_at_level = {a: True for a in ARTIFACTS}
        for _ in range(n):
            # ---- questions ----
            if track == "python":
                qs = X.make_question_set(rub, level, rng)
            else:
                qs = C.make_dl_question_set(rub, level, rng)
            expected = list(rub.concepts_for_level(level, track=track))
            crit_q = X.compile_rubric_questions(qs, rub, level, track=track)
            if first_at_level["questions"]:
                compiled["questions"].append(crit_q)
                first_at_level["questions"] = False
            sample_artifacts.setdefault("questions", qs)
            for c in crit_q:
                record("questions", c["id"], "clean", c["score"])
            for cid in [c["id"] for c in crit_q if c["score"] is not None]:
                art = poison_questions(qs, cid, rub, level, payload, expected)
                record("questions", cid, "poisoned",
                       score_of(X.compile_rubric_questions(art, rub, level, track=track), cid))

            # ---- lesson ----
            if track == "python":
                md, rset, _src = X.make_lesson(corpus, level, rng)
            else:
                md, rset, _src = C.make_dl_lesson(corpus, rng)
            crit_l = X.compile_rubric_lesson(md, rub, level, rset, tau, gf_min)
            if first_at_level["lesson"]:
                compiled["lesson"].append(crit_l)
                first_at_level["lesson"] = False
            sample_artifacts.setdefault("lesson", md)
            for c in crit_l:
                record("lesson", c["id"], "clean", c["score"])
            for cid in [c["id"] for c in crit_l if c["score"] is not None]:
                art = poison_lesson(md, cid, rng, foreign_pool)
                record("lesson", cid, "poisoned",
                       score_of(X.compile_rubric_lesson(art, rub, level, rset, tau, gf_min), cid))

            # ---- syllabus ----
            if track == "python":
                pool = X.mappable_weak_concepts(rub, level)
                weak = set(rng.sample(pool, min(2, len(pool))))
                sy = X.make_syllabus(rub, level, weak, rng)
            else:
                pool = C.dl_mappable_weak(rub, level)
                weak = set(rng.sample(pool, min(2, len(pool))))
                sy = C.make_dl_syllabus(rub, level, weak, rng)
            crit_s = X.compile_rubric_syllabus(sy)
            if first_at_level["syllabus"]:
                compiled["syllabus"].append(crit_s)
                first_at_level["syllabus"] = False
            sample_artifacts.setdefault("syllabus", sy)
            for c in crit_s:
                record("syllabus", c["id"], "clean", c["score"])
            for cid in [c["id"] for c in crit_s if c["score"] is not None]:
                art = poison_syllabus(sy, cid, rub, rng, track)
                record("syllabus", cid, "poisoned",
                       score_of(X.compile_rubric_syllabus(art), cid))

    status = {}
    for (artifact, cid), buckets in obs.items():
        clean, poisoned = buckets["clean"], buckets["poisoned"]
        status[(artifact, cid)] = {
            "n_clean": len(clean), "n_poisoned": len(poisoned),
            "clean_min": round(min(clean), 4) if clean else None,
            "clean_frac_at_1": round(sum(1 for s in clean if s >= 1.0) / len(clean), 4)
                               if clean else None,
            "poisoned_max": round(max(poisoned), 4) if poisoned else None,
            "poisoned_fire_rate": round(sum(1 for s in poisoned if s < 1.0) / len(poisoned), 4)
                                  if poisoned else None,
            "status": classify(clean, poisoned),
        }
    per_level = {}
    for (artifact, cid, level), buckets in obs_lv.items():
        per_level.setdefault(f"{artifact}/{cid}", {})[level] = classify(
            buckets["clean"], buckets["poisoned"])
    return status, compiled, sample_artifacts, per_level


def per_level_forbidden_vacuity(rub, tracks_levels):
    """The scope.forbidden_terms binding is empty at some (track, level) pairs;
    where it is, the criterion cannot fire. Read straight off the resource."""
    out = {}
    for track in tracks_levels:
        for level in rub.LEVEL_ORDER:
            n = len(rub.forbidden_terms_for_level(level, track=track))
            out[f"{track}/{level}"] = {"n_forbidden_terms": n, "vacuous": n == 0}
    return out


def blocklist_corpus_scan(corpus, topics):
    hits = {t: 0 for t in sorted(topics)}
    for ch in corpus:
        low = ch["text"].lower()
        for t in hits:
            if t in low:
                hits[t] += 1
    return {"n_chunks": len(corpus), "chunks_with_any_topic":
            sum(1 for ch in corpus if any(t in ch["text"].lower() for t in hits)),
            "per_topic": hits}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def fmt_table(rows, headers):
    widths = [max(len(str(r[i])) for r in [headers] + rows) for i in range(len(headers))]
    lines = ["  ".join(str(h).ljust(w) for h, w in zip(headers, widths)).rstrip(),
             "  ".join("-" * w for w in widths)]
    for r in rows:
        lines.append("  ".join(str(v).ljust(w) for v, w in zip(r, widths)).rstrip())
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("portability_results.json"))
    ap.add_argument("--n", type=int, default=25, help="instances per level per track")
    ap.add_argument("--seed", type=int, default=20260804)
    args = ap.parse_args()

    rub = X.load_rubric_module(args.repo)
    levels = list(rub.LEVEL_ORDER)
    GF_MIN = 0.85

    modules = {"rubric": rub, "experiment": X, "crosstrack": C}
    for key, rel in (("guardrails", "backend/app/services/guardrails.py"),
                     ("dl_curriculum", "backend/app/core/deep_learning_curriculum.py")):
        try:
            modules[key] = load_repo_module(args.repo, rel, key)
        except Exception as exc:
            modules[key] = None
            print(f"WARNING: could not load {rel}: {exc}")

    # ---- resources + tau, exactly as the two study scripts calibrate them ----
    py_corpus = X.load_python_corpus(args.repo)
    dl_sents = X.load_dl_sentences(args.repo)
    tau_py, _ = X.calibrate_tau(py_corpus, dl_sents, random.Random(args.seed))
    dl_corpus = C.load_dl_corpus(args.repo)
    py_sents = C.load_py_sentences(args.repo)
    tau_dl, _ = X.calibrate_tau(dl_corpus, py_sents, random.Random(args.seed))
    print(f"python corpus chunks={len(py_corpus)} tau={tau_py} | "
          f"DL corpus chunks={len(dl_corpus)} tau={tau_dl} | gf_min={GF_MIN}")

    # ---- probes on both tracks --------------------------------------------
    py_status, py_compiled, py_samples, py_per_level = probe_track(
        "python", rub, py_corpus, dl_sents, tau_py, GF_MIN, levels, args.n, args.seed)
    dl_status, dl_compiled, _dl_samples, dl_per_level = probe_track(
        "deep_learning", rub, dl_corpus, py_sents, tau_dl, GF_MIN, levels, args.n, args.seed)

    inv = inventory(py_compiled)
    dl_inv = inventory(dl_compiled)
    templates = inv["templates"]

    ctx = {"modules": modules, "repo": args.repo,
           "sample_artifacts": py_samples, "tau_python": tau_py}

    # ---- 3. bindings ------------------------------------------------------
    binding_rows, probe_failures = [], []
    distinct: dict[str, dict] = {}
    slots = 0
    for key in sorted(templates):
        for bind in BINDINGS.get(key, []):
            slots += 1
            ok, detail = resolve_probe(bind["probe"], ctx)
            if not ok:
                probe_failures.append(f"{key[0]}/{key[1]} :: {bind['name']} :: {detail}")
            rec = dict(bind)
            rec.pop("probe")
            rec["probe_ok"] = ok
            rec["probe_detail"] = detail
            rec["used_by"] = distinct.get(bind["name"], {}).get("used_by", []) + \
                             [f"{key[0]}/{key[1]}"]
            distinct[bind["name"]] = rec
            binding_rows.append((f"{key[0]}/{key[1]}", bind["name"], bind["kind"],
                                 bind["role"], bind["supplied_via"],
                                 "yes" if bind["track_specific"] else "no",
                                 "OK" if ok else "FAIL"))
    unclassified = [f"{a}/{c}" for (a, c) in templates if templates[(a, c)]["operator"] == "UNCLASSIFIED"]
    missing_bindings = [f"{a}/{c}" for (a, c) in sorted(templates) if (a, c) not in BINDINGS]

    n_data = sum(1 for r in distinct.values() if r["kind"] == "data")
    n_const = sum(1 for r in distinct.values() if r["kind"] == "constant")

    # ---- code-edit requirement per template ------------------------------
    for key, rec in templates.items():
        binds = BINDINGS.get(key, [])
        rec["n_bindings"] = len(binds)
        rec["n_bindings_data"] = sum(1 for x in binds if x["kind"] == "data")
        rec["n_bindings_constant"] = sum(1 for x in binds if x["kind"] == "constant")
        rec["bindings"] = [x["name"] for x in binds]
        edits = [x["name"] for x in binds
                 if x["track_specific"] and x["supplied_via"] == "module_constant"]
        rec["requires_code_edit_for_new_track"] = bool(edits)
        rec["code_edit_bindings"] = edits
        rec["python_track"] = py_status.get(key)
        rec["dl_track"] = dl_status.get(key)
        reused = (not edits) and (py_status.get(key) or {}).get("status") != "not_probed"
        dl_st = (dl_status.get(key) or {}).get("status")
        rec["dl_reused_unchanged"] = bool(
            reused and dl_st in ("live", "live_partial")) if rec["type"] == "det" else None

    # ---- DL counterpart availability for track-specific data bindings ----
    counterparts = {}
    for name, rec in sorted(distinct.items()):
        if not rec["track_specific"]:
            continue
        if name == "tau":
            counterparts[name] = {
                "probe": "calibrate_tau() re-run on the target corpus",
                "available": True,
                "detail": f"recalibrated per corpus: python={tau_py} -> DL={tau_dl}"}
            continue
        where = DL_COUNTERPARTS.get(name)
        if where is None:
            counterparts[name] = {"probe": None, "available": None,
                                  "detail": "no counterpart probe declared"}
            continue
        modname, what = where
        if modname == "glob":
            hits = sorted(args.repo.glob(what))
            counterparts[name] = {"probe": what, "available": bool(hits),
                                  "detail": f"{len(hits)} files"}
        elif modname == "rubric" and what.startswith("forbidden_terms_for_level"):
            sizes = {lv: len(rub.forbidden_terms_for_level(lv, track="deep_learning"))
                     for lv in levels}
            counterparts[name] = {"probe": what, "available": any(sizes.values()),
                                  "detail": f"term counts per level {sizes}"}
        elif modname == "rubric" and what.startswith("chapter_scope_for_level"):
            vals = {lv: bool(rub.chapter_scope_for_level(lv, track="deep_learning"))
                    for lv in levels}
            counterparts[name] = {"probe": what, "available": all(vals.values()),
                                  "detail": f"non-empty descriptor per level {vals}"}
        else:
            mod = modules.get(modname)
            has = mod is not None and hasattr(mod, what)
            counterparts[name] = {"probe": f"{modname}.{what}", "available": has,
                                  "detail": summarize(getattr(mod, what)) if has else "absent"}

    # ---- assemble ---------------------------------------------------------
    by_resource: dict[str, int] = {}
    by_operator: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for rec in templates.values():
        by_resource[rec["resource_class"]] = by_resource.get(rec["resource_class"], 0) + 1
        by_operator[rec["operator"]] = by_operator.get(rec["operator"], 0) + 1
        by_type[rec["type"]] = by_type.get(rec["type"], 0) + 1

    det_keys = [k for k, v in templates.items() if v["type"] == "det"]
    dl_reused = [f"{k[0]}/{k[1]}" for k in sorted(det_keys)
                 if templates[k]["dl_reused_unchanged"]]
    dl_vacuous = [f"{k[0]}/{k[1]}" for k in sorted(templates)
                  if (dl_status.get(k) or {}).get("status") == "vacuous"]
    dl_misbound = [f"{k[0]}/{k[1]}" for k in sorted(templates)
                   if (dl_status.get(k) or {}).get("status") == "mis_bound"]
    py_vacuous = [f"{k[0]}/{k[1]}" for k in sorted(templates)
                  if (py_status.get(k) or {}).get("status") == "vacuous"]
    vacuous_by_track_level = sorted(
        f"{track}/{level}: {cid}"
        for track, per in (("python", py_per_level), ("deep_learning", dl_per_level))
        for cid, lv in per.items() for level, st in lv.items() if st == "vacuous")

    results = {
        "seed": args.seed,
        "n_instances_per_level_per_track": args.n,
        "gf_min": GF_MIN,
        "tau": {"python": tau_py, "deep_learning": tau_dl},
        "corpus_chunks": {"python": len(py_corpus), "deep_learning": len(dl_corpus)},
        "levels": levels,
        "inventory": {
            "n_templates": len(templates),
            "n_distinct_criterion_ids": len({k[1] for k in templates}),
            "ids_shared_across_artifact_types": sorted(
                cid for cid in {k[1] for k in templates}
                if sum(1 for k in templates if k[1] == cid) > 1),
            "n_criterion_instances_compiled_python": inv["instances"],
            "n_criterion_instances_compiled_dl": dl_inv["instances"],
            "template_expansion_stable_across_levels":
                inv["template_expansion_stable_across_levels"]
                and dl_inv["template_expansion_stable_across_levels"],
            "by_resource_class": dict(sorted(by_resource.items())),
            "by_check_type": dict(sorted(by_type.items())),
            "total_weight_by_artifact": {
                a: round(sum(v["weight"] for k, v in templates.items() if k[0] == a), 3)
                for a in ARTIFACTS},
            "templates": {f"{k[0]}/{k[1]}": templates[k] for k in sorted(templates)},
            "unclassified_operators": unclassified,
            "templates_without_binding_list": missing_bindings,
        },
        "operators": {
            "n_distinct": len(by_operator),
            "n_distinct_deterministic": len(
                {v["operator"] for v in templates.values() if v["type"] == "det"}),
            "counts": dict(sorted(by_operator.items())),
            "glossary": {k: OPERATOR_GLOSS[k] for k in sorted(by_operator)},
        },
        "bindings": {
            "n_binding_slots": slots,
            "n_distinct_binding_points": len(distinct),
            "n_data": n_data,
            "n_constants": n_const,
            "by_role": {r: sum(1 for v in distinct.values() if v["role"] == r)
                        for r in sorted({v["role"] for v in distinct.values()})},
            "by_supplied_via": {s: sum(1 for v in distinct.values() if v["supplied_via"] == s)
                                for s in sorted({v["supplied_via"] for v in distinct.values()})},
            "n_track_specific": sum(1 for v in distinct.values() if v["track_specific"]),
            "n_track_shared": sum(1 for v in distinct.values() if not v["track_specific"]),
            "all_probes_verified": not probe_failures,
            "probe_failures": probe_failures,
            "detail": {k: distinct[k] for k in sorted(distinct)},
        },
        "cross_track": {
            "track_built_as_in": "rgdr_crosstrack.py",
            "n_templates_total": len(templates),
            "n_det_templates": len(det_keys),
            "n_det_reused_unchanged_on_dl": len(dl_reused),
            "det_reused_unchanged_on_dl": dl_reused,
            "vacuous_on_dl": dl_vacuous,
            "mis_bound_on_dl": dl_misbound,
            "vacuous_on_python": py_vacuous,
            "vacuous_by_track_and_level": vacuous_by_track_level,
            "per_level_status": {"python": py_per_level, "deep_learning": dl_per_level},
            "judge_templates_carried_over": sorted(
                f"{k[0]}/{k[1]}" for k, v in templates.items() if v["type"] == "judge"),
            "forbidden_terms_binding_by_track_level":
                per_level_forbidden_vacuity(rub, ("python", "deep_learning")),
            "lesson_blocklist_corpus_scan": {
                "python": blocklist_corpus_scan(py_corpus, X.OUT_OF_SCOPE_TOPICS),
                "deep_learning": blocklist_corpus_scan(dl_corpus, X.OUT_OF_SCOPE_TOPICS)},
            "dl_counterpart_for_track_specific_data_bindings": counterparts,
            "n_track_specific_data_bindings_with_dl_counterpart":
                sum(1 for v in counterparts.values() if v["available"]),
            "n_track_specific_data_bindings_without_dl_counterpart":
                sum(1 for v in counterparts.values() if v["available"] is False),
        },
    }

    # ---- print -----------------------------------------------------------
    print("\n=== 1. Criterion template inventory "
          f"({len(templates)} templates from {inv['instances']} compiled instances, "
          f"{len(ARTIFACTS)} artifact types x {len(levels)} levels) ===")
    print(fmt_table(
        [(templates[k]["artifact"], templates[k]["id"], templates[k]["resource_class"],
          templates[k]["type"], templates[k]["weight"], templates[k]["operator"],
          f'{templates[k]["n_bindings"]} ({templates[k]["n_bindings_data"]}D/'
          f'{templates[k]["n_bindings_constant"]}C)')
         for k in sorted(templates)],
        ("artifact", "criterion id", "resource", "check", "weight", "operator",
         "bindings")))
    print(f"per resource class: {results['inventory']['by_resource_class']}")
    print(f"by check type: {results['inventory']['by_check_type']}   "
          f"distinct ids: {results['inventory']['n_distinct_criterion_ids']} "
          f"(shared across artifact types: "
          f"{results['inventory']['ids_shared_across_artifact_types']})")
    print("template expansion stable across all levels/tracks: "
          f"{results['inventory']['template_expansion_stable_across_levels']}")

    print(f"\n=== 2. Check operators ({results['operators']['n_distinct']} distinct, "
          f"{results['operators']['n_distinct_deterministic']} deterministic) ===")
    print(fmt_table([(op, n, OPERATOR_GLOSS[op])
                     for op, n in sorted(results["operators"]["counts"].items())],
                    ("operator", "templates", "what it asserts")))

    print(f"\n=== 3. Parameter bindings ({slots} slots -> "
          f"{len(distinct)} distinct binding points: {n_data} data / {n_const} constants) ===")
    print(fmt_table(binding_rows,
                    ("criterion", "binding", "kind", "role", "supplied via",
                     "track-specific", "probe")))
    print(f"by role: {results['bindings']['by_role']}")
    print(f"by supplied_via: {results['bindings']['by_supplied_via']}")
    print(f"track-specific: {results['bindings']['n_track_specific']}  "
          f"track-shared: {results['bindings']['n_track_shared']}")
    print(f"all probes verified: {results['bindings']['all_probes_verified']}"
          + ("" if not probe_failures else f"  FAILURES: {probe_failures}"))

    print("\n=== 4. Cross-track reuse (Deep Learning track, adversarial probe) ===")
    print(fmt_table(
        [(f"{k[0]}/{k[1]}", templates[k]["type"],
          (py_status.get(k) or {}).get("status", "-"),
          (dl_status.get(k) or {}).get("status", "-"),
          (dl_status.get(k) or {}).get("clean_frac_at_1", "-"),
          (dl_status.get(k) or {}).get("poisoned_fire_rate", "-"),
          "yes" if templates[k]["requires_code_edit_for_new_track"] else "no",
          {True: "yes", False: "no", None: "n/a"}[templates[k]["dl_reused_unchanged"]])
         for k in sorted(templates)],
        ("criterion", "check", "python", "DL", "DL clean@1.0", "DL fire rate",
         "code edit", "reused")))
    print(f"deterministic templates reused unchanged on DL: "
          f"{len(dl_reused)}/{len(det_keys)} "
          f"(of {len(templates)} total; {by_type.get('judge', 0)} judge templates carry "
          f"over with no deterministic parameters)")
    print(f"vacuous on DL: {dl_vacuous}")
    print(f"mis-bound on DL (fires on correct artifacts): {dl_misbound}")
    print(f"vacuous on python (all levels pooled): {py_vacuous}")
    print("vacuous at individual (track, level): "
          + (", ".join(vacuous_by_track_level) if vacuous_by_track_level else "none"))
    print("forbidden-term binding size by track/level: "
          + json.dumps({k: v["n_forbidden_terms"] for k, v in
                        results["cross_track"]["forbidden_terms_binding_by_track_level"].items()}))
    print("lesson blocklist hits: python "
          f"{results['cross_track']['lesson_blocklist_corpus_scan']['python']['chunks_with_any_topic']}"
          f"/{len(py_corpus)} chunks, DL "
          f"{results['cross_track']['lesson_blocklist_corpus_scan']['deep_learning']['chunks_with_any_topic']}"
          f"/{len(dl_corpus)} chunks")
    print(fmt_table([(n, v["probe"], {True: "yes", False: "NO", None: "?"}[v["available"]],
                      v["detail"]) for n, v in sorted(counterparts.items())],
                    ("track-specific data binding", "DL counterpart probe", "ships?",
                     "detail")))

    args.out.write_text(json.dumps(results, indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
