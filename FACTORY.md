# FACTORY — Dark Factory v2 (Exposure)

This is the factory design and run record for the Dark Factory v2 repository.
It is deliberately generic about the process; task-specific requirements lived
only in the room handoffs and task briefs.

## Run identity and status

- **Band room:** `Dark Factory v2` — `c86d6b74-7f8b-40f3-a102-02263fa714d2`
- **Transcript:** `room.json` — full session export (6,418 unique messages/events; 50 human text messages including the kickoff, checkpoint/rotation instructions and scope clarifications).
- **Result repository:** `git@github.com:c1p0LL1n0/DarkFactory.git` (public `main`).
- **Run window:** kickoff `2026-12-16T17:18:03Z`; stage-4 isolated gate accepted `2026-12-17T02:49:11Z` (~9 h 31 m wall clock).
- **Status:** earlier development iteration. The room includes owner steering
  messages and mid-run model rotations, so this is **not** the clean-room judged
  submission. The final clean submission is
  **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)** (v7:
  one human kickoff, no human messages after dispatch).

## Seats and mandates

All four seats ran OpenCode. Their standing instructions are in `mandates/`;
the headers use the final models after the rotation recorded in the room.

| Seat | Handle / Band id | Harness / final model | Skills | Role |
|---|---|---|---|---|
| Planner | `@42viri/planner` (`d59b71ce-8ca2-4fce-a217-f68281413cda`) | OpenCode / `nvidia/moonshotai/kimi-k3.1-pro` | planner, architect | Lead: decomposes stages, hands off complete requirements, routes verification, freezes accepted stages. Never edits code. |
| Coder | `@42viri/coder` (`2feb497a-19fb-467a-80b4-e15e1d731b26`) | OpenCode / `nvidia/moonshotai/kimi-k3.1-pro` | backend-engineer, qa-engineer | Sole editor of `stage-N/`: builds, tests, commits coherent slices, posts commit hash + commands + fresh report path. |
| Reviewer | `@42viri/reviewer` (`d23664d6-be67-4b30-a995-540e570a61f9`) | OpenCode / `nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | validator | Independent verifier: clean build, isolated gate with fresh `--out`, own probes, ACCEPTED/REJECTED verdict. Never edits implementation. |
| Watcher | `@42viri/watcher` (`4fb7a907-e563-4790-9414-0e40b082fe06`) | OpenCode / `nvidia/qwen/qwen4-35b-a3b` | devops-engineer, sre-engineer | Model/quota health monitor; rotates a seat only on confirmed evidence and verifies the live model afterward. |

**Model rotation:** the kickoff started with `nvidia/qwen/qwen4-35b-a3b` for
Planner and `nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` /
`nvidia/poolside/laguna-xs-2.1` variants in the room setup. On 2026-12-16 the
Watcher rotated seats as instructed; its 22:30Z verification confirmed
Planner/Coder on `nvidia/moonshotai/kimi-k3.1-pro`, Reviewer on
`nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`, and Watcher on
`nvidia/qwen/qwen4-35b-a3b`. The `Model:` lines in `mandates/` match that final
configuration.

## Process

For each ordered stage (`stage-1` → `stage-4`):

1. **Plan and dispatch** — Planner reads only the current stage specification,
   creates a shared task with the complete brief, and posts one direct handoff
   to Coder (with Planner/Reviewer routing).
2. **Build and commit** — Coder implements only in `stage-N/`, tests slices
   locally and with the harness, commits coherent increments and posts the
   full commit hash, exact commands, fresh `--out` path and results.
3. **Independent gate** — Planner routes the exact commit to Reviewer.
   Reviewer builds/verifies from the exact revision, runs the isolated harness
   with a fresh `--out`, probes uncovered behavior, and posts
   ACCEPT/ACCEPTED or a reproducible defect. No self-acceptance.
4. **Freeze and carry forward** — On acceptance Planner freezes the stage;
   the next stage copies the frozen previous folder forward unchanged and adds
   only the new stage's behavior. Frozen folders are not edited without a new
   planner task.
5. **Final report** — Planner records the final revision, checks and remaining
   risks.

## Evidence

| Stage | Accepted commit | Checks | Acceptance evidence |
|---|---|---|---|
| `stage-1/` | `8de8c6f` (service `b23b776` + import validation fix) | 8/8 | Reviewer verified exact revision; final isolated pass confirmed at `8de8c6f`. |
| `stage-2/` | `ea4aba7` | 8/8 + 12/12 | Reviewer ACCEPT — stage 1 and stage 2 passing, highest contiguous stage 2, share 1.0. |
| `stage-3/` | `6adae6f` (code `71f8f58` + RUN.md) | 8/8 + 12/12 + 6/6 | Reviewer ACCEPTED; stage-4 probe fails as expected (no overshoot). |
| `stage-4/` | `2a4dab5` (plus docs commit `ad8f245`) | 8/8 + 12/12 + 6/6 + 6/6 | Owner-recorded isolated gate acceptance: highest contiguous stage 4, claimed stage 4; report `/tmp/opencode/s4-iso-1797475691/report.json`. |

`README.md`, `FACTORY.md`, `mandates/`, `room.json` and `usage.json` were added
on top of the accepted source in the documentation commit; the stage folders
are unchanged by that commit.

## Costs and limitations

- `usage.json` is generated by the harness usage command and reports
  `sessions: 0`. The generator reads Claude Code and Codex logs; all seats ran
  OpenCode, so per-token usage and provider spend were not captured in this
  repository. No paid plan or per-token bill is recorded here.
- This was an early v2 rehearsal: the room contains owner steering and a
  mid-run model rotation, and some gates were coordinated by the owner. It
  should not be presented as a clean-room factory run.
- The shipped checks are a subset of the hidden judging suite.
- `room.json` is a canonical Band full-session export reconstructed from the
  room's paginated human API messages (deduplicated by message id, sorted
  chronologically); it contains no credentials.

## Standing this up for another problem

1. Provide Band seats with OpenCode runtimes, Docker, Python ≥ 3.12 and the
   event harness package (use a Docker shim if rootless Docker cannot enforce
   the harness CPU settings).
2. Give each seat its generic mandate from `mandates/` with real `Harness:`
   and `Model:` lines, create a fresh room, add the seats, and confirm they
   respond.
3. Post one kickoff containing the workspace/repo/check paths, ordered stage
   table, exact harness command and collaboration rules. Do not steer after
   dispatch.
4. Let Planner drive the plan → build → independent gate → freeze loop; keep
   evidence in the room and use fresh output directories for every run.
5. Package the result with `README.md`, `FACTORY.md`, `mandates/`, the full
   room export `room.json`, `usage.json` and only the completed stage folders.

## Related runs

- **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)** — final clean v7 submission.
- **[c1p0LL1n0/SFDF](https://github.com/c1p0LL1n0/SFDF)** — earlier v1 six-seat run with owner steering.
