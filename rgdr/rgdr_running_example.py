"""Running example for the journal version (R1): one beginner instance traced
through compilation, scored clean and mutated. Also times deterministic evaluation."""
import random, sys, json, time
from pathlib import Path
import rgdr_experiment as rx
repo = Path(sys.argv[1]); rng = random.Random(20260804)
rub = rx.load_rubric_module(repo); corpus = rx.load_python_corpus(repo)
level = "beginner"
qs = rx.make_question_set(rub, level, rng)
weak = set(rng.sample(rx.mappable_weak_concepts(rub, level), 2))
sy = rx.make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)
lesson, rset, src = rx.make_lesson(corpus, level, rng)
out = {"level": level, "forbidden": rub.forbidden_terms_for_level(level, track="python"),
       "slots": list(rub.concepts_for_level(level, track="python")),
       "weak": sorted(weak), "q0": qs[0], "syllabus": sy, "lesson_src": src, "rset_ids": [c.get("id", c.get("source")) for c in rset]}
show = lambda cs: [{k: c[k] for k in ("id", "type", "weight", "evidence", "score")} for c in cs]
out["q_clean"] = show(rx.compile_rubric_questions(qs, rub, level))
d1 = rx.mutate_scope_violation(qs, rub, level, rng, 1.0)
out["q_d1_stem0"] = d1[0]["question"]
out["q_d1"] = show(rx.compile_rubric_questions(d1, rub, level))
out["sy_clean"] = show(rx.compile_rubric_syllabus(sy))
d5 = rx.mutate_adaptivity_miss(sy, rub, rng, 1.0)
out["sy_d5"] = show(rx.compile_rubric_syllabus(d5)); out["sy_d5_obj"] = d5
out["l_clean"] = show(rx.compile_rubric_lesson(lesson, rub, level, rset, 1.9, 0.85))
t = time.perf_counter(); K = 200
for _ in range(K):
    rx.compile_rubric_questions(qs, rub, level); rx.compile_rubric_syllabus(sy)
    rx.compile_rubric_lesson(lesson, rub, level, rset, 1.9, 0.85)
out["ms_per_instance_all3"] = round((time.perf_counter() - t) / K * 1000, 2)
print(json.dumps(out, indent=1, default=str)[:6000])
Path("running_example.json").write_text(json.dumps(out, indent=2, default=str))
