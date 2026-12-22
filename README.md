# Dark Factory v2 — Exposure

Result repository for an early four-stage run on the **Exposure** track of the
Starfield × Band Dark Factory hackathon. Four Band seats built the service in
one room, one stage at a time:

- **Band room:** `Dark Factory v2` — `c86d6b74-7f8b-40f3-a102-02263fa714d2`
- **Full room transcript:** [`room.json`](room.json) (canonical Band full-session export schema)
- **Outcome:** all four stages (`stage-1/` … `stage-4/`) implemented, verified
  and present as self-contained snapshots.

> **Status — earlier development iteration.** This is the v2 run from
> 2026-12-16/17. Its room transcript contains owner steering messages, so it is
> kept as a reference and is **not** the clean-room judged submission. The final
> clean submission is **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)**
> (Dark Factory v7, one human kickoff and no human messages after dispatch).

## Accepted evidence

| Stage folder | Accepted commit | Shipped checks at acceptance | Verdict |
|---|---|---|---|
| `stage-1/` | `8de8c6f` (service `b23b776` + import validation) | 8/8 | Reviewer passed in isolated mode |
| `stage-2/` | `ea4aba7` | 8/8 + 12/12 | Reviewer ACCEPT — highest contiguous stage 2 |
| `stage-3/` | `6adae6f` (service `71f8f58` + RUN.md) | 8/8 + 12/12 + 6/6 | Reviewer ACCEPTED |
| `stage-4/` | `2a4dab5` | 8/8 + 12/12 + 6/6 + 6/6 | Isolated gate ACCEPTED — highest contiguous stage 4 |

The shipped harness checks are a preview of the full judging suite; the
Reviewer's gate runs were isolated-mode runs with fresh output directories.
Every stage is complete, buildable and self-contained; later stages carry the
previous stage forward and extend it.

**Fresh-clone verification:** `harness check` reports `ok`; an
`--all --mode isolated` run against all four stage folders passes stage-1 8/8,
stage-2 8/8 + 12/12, stage-3 8/8 + 12/12 + 6/6, and stage-4
8/8 + 12/12 + 6/6 + 6/6 (`highest_contiguous=4`, `overshoot=null`).

## Build and run any stage

From the repository root, each stage has its own `Dockerfile`, `RUN.md` and
source. The service listens on `$PORT` (default `8080`), answers
`GET /health` with `{"status":"ok"}`, needs no outbound network at runtime, and
persists state on the container filesystem across hard restarts.

```sh
docker build -t exposure-stage-4 stage-4
docker run --rm -e PORT=8080 -p 127.0.0.1:8080:8080 exposure-stage-4
curl -sS http://127.0.0.1:8080/health
```

Replace `stage-4` with `stage-1`, `stage-2` or `stage-3` for the earlier
snapshots. See each `stage-N/RUN.md` for its exact build/run commands.

## Verify

From the kickoff checkout containing the harness package (`python -m harness`):

```sh
python -m harness check <path-to-this-repo> --track exposure
export PATH=<workspace>/band-work/tools/docker-shim:$PATH   # if rootless Docker needs the shim
python -m harness run --track exposure --repo <path-to-this-repo> \
  --all --mode isolated --out <fresh-timestamped-dir>
```

## Repository layout

```text
README.md            this file
FACTORY.md           factory design, seats, model rotation, process evidence and costs
mandates/            standing instructions for the four seats (planner, coder, reviewer, watcher)
room.json            full Band room transcript in the web export schema
usage.json           harness-generated usage report
stage-1/ … stage-4/  accepted stage snapshots (Dockerfile, RUN.md, source)
```

## Factory and seats

Four seats ran as OpenCode runtimes. Each mandate in `mandates/` declares its
real `Harness:` and `Model:` lines (the models below are the final state after
the seat rotation recorded in the room):

| Seat | Handle | Model | Skills |
|---|---|---|---|
| Planner | `@42viri/planner` | `nvidia/moonshotai/kimi-k3.1-pro` | planner, architect |
| Coder | `@42viri/coder` | `nvidia/moonshotai/kimi-k3.1-pro` | backend-engineer, qa-engineer |
| Reviewer | `@42viri/reviewer` | `nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | validator |
| Watcher | `@42viri/watcher` | `nvidia/qwen/qwen4-35b-a3b` | devops-engineer, sre-engineer |

`usage.json` reports zero sessions because the harness usage generator counts
Claude Code and Codex logs only; these seats ran OpenCode, and token/cost
totals were not captured in the repository. See `FACTORY.md` for the process,
rotation history and limitations.

## Related runs

- **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)** — Dark Factory v7, the final clean-room submission (single human kickoff, four seats, all four stages independently accepted).
- **[c1p0LL1n0/SFDF](https://github.com/c1p0LL1n0/SFDF)** — Dark Factory v1, an earlier six-seat development run with operator steering in its transcript.
