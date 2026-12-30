# Minimal intervention learning

Opt-in team mode. No changes to ordinary eval scores, approval, or deployment
authority. Use a private evaluation deployment. The SQLite snapshot restores
Runner's round, goal, plan, selected output, checker feedback, history and
consumed budgets. It does **not** snapshot a Docker filesystem, a Git worktree,
a backend conversation or a model's state. Use a pinned checkout/image and
stateless agents. Do not use a backend with shared chat history or external
side effects for a controlled comparison.

## Enable

1. Follow TEAM.md. Choose a new private state directory. Add
   `"guidance_after_round": 1` to a profile with at least two rounds and
   enough remaining call/token/cost budget. Supply `--team-guidance-file`
   with a dedicated token (same file format as the service token; never
   reuse the API or approval token). Use the usual Bearer header as well.
2. Optional: set `"allow_guidance_trials": true` and `--team-queue 4` or
   larger. Only a request with a heuristic launches the extra three jobs.
   **Each arm gets its own copy of the remaining budget**; total new spend
   can be four times that remainder. No trial is an external action.
3. A failed check at the selected round yields `awaiting_guidance`, releases
   the worker and ends the current event stream. Cancel still works.
   Read GET /v1/teams/{id}/episode. Send the returned checkpoint in a
   POST /v1/teams/{id}/guidance with X-Team-Guidance and a JSON body:

```json
{
  "checkpoint": "<64 hex characters>",
  "actor": "human",
  "kind": "direction",
  "seconds": 30,
  "hint": "Check whether the lock scope crosses await."
}
```

Actors are operator-declared human, mentor or script. Use zero seconds for
non-human sources and measured time for human advice. Kinds: clarification,
information, environment, direction, location, solution, implementation;
retry omits hint and heuristic. Guidance confers no authorization. For a
controlled experiment supply an additional distinct heuristic string for
direction, location or solution. For example, pass a local JSON object
containing just the hint to `llm-kee memory distill hint.json`. This selects
from closed diagnostic templates; use the returned heuristic only for a
candidate, not on hold. Never submit credentials, verifier answers or
sensitive data. Workers receive hints; reviewers do not receive the field,
but worker output can echo it. Secure backend logs, SQLite and receipts.

Exact duplicate requests return 202 with duplicate=true. Conflicting or stale
checkpoints return 409; insufficient queue capacity returns 429 without a
partial fork. Reconnect to events after resume. The primary job follows
normal checks and approval. The retry, reflection and heuristic jobs cannot
become delivery successes. Guided runs cannot seed normal team history or
memory_from. The episode view supplies per-arm IDs, guidance hashes,
cumulative costs, output digests and status. To compute incremental costs
subtract before once per arm. Do not add the common prefix four times.

## Independent recheck

Use PERFIT-Bench's mil episode command with independent verifier outputs.
Hash the selected output using Runner's compact serde_json bytes. Freeze
each verifier and its budget before the run; do not pass its private tests to
the agents. Repeating the same request retrieves a receipt, not a new sample.
For independent repeats use fresh jobs and isolated inputs. A single
four-arm comparison only nominates a candidate for new tasks.

## Test

From this repository with the sibling projects present:

```sh
cargo build --release --locked --bins
cargo build --locked --manifest-path ../NOX/integrations/engineering/Cargo.toml
cargo build --release --locked --manifest-path ../LLM-KEE/Cargo.toml --bin llm-kee
python3 tests/team.py -k guidance
python3 tests/intervention.py -v
```

The integration uses scripted replies, a deterministic external output
check and isolated real KEE scratch drafts. It measures plumbing, not LLM
quality, human labor or a real Harbor benchmark.
