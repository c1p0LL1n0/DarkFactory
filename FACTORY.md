# FACTORY

## Room
- Band room: Dark Factory v2 (`c86d6b74-7f8b-40f3-a102-02263fa714d2`)
- Result repo: `git@github.com:c1p0LL1n0/DarkFactory.git` (main)

## Seats / roles
- Planner (`42viri/planner`, d59b71ce-8ca2-4fce-a217-f68281413cda): decompose stages, hand off, route verification, freeze accepted increments.
- Coder (`42viri/coder`, 2feb497a-19fb-467a-80b4-e15e1d731b26): implement scoped stage only, commit with evidence.
- Reviewer (`42viri/reviewer`, d23664d6-be67-4b30-a995-540e570a61f9): independent gate from exact commit (clean build, harness, probes), ACCEPTED/REJECTED.
- Watcher (`42viri/watcher`, 4fb7a907-e563-4790-9414-0e40b082fe06): model/quota/context health, rotate only on confirmed evidence.

## Process
- One stage at a time in order (1->4). Next stage opens only after accepted+frozen previous.
- Coder posts commit hash + commands + results. Reviewer runs isolated harness gate on exact commit.
- No kickoff code copied; specs read from kickoff package.

## Skills / discipline
- Skills source: `agent-team/skills/` (`planner`, `backend-engineer`, `validator`, `watcher`, `autonomous-execution`, `devops-engineer`).
- Rules: result-only messages (<=3 lines), no reasoning dumps, fresh timestamped `--out`, stop after 2 empty tool outputs, no secret leakage.
