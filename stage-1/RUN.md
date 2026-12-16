# Exposure — stage 1

The stage-1 Exposure HTTP backend: it tracks what each deployment runs, which
published advisories that software is exposed to, and which upgrades to make each
day with the maintenance time available.

Python 3 standard library only — no packages to install, no network access needed
at run time. State is persisted to SQLite under `/data` (override with `STATE_DIR`)
and survives a restart of the container, including one that kills the process.

## Build and start

From this folder:

```sh
docker build -t exposure-stage1 .
docker run -d --name exposure-stage1 -e PORT=8080 -p 8080:8080 exposure-stage1
```

The image listens on `$PORT` (8080 by default). State lives in `/data` inside the
container, which is kept across `docker restart`.

## Check it is up

```sh
curl http://127.0.0.1:8080/health
# {"status": "ok"}
```

## Stop

```sh
docker rm -f exposure-stage1
```