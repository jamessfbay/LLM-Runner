"""Local dev only. Compare bounded Rust policies on the same settled feedback."""
from datetime import date
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


runner = load(Path(__file__).with_name("paired_optimizer.py"))
review = load(runner.REVIEW)
v1, require, root = review.v1, review.require, runner.ROOT
graph = load(root / "LLM-KG/tools/outcome_graph.py")
lineage = load(root / "LLM-MemShare/tools/strategy_grants.py")
years = (2023, 2024, 2025)
limit = 120_000_000


def split(rows, year):
    train, queries = review.data.split(review.base, rows, year)
    past, future = [], []
    for test, group, close, settled, key, x, y in rows:
        if test and close[:4] == str(year):
            dest = future
            require(queries[len(dest)] == (group, key, x, y), "query alignment")
        elif not test and 2*(year-4) <= group < 2*year:
            dest = past
            require(train[len(dest)] == dict(cohort=group, x=x, y=y), "train alignment")
        else:
            continue
        dest.append(dict(case=key, source=v1.pin([review.base.SHA, key]),
                         observed_at=date.fromisoformat(close).toordinal(),
                         settled_at=date.fromisoformat(settled).toordinal(),
                         production_authorized=False))
    require(len(past) == len(train) and len(future) == len(queries) and
            graph.validate(past, future, date(year, 1, 1).toordinal()), "overlapping split")
    return train, queries


def check_search(req, arm, result):
    width = 1 if arm == "greedy" else 2 + len(req["rejected"])
    require(result["width"] == width and 0 < len(result["search"]) <= 144, "search budget")
    costs = {}
    banned = {r[1] for r in req["rejected"]}
    for node in result["search"]:
        prefix, op, losses = node["prefix"], node["op"], node["loss"]
        path = (*prefix, op)
        require(path not in costs and path[0] == 0 and 2 <= len(path) <= 7 and
                all(type(i) is int and 1 <= i <= 24 for i in path[1:]) and path[1] not in banned
                and (len(path) == 2 or path[:-1] in costs), "invalid expansion")
        require(len(losses) == 3 and all(type(f) in (int, float) and math.isfinite(f) and f >= 0
                                         for f in losses), "invalid fold")
        costs[path] = losses[0]+losses[1]+losses[2]
    reply = result["reply"]
    for i, loss in enumerate(reply["trace"], 2):
        require(costs.get(tuple(reply["candidate"][:i])) == loss, "unwitnessed edit")
    gain = review.audit(req, reply)
    # Rebuild the traversal from the reported fold losses. The independent
    # reviewer above recomputes predictions and losses along the selected path.
    initial = reply["validation_cases"]*gain + reply["trace"][-1] if reply["trace"] else None
    if initial is not None:
        require(reconstruct(costs, width, banned, initial) == reply["candidate"], "search drift")
    return gain


def reconstruct(costs, width, banned, current):
    used = set()

    def rank(prefix, ops):
        keys = [(*prefix, op) for op in ops]
        require(all(k in costs for k in keys), "missing expansion")
        used.update(keys)
        return sorted((costs[k], k[-1]) for k in keys)

    path = [0]
    all_ops = range(1, 25)
    for _ in range(3):
        starts = rank(path, [op for op in all_ops if len(path) > 1 or op not in banned])
        best_dims = {}
        for loss, op in starts:
            best_dims.setdefault((op-1)%12, (loss, op))
        first = [op for _, op in best_dims.values()]
        order = first + [op for op in all_ops if op not in first]
        choices = [(loss, op) for loss, op in best_dims.values() if loss+1e-10 < current][:width]
        if not choices:
            break
        trials = []
        for loss, op in choices:
            cost, nxt = rank(path+[op], order[:24//len(choices)])[0]
            trials.append((cost, [op, nxt]) if cost+1e-10 < loss else (loss, [op]))
        current, edits = min(trials, key=lambda t: t[0])
        path.extend(edits)
        if len(edits) == 1:
            break
    require(used == costs.keys(), "unexpected expansion")
    return path


def attempt(arm, req, queries, frame):
    raw = subprocess.check_output([runner.BIN/"kee-branch", arm], input=frame, env={}, timeout=30)
    out = json.loads(raw, object_pairs_hook=v1.unique)
    gain = check_search(req, arm, out)
    reply = out["reply"]
    result = v1.evaluate(queries, reply, len(req["train"]), gain, review.gate)
    m = result["metrics"]["proposed"]
    return dict(width=out["width"], expansions=len(out["search"]), output=v1.pin(out),
                program=reply["candidate"], hits=m["hits"], brier=m["brier"],
                verdict=result["verdict"], blockers=result["blockers"])


def measured(log, key, spent, arm, *args):
    def event(status, **details):
        log.write(v1.encode(dict(key=key, arm=arm, status=status, **details))+b"\n")
        log.flush()
        os.fsync(log.fileno())

    event("started")
    before, start, wall = runner.cpu(), time.process_time_ns(), time.monotonic_ns()
    outcome = None
    try:
        outcome = attempt(arm, *args)
    finally:
        times = dict(worker_us=runner.cpu()-before, reviewer_us=(time.process_time_ns()-start)//1000,
                     wall_us=(time.monotonic_ns()-wall)//1000)
        spent[arm] += times["worker_us"] + times["reviewer_us"]
        status = "over_budget" if spent[arm] > limit else "failed" if outcome is None else "ok"
        event(status, cumulative_us=spent[arm], timing=times, outcome=outcome)
    require(status == "ok", status)
    return dict(**outcome, timing=times)


def history(records, seed, year):
    selected = [r for r in records if r["seed"] == seed]
    require([r["year"] for r in selected] == list(range(years[0], year)), "missing history")
    deps, allowed, previous, rejected = {}, set(), [], []
    for r in selected:
        node = r["chain"]
        witness = r["arms"]["branch"]
        deps[node] = [r["feedback"]] if r["feedback"] else []
        require(deps[node] == previous, "broken feedback chain")
        if witness["verdict"] == "hold":
            allowed.add(node)
            if len(witness["program"]) > 1:
                rejected.append(witness["program"])
        previous = [node]
    if previous:
        require(lineage.authorize(previous[0], deps, allowed.__contains__), "replication needed")
    return rejected, previous[0] if previous else None


def run(log):
    require(review.data.DEV == years, "development years changed")
    paths = [Path(__file__).resolve(), Path(runner.__file__), runner.REVIEW, Path(v1.__file__),
             Path(graph.__file__), Path(lineage.__file__), review.PANEL, v1.DATA, v1.GATE,
             review.WORKER.with_name("kee-branch.rs"), *v1.NATIVE[1:]]
    versions = {str(p.resolve().relative_to(root)): sha256(p.read_bytes()).hexdigest() for p in paths}
    plan = dict(schema="branch-dev/v1", archive=review.base.SHA, source=review.base.URL,
                versions=versions, cpu_limit_us_per_arm=limit, production_authorized=False,
                development=True, l5_verified=False)
    records, seen, spent = [], set(), dict(greedy=0, branch=0)
    rows = review.data.load(review.base, years)
    for year in years:
        train, queries = split(rows, year)
        require(seen.isdisjoint(q[1] for q in queries), "repeated issuer")
        seen.update(q[1] for q in queries)
        for shift, seed in enumerate(runner.SEEDS):
            rejected, feedback = history(records, seed, year)
            req = dict(train=runner.select(train, seed), queries=[q[2] for q in queries],
                       parent=[0], rejected=rejected)
            frame = v1.encode(req)
            require(len(frame) <= v1.MAX, "frame limit")
            key = dict(year=year, seed=seed, feedback=feedback, input_sha256=sha256(frame).hexdigest(),
                       cases=len(queries), train=len(req["train"]), rejected=rejected, plan=v1.pin(plan))
            order = ("branch", "greedy") if (year+shift)%2 else ("greedy", "branch")
            arms = {a: measured(log, key, spent, a, req, queries, frame) for a in order}
            chain = v1.pin([key, {a: {k:v for k,v in r.items() if k != "timing"} for a,r in arms.items()}])
            records.append(dict(**key, arms=arms, chain=chain))
            require(all(a["verdict"] == "hold" for a in arms.values()), "independent replication required")
    return dict(**plan, results=records)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("xb") as journal:
        print(json.dumps(run(journal), sort_keys=True, indent=2))
