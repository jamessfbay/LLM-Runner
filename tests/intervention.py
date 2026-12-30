"""Opt-in sibling integration: run from LLM-Runner. Mock replies, real queues and KEE drafts."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import unittest

import team

ROOT = Path(__file__).resolve().parents[2]
NOX = ROOT / "NOX/integrations/engineering"


def digest(data):
    return sha256(data).hexdigest()


class Integration(unittest.TestCase):
    def test_scratch_not_promotion(self):
        host = team.Teams()
        self.addCleanup(host.doCleanups)
        host.setUp()
        host.profile.update(guidance_after_round=1, allow_guidance_trials=True)
        goal = "needs-hint"
        hint = "Check the lock scope across await in private-file"
        input_file = host.root / "hint.json"
        input_file.write_text(json.dumps(dict(hint=hint)))
        distilled = json.loads(subprocess.check_output(
            [ROOT / "LLM-KEE/target/release/llm-kee", "memory", "distill", input_file],
            cwd=host.root))
        self.assertEqual(distilled["status"], "candidate")
        rule = distilled["heuristic"]
        self.assertNotIn("private-file", rule)
        config = json.loads((NOX / "config.example.json").read_text())
        config.update(state=str(host.root / "state"), evaluator=None,
                      kee=str(ROOT / "LLM-KEE/target/release/llm-kee"))
        cfg = host.root / "nox-config.json"
        cfg.write_text(json.dumps(config))
        cmd = [NOX / "target/debug/nox-engineering", "--config", cfg, "guidance"]
        with host.service():
            host.api(data=dict(id="example", goal=goal), expected=202)
            self.assertIn("awaiting_guidance", host.api("/example/events"))
            paused = host.api("/example/episode")
            decision = json.loads(subprocess.check_output(cmd, input=json.dumps(paused).encode()))
            self.assertEqual(decision["next"], "request_minimal_hint")
            request = dict(actor="script", seconds=0, checkpoint=paused["checkpoint"],
                           kind="direction", hint=hint, heuristic=rule)
            host.api("/example/guidance", request, 202, **{"x-team-guidance": host.guidance.read_text()})
            for arm in host.api("/example/episode")["arms"].values():
                host.api("/"+arm["job"]+"/events")
            record = host.api("/example/episode")
            proofs = {}
            for name, arm in record["arms"].items():
                actual = host.api("/"+arm["job"])["progress"]["best"]["output"]
                # Host grades the actual output; never read model self-assessment.
                output_hash = digest(json.dumps(actual, separators=(",", ":"), sort_keys=True).encode())
                proofs[name] = dict(job=arm["job"], output_sha256=output_hash, violations=0,
                                    reward={"exact": int(actual == {"title": "ok"})})
        episode = host.root / "episode.json"
        evidence = host.root / "evidence.json"
        candidate = host.root / "candidate.txt"
        episode.write_text(json.dumps(record))
        evidence.write_text(json.dumps(proofs))
        candidate.write_text(rule)
        signal = subprocess.check_output([sys.executable,"-m","perfit_bench","mil","episode",
                                          episode,evidence,"--require","exact","--pin",
                                          digest(episode.read_bytes()),"--check"],cwd=ROOT/"PERFIT-Bench")
        self.assertEqual(json.loads(signal)["actor"], "script")
        cmd.extend(["--candidate", candidate, "--pin", digest(signal)])
        draft = json.loads(subprocess.check_output(cmd,input=signal))
        self.assertEqual(draft["status"], "pending_review")
        self.assertIs(draft["production_authorized"], False)
        self.assertEqual(json.loads(subprocess.check_output(cmd,input=signal)),draft)
        store = Path(config["state"])/"intervention-trials"/draft["binding"]/".llm_kee/memory"
        self.assertEqual(len(list((store/".drafts").glob("*.json"))),1)
        self.assertFalse(list(store.rglob("*.md")))
        candidate.write_text("changed")
        self.assertNotEqual(subprocess.run(cmd,input=signal,capture_output=True).returncode,0)


if __name__ == "__main__":
    unittest.main()
