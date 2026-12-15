# The deterministic counterparts

An agent on every commit costs money and energy and can vary between runs; a script gives the
same answer every time. Keep the agent for the rules that are hard to code and for a new rule
written as a sentence; these scripts check the cheap rules with no model in the loop, for a
pipeline or a schedule.

Each is standard-library Python 3 or plain bash, runs from the repository root, reads the same
sources the MCP tools read through the server's own functions (`mcp-tools/mtg_mcp_server.py`),
names its ADL manifest and ASSERT in its header comment, prints one line per finding and a final
`PASS` or `FAIL`, and exits 0 for pass and 1 for fail.

| Script | Fitness function | Exits 1 when |
|---|---|---|
| `static/check_data_boundaries.py` | 1. Data ownership and 2. Cache ownership, from the deployed configuration alone | a Deployment's `DB_URL` or `CACHE_URL` names a store its ownership ASSERT does not allow it, or the Student Sign-in sets a `DB_URL` |
| `dynamic/check_queue_depth.py` | 8. Queue depth | `student-answer` (or `--queue`) holds `--threshold` (default 100) messages or more, ready plus unacknowledged, or the broker cannot be read |
| `dynamic/check_connections.py` | 9. Connections | the `answers-db` pools' maxima sum to 10 or more, the connections in use reach the limit or the database refuses one, any pool reports a pending connection, or a configured pool is not in Prometheus yet (BLIND) |
| `actions/scale_on_queue_depth.sh` | 10. Scaling | it cannot read the depth or the replicas, the scale fails, or `MAX_REPLICAS` is outside the manifest's bounds |
| `ndqms/ndqms.py` | 11. NDQMS | a quantum's NDQMS exceeds 0.5 or the mean exceeds 0.3 (structural measurement), or a quantum publishes a shared-database channel; it says which |

```bash
python3 fitness/static/check_data_boundaries.py
python3 fitness/dynamic/check_queue_depth.py --threshold 100
python3 fitness/dynamic/check_connections.py
fitness/actions/scale_on_queue_depth.sh
python3 fitness/ndqms/ndqms.py --traffic uniform
```

`check_data_boundaries.py` needs only Kubernetes. The others need the layers named for their
fitness function in `mcp-tools/README.md`.

## The action, on a schedule

`scale_on_queue_depth.sh` reads the `student-answer` depth; at or above `THRESHOLD` (default the
manifest's `ANSWER_QUEUE_DEPTH_THRESHOLD`, 100) it scales the Auto Grader out to `MAX_REPLICAS`
(default the manifest's `MAX_AUTO_GRADERS`, 8); once the queue is drained on two reads it scales
in to `MIN_AUTO_GRADERS` (1); otherwise it changes nothing and says so, so running it again is
harmless. It reads both constants from `adl/infrastructure/mtg-capabilities.adl` on every run and
refuses a `MAX_REPLICAS` outside them. Every line it logs is timestamped, and the one that
matters starts with `ACTION:`.

On a workstation it reads the depth through the MCP server's CLI mode and scales with `kubectl`.
In the cluster, `actions/cronjob.yaml` runs it every minute with a service account that may get
and patch the scale of `auto-grader-service` and nothing else; the depth comes from the broker's
management API with the broker's own credentials Secret. The script and the manifest it reads
travel in one ConfigMap, made from the repository:

```bash
kubectl -n mtg create configmap mtg-scale-on-queue-depth \
  --from-file=fitness/actions/scale_on_queue_depth.sh \
  --from-file=adl/infrastructure/mtg-capabilities.adl
kubectl apply -f fitness/actions/cronjob.yaml
kubectl -n mtg logs -l job-name --tail=5 --prefix   # the latest runs
```

Remove it:

```bash
kubectl delete -f fitness/actions/cronjob.yaml --ignore-not-found
kubectl -n mtg delete configmap mtg-scale-on-queue-depth --ignore-not-found
kubectl -n mtg scale deploy/auto-grader-service --replicas=1
```

## NDQMS and its chart

`ndqms.py` computes fitness function 11 in full and prints every term for every edge and both
quanta, with the same arithmetic the agent is given (`mtg_mcp_server.ndqms`):

```bash
python3 fitness/ndqms/ndqms.py --traffic uniform      # the structural measurement: the README's baseline
python3 fitness/ndqms/ndqms.py --traffic observed     # adds the observed measurement
python3 fitness/ndqms/ndqms.py --offline              # the ADL and the chart's configuration, no cluster
python3 fitness/ndqms/ndqms.py --offline --assume-env auto-grader-service:DB_URL=postgresql://test-db:5432/test
```

`--traffic uniform` gives every edge traffic 1.0 and reproduces the baseline in
`mcp-tools/README.md` term for term: Administration QI 0.4, QCA 1.0, S +0.4; Testing QI 0.6,
QCA 1.0, S +0.6; NDQMS 0 for both, PASS. `--traffic observed` adds the measurement with the
traffic seen since the install (messages per queue, requests per call). `--assume-env
SERVICE:VAR=VALUE` overrides one service's configuration, live or offline, so the
shared-database case can be measured without touching the cluster.

`--chart` draws both measurements on the quantum main sequence, the book's NDQMS figure, as one
SVG (standard library only): quantum instability on the horizontal axis, quantum contract
abstraction on the vertical, the main sequence QCA + QI = 1 and the Zone of Pain below it, a
circle per quantum at its structural measurement and a square at its observed measurement, joined
by an arrow. With `--offline` it draws the structural measurement only, and says so.

```bash
python3 fitness/ndqms/ndqms.py --chart ndqms.svg
rsvg-convert -d 150 -p 150 -o ndqms.png ndqms.svg                        # librsvg
inkscape ndqms.svg --export-type=png --export-dpi=150                    # or Inkscape
```

Each circle and square carries its quantum and its QI and QCA as `data-` attributes, the same
values the table prints in that run.
