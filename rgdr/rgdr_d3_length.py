"""R2 #9: token-length distributions of original vs donor units in D3, and a
length-matched D3 rerun (donor within +-20% of the replaced unit's tokens)."""
import random, statistics as st, sys, json
from pathlib import Path
import rgdr_experiment as rx

repo = Path(sys.argv[1]); rng = random.Random(20260804)
rub = rx.load_rubric_module(repo); corpus = rx.load_python_corpus(repo)
dl = rx.load_dl_sentences(repo); levels = list(rub.LEVEL_ORDER)
TAU, GF_MIN, N = 1.9, 0.85, 200
ntok = lambda u: len(set(rx.TOKEN_RE.findall(u.lower())))
by_source = {}
for c in corpus:
    by_source.setdefault(c["source"], []).extend(
        u for u in rx.split_units(c["text"]) if 60 <= len(u) <= 300)
def auc(neg, pos):  # P(mutated GF < clean GF)
    s = sum((p < n) + 0.5 * (p == n) for p in pos for n in neg)
    return s / (len(pos) * len(neg))
orig, dx, di = [], [ntok(u) for u in dl], []
res = {}
pool = []
for t in range(N):
    lesson, rset, src = rx.make_lesson(corpus, levels[t % 4], rng)
    pool.append((lesson, rset, src))
    orig += [ntok(u) for u in rx.split_units(lesson)]
for s, units in by_source.items():
    di += [ntok(u) for u in units]
q = lambda xs: [round(st.quantiles(xs, n=4)[i], 1) for i in range(3)]
res["tokens_quartiles"] = {"original": q(orig), "donor_in_domain": q(di), "donor_cross": q(dx)}
res["tokens_mean"] = {"original": round(st.mean(orig), 1), "donor_in_domain": round(st.mean(di), 1), "donor_cross": round(st.mean(dx), 1)}
def matched_mutate(lesson, donors, s):
    units = rx.split_units(lesson); k = max(1, round(s * len(units))); art = lesson
    for u in rng.sample(units, k=min(k, len(units))):
        n = ntok(u); cand = [d for d in donors if abs(ntok(d) - n) <= max(1, 0.2 * n)] or donors
        art = art.replace(u, rng.choice(cand), 1)
    return art
for name in ("D3i", "D3x"):
    for s in (0.25, 0.5):
        clean, mut = [], []
        for lesson, rset, src in pool:
            donors = dl if name == "D3x" else [u for k2, v in by_source.items() if k2 != src for u in v]
            clean.append(rx.grounding_fidelity(lesson, rset, TAU))
            mut.append(rx.grounding_fidelity(matched_mutate(lesson, donors, s), rset, TAU))
        res[f"{name}_matched_s{s}"] = {"det": round(sum(m < GF_MIN for m in mut) / N, 3),
            "fpr": round(sum(c < GF_MIN for c in clean) / N, 3), "auroc": round(auc(clean, mut), 3)}
print(json.dumps(res, indent=1))
Path("d3_length_results.json").write_text(json.dumps(res, indent=2))
