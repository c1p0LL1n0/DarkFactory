# Exposure — stage 2

The stage-2 Exposure HTTP backend: stage 1 plus ecosystems (plain/wren/heron/crane,
each ordering its versions its own way), slot-sharing upgrades, yanked releases,
deployment freezes, takeover of a stage-1 export, and the operations dashboard at
`GET /dashboard`.

Python 3 standard library only — no packages to install, no network access needed
at run time. State is persisted to SQLite under `/data` (override with `STATE_DIR`)
and survives a restart of the container, including one that kills the process.

## Build and start

From this folder:

```sh
docker build -t exposure-stage2 .
docker run -d --name exposure-stage2 -e PORT=8080 -p 8080:8080 exposure-stage2
```

The image listens on `$PORT` (8080 by default). State lives in `/data` inside the
container, which is kept across `docker restart`.

## Check it is up

```sh
curl http://127.0.0.1:8080/health
# {"status": "ok"}
```

The dashboard is at `http://127.0.0.1:8080/dashboard` (no token needed to load the
page; the ops token is entered in the browser).

## Stop

```sh
docker rm -f exposure-stage2
```