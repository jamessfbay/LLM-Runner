"""Offline NOX contract checks. --system also exercises the local eight-repo fixture."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
NOX = ROOT.parent / "NOX/integrations/engineering"
WORKER = NOX / "target/debug/nox-engineering"
CONFIG = NOX / "config.example.json"
RUNNER = ROOT / "target/debug/runner-pairs"
SCOPE = dict(tenant="example", project="repair", repository="example/repair")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def freeze(folder, experiment, count):
    # The sibling synthetic evaluator fingerprints the issue ID. Real trials
    # must freeze task content, checkout, validator, model and limits as well.
    cases = [dict(case_id=f"issue-{i}", input_sha256=digest(f"issue-{i}".encode()))
             for i in range(1, count + 1)]
    manifest = dict(schema="llm-runner.repair-cohort/v1", **SCOPE,
                    experiment=experiment, cases=cases)
    path = folder / (experiment["kind"] + ".json")
    path.write_text(json.dumps(manifest))
    return path, digest(path.read_bytes())


def prepare(frozen, batch, config=CONFIG, ok=True, worker=WORKER):
    path, pin = frozen
    p = subprocess.run([RUNNER, "--manifest", path, "--expect-sha256", pin,
                        "--nox-bin", worker, "--nox-config", config],
                       input=json.dumps(batch).encode(), capture_output=True, timeout=15)
    if not ok:
        assert p.returncode and not p.stdout and b"PRIVATE_LOG" not in p.stderr, p
        return
    assert not p.returncode, p.stderr
    audit = json.loads(p.stderr)
    assert audit["manifest_sha256"] == pin and audit["panel_bytes_sha256"] == digest(p.stdout)
    assert audit["status"] == "unsigned" and audit["pairs"] * 2 == len(batch["rows"])
    return json.loads(p.stdout)


def test_contract():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        exp = dict(epoch="trial", snapshot="s1", kind="replay", baseline="old", candidate="new")
        frozen = freeze(folder, exp, 3)
        rows = []
        for case in json.loads(frozen[0].read_text())["cases"]:
            for arm in ("baseline", "candidate"):
                key = case["case_id"] + arm
                accepted = key in ("issue-1candidate", "issue-2baseline")
                result = dict(strategy_version=exp[arm], source_record_id=key, evidence_id=key+"-e",
                              cost=1.5, accepted=accepted, policy_violations=0,
                              contract_passed=True, elapsed_ms=100, repair_attempts=2)
                rows.append(dict(**case, arm=arm, result=result))
        batch = dict(manifest_sha256=frozen[1], experiment=exp, rows=rows[::-1])
        panel = prepare(frozen, batch)
        m = panel["measurements"]
        assert (m["pairs"], m["gained"], m["regressed"], m["candidate"]["cost"]) == (3, 1, 1, 4.5)
        wrong = folder / "other.json"
        wrong.write_text(json.dumps(dict(json.loads(CONFIG.read_text()), tenant="other")))
        prepare(frozen, batch, wrong, ok=False)
        for change in [dict(manifest_sha256="0"*64), dict(experiment=dict(exp, epoch="stale")),
                       dict(rows=rows[:-2]), dict(rows=rows[:-1]), dict(rows=rows[:-1]+[rows[0]]),
                       dict(rows=[dict(rows[0], input_sha256="0"*64)] + rows[1:])]:
            prepare(frozen, dict(batch, **change), ok=False)
        for change in [dict(cost=-1), dict(accepted="true"), dict(strategy_version="new"),
                       dict(source_record_id=rows[1]["result"]["source_record_id"]),
                       dict(evidence_id=rows[1]["result"]["evidence_id"]), dict(raw="PRIVATE_LOG"), {}]:
            result = dict(rows[0]["result"], **change)
            if not change:
                del result["cost"]
            prepare(frozen, dict(batch, rows=[dict(rows[0], result=result)]+rows[1:]), ok=False)
        frozen[0].write_bytes(frozen[0].read_bytes()+b" ")
        prepare(frozen, batch, ok=False)
        observed = dict(exp, kind="observed")
        frozen = freeze(folder, observed, 3)
        prepare(frozen, dict(batch, experiment=observed, manifest_sha256=frozen[1]), ok=False)
    print("NOX prepare: 3 pairs, 1 gain, 1 regression; rejection checks passed", flush=True)


def system(rsi):
    rsi = rsi.resolve(strict=True)
    version = subprocess.check_output([rsi, "--version"], text=True, timeout=10).strip()
    if version != "rsi 0.13.0":
        raise SystemExit(f"CTOLoopRust requires rsi 0.13.0, found {version}. "
                         "Use --rsi-bin with the isolated cf5418f build (see ECOSYSTEM.zh-CN.md).")
    print(f"{version} sha256={digest(rsi.read_bytes())}", flush=True)
    # Only the synthetic test harness is wrapped. Preserve NOX's negative cases,
    # independent signing, live host observations, revocation and rollback checks.
    spec = importlib.util.spec_from_file_location("engineering_system", NOX / "tests/system.py")
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    original, simulate = fixture.command, fixture.observations
    cohorts, checked = {}, []
    with tempfile.TemporaryDirectory() as tmp:
        # Redirect only the fixture's sibling paths, never the installed binary.
        project = Path(tmp)
        for name in ("LLM-CLAW", "LLM-KG", "LLM-KEE"):
            (project / name).symlink_to(fixture.PROJECT / name, target_is_directory=True)
        release = project / "PERFITRSI/target/release"
        release.mkdir(parents=True)
        (release / "rsi").symlink_to(rsi)
        fixture.PROJECT = project

        def observations(state, phase, *args, **kwargs):
            if phase in ("replay", "shadow"):
                exp = dict(epoch="trial", snapshot=state["snapshot"], kind=phase,
                           baseline=state["baseline"], candidate=state["candidate"]["version"])
                cohorts[phase] = freeze(Path(tmp), exp, 40)
            return simulate(state, phase, *args, **kwargs)

        def command(argv, payload=None, env=None, ok=True):
            reference = original(argv, payload, env, ok)
            if (ok and argv[-1] == "prepare" and payload["kind"] in cohorts
                    and len(payload["rows"]) > 2):
                phase = payload["kind"]
                frozen = cohorts[phase]
                exp = {k: v for k, v in payload.items() if k != "rows"}
                batch = dict(manifest_sha256=frozen[1], experiment=exp, rows=payload["rows"])
                guarded = prepare(frozen, batch, argv[2], worker=argv[0])
                assert guarded == reference
                checked.append(phase)
                return guarded
            return reference

        fixture.observations, fixture.command = observations, command
        fixture.test_system()
    assert checked == ["replay", "shadow"] * 2, checked
    print("Eight-repository fixture: 4 x 40 frozen pairs, promotion, revocation and rollback passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--system", action="store_true")
    parser.add_argument("--rsi-bin", type=Path, default=ROOT.parent / "PERFITRSI/target/release/rsi")
    args = parser.parse_args()
    test_contract()
    if args.system:
        system(args.rsi_bin)
