# Exposure — stage 4

The self-contained stage-4 Exposure HTTP backend. It includes stages 1–3 and adds
advisory amendments and withdrawals, late exploit reports, scans up to 14 days late,
acceptance-ordered `known` reads, and accepted risk. Deployment, exposure, summary,
plan, dashboard, import/export and SQLite-WAL persistence behavior carry forward.

Python 3 standard library only: no packages to install and no runtime network access.
State is persisted under `/data` (override with `STATE_DIR`) and every completed
mutation is flushed before its response, including across SIGKILL and restart.

## Build and start

From this folder:

```sh
docker build -t exposure-stage4 .
docker run -d --name exposure-stage4 -e PORT=8080 -p 8080:8080 exposure-stage4
```

The image listens on `$PORT` (8080 by default). State lives in `/data` inside the
container, which is kept across `docker restart`.

## Check it is up

```sh
curl http://127.0.0.1:8080/health
# {"status": "ok"}
```

The operations dashboard is at `http://127.0.0.1:8080/dashboard`.

## Time-based reads

`GET /exposures`, `GET /summary` and `GET /deployments/{id}` accept `as_of`.
`GET /exposures` and `GET /summary` also accept `known` together with `as_of` to
show the earlier day as known at the end of the `known` day. Late scans and exploit
reports are included in ordinary `as_of` reads, but only requests in the relevant
acceptance-history prefix are included in a `known` read.

## Stop

```sh
docker rm -f exposure-stage4
```
