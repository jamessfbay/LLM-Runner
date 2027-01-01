"""Replay the public development archive. No network or production path."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]


def module(name):
    spec = importlib.util.spec_from_file_location(Path(name).stem, ROOT/name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


old = module("CTOLoopRust/tools/booking_controls.py")
e = old.exp
sources = ["BI/services/api/app/booking_allocation.py","BI/services/api/app/booking_capacity.py",
           "NOX/tools/operations/booking_property_review.py","LLM-KG/tools/booking_cohorts.py",
           "LLM-MemShare/tools/booking_history.py","PERFITRSI/tools/property_audit.py"]
alloc, capacity, review, cohorts, history, summary = map(module, sources)
versions = {path:e.sha256((ROOT/path).read_bytes()).hexdigest() for path in
            sources+["LLM-KEE/src/bin/kee-booking-dense.rs",str(HERE.relative_to(ROOT)),
                     "CTOLoopRust/tools/booking_controls.py"]}
DENSE = e.WORKER.with_name("kee-booking-dense")
MONTHS = range(e.data.FIRST-8,e.data.PERIODS[-1]+1)
NAMES = ["baseline","e1","e2","e3","e4","e5","static","recent","long","adaptive","specialist","blend"]
DISTINCT = "55fc2afdbca295cf14497bb98fb60b7d9def4984699f6910b8b77438a0c34daa"


def predict(kind, raw, log):
    cmd = {"old":[e.WORKER],"dense":[DENSE],"property":[DENSE,"--property"]}[kind]
    log("input",dict(mode=kind,digest=e.sha256(raw).hexdigest()))
    start = e.child_cpu()
    output = None
    try:
        output = subprocess.check_output(cmd,input=raw,env={},timeout=20)
    finally:
        elapsed = e.child_cpu()-start
        log("failed" if output is None else "output",dict(mode=kind,cpu_us=elapsed,
            digest=e.sha256(output).hexdigest() if output is not None else None))
    return json.loads(output,object_pairs_hook=e.receipt._unique)


def evaluate(rows, out, m):
    experts,rules,adaptive = zip(*out["scores"],strict=True)
    columns = [list(c) for c in (*zip(*experts,strict=True),*zip(*rules,strict=True),
                                adaptive,*zip(*out["property"],strict=True))]
    days,hotels,labels = [r.day for r in rows],[r.features[0] for r in rows],[r.label for r in rows]
    report, pooled = {}, []
    for name,scores in zip(NAMES,columns,strict=True):
        shared = e.queue(scores,labels,hotels,days)
        fixed = capacity.evaluate(days,hotels,labels,columns[0],scores,alloc.weights)
        brier = e.metrics(scores,labels,10)["brier"]
        report[name] = dict(shared=shared,fixed=fixed,brier=brier)
        pooled.append(shared["precision"]-brier)
    reward = dict(month=m,experts=pooled[:6],rules=pooled[6:9],property=[])
    for name in capacity.HOTELS:
        fixed = [v["fixed"][name] for v in report.values()]
        slots = fixed[0]["slots"]
        values = [v["hits"]/slots-v["brier"] if slots else 0. for v in fixed]
        reward["property"].append(dict(slots=slots,experts=values[:6],rules=[values[i] for i in (6,8,10)]))
    review.audit(rows,columns,list(report.values()),reward)
    return {k:v for k,v in report.items() if not k.startswith("e")}, reward


def process(groups, plan, records, m, log):
    train,rows = e.data.split(groups,m)
    cutoff = e.data.start(m).toordinal()
    e.require(e.graph.validate(e.unique_groups(train),e.unique_groups(rows),cutoff),"split")
    feedback,parents = history.select(records,m,cutoff,plan,e.pin,e.lineage.authorize)
    previous = [{k:v for k,v in r.items() if k!="property"} for r in feedback]
    raw = e.frame(train,rows,previous,m)
    enriched = e.frame(train,rows,feedback,m)
    order = ["old","dense"] if m%2==0 else ["dense","old"]
    reference = None
    for kind in order+order[::-1]:
        out = predict(kind,raw,log)
        if reference is None:
            reference = e.pin(out)
        e.require(reference==e.pin(out),"dense parity")
    out = predict("property",enriched,log)
    e.require(reference==e.pin({k:v for k,v in out.items() if k not in ("property","weights")}),"control drift")
    e.review.verify(train,rows,previous,m,out)
    review.verify_scores(rows,feedback,m,out,e.review)
    arms,reward = evaluate(rows,out,m)
    record = dict(plan=e.pin(plan),month=m,cases=len(rows),train=len(train),parents=parents,
                  settled=max(r.settled for r in rows),evaluation=e.pin(rows),reward=reward,
                  paired=[e.sha256(raw).hexdigest(),reference],input=e.sha256(enriched).hexdigest(),
                  predictions=e.pin(out),weights=out["weights"],arms=arms)
    return dict(**record,head=e.pin(record))


def panel(groups, name, expected, journal):
    plan = dict(schema="property/v1",purpose="public-development",recipient=DENSE.name,
                archive=e.data.SOURCE,versions=versions,base=e.pin(e.PLAN),panel=name,
                months={m:e.pin(groups[m]) for m in MONTHS},production_authorized=False)
    records = []
    for m in MONTHS:
        def log(stage,data):
            journal.write(e.encode(dict(panel=name,month=m,stage=stage,**data))+b"\n")
            journal.flush()
            os.fsync(journal.fileno())
        start = time.process_time_ns()
        log("started",dict(plan=e.pin(plan)))
        try:
            row = process(groups,plan,records,m,log)
            records.append(row)
        except BaseException:
            log("aborted",dict(reviewer_us=(time.process_time_ns()-start)//1000))
            raise
        log("finished",dict(head=row["head"],reviewer_us=(time.process_time_ns()-start)//1000))
        if m>=e.data.FIRST:
            def hits(arm):
                return round(sum(h["hits"] for h in row["arms"][arm]["fixed"].values()),2)
            print(name,str(e.data.start(m))[:7],len(row["parents"]),row["cases"],
                  *(hits(k) for k in ("baseline","long","adaptive","specialist","blend")),file=sys.stderr,flush=True)
    e.require(e.pin([r["paired"] for r in records])==expected,"frozen controls mismatch")
    return dict(records=records,plan=plan,aggregate=summary.summarize(records[8:],e.interval))


def run(journal):
    source = e.receipt.verify(old.FIXTURE.read_bytes(),old.PIN)
    expected = e.pin([[r["input_sha256"],r["predictions"]] for r in source["records"]])
    groups = e.data.load()
    unique = cohorts.distinct(groups)
    return dict(original=old.PIN,raw=panel(groups,"raw",expected,journal),
                distinct=panel(unique,"distinct",DISTINCT,journal),production_authorized=False,
                development=True,l5_verified=False)


if __name__=="__main__":
    with Path(sys.argv[1]).open("xb") as log:
        body = run(log)
    print(e.encode(dict(body=body,receipt=e.pin(body))).decode())
