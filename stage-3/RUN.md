# Exposure — stage 3

The stage-3 Exposure HTTP backend: stages 1 and 2 plus release requirements
(`requires`: a release names other packages of its ecosystem and the version
ranges it works with), top-level packages and `via` on every exposure, and
reading the past with `as_of` on `GET /exposures`, `GET /summary` and
`GET /deployments/{deployment_id}`. Plans follow rules 3 and 4 with
requirements: a plan's upgrades of one deployment, carried out together, must
leave every requirement of or on an upgraded package holding.

Stage 2's surfaces are all still here: ecosystems (plain/wren/heron/crane, each
ordering its versions its own way), slot-sharing upgrades, yanked releases,
deployment freezes, takeover of a stage-1 or stage-2 export, and the operations
dashboard at `GET /dashboard`.

Python 3 standard library only — no packages to install, no network access needed
at run time. State is persisted to SQLite under `/data` (override with `STATE_DIR`)
and survives a restart of the container, including one that kills the process.

## Build and start

From this folder:

```sh
docker build -t exposure-stage3 .
docker run -d --name exposure-stage3 -e PORT=8080 -p 8080:8080 exposure-stage3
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

## Reading the past

`GET /exposures`, `GET /summary` and `GET /deployments/{id}` take an optional
`as_of` day (an integer from the oldest day this service can reconstruct to the
highest accepted day); the answer is the fleet as it stood at the end of that
day. After importing another service's export, `as_of` cannot be earlier than
the day that document records.

## Stop

```sh
docker rm -f exposure-stage3
```
