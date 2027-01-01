"""Offline subprocess adapter. Fits receive masked comparisons, never query outcomes."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

BINARY = Path(__file__).resolve().parents[2]/"LLM-KEE/target/release/kee-linkage"


def sample(seed, case):
    return int(hashlib.sha256(f"fit:{seed}:{case}".encode()).hexdigest(),16)%5 != 0


def run(payload):
    if set(payload)-{"lossless"}!={"train","queries","seeds","parent"}:
        raise ValueError("unexpected fields")
    train = payload["train"]
    if type(payload.get("lossless",False)) is not bool:
        raise ValueError("invalid veto flag")
    if any(set(row)!={"year","options","label","case"} or type(row["year"]) is not int
           or not 2011<=row["year"]<=2014 for row in train):
        raise ValueError("fit scope")
    if any(type(q) is not list for q in payload["queries"]):
        raise ValueError("query schema")

    def call(mode,rows,**params):
        data = dict(mode=mode,train=[{k:r[k] for k in ("year","options","label")} for r in rows],**params)
        raw = json.dumps(data,separators=(",",":"),allow_nan=False).encode()
        output = subprocess.check_output([BINARY],input=raw,env={},timeout=30)
        return json.loads(output)

    parent = payload["parent"]
    search = call("Search",train,parent=parent,lossless=payload.get("lossless",False))
    child = search["genome"]
    runs = []
    for seed in payload["seeds"]:
        fold = [r for r in train if sample(seed,r["case"])]
        runs.append(dict(seed=seed,**{name:call("Fit",fold,genome=g,queries=payload["queries"])
                    for name,g in (("parent",parent),("child",child))}))
    return dict(search=search,runs=runs)


if __name__=="__main__":
    print(json.dumps(run(json.load(sys.stdin)),allow_nan=False,separators=(",",":")))
