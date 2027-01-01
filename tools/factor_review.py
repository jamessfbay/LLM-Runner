"""Development-only width × veto experiment on the frozen Form D splits."""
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

HERE = Path(__file__).resolve()
spec = importlib.util.spec_from_file_location("branch", HERE.with_name("branch_review.py"))
branch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(branch)
runner, review, root = branch.runner, branch.review, branch.root
v1, require = review.v1, review.require
receipt = v1.load(root/"LLM-CLAW/tools/decision_receipt.py")
HISTORY = "8aca7c02e8c4b63707dc14dd18c7398818a8a8810f92092598f29da8495864ee"
ARMS = ("one", "one_veto", "two", "two_veto", "schedule", "schedule_veto")


def parse(raw):
    result = json.loads(raw, object_pairs_hook=v1.unique)
    v1.encode(result)  # reject NaN, Infinity and overflow
    return result


def frozen():
    data = receipt.verify((root/"CTOLoopRust/tests/fixtures/branch-dev-v1.json").read_bytes(), HISTORY)
    records = data.pop("results")
    for name, digest in data["versions"].items():
        require(sha256((root/name).read_bytes()).hexdigest() == digest, "reference drift: "+name)
    require(review.data.DEV == branch.years == (2023, 2024, 2025), "dev scope")
    for (year, seed), r in zip(((y,s) for y in branch.years for s in runner.SEEDS), records, strict=True):
        key = {k:v for k,v in r.items() if k not in ("arms","chain")}
        require((year, seed) == (r["year"], r["seed"]) and key["plan"] == v1.pin(data)
                and r["chain"] == v1.pin([key, r["arms"]]), "reference chain")
    return data, records


def check_folds(rows):
    intervals = {}
    for test, group, close, settled, key, _, _ in rows:
        require(test == (int(key[0],16) < 8), "issuer partition")
        day = date.fromisoformat(close)
        if test:
            require((day-date(day.year,1,1)).days == 7*group+6, "week")
        else:
            cohort, end = review.base.cohort(day, False)
            require(group == cohort and (end-day).days % 7 == 0, "semester")
            start, finish = intervals.get(group, (close, settled))
            intervals[group] = min(start, close), max(finish, settled)
    ordered = [intervals[g] for g in sorted(intervals)]
    require(all(a[1] < b[0] for a,b in zip(ordered, ordered[1:])), "unsettled fold")


def audit(req, out, width):
    require(out["width"] == width and 0 < len(out["search"]) <= 144, "wrong width or budget")
    reply = out["reply"]
    gain = review.audit(req, reply)
    costs = {}
    for entry in out["search"]:
        path = (*entry["prefix"], entry["op"])
        a,b,c = entry["loss"]
        require(path not in costs and all(type(i) is int for i in path)
                and all(type(x) in (int,float) and x >= 0 for x in (a,b,c)), "bad expansion")
        costs[path] = a+b+c
    require(reply["trace"] and reply["trace"] == [costs[tuple(reply["candidate"][:i])]
            for i in range(2,len(reply["candidate"])+1)], "missing improvement")
    require((out["initial"] - reply["trace"][-1])/reply["validation_cases"] == gain, "initial loss")
    require(branch.reconstruct(costs, width, {r[1] for r in req["rejected"]}, out["initial"])
            == reply["candidate"], "selection")
    return gain


def weekly(queries, scores):
    weeks = {}
    for i, (week, _, _, _) in enumerate(queries):
        weeks.setdefault(week, []).append(i)
    ranks = [sorted(block, key=lambda i: (-scores[i], queries[i][1])) for block in weeks.values()]
    return ranks, [sum(queries[i][-1] for i in r[:len(r)//10]) for r in ranks]


def evaluate(req, queries, width, frame, reference):
    raw = subprocess.check_output([runner.BIN/"kee-factor",str(width)], input=frame, env={}, timeout=30)
    out = parse(raw)
    gain = audit(req, out, width)
    reply = out["reply"]
    digest = v1.pin({k:out[k] for k in ("width","search","reply")})
    if reference:
        require(digest == reference["output"], "old search mismatch")
    result = v1.evaluate(queries, reply, len(req["train"]), gain, review.gate)
    m = result["metrics"]["proposed"]
    recent = [r["y"] for r in req["train"][-reply["budget"]:]
              if r["cohort"] >= req["train"][-1]["cohort"]-1]
    mean = (1+sum(recent))/(2+len(recent))
    adjusted = [0.75*p+0.25*mean for p in reply["proposed"]]
    require(adjusted == out["diagnostic"], "calibration mismatch")
    ranks, hits = weekly(queries, reply["proposed"])
    require(weekly(queries, adjusted)[0] == ranks and sum(hits) == m["hits"], "ranking drift")
    brier = math.fsum((p-q[-1])**2 for p,q in zip(adjusted,queries,strict=True))/len(queries)
    return dict(output=digest, program=reply["candidate"], hits=m["hits"], weekly=hits,
                brier=m["brier"], diagnostic_brier=brier, expansions=len(out["search"]),
                verdict=result["verdict"], blockers=result["blockers"])


def measured(log, key, spent, *args):
    arm = key["arm"]
    require(spent[arm] < branch.limit, "no remaining budget")

    def emit(status, **fields):
        log.write(v1.encode(dict(key=key, status=status, **fields))+b"\n")
        log.flush()
        os.fsync(log.fileno())

    emit("started")
    cpu, process, wall = runner.cpu(), time.process_time_ns(), time.monotonic_ns()
    result = None
    try:
        result = evaluate(*args)
    finally:
        timing = dict(worker=runner.cpu()-cpu, reviewer=(time.process_time_ns()-process)//1000,
                      wall=(time.monotonic_ns()-wall)//1000)
        spent[arm] += timing["worker"]+timing["reviewer"]
        status = "failed" if result is None else "over_budget" if spent[arm]>branch.limit else "ok"
        emit(status, timing=timing, cumulative=spent[arm], outcome=result)
    require(status == "ok", status)
    return dict(key=key, timing=timing, outcome=result)


def order(index, reverse):
    shift = index % len(ARMS)
    arms = ARMS[shift:] + ARMS[:shift]
    return arms[::-1] if reverse else arms


def run(log, reverse):
    old, records = frozen()
    versions = dict(old["versions"])
    for path in (HERE, Path(receipt.__file__), review.WORKER.with_name("kee-factor.rs")):
        versions[str(path.relative_to(root))] = sha256(path.read_bytes()).hexdigest()
    plan = dict(schema="factor-dev/v1", history=HISTORY, archive=review.base.SHA,
                production_authorized=False, development=True, l5_verified=False, versions=versions,
                cpu_limit_us_per_arm=branch.limit)
    rows = review.data.load(review.base, branch.years)
    check_folds(rows)
    spent, results = dict.fromkeys(ARMS, 0), []
    for i, record in enumerate(records):
        year, seed = record["year"], record["seed"]
        if i % len(runner.SEEDS) == 0:
            train, queries = branch.split(rows, year)
        history, prev = branch.history(records[:i], seed, year)
        require((history, prev) == (record["rejected"],record["feedback"]), "feedback drift")
        req = dict(train=runner.select(train, seed), queries=[q[2] for q in queries], parent=[0], rejected=history)
        require(v1.pin(req) == record["input_sha256"], "subsample drift")
        for arm in order(i, reverse):
            policy = arm.split("_")[0]
            width = {"one":1,"two":2,"schedule":year-2021}[policy]
            req["rejected"] = history if arm.endswith("_veto") else []
            frame = v1.encode(req)
            require(len(frame)<=v1.MAX, "frame")
            key = dict(plan=v1.pin(plan), year=year, seed=seed, arm=arm, width=width,
                       input=sha256(frame).hexdigest(), cases=len(queries))
            ref = {"one_veto":"greedy", "schedule_veto":"branch"}.get(arm)
            result = measured(log, key, spent, req, queries, width, frame, record["arms"].get(ref))
            require(result["outcome"]["verdict"] == "hold", "replication required")
            results.append(result)
    return dict(**plan, results=results)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("xb") as log:
        print(v1.encode(run(log, sys.argv[2:] == ["--reverse"])).decode())
