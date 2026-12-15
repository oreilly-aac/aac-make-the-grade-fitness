# Generate the Make the Grade fitness tools (MCP server, deterministic scripts, fault injection)

> This prompt generates the governing half of Make the Grade: a read-only MCP server that
> gives an AI agent eyes on the running system so the agent itself can be the fitness
> function, the deterministic scripts that check the cheap rules with no agent, the one
> fitness function that acts, and the Istio fault-injection manifests the chapter uses to
> make fitness functions fail on purpose.
>
> The prompt is the product: submit it to a fresh AI code-generation session in the root
> of this repository, which already holds `adl/` (hand-maintained, canonical, not yours to
> write or copy), `LICENSE` and `README.md`. You generate `mcp-tools/`, `fitness/`,
> `fault-injection/` and `scripts/`, and nothing else.
>
> `mcp-tools/README.md` is hand-maintained and part of this input: it already exists, the
> book points readers at it, and it holds every fitness-function command as the book ran it.
> Do not write or rewrite it. Read it first and build the server, tools and scripts so that
> every command, tool name, argument and procedure it prints works exactly as written. The
> section `mcp-tools/README.md` below describes what that README contains; treat it as the
> README's specification, not as an instruction to write one. If the code cannot match the
> README, stop and report the conflict instead of changing either. The system you observe is in a separate
> repository, `aac-make-the-grade-app`, and runs in the `mtg` namespace of the current
> kubectl context; its names are pinned at the end of this prompt and you invent no others.

## The system you are observing

Make the Grade is a standardized-testing system: two business domains (Administration,
Testing) in two architecture quanta, eight Java services, two nginx gateways, two PostgreSQL
databases (`test-db` and `answers-db`, both in the Administration Quantum),
one Valkey cache (`qa-cache`), two RabbitMQ brokers, one per quantum, all under Istio with
Prometheus, Grafana and Tempo on the cluster. A test day: an administrator starts a
scheduled test, which is published to the `scheduled-test` queue; the Test Publisher loads
it into the cache; students take it one question at a time and each answer goes to the
`student-answer` queue, confirmed durable before the next question; the Auto Grader
grades against the cache and publishes to `graded-answer`; the Answer Recorder writes each
graded answer to `answers-db` (the latest answer per student, test and question); the Reporting service reads that database, reached
from the Admin Gateway by a synchronous forward inside the Administration Quantum. The
brokers follow the domain-broker pattern: `admin-broker`, in the Administration Quantum,
carries `scheduled-test`; `testing-broker`, in the Testing Quantum, carries `student-answer`
and `graded-answer`. Each quantum publishes only to its own broker, and the quanta meet only
where a consumer reads the other quantum's broker: the Test Publisher reads `scheduled-test`
from `admin-broker`, and the Answer Recorder reads `graded-answer` from `testing-broker`.
The Testing Quantum is temporally coupled to the Administration Quantum: the Test Taker can
serve a test only once the Test Publisher has filled the cache from the scheduled test.
Each event contract is a published AsyncAPI schema in the app repository
(`contracts/asyncapi/<contract>.yaml`), whose build fails on a breaking schema change.

Read every file under `adl/` before you write anything. They are the rules the tools
exist to observe, and the fitness-function commands you write must `Read` them by their
exact paths.

## Punctuation and spelling

Punctuation in every file you write is ASCII. Never emit an em dash (U+2014) or an en dash
(U+2013), in Markdown, code comments, string literals or filenames; filenames are letters,
digits, hyphen, underscore and period only. Use a plain `-`, or rephrase with a comma, a
colon, parentheses or two sentences. Spelling is US English: honor, behavior, color.

## The MCP server, `mcp-tools/mtg_mcp_server.py`

- **Dependency-free**, standard library only. It speaks MCP (JSON-RPC 2.0 over stdio)
  directly, and observes the cluster with `kubectl` (`get`, and `exec` into pods to run
  `psql`, `valkey-cli` and `rabbitmqctl`), the RabbitMQ management API over `urllib`
  through a port-forward or `kubectl exec`, Prometheus over `urllib`, and the Tempo query
  API over `urllib`. A port-forward the server, the CLI mode or the check script opens is
  closed on every exit path, including when Claude Code ends the stdio session (stdin
  closes) and on SIGTERM; test it by running the twelve and counting
  the broker port-forwards afterwards, by program name: zero.
- **Read-only by default.** Exactly one tool mutates anything, `scale_auto_grader`, and it
  refuses to run unless the environment variable `ALLOW_ACTIONS=1` is set, so a reader
  who registers the server gets a server that cannot change the system until they say so.
  It also reads `MIN_AUTO_GRADERS` and `MAX_AUTO_GRADERS` from
  `adl/infrastructure/mtg-capabilities.adl` on every call and refuses any replica count
  outside them, naming the constant: the ADL bounds the tool itself, not only the agent
  that calls it. The script and the CronJob enforce the same bounds the same way. Test it:
  a request for one more than the maximum is refused, with or without `ALLOW_ACTIONS`.
  Every other tool returns raw observed facts and makes no judgment; the reasoning is the
  agent's.
- **Configured via env with defaults, nothing cluster-specific hard-coded:**
  `KUBE_CONTEXT` (current context), `NAMESPACE` (`mtg`), `BROKERS` (`admin-broker,testing-broker`;
  each queue is read from the broker that carries it, and every queue result names its
  broker and that broker's quantum), `BROKER_MGMT_USER` and `BROKER_MGMT_PASSWORD` (the
  chart's defaults, read from each broker's Secret `<broker>-credentials` when unset),
  `APP_REPO` (`../aac-make-the-grade-app`, where the published schemas are read), `PROM_URL` (`http://localhost:9090`), `TEMPO_URL`
  (`http://localhost:3200`), `METRIC_NAME` (`http_server_requests_seconds`),
  `SERVICE_LABEL` (`service`), `LATENCY_WINDOW` (`5m`, the PromQL range every `rate()`
  uses; no range literal anywhere in the file; reject a malformed value instead of pasting
  it into a query, and document that `1m` is the practical floor at the chart's 15 second
  scrape interval), `TRACE_LOOKBACK` (`3600` seconds), `ALLOW_ACTIONS` (unset).
- **A CLI mode** for exercising a tool without an agent:
  `python3 mcp-tools/mtg_mcp_server.py call <tool> [args]`.
- **Blind is not empty.** Any tool whose source answered but held zero series or zero
  rows for the namespace reports that in a `warnings` list with a string beginning
  `BLIND:`, never a bare empty result. A fitness function that cannot observe must fail
  red, not pass green.

The tools, by ADL concern:

Data and cache ownership (`adl/data/mtg-data-ownership.adl`):

- `get_service_config`: for every Deployment in the namespace, the `DB_URL`, `CACHE_URL`
  and `BROKER_URL` it sets, each resolved to a bare host (strip any `jdbc:` prefix and any
  `user:pass@`); one line per service, and a service that sets none says so.
- `get_db_connections`: the service-to-database and service-to-cache TCP connections
  actually observed, from Istio's `istio_tcp_connections_opened_total` via Prometheus,
  which is cumulative since the sidecars started and must say so in a `note`.

No answer lost (`adl/data/mtg-answer-consistency.adl`):

- `get_queue_depth(queue?)`: for each queue (or the named one) from the management API:
  messages ready, messages unacknowledged, consumer count, publish and deliver rates. `0`
  ready and `0` unacknowledged on every queue means the broker is drained. The plain
  `/api/queues` statistics lag the broker by 4 to 5 seconds and read 0 right after a burst,
  so read the depth with `?disable_stats=true&enable_queue_totals=true`, and confirm a drain
  with two reads before anything acts on it.
- `get_answer_counts`: the three Prometheus counters `mtg_answers_accepted_total`,
  `mtg_answers_graded_total` and `mtg_answers_recorded_total`, summed across replicas,
  and `SELECT count(*) FROM graded_answers` by `psql` inside the `answers-db` pod, in one
  payload, so an agent can see at a glance whether every accepted answer was graded,
  recorded and stored once. Also return the broker's own totals per queue (published,
  acknowledged): they are complete, while a Prometheus counter trails when an Auto Grader
  replica is removed before its last scrape (name those pods as `pods_gone`); fitness
  function 3 judges on the broker's totals and reports a trailing counter without failing.
  Count only pods of the current install: Prometheus keeps the series of pods from an
  earlier install for its whole lookback, and a reader who cleans up and reinstalls, as the
  README says, would otherwise see the old install's counts added to the new ones and a
  false FAIL. A pod belongs to the current install when it started at or after the broker
  started (`process_start_time_seconds`), whether it still runs or was removed since.
- `get_grade_sample(n)`: `n` random rows from `graded_answers` (student, test, question,
  answer, correct) and, for each, the `answer_key` field of the hash
  `mtg:test:<test_id>:q:<question_id>` read with `valkey-cli` inside the `qa-cache` pod,
  so the agent can check that every recorded grade matches the key.

Communication, the quantum boundary and contracts (`adl/integration/*.adl`):

- `get_communication_edges`: the inter-service hops observed at runtime: an asynchronous
  hop as a broker channel (queue, its publishers and consumers, and the producer to
  consumer pairs Tempo saw), a synchronous hop as a direct service-to-service HTTP flow
  from `istio_requests_total`, each tagged with the quantum of its source and destination
  so a cross-quantum edge is visible without the agent computing it. Blind views carry a
  `BLIND:` warning. Spring AMQP's publisher and consumer metrics appear only after a pod's
  first message, so after any rollout the broker view is empty until the next test day:
  fall back to Tempo's spans for those pods rather than reporting BLIND. Istio records a
  request aborted by fault injection with `destination_workload="unknown"`, so name a
  synchronous edge by the destination service when the workload is unknown, or every
  injected 503 disappears from the edge. Count every `istio_requests_total` series over the
  window the way `get_service_latency` does, value now minus value at the window's start
  with a series born inside the window counting in full: an injected abort's 503s arrive as
  a new series (`response_flags="FI"`), and `increase()` reads its first sample as zero, so
  the one 503 a walk stops on vanishes.
- `get_queue_depth` and `peek_messages` take an optional `wait` (seconds): the agent has no
  other way to wait for a drain or for a message to arrive.
- `peek_messages(queue, n)`: up to `n` messages from a queue through the management API
  with `ackmode` `reject_requeue_true`, so nothing is consumed; returns each message's
  headers and the `contract_version` header and field, or their absence.

Responsiveness, queue depth, connections and scale (`adl/infrastructure/mtg-capabilities.adl`):

- `get_service_latency(service, uri?)`: p50, p95 and p99 from the
  `http_server_requests_seconds` histogram over `LATENCY_WINDOW`, per `uri` when asked, with
  the request rate so "fast" can be told from "no traffic", and the window actually used in
  the payload. Handle the burst case: Micrometer creates a route's series on its first
  request, so a test day that completes between two scrapes lands in Prometheus as a series
  whose first sample already holds the whole count, and `rate()` or `increase()` over it is
  zero, which makes `histogram_quantile` return NaN while `_count` says 600 requests
  happened, or, beside an older series, a plausible but wrong number with no NaN to warn of
  it (an injected delay's requests are such a series, `response_flags="DI"`). So count every
  series over the window as its value now minus its value at the window's start, a series
  born inside the window counting in full, and say so in a `note` when it mattered. With no
  request at all in the window, compute the quantile over the cumulative bucket values
  (since the pod started), return it labeled `since_start`, and say why in a `note`. Also
  return `http_server_requests_seconds_max` for the route. Never return NaN as if it were a
  measurement.
  Return the mesh's view of the same requests from both of Istio's reporters, the calling
  sidecar (`reporter="source"`) and the service's own sidecar (`reporter="destination"`),
  each with its share of requests over 100, 250 and 500 ms. When the two sidecars disagree
  with each other, or either disagrees with the service's histogram (one sees requests over
  250 ms that another does not), say so in a `note` and name which views agree, so the
  agent can tell a real slow request from a gap in one metric. Observed on 2026-11-04: under
  three back-to-back rounds the service histogram and the destination sidecar both saw
  `/next` requests between 0.45 and 0.55 s while the source sidecar recorded none over
  250 ms.
- `get_db_connection_usage`: for `answers-db`, the HikariCP metrics per service from
  Prometheus (active, idle, pending, max) and `SELECT count(*) FROM pg_stat_activity WHERE
  datname = 'answers'` with `SHOW max_connections` by `psql` inside the pod, so the agent
  can compare connections in use against the limit of 10 and see whether any request
  waited.
- `get_replicas(deployment)`: desired, current and ready replicas.
- `scale_auto_grader(replicas)`: the one action. Refuses without `ALLOW_ACTIONS=1`,
  refuses a value outside 1 to 16, runs `kubectl scale deployment/auto-grader-service`,
  and returns what it changed from and to. An agent calling it after reading the queue
  depth is the acting fitness function.

Tracing:

- `find_traces(service, span_name?)`: recent traces from Tempo (id, root service and span,
  duration), newest first, plus the service names Tempo knows.
- `get_trace_spans(trace_id)`: every span, ordered, with cross-service hops paired producer
  to consumer and the gap between them.

Fourteen tools, `get_contract_schema` included. State the count only by counting what you
generated.

Also generate `mcp-tools/test_parsers.py`, offline unit tests with no cluster for the pure
functions: the `DB_URL` and `CACHE_URL` resolution to a bare host (both `jdbc:` and
`user:pass@` shapes), the reduction of an `istio_requests_total` payload and a RabbitMQ
queues payload to a normalized edge list, the quantum tagging of an edge from the service
names, the `contract_version` extraction from a peeked message, and the NDQMS arithmetic
shared with the script below.

## `mcp-tools/README.md`

Document: registering the server with Claude Code from the repository root under the exact
name `mtg-fitness` (`claude mcp add mtg-fitness -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"`;
the name is quoted in the book and in every `--allowedTools` list, so it is fixed); the
environment settings; the CLI mode; a table, derived from what each tool actually reads,
of which cluster layer each fitness function
needs; and **twelve fitness functions, in exactly this order, numbered the same way and
headed with exactly the names in bold below (`### 5. Quantum boundary`), because the book's
table of the twelve prints these numbers and names and the chapter cites them by both.**
Any other place that lists them (the cluster-layer table, the CLI mode, `fitness/README.md`)
uses the same numbers and names, and calls an ADL document a manifest. Each is one `claude -p` command that `Read`s the ADL
file named, calls the tools named, and ends in one line, `VERDICT: PASS` or `VERDICT:
FAIL`, with `--allowedTools` listing `Read` and exactly the `mcp__mtg-fitness__<tool>`
names it uses. For each, say what green looks like, how to make it red, and how to put the
system back.

Registration: say the default scope is local to the directory, so the fitness functions
run from the repository root; how to check it (`claude mcp get mtg-fitness`); how to replace
an existing registration (`claude mcp remove mtg-fitness -s local`, then add again); and how
to name the context to observe (`claude mcp add mtg-fitness -e KUBE_CONTEXT=<context> --
...`). The Prometheus and Tempo port-forwards run in the background (`&`) in the reader's
shell, and the README says to restart them when Prometheus or Tempo restarts.

Wording, in every README, script output and chart legend: NDQMS produces a **measurement**,
the structural measurement (traffic 1.0) and the observed measurement (traffic as seen),
never a "reading": the book says measurement, and the README must match it.

Cross-repository commands: state once, in the README's prerequisites, where the app clone is
(`APP=../aac-make-the-grade-app`, both cloned side by side), and write every line that runs
an app script as `(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)`, so every block
runs from the fitness repository root as pasted. Every "Back" step that changes a Deployment
ends with `kubectl -n mtg rollout status deploy/<name>`. In fitness function 6's procedure,
say that the walk waits about a minute, stops at step 2 and exits 1, which is expected there.
The check script's lists of which fitness functions each layer enables come from the same
table the README prints.

Measured numbers: the README states no number measured on a run (latencies, rates, queue
peaks, drain times, connection counts, NDQMS observed values); those vary by machine, and the
book carries the measured run. It states only values the ADL or the charts pin and the
structural NDQMS computed from the ADL, says what green and red look like, and how to read
each verdict. Put measured numbers in your final report.

Close `mcp-tools/README.md` with a **Clean up** section, as a courtesy to a reader who
borrowed a cluster: put back any red seed still applied (each one's revert command again,
in one block), delete any fault-injection manifest still applied (`kubectl delete -f
fault-injection/ --ignore-not-found`), scale the Auto Grader back to 1 and `kubectl delete -f
fitness/actions/cronjob.yaml --ignore-not-found` if the CronJob was applied, stop the Prometheus and Tempo port-forwards and any broker
port-forward left over, killed by PID and matched on the program name, so the command
cannot match the shell that runs it or a `claude -p` whose prompt quotes the pattern
(`ps -eo pid,args | awk '$2 ~ /(^|\/)kubectl$/ && /port-forward deploy\/(admin|testing)-broker/ {print $1}' |
xargs -r kill`; `pkill -f` and a plain `grep` of the command line match both), and
`claude mcp remove mtg-fitness -s local`, and end with `kubectl -n mtg rollout status deploy
--timeout=5m` (finished when every Deployment has rolled out). Say that it leaves the Make the
Grade system and the
cluster layers installed, and point at the app repository's README for those. Run it after
a full pass of the twelve and confirm `kubectl get virtualservice -n mtg` finds nothing.

1. **Data ownership**: `adl/data/mtg-data-ownership.adl`; `get_service_config`,
   `get_db_connections`. The verdict judges and names the data-ownership ASSERTs (which
   named services may access each database), never the quantum rule, which is fitness
   function 5's: Reporting reaching the Test Database breaks data ownership although both
   sit in the Administration Quantum, and the verdict must say it that way. Red: `kubectl -n mtg set env deploy/auto-grader-service
   DB_URL=postgresql://test-db:5432/test`. The Auto Grader opens no database, so its pod
   keeps running and the rollout completes, and the configured view names the service, the
   database and the ASSERT. The same seed is a Testing service configured for an
   Administration store, so fitness functions 5 and 11 go red with it too. Revert with
   `kubectl -n mtg set env deploy/auto-grader-service DB_URL-`.
2. **Cache ownership**: same ADL; `get_service_config`, `get_db_connections`. Red: set
   `CACHE_URL` on `reporting-service`.
3. **No answer lost**: `adl/data/mtg-answer-consistency.adl`; `get_queue_depth`,
   `get_answer_counts`, `get_grade_sample`. The command must wait for the broker to drain
   before judging, and must say that a mismatch between accepted and recorded with a
   drained broker is a lost answer. It judges the manifest's three ASSERTs as stated: every
   accepted answer written (the broker's acknowledged total of `graded-answer` and
   `mtg_answers_recorded_total`, which counts every write, a retake's replacement included,
   both equal to accepted); one row per student, test and question holding the latest
   answer (rows equal distinct, and a sampled row's answer equals that student's latest
   accepted answer); every recorded grade equal to the cache's key. A red case says an
   answer is unwritten, never "lost", while the broker still holds it; it is lost only if
   the broker has drained without writing it. Red: scale `answer-recorder-service` to 0
   before a test day, which leaves the `graded-answer` queue holding what was never
   written; the verdict names the gap; scale it back to 1 and the queue drains. The walk waits for the
   drain up to `DRAIN_TIMEOUT`, so the README says to run 3 from a second terminal while the
   walk waits (or to walk with `DRAIN_TIMEOUT=60`), and that the walk then ends saying the
   broker did not drain. The README also warns that this red run of 3 takes about ten
   minutes, because the command waits its full drain timeout (600 seconds) on a queue that
   has no consumer.
4. **Communication style**: `adl/integration/mtg-dynamic-quantum.adl` and
   `adl/integration/mtg-static-quantum.adl` (the sagas' asynchronous hops are declared in the
   first, the gateways' synchronous forwards in the second, so the command reads both);
   `get_communication_edges`. Red: the ADL variant you do not write; instead point the
   command at the chapter's claim and let the agent find the hop that disagrees after
   `fault-injection/reporting-abort.yaml` (below) turns the Admin Gateway's forward to
   Reporting into failures; that synchronous hop sits inside the Administration Quantum.
5. **Quantum boundary**: `adl/integration/mtg-static-quantum.adl`;
   `get_communication_edges`, `get_service_config`. The command states the ADL's rules:
   each quantum publishes only to its own broker; the only edges between the quanta are the
   Test Publisher reading `scheduled-test` from `admin-broker` and the Answer Recorder
   reading `graded-answer` from `testing-broker` (so those two services' `BROKER_URL`
   names the other quantum's broker, and no other service's may); any other cross-quantum
   edge, a publisher on the other quantum's broker, or a service configured for a database
   or cache in the other quantum is a violation. Red: the seed in fitness function 1. The
   README also shows Reporting pointed at the Test Database: a data-ownership violation
   (fitness function 1 red) that stays inside the Administration Quantum, so 5 stays green;
   run it and its revert. The README says that run at once the configured view alone turns
   1 red and the observed view may show no connection yet, and that after about 30 seconds
   (two scrapes) the observed view shows Reporting's connections to `test-db` too.
6. **Contract versions**: `adl/integration/mtg-contracts.adl`; `peek_messages` on each
   of the three queues, and `get_contract_schema` (a tool that reads
   `$APP_REPO/make-the-grade/contracts/asyncapi/<contract>.yaml` and returns the message's
   JSON Schema); every peeked message must carry `contract_version` 1 as header and field
   AND validate against its published schema (the server validates with a small
   standard-library checker for the JSON Schema keywords the schemas use: `type`,
   `required`, `properties`, `items`, `enum`), and the verdict names any message that does
   not. `scheduled-test` and `graded-answer` are consumed within
   milliseconds, so a peek on a running system finds nothing there: the README gives the
   procedure that holds their consumers (scale the Test Publisher and the Answer Recorder
   to 0, walk a test day, run the simulator for three rounds, `--students 100 --rounds 3`,
   so the metered Auto Grader holds a `student-answer` backlog long enough to peek, run 6,
   scale back), and says that on an idle system 6 is red, BLIND, because a contract no
   message shows cannot be verified. The README's command and the procedure the book
   prints are the same three-round run.
7. **Responsiveness**: `adl/infrastructure/mtg-capabilities.adl`; `get_service_latency`
   for `test-taker-service`, judged on the manifest's two responsiveness ASSERTs exactly as
   stated: the service's own histogram p95 within `NEXT_QUESTION_P95` (200 ms), and in each
   mesh view (calling sidecar, service sidecar) no more than `MESH_SLOW_SHARE` (0.05) of
   requests over `MESH_SLOW_BOUND` (250 ms), because the mesh's buckets cannot place a p95
   against 200 ms. The command reads both constants from the manifest and states no other
   rule. Every next question is returned by `POST /answer` (`GET /next` serves only the
   first), so the command judges `/answer` as the next-question route. A mesh view with no
   requests in the window is BLIND, never a pass. On a fresh install the first
   test day runs on cold JVMs and reads red; the README says so and gives the fix that
   works: wait out `LATENCY_WINDOW` (5 minutes) after the first test day, walk another, then
   run 7. Red: `fault-injection/test-taker-delay.yaml`; the README says the share of caller
   requests over 250 ms rises above 0.05 and the verdict fails, and reaches 1.0 only once
   the window holds nothing but delayed traffic. The printed command does not set
   `LATENCY_WINDOW`; the README explains `LATENCY_WINDOW=1m` as an option, because at one
   minute the answers a reader submitted before typing the command have usually slid out of
   the window. The red procedure drives the delayed traffic with the simulator,
   `--students 100`, one round, never with the walk, and says why: the walk waits for the
   metered drain, and by then the delayed requests can slide out of the window. It waits
   30 seconds (two scrapes at the chart's 15 second interval) after the simulator and
   before running 7; run at once, the service sidecar view is BLIND.
8. **Queue depth**: same ADL; `get_queue_depth` for `student-answer` against the
   threshold of 100. Red: run the simulator with 100 students at the default one Auto
   Grader replica, then run 8 right after the simulator finishes, while the queue drains
   (the simulator submits its answers in seconds and exits; grading is metered, so one
   Auto Grader takes several minutes to drain `--rounds 3`). The README gives no measured
   rate or drain time; it says the grading is metered on purpose and why (a laptop runs
   100 students, not 200,000).
9. **Connections**: same ADL; `get_db_connection_usage` against the three connection
   ASSERTs as the manifest states them: the pools that reach the Student Answers Database
   together hold fewer than `MAX_ANSWERS_DB_CONNECTIONS` (10), at least one connection is
   free, and no request waits. The first is the one a misconfiguration breaks; the database
   itself refuses the eleventh connection, so connections in use can never exceed 10, and
   the command must not judge that as an ASSERT. The README states only what a captured run shows for the red
   case (a refused connection, the pools' sum against the limit), never a wait that was not
   observed. The app chart pins the pools: Answer Recorder 5, Reporting
   3, 8 held together (`DB_POOL_MAX`); every number in the README comes from these. Red:
   raise the Answer Recorder's pool to 8, so the pools could hold 11 against a database
   that refuses the eleventh connection. Recovery must restore the chart's value AND
   replace the pod that holds the connections, since a new pod cannot start while the old
   one holds every free slot: `kubectl -n mtg set env deploy/answer-recorder-service
   DB_POOL_MAX=5`, then scale it to 0 and back to 1; finished when
   `fitness/dynamic/check_connections.py` lists both pools and prints PASS; the script treats
   a service configured for `answers-db` whose pool is not yet in Prometheus as BLIND and
   fails, so it cannot pass before the new pod is scraped. After each rollout, the red and
   the recovery alike, the README says to wait about 30 seconds (two scrapes) before running
   9 or the script: until then Prometheus still holds the replaced pod's pool series, and the
   sum counts both pods (16 in the red case) or the script fails on the old pool. Run the red
   and the recovery.
10. **Scaling**, the acting fitness function: same ADL; `get_queue_depth`, `get_replicas`,
    `scale_auto_grader`, run with `ALLOW_ACTIONS=1` in the environment. The command tells
    the agent to read `MAX_AUTO_GRADERS` (8) and `MIN_AUTO_GRADERS` (1) from the manifest:
    if the depth is at or above the threshold and the Auto Grader has fewer than
    `MAX_AUTO_GRADERS` replicas, scale it to that and report the depth, the change and the
    time; if the queue is drained and the Auto Grader has more than `MIN_AUTO_GRADERS`, scale
    it to that; otherwise do nothing and say so. The script and the CronJob read the same
    two constants from the manifest. The verdict line is followed by one line `ACTION: <what it did>`.
    The README prints the command twice: first without `ALLOW_ACTIONS`, so a reader sees the
    refusal (FAIL, the replicas unchanged), then with `ALLOW_ACTIONS=1` to act.
11. **NDQMS**, the normalized distance from the quantum main sequence, in full:
    `adl/integration/mtg-static-quantum.adl`, `adl/integration/mtg-contracts.adl` and
    `adl/integration/mtg-dynamic-quantum.adl` (for the temporal coupling);
    `get_communication_edges`, `get_service_config`. The command MUST state the edge
    direction or the agent inverts QI: edges run consumer to provider; for an
    asynchronous event the SUBSCRIBER is the consumer and the PUBLISHER is the provider;
    for a synchronous call the caller is the consumer. Severity: asynchronous event 0.4,
    synchronous call 0.6, shared database 1.0, static shared library 0.3, plus 0.2 for
    temporal and 0.4 for atomic coupling, capped at 1. The `scheduled-test` edge takes the
    temporal modifier (0.4 + 0.2 = 0.6): the dynamic manifest asserts that the Testing
    Quantum is temporally coupled to the Administration Quantum through the cache, the
    book's own example of temporal coupling (a cache of data another quantum owns). Traffic normalized to the busiest
    edge. Per quantum: QI = W_out / (W_out + W_in); QCA = the consumption-weighted average
    of the abstraction score of the channels it publishes, versioned event with a published
    schema and a compatibility check 1.0 (the contracts manifest declares `Published Schema`
    and `Compatibility Check` for each event, and the tools confirm the schema file exists in
    the app repository; a versioned event without both scores 0.5, the book's class for a
    contract with no published schema or compatibility guarantee), versioned sync API 0.8,
    unversioned API 0.5, shared library 0.2, shared database 0.0, where a
    channel's consumption u(c) is the sum of the weights w(e) = severity x normalized
    traffic of every edge that uses it (the book's definition), floored at 0.05, the
    dead-channel floor, so a heavily coupled channel counts for more than a light one; S = QCA + QI - 1, the Zone of Pain is S < 0, the pain distance
    DP = max(0, -S), the speculation distance SP = sigma x max(0, S), where sigma is the
    ratio of dead published channels (no consumer in the window) to all the quantum's
    published channels (the book's definition, `ch-integ-NDQMS`), and NDQMS =
    max(DP, 0.5 x SP). The verdict uses the book's gate, the contracts manifest's
    `NDQMS_MAX` (0.5) and `NDQMS_MEAN_MAX` (0.3): FAIL if any quantum's NDQMS exceeds 0.5 or
    the mean exceeds 0.3, judged on the structural measurement (traffic 1.0) and reported for
    the observed one; and, separately, FAIL if the manifest's hard rule breaks, any quantum
    publishing a shared-database channel. The verdict says which of the two failed: a
    measurement can sit inside the gate while the rule is broken. Print every term for both
    quanta and every edge. State in the README what the baseline measurement is expected to
    be, computed from the ADL with traffic 1.0, and that it is `VERDICT: PASS`.
12. **End-to-end tracing**: `adl/integration/mtg-dynamic-quantum.adl`; `find_traces` for
    `test-taker-service` with an `http post /answer` root (Micrometer names server spans in
    lower case), `get_trace_spans` on the newest by start time (`find_traces` returns traces
    sorted newest first, and the README says so), and
    the verdict confirms ONE trace holds spans from `test-taker-service`,
    `auto-grader-service` and `answer-recorder-service` and reports the two per-hop gaps.

## The deterministic counterparts, `fitness/`

Standard-library Python 3 and plain bash, no agent, exit 0 for pass and 1 for fail,
printing one line per finding and a final `PASS` or `FAIL`. Each reads the same sources
the MCP tools read, through the same functions where possible (import from the server
module rather than duplicating), and each names the ADL manifest and the ASSERT it checks in
its header comment.

- `fitness/static/check_data_boundaries.py`: fitness functions 1 and 2 from the deployed
  configuration alone (`DB_URL`, `CACHE_URL` per Deployment against the ownership
  asserts). No cluster layer beyond Kubernetes.
- `fitness/dynamic/check_queue_depth.py`: fitness function 8; `--threshold` defaults to
  100 and `--queue` to `student-answer`.
- `fitness/dynamic/check_connections.py`: fitness function 9; fails if connections in use
  reach the limit or any pool reports pending connections.
- `fitness/actions/scale_on_queue_depth.sh`: fitness function 10 with no model in the
  loop, for a cron job or a pipeline: reads the depth, scales out to `MAX_REPLICAS`
  (default 8) at or above `THRESHOLD` (default 100), scales in to 1 when drained, logs
  what it did, and is idempotent when nothing needs to change. Include the two-line
  Kubernetes CronJob manifest that runs it every minute, `fitness/actions/cronjob.yaml`,
  with the RBAC it needs (a Role that may `get` and `patch` the one Deployment's scale,
  nothing wider).
- `fitness/ndqms/ndqms.py`: fitness function 11, printing every term as a table and the
  verdict, with `--traffic observed` (from Prometheus) or `--traffic uniform` (every edge
  1.0, which reproduces the README's expected baseline).
  `--chart <file.svg>` also draws both measurements on the quantum main sequence, so the book's
  NDQMS figure can be reproduced from the repository. With `--chart` the script computes the
  uniform and the observed measurement in the same run (with `--offline`, the uniform measurement
  only, and the chart says so) and writes one SVG, standard library only, ASCII text only:
  quantum instability (QI) on the horizontal axis from 0 to 1, quantum contract abstraction
  (QCA) on the vertical axis from 0 to 1.15, both labeled with their formulas; the main
  sequence QCA + QI = 1 as a diagonal labeled along the line; the region below it shaded
  and labeled "Zone of Pain (S < 0)"; for each quantum, a circle at its uniform measurement and
  a square at its observed measurement, joined by an arrow from circle to square, in one color
  per quantum that stays distinct for color-blind readers and in grayscale; beside each
  circle the quantum's name and "structural S = +0.667" (the value, signed, three places),
  beside each square "observed S = ...", placed so no label overlaps a point, the line or
  another label; a legend naming the circle (structural measurement, every edge traffic 1.0)
  and the square (observed measurement, messages and requests since install); no title, since
  the book's caption carries it; white background, a 7.2 by 6 inch viewBox, sans-serif
  text. The README in `fitness/` shows the command and how to convert the SVG to PNG.

A README in `fitness/` that lists the scripts, what each exits on, and the one sentence of
why they exist beside the agent: an agent on every commit costs money and energy and can
vary between runs; a script gives the same answer every time; keep the agent for the rules
that are hard to code and for a new rule written as a sentence.

## The prerequisite check, `scripts/check-prerequisites.sh`

A bash script, named exactly `scripts/check-prerequisites.sh`, that only observes and
never installs, and tells a reader which fitness functions will work before they run one.
It reports, one line each as `ok`, `missing`, `not responding` or `skipped` with the reason:

1. **Required:** `kubectl` with a reachable context; `python3` 3.9 or later; the `mtg`
   namespace present with every expected Deployment ready (the eight services, the two
   gateways, the databases, the cache, the broker); the `claude` CLI on the path and the
   `mtg-fitness` server registered with it (`claude mcp list`).
2. **Per layer, each line naming the fitness functions it enables by number:** the
   namespace injected and the pods at `2/2` (4, 5, 11, and the observed half of 1 and 2);
   Prometheus answering at `PROM_URL` with at least one `up{job=~"mtg/.*"}` series (7, 8,
   9, 10 and the counters in 3); the RabbitMQ management API reachable (3, 6, 8, 10); Tempo
   answering at `TEMPO_URL` with the Test Taker among its known services (12, and the
   trace-based edges of 4, 5 and 11); the Istio `VirtualService` CRD present (the fault-injection runs).
   When Prometheus or Tempo is not responding, say that the port-forwards in the README
   are the usual cause and print the two commands.

Tier 2 only warns. The script exits 0 when tier 1 passes, 1 when it does not, and closes
with one sentence: which fitness functions will work and which will not, by number, or
that all twelve will. `--quiet` prints only the failures. Portable: bash 4, `kubectl`,
`curl`, `python3`; no `jq`. Reuse the server's own functions for the Prometheus, Tempo and
management-API probes by calling the CLI mode rather than duplicating them.

## Clusters you did not build

A second cluster (multi-node, Cilium with socket-level load balancing, Pod Security baseline
enforced, a scoped Istio, a 30-second Prometheus with an annotation scrape job) showed what
the tools must tell apart. Build for it:

- `get_db_connections`: when the TCP telemetry exists but every destination of interest is
  `PassthroughCluster`, the warning says so: the sidecar sees pod addresses, not Service
  names, which a CNI's socket-level load balancing causes, and it names the configured view
  and `check_data_boundaries.py` as what still works. Never say "no sidecars" when the
  sidecars are there.
- Mesh request counts: sum one scrape job, never all of them; when two jobs carry the same
  `istio_*` series, report the duplicate in a note.
- Waits: every "wait two scrapes" reads the scrape interval from the PodMonitor or
  Prometheus and waits two of those intervals, and the README says so rather than "30 seconds".
- `scripts/check-prerequisites.sh` also checks, and names what each failure disables: pods
  in `mtg` that exist (zero pods after an install usually means Pod Security; it reads the
  namespace events for "violates PodSecurity"); whether istiod restricts discovery and, if
  so, whether `mtg` carries the label it needs; and whether the sidecars' TCP telemetry
  resolves Service names (all `PassthroughCluster` means fitness functions 1 and 2 will be
  blind on their observed view). It never says all twelve will work when any of these fails.

## Fault injection, `fault-injection/`

Istio manifests that make specific fitness functions fail on purpose, each with a header
comment naming the fitness function it fails and the `kubectl delete -f` that recovers:

- `test-taker-delay.yaml`: a `VirtualService` for `test-taker-service` injecting a fixed
  delay of 400 ms on 100 percent of requests, so fitness function 7 goes red against the
  200 ms threshold while the system keeps working.
- `reporting-abort.yaml`: a `VirtualService` for `reporting-service` aborting 100 percent
  of requests with HTTP 503, so the Admin Gateway's forward to Reporting fails and
  fitness function 4 reports the failing hop. The forward stays inside the Administration
  Quantum, so fitness function 5 stays green under it, and the README says why.
- `signin-delay.yaml`: a 2 second delay on `student-signin-service`, for a demonstration
  of the Student UI under a slow sign-in; no fitness function reads it, and the README
  says so.

A `fault-injection/README.md` that lists them and states plainly that the broker hops are
TCP, which Istio's HTTP fault injection does not touch, so the asynchronous stressor is the
queue backlog from a test day, not a manifest.

## Names pinned by the system repository (use these, invent no others)

Namespace `mtg`. Deployments, Services and `app` labels: `admin-signin-service`,
`test-admin-service`, `reporting-service`, `student-signin-service`,
`test-publisher-service`, `test-taker-service`, `auto-grader-service`,
`answer-recorder-service`, `admin-gateway`, `testing-gateway`. Administration Quantum:
`admin-signin-service`, `test-admin-service`, `reporting-service`,
`answer-recorder-service`, `admin-gateway`, `test-db`, `answers-db`. Testing Quantum:
`student-signin-service`, `test-publisher-service`, `test-taker-service`,
`auto-grader-service`, `testing-gateway`, `qa-cache`, `testing-broker`. The Administration
Quantum also holds `admin-broker`. Databases `test-db` (database `test`, role `test`) and `answers-db`
(database `answers`, role `answers`); `DB_URL` values `postgresql://test-db:5432/test` and
`postgresql://answers-db:5432/answers`; cache `qa-cache`, `CACHE_URL`
`redis://qa-cache:6379`; brokers `admin-broker` and `testing-broker` (Deployments and
Services), `BROKER_URL` `amqp://admin-broker:5672` (Test Administration, the Test
Publisher) or `amqp://testing-broker:5672` (the Test Taker, the Auto Grader, the Answer
Recorder), each with its management API on 15672 (user `mtg`, password in Secret
`<broker>-credentials`) and Prometheus plugin on 15692. On `admin-broker`, exchange
`mtg.admin` and queue `scheduled-test` (consumer `test-publisher-service`); on
`testing-broker`, exchange `mtg.testing` and queues `student-answer` (consumer
`auto-grader-service`) and `graded-answer` (consumer `answer-recorder-service`); schemas at
`make-the-grade/contracts/asyncapi/<contract>.yaml` in the app repository; header and field `contract_version`. Table `graded_answers`
(`student_id`, `teacher_id`, `school_id`, `test_id`, `question_id`, `answer`, `correct`,
`recorded_at`). Counters `mtg_answers_accepted_total`, `mtg_answers_graded_total`,
`mtg_answers_recorded_total`. Cache hash `mtg:test:<test_id>:q:<question_id>` with field
`answer_key`. Metric `http_server_requests_seconds` labeled `service`. Helm values
`autoGrader.replicas`, `autoGrader.gradeDelayMs`. Test Taker routes `/answer` and `/next`
(the `uri` label), server span name `http post /answer`. The
scheduled test is `year5-math-a`. Thresholds from the ADL: p95 200 ms, queue depth 100,
connections 10, students 100.

## Acceptance criteria

- The server registers with Claude Code, every tool answers in CLI mode against the running
  system, and `python3 mcp-tools/test_parsers.py` passes offline.
- All twelve fitness functions return `VERDICT: PASS` on a healthy system after one test
  day, and each one's documented way to turn it red does so, with the verdict naming what
  failed, and the documented recovery turns it green again. Run them; do not claim it.
- **From a reinstall, as a reader would:** run the app README's clean-up, reinstall the app,
  walk one test day, and run all twelve: every one is green on that first day except
  fitness function 7 on cold JVMs and fitness function 6 with no messages waiting, as their
  README sections say. In particular 3 is green
  although Prometheus still holds the previous install's counters.
- **Each red as a reader triggers it, timed as the README says:** fitness function 4 under
  `reporting-abort.yaml` is red after a walk that stops on its first 503, run as soon as
  the README says to (if the README says to wait for a scrape, it says how long), and
  green again after the recovery.
- Fitness function 10, run with `ALLOW_ACTIONS=1` while the queue is backed up, scales the
  Auto Grader to 8 and the queue drains; run again when drained, it scales back to 1. The
  cron script does the same with no agent.
- `fitness/ndqms/ndqms.py --traffic uniform` reproduces the expected baseline the README
  states, term for term. The MCP server, `ndqms.py` and the agent's command for fitness
  function 11 all use the same consumption, the sum of edge weights. The uniform baseline:
  edges `scheduled-test` (consumer Testing, provider Administration, severity 0.4 + 0.2
  temporal = 0.6) and `graded-answer` (consumer Administration, provider Testing, 0.4), each
  a versioned event with a published schema (1.0); Administration W_out 0.4, W_in 0.6,
  QI 0.4, QCA 1.0, S +0.4; Testing W_out 0.6, W_in 0.4, QI 0.6, QCA 1.0, S +0.6; NDQMS 0 for
  both, mean 0: PASS. With the Auto Grader's `DB_URL` pointed at the Test Database (a
  shared-database edge, severity 1.0, consumer Testing, provider Administration):
  Administration W_out 0.4, W_in 1.6, QI 0.2, QCA = (1.0 x 0.6 + 0.0 x 1.0) / (0.6 + 1.0)
  = 0.375, S -0.425, DP 0.425, NDQMS 0.425; Testing QI 0.8, S +0.8; mean NDQMS 0.2125. The
  gate holds (0.425 is not above 0.5), and the verdict is FAIL on the hard rule: the
  Administration Quantum publishes a shared-database channel.
  Test it offline.
- `fitness/ndqms/ndqms.py --chart ndqms.svg` (every README mention of `--chart` names the file) writes an SVG that a browser opens, with each
  quantum's circle and square at exactly the QI and QCA the table printed in the same run;
  check the coordinates in the SVG against the table, and look at the rendered image for
  overlapping labels.
- No tool without `ALLOW_ACTIONS=1` changes anything; prove it by running every tool and
  diffing the namespace's Deployments before and after.
- `scripts/check-prerequisites.sh` is exercised: with the system running and every layer
  up it reports all twelve available; with Tempo's port-forward stopped it names 12 (and the
  parts of 4, 5 and 11 that read traces) and prints the port-forward command; with the namespace absent it exits
  1.
- Every `claude -p` command `Read`s a path under `adl/` that exists. A command that names a
  file that does not exist is a defect. Do not create, copy or rename anything under `adl/`.

Make reasonable decisions about internal structure and proceed. Do not ask clarifying
questions.
