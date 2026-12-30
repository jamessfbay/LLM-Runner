import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import path_pool as runner


def request(i):
    return {"question": f"Find\nfile {i}", "files": [f"src/\u00e9 {i}.rs"], "limit": 5}


def ranking(paths):
    return {arm: paths for arm in ("lexical", "structure", "hybrid")}


def cli(payload, *args):
    return subprocess.run(
        [sys.executable, "-I", "-B", runner.__file__, *args], input=payload,
        capture_output=True, text=True, timeout=15,
    )


class PathPoolTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"NODE_ENV": "test", "NOX_DEPLOY_LEARNING": "0"}))
        self.packet = {"workers": 2, "requests": [request(0), request(1)]}

    def test_real_cli_preserves_order_across_full_batch(self):
        rows = [request(i) for i in range(32)]
        rows[0]["files"] = []
        rows[1]["files"] *= 2
        rows[2]["files"] = ["line\nbreak.rs"]
        result = cli(json.dumps({"workers": 4, "requests": rows}))
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [ranking(list(dict.fromkeys(row["files"]))) for row in rows]
        self.assertEqual(json.loads(result.stdout), {"results": expected})

    def test_real_workers_are_bounded_reused_and_reaped(self):
        rows = [dict(request(i), files=[f"dir{i}/{j}.rs" for j in range(8)]) for i in range(9)]
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            with patch.object(runner, "serve", wraps=runner.serve) as serve:
                results = runner.run_batch({"workers": 2, "requests": rows})["results"]
        self.assertEqual(spawn.call_count, 2)
        for call in spawn.call_args_list:
            self.assertEqual(call.args, ([ROOT.parent / "LLM-KG/target/release/examples/path_rank"],))
            self.assertEqual(call.kwargs["env"], {"LANG": "C"})
        for call in serve.call_args_list:
            child = call.args[0]
            self.assertEqual(child.returncode, 0)
            self.assertTrue(child.stdin.closed and child.stdout.closed)
        for row, result in zip(rows, results, strict=True):
            for paths in result.values():
                self.assertEqual(len(set(paths)), 5)
                self.assertTrue(set(paths).issubset(row["files"]))

    def test_empty_batch_never_spawns(self):
        with patch.object(subprocess, "Popen") as spawn:
            self.assertEqual(runner.run_batch({"workers": 4, "requests": []}), {"results": []})
            spawn.assert_not_called()

    def test_rejects_invalid_packets_before_startup(self):
        bad = [None, [], {"requests": []}, {**self.packet, "command": "other"},
               {**self.packet, "requests": {}}, {**self.packet, "requests": [request(1)] * 33}]
        bad.extend({**self.packet, "workers": n} for n in (0, -1, 5, True, 1.0, "2"))
        for update in ({"args": []}, {"question": " "}, {"question": 1},
                       {"files": "x"}, {"files": [""]}, {"files": ["a\0b"]},
                       {"files": [1]}, {"limit": True}, {"limit": 5.0}, {"limit": 6}):
            bad.append({"workers": 1, "requests": [request(0), {**request(1), **update}]})
        with patch.object(subprocess, "Popen") as spawn:
            for packet in bad:
                with self.subTest(packet=packet), self.assertRaises(ValueError):
                    runner.run_batch(packet)
            for env in ({"NODE_ENV": " Production "}, {"NOX_DEPLOY_LEARNING": "1"}):
                with patch.dict(os.environ, env), self.assertRaisesRegex(ValueError, "development"):
                    runner.run_batch(self.packet)
            spawn.assert_not_called()

    def test_cli_rejects_overrides_and_duplicate_keys_without_stdout(self):
        good = json.dumps(self.packet)
        for payload, args in ((good, ["other"]), (good + good, []),
                              ('{"workers":1,' + good[1:], []), ("null", [])):
            result = cli(payload, *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr)

    def test_every_arm_is_scoped_to_one_request(self):
        row = dict(request(0), files=["a", "b"])
        good = ranking(row["files"])
        for arm in good:
            for paths in ([], ["a"], ["a", "a"], ["a", "b", "a"], ["a", 1],
                          ["a", request(1)["files"][0]], "ab"):
                line = json.dumps({**good, arm: paths}).encode() + b"\n"
                with self.subTest(arm=arm, paths=paths), self.assertRaises(ValueError):
                    runner.validate_result(line, row)

    def test_worker_rejects_protocol_errors_and_unsuccessful_exit(self):
        row = request(0)
        good = json.dumps(ranking(row["files"])).encode() + b"\n"
        for reply in (b"", b"bad\n", b"{}\n", good[:-1], good * 2,
                      b'{"lexical":[],' + good[1:], b'{"extra":[],' + good[1:], good):
            child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(reply))
            child.wait.return_value = 1 if reply == good else 0
            jobs = runner.SimpleQueue()
            jobs.put((0, row))
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                runner.serve(child, jobs, [None])

    def test_timeout_kills_and_reaps_blocked_workers(self):
        def stall(child, jobs, results):
            child.stdout.read(1)  # Real path_rank is waiting for stdin.

        with (patch.object(runner, "serve", side_effect=stall) as serve,
              patch.object(runner, "TIMEOUT_SECONDS", 0.1),
              self.assertRaises(TimeoutError)):
            runner.run_batch(self.packet)
        self.assertEqual(serve.call_count, 2)
        for call in serve.call_args_list:
            child = call.args[0]
            self.assertLess(child.returncode, 0)
            self.assertTrue(child.stdin.closed and child.stdout.closed)

    def test_partial_startup_failure_reaps_first_worker(self):
        start = subprocess.Popen
        children = []

        def spawn(*args, **kwargs):
            if children:
                raise OSError("second worker failed")
            children.append(start(*args, **kwargs))
            return children[0]

        with patch.object(subprocess, "Popen", side_effect=spawn), self.assertRaises(OSError):
            runner.run_batch(self.packet)
        self.assertLess(children[0].returncode, 0)
        self.assertTrue(children[0].stdin.closed and children[0].stdout.closed)


if __name__ == "__main__":
    unittest.main()
