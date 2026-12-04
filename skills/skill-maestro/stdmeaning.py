#!/usr/bin/env python3
"""stdmeaning.py: the meaning reading with the standard library only (no numpy, no fastembed, no network).

It is a weaker stand-in, not fastembed: every skill is read "from what it is for" (meaning.skill_texts), words are
stemmed, and each word gets a 256-number vector by RANDOM INDEXING: its own fixed hashed sparse vector (sha256, so no
unseeded randomness) plus BETA times the hashed vectors of the words it shares a skill text with, idf weighted. Words
that live in the same skills ("merge", "branch", "PR") end up close; a skill or a task is the idf-weighted sum of its
words, ranked by cosine. The model is cached in the state folder, keyed by a hash of the skill texts.

    python -I -B stdmeaning.py search "merge the pull request" [-k 5] [--root DIR]
    python -I -B stdmeaning.py eval [probes.tsv ...]     # words alone vs stdlib meaning vs fused, on one pool
    python -I -B stdmeaning.py --selftest
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIM, NNZ, BETA, VERSION = 256, 8, 1.0, 1
STOP = set("a an the and or of to in on for with at by from is are was be it this that these those as into my me i we "
           "you your our their its do does did can will would should could use used using when what which how not no "
           "but if then so than also any all each per via about over under up out one more most other such only".split())


def stem(w: str) -> str:
    for suf in ("ations", "ation", "ing", "ies", "ed", "es", "ly", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[:-len(suf)] + ("y" if suf == "ies" else "")
    return w


def toks(text: str) -> list[str]:
    return [stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP and len(w) > 1]


def _idx(term: str) -> list[tuple[int, int]]:
    d = hashlib.sha256(term.encode()).digest()
    return [(int.from_bytes(d[2 * i:2 * i + 2], "big") % DIM, 1 if d[16 + i] & 1 else -1) for i in range(NNZ)]


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _text_hash(texts: dict[str, str]) -> str:
    h = hashlib.sha256(f"v{VERSION}|{DIM}|{NNZ}|{BETA}".encode())
    for n in sorted(texts):
        h.update(n.encode() + b"\0" + texts[n].encode() + b"\0")
    return h.hexdigest()[:16]


def build(texts: dict[str, str]) -> dict:
    docs = {n: toks(t) for n, t in texts.items()}
    df: dict[str, int] = {}
    for ws in docs.values():
        for w in set(ws):
            df[w] = df.get(w, 0) + 1
    N = max(len(docs), 1)
    idf = {w: math.log(1 + N / c) for w, c in df.items()}
    dsum: dict[str, list[float]] = {}                      # per skill: the idf weighted sum of its words' own vectors
    for n, ws in docs.items():
        v = [0.0] * DIM
        for w in sorted(set(ws)):
            for i, s in _idx(w):
                v[i] += s * idf[w]
        dsum[n] = v
    ctx = {w: [0.0] * DIM for w in df}
    for n, ws in docs.items():
        for w in set(ws):
            c = ctx[w]
            for i in range(DIM):
                c[i] += dsum[n][i]
            for i, s in _idx(w):
                c[i] -= s * idf[w]                        # not itself
    terms = {}
    for w in df:
        v = [BETA * x for x in _unit(ctx[w])]
        for i, s in _idx(w):
            v[i] += s / math.sqrt(NNZ)
        terms[w] = [round(x * 1000) for x in _unit(v)]
    model = {"hash": _text_hash(texts), "idf": {w: round(x, 4) for w, x in idf.items()}, "terms": terms}
    model["docs"] = {n: _vec(model, ws) for n, ws in docs.items()}
    return model


def _vec(model: dict, ws: list[str]) -> list[float]:
    v = [0.0] * DIM
    tf: dict[str, int] = {}
    for w in ws:
        tf[w] = tf.get(w, 0) + 1
    top = max(model["idf"].values(), default=1.0)
    for w, c in tf.items():
        t = model["terms"].get(w)
        if t is None:                                      # a word no skill uses: only its own hashed vector
            t = [0] * DIM
            for i, s in _idx(w):
                t[i] = 1000 * s / math.sqrt(NNZ)
        k = (1 + math.log(c)) * model["idf"].get(w, top)
        for i in range(DIM):
            v[i] += k * t[i]
    return _unit(v)


def cache_path(state: Path | None, key: str) -> Path:
    base = Path(state) if state else Path(os.environ.get("MAESTRO_STATE") or Path.home() / ".claude" / "skill-maestro-state")
    return base / f"stdmeaning_{key}.json"


def model_for(texts: dict[str, str], state: Path | None = None, write: bool = True) -> dict:
    p = cache_path(state, _text_hash(texts))
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
        if m.get("hash") == _text_hash(texts):
            return m
    except (OSError, ValueError):
        pass
    m = build(texts)
    if write and os.environ.get("MAESTRO_NO_LEDGER") != "1":
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(m, f)
            os.replace(tmp, p)
            for old in p.parent.glob("stdmeaning_*.json"):       # one cache per library, the newest only
                if old != p and old.stat().st_mtime < p.stat().st_mtime - 3600:
                    old.unlink(missing_ok=True)
        except OSError:
            pass
    return m


def rank_texts(prompts: list[str], texts: dict[str, str], k: int = 40, state: Path | None = None,
               write: bool = True) -> list[list[tuple[str, float]]]:
    m = model_for(texts, state, write)
    out = []
    for p in prompts:
        q = _vec(m, toks(p))
        sc = sorted(((sum(a * b for a, b in zip(q, d)), n) for n, d in m["docs"].items()), key=lambda x: (-x[0], x[1]))
        out.append([(n, round(s, 4)) for s, n in sc[:k]])
    return out


def rank(prompts: list[str], k: int = 40, root: Path | None = None, state: Path | None = None,
         write: bool | None = None) -> list[list[tuple[str, float]]]:
    """Same shape as meaning.rank: for each prompt, the top k (skill, cosine)."""
    spec = importlib.util.spec_from_file_location("maestro_meaning_texts", HERE / "meaning.py")
    ME = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ME)                             # only its skill_texts is used (stdlib; numpy is lazy there)
    return rank_texts(prompts, ME.skill_texts(Path(root) if root else ME.ROOT), k, state, write is not False)


def evaluate(files: list[Path], root: Path | None = None) -> dict:
    """Words alone vs stdlib meaning vs the fusion meaning.py uses (3:1), on the skills this library holds."""
    spec = importlib.util.spec_from_file_location("maestro_meaning_eval", HERE / "meaning.py")
    ME = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ME)
    root = Path(root) if root else ME.ROOT
    ix = importlib.util.spec_from_file_location("maestro_index", HERE / "index.py")
    IX = importlib.util.module_from_spec(ix)
    ix.loader.exec_module(IX)
    fp = HERE.parent / "skill-finder" / "find_skill.py"
    fs_spec = importlib.util.spec_from_file_location("find_skill", fp)
    fs = importlib.util.module_from_spec(fs_spec)
    fs_spec.loader.exec_module(fs)
    sk = fs.load(root)
    pool = {s["name"] for s in sk}
    F = IX.FastSearch(fs, sk)
    texts = {n: t for n, t in ME.skill_texts(root).items() if n in pool}
    res = {"pool_skills": len(pool)}
    for f in files:
        probes = [(q, g & pool) for q, g in ME.read_probes(f) if g & pool]
        mean = rank_texts([q for q, _ in probes], texts, len(pool), write=False)
        t = {m: {"@1": 0, "@3": 0} for m in ("words", "stdlib_meaning", "fused")}
        for (q, good), mr in zip(probes, mean):
            w = [r["name"] for r in F.search(sk, q, len(pool))]
            m = [n for n, _ in mr]
            for nm, lst in (("words", w), ("stdlib_meaning", m), ("fused", ME.fuse([m, w], [3.0, 1.0]))):
                t[nm]["@1"] += bool(good & set(lst[:1]))
                t[nm]["@3"] += bool(good & set(lst[:3]))
        res[f.name] = {"n": len(probes), **t}
    return res


def _selftest() -> bool:
    ok = []
    texts = {"git-merge": "merge a pull request, PR, branch, rebase and resolve conflicts in git",
             "pdf-fill": "fill in PDF forms and extract tables from PDF documents",
             "chart": "draw a chart, plot graph, visualise data series",
             "deploy": "deploy a release branch to production and roll back"}
    m1, m2 = build(texts), build(texts)
    ok.append(m1 == m2)                                       # deterministic
    ok.append(rank_texts(["merge my PR"], texts, 4, write=False)[0][0][0] == "git-merge")
    ok.append(rank_texts(["extract a table from a pdf"], texts, 4, write=False)[0][0][0] == "pdf-fill")
    ok.append(rank_texts(["plot the numbers"], texts, 4, write=False)[0][0][0] == "chart")
    with tempfile.TemporaryDirectory() as td:
        a = model_for(texts, Path(td))
        ok.append(len(list(Path(td).glob("stdmeaning_*.json"))) == 1 and model_for(texts, Path(td)) == a)
        ok.append(model_for({**texts, "x": "new skill text"}, Path(td))["hash"] != a["hash"])   # keyed by the skill list
    print("stdmeaning selftest:", "PASS" if all(ok) else f"FAIL {ok}")
    return all(ok)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] == "--selftest":
        return 0 if _selftest() else 1
    root = Path(argv[argv.index("--root") + 1]) if "--root" in argv else None
    if argv[0] == "eval":
        files = [Path(a) for a in argv[1:] if not a.startswith("-") and a != str(root)] or \
                [HERE / "probes_creative.tsv", HERE / "evals" / "probes_walkforward_2026-10-16.tsv",
                 HERE.parent / "skill-finder" / "probes_heldout.tsv", HERE.parent / "skill-finder" / "probes_real.tsv"]
        print(json.dumps(evaluate(files, root), indent=1))
        return 0
    if argv[0] == "search":
        k = int(argv[argv.index("-k") + 1]) if "-k" in argv else 5
        skip = {str(k), str(root)}
        q = " ".join(a for a in argv[1:] if not a.startswith("-") and a not in skip)
        print("\n".join(f"{s:.3f}  {n}" for n, s in rank([q], k, root)[0]))
        return 0
    print(f"unknown command {argv[0]!r}; see --help")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
