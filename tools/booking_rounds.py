"""Ten chronological development rounds, with delayed training and feedback."""
from collections import defaultdict
from hashlib import sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
VERSIONS = {}


def load(name):
    path = ROOT/name
    VERSIONS[name] = sha256(path.read_bytes()).hexdigest()
    spec = importlib.util.spec_from_file_location(path.stem,path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


data = load("PERFIT-Bench/booking_months.py")
metrics = load("PERFIT-Bench/accuracy_metrics.py").metrics
queue = load("BI/services/api/app/booking_queue.py").queue
router = load("BI/services/api/app/decision_router.py")
rank = load("BI/services/api/app/operations_rank.py")
audit = load("CTOLoopRust/tools/route_audit.py")
pairs = load("PERFITRSI/tools/accuracy_pairs.py")
summary = load("PERFITRSI/tools/booking_audit.py")
interval = load("PERFITRSI/tools/walkforward_audit.py")._interval
gate = load("NOX/tools/operations/accuracy_gate.py")
review = load("NOX/tools/operations/booking_review.py")
graph = load("LLM-KG/tools/outcome_graph.py")
lineage = load("LLM-MemShare/tools/strategy_grants.py")
receipt = load("LLM-CLAW/tools/decision_receipt.py")
WORKER = ROOT/"LLM-KEE/target/release/kee-booking"
for path in [HERE,ROOT/"LLM-KEE/src/bin/kee-booking.rs",ROOT/"LLM-KEE/Cargo.toml",ROOT/"LLM-KEE/Cargo.lock"]:
    VERSIONS[str(path.relative_to(ROOT))] = sha256(path.read_bytes()).hexdigest()
PLAN = dict(schema="booking-dev/v1",archive=data.SOURCE,versions=VERSIONS,development=True,
            production_authorized=False,l5_verified=False,delay_months=4,periods=data.PERIODS,
            objective="daily pooled top 10% precision minus Brier",warmup_months=8)


def encode(obj):
    return json.dumps(obj,sort_keys=True,allow_nan=False,separators=(",",":")).encode()


def pin(obj):
    return sha256(encode(obj)).hexdigest()


def require(ok,reason):
    if not ok:
        raise ValueError(reason)


def unique_groups(rows):
    # Treat identical source rows as one dependence unit for overlap checks.
    # Preserve the multiplicities in scoring, since there are no reservation IDs.
    unique = {}
    for r in rows:
        unique.setdefault(r.source,dict(case=str(r.line),source=r.source,observed_at=r.day,
                         settled_at=r.settled,production_authorized=False))
    return list(unique.values())


def feedback(records, month):
    cutoff = data.start(month).toordinal()
    rewards, parents, allowed = [],{},set()
    for row in records:
        m = row["month"]
        if m+4>month:
            continue
        head = row["head"]
        require(row["settled"] < cutoff and head == pin({k:v for k,v in row.items() if k!="head"})
                and row["plan"] == pin(PLAN) and row["reward"]["month"]==m, "invalid feedback")
        require(row["parents"] == [r["head"] for r in records if r["month"]+4<=m],"ancestry")
        parents[head] = row["parents"]
        allowed.add(head)
        rewards.append(row["reward"])
    require([r["month"] for r in rewards]==list(range(data.FIRST-8,month-3)), "missing history")
    parents["current"] = list(parents)
    require(lineage.authorize("current",parents,(allowed|{"current"}).__contains__),"feedback lineage")
    return rewards,parents["current"]


def frame(train,queries,rewards,month):
    stats = defaultdict(lambda:[0,0])
    for row in train:
        counts = stats[row.features]
        counts[0] += 1
        counts[1] += row.label
    payload = dict(train=[[list(x),*stats[x]] for x in sorted(stats)], queries=[r.features for r in queries],
                   month=month,feedback=rewards)
    raw = encode(payload)
    require(len(raw)<=12_000_000,"oversize")
    return raw


def baseline(train,queries):
    fields = ("hotel","lead","stay","weekday","month")
    def features(row):
        return {k:1<<v for k,v in zip(fields,row.features[:5],strict=True)}
    return rank.fit_predict([(features(r),r.label) for r in train],[features(r) for r in queries],
                            fields=fields,smoothing=50)


def process(groups, records, month, log):
    train,queries = data.split(groups,month)
    cutoff = data.start(month).toordinal()
    tg,qg = unique_groups(train),unique_groups(queries)
    require(graph.validate(tg,qg,cutoff),"overlap")
    rewards,parents = feedback(records,month)
    raw = frame(train,queries,rewards,month)
    blind = dict(month=month,plan=pin(PLAN),parents=parents,train=len(train),cases=len(queries),
                 train_digest=pin(train),input_sha256=sha256(raw).hexdigest(),
                 unique_sources=len(qg),latest_training=max(r.settled for r in train))
    log("frozen",blind)
    output = subprocess.check_output([WORKER],input=raw,env={},timeout=20)
    out = json.loads(output,object_pairs_hook=receipt._unique)
    log("predicted",dict(month=month,predictions=pin(out)))
    review.verify(train,queries,rewards,month,out)
    experts, rules, adaptive = zip(*out["scores"],strict=True)
    columns = [list(c) for c in zip(*experts,strict=True)] + [list(c) for c in zip(*rules,strict=True)]
    labels, hotels, days = [r.label for r in queries],[r.features[0] for r in queries],[r.day for r in queries]
    review.close(columns[0],baseline(train,queries))
    daily,monthly,utility = {},{},[]
    names = ["baseline","e1","e2","e3","e4","e5","static","recent","long","adaptive"]
    for name,scores in zip(names,columns+[list(adaptive)],strict=True):
        day = queue(scores,labels,hotels,days)
        review.audit_days(days,scores,labels,day)
        window = metrics(scores,labels,10)
        require(audit.verify(scores,labels,10,window),"metric mismatch")
        utility.append(day["precision"]-window["brier"])
        if name not in ("e1","e2","e3","e4","e5"):
            monthly[name],daily[name] = window,day
    record = dict(**blind,settled=max(r.settled for r in queries),evaluation_digest=pin(queries),
                  predictions=pin(out),policy=out["policies"],meta=out["meta"],
                  reward=dict(month=month,experts=utility[:6],rules=utility[6:9]),daily=daily,monthly=monthly)
    if month>=data.FIRST:
        paired = pairs.compare(columns[0],list(adaptive),labels,days,10)
        validation = dict(baseline=monthly["baseline"],candidate=monthly["adaptive"],paired=paired)
        record.update(paired=paired, business=router.select(validation),
            decision=gate.evaluate(dict(**validation,metric="predictive_ranking",divisor=10,
                                  dataset_verified=True,split_verified=True,production_authorized=False)))
    return dict(**record,head=pin(record))


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return round(1e6*(usage.ru_utime+usage.ru_stime))


def run(journal):
    def log(stage,body):
        journal.write(encode(dict(stage=stage,body=body))+b"\n")
        journal.flush()
        os.fsync(journal.fileno())

    groups = data.load()
    records,seen = [],set()
    for m in range(data.FIRST-8,data.PERIODS[-1]+1):
        sources = {r.source for r in groups[m]}
        require(seen.isdisjoint(sources),"reused source")
        seen.update(sources)
        start,worker,wall = time.process_time_ns(),child_cpu(),time.monotonic_ns()
        log("started",dict(month=m,previous=records[-1]["head"] if records else pin(PLAN)))
        outcome = None
        try:
            outcome = process(groups,records,m,log)
        finally:
            log("finished" if outcome else "failed",dict(month=m,head=outcome["head"] if outcome else None,
                reviewer_us=(time.process_time_ns()-start)//1000,worker_us=child_cpu()-worker,
                wall_us=(time.monotonic_ns()-wall)//1000))
        records.append(outcome)
        if m>=data.FIRST:
            a,b = [outcome["daily"][name]["hits"] for name in ("baseline","adaptive")]
            print(str(data.start(m))[:7],len(outcome["parents"]),outcome["cases"],round(a,2),round(b,2),
                  outcome["business"]["selected"],outcome["decision"]["decision"],file=sys.stderr,flush=True)
    return dict(**PLAN,records=records,aggregate=summary.summarize(records[8:],interval))


if __name__=="__main__":
    with Path(sys.argv[1]).open("xb") as journal:
        result = run(journal)
        print(encode(dict(body=result,receipt=pin(result))).decode())
