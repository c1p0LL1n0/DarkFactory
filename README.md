# Dark Factory v2 — Exposure

Result repository for the Starfield Exposure track (Band dark factory run).

## What this is
- Stage-by-stage HTTP service implementation for `exposure` (stages 1-4).
- Each stage is a self-contained deliverable in `stage-1/` ... `stage-4/` with `Dockerfile` and `RUN.md`.

## Accepted evidence (isolated harness)
- Stage 4 isolated gate (commit `2a4dab5`): **PASS** (stages 1-4 pass, highest contiguous stage 4, claimed stage 4).
- Report: `/tmp/opencode/s4-iso-1797475691/report.json` (local run artifact).

## Run / verify
From `starfield-buildathon-2026/`:

```bash
export PATH=/goinfre/ihavauch/Hackathon_online/band-work/tools/docker-shim:$PATH
.venv/bin/python -m harness run --track exposure --repo /goinfre/ihavauch/Hackathon_online/band-work/result-v2 --stage 4 --mode isolated --out /tmp/opencode/s4-iso-<ts>
```

See each `stage-*/RUN.md` for service run commands.
