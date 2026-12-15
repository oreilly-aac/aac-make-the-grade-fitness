# mtg-fitness: the MCP server and the twelve fitness functions

The AI agent is the fitness function. `mtg_mcp_server.py` gives it eyes on the running Make the
Grade system: fourteen tools that observe and return raw facts, and make no judgment. The agent
reads an ADL manifest from `adl/`, calls the tools, and decides whether what runs honors what
the manifest says. Each of the twelve fitness functions below is one `claude -p` command that
ends in one line, `VERDICT: PASS` or `VERDICT: FAIL`.

The server is standard-library Python (3.9 or later) with nothing to install. It speaks MCP
(JSON-RPC 2.0 over stdio) itself and observes the cluster with `kubectl` (`get`, and `exec` into
the database and cache pods for `psql` and `valkey-cli`), each RabbitMQ broker's management API
through a port-forward it opens itself and closes on every exit path, Prometheus, and Tempo.

**Read-only by default.** Exactly one tool changes anything, `scale_auto_grader`, and it refuses
to run unless `ALLOW_ACTIONS=1` is in the server's environment. It also reads
`MIN_AUTO_GRADERS` and `MAX_AUTO_GRADERS` from `adl/infrastructure/mtg-capabilities.adl` on
every call and refuses any replica count outside them, naming the constant, with or without
`ALLOW_ACTIONS`: the ADL bounds the tool itself, not only the agent that calls it.

**Blind is not empty.** When a source answers but holds nothing for the namespace (no series, no
rows, no messages), the tool says so in its `warnings` list with a string beginning `BLIND:`.
Every fitness function below treats a `BLIND:` warning on what it judges as a failure: a fitness
function that cannot observe fails red, it never passes green.

## Prerequisites

Clone the two repositories side by side; every command here runs from the root of this one:

```bash
APP=../aac-make-the-grade-app      # the app clone, beside this repository
```

Every line that runs an app script is written `(cd "$APP/make-the-grade" && scripts/...)`, so it
runs as pasted from this repository's root. The system runs in the `mtg` namespace of your
current kubectl context, installed from the app repository's `make-the-grade/README.md`, and
the cluster layers come from its `kubernetes-setup/`. Check what will work before you start:

```bash
scripts/check-prerequisites.sh
```

Prometheus and Tempo are read over two port-forwards, started in the background in your shell.
A port-forward ends with its pod, so restart these whenever Prometheus or Tempo restarts:

```bash
kubectl -n observability port-forward svc/kube-prometheus-stack-prometheus 9090:9090 &
kubectl -n observability port-forward svc/tempo 3200:3200 &
```

The brokers' management APIs need no port-forward from you: the server opens one to
`deploy/admin-broker` or `deploy/testing-broker` when a tool needs it and closes it when the
call (CLI mode) or the session (Claude Code) ends, on SIGTERM too.

## Register the server with Claude Code

From the repository root, under the exact name `mtg-fitness`. The book and every
`--allowedTools` list below address the tools as `mcp__mtg-fitness__<tool>`, so the name is
fixed:

```bash
claude mcp add mtg-fitness -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"
```

The default scope is local: the registration belongs to this directory, so run the fitness
functions from the repository root. Check it with `claude mcp get mtg-fitness`. To replace an
existing registration, remove it and add it again:

```bash
claude mcp remove mtg-fitness -s local
claude mcp add mtg-fitness -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"
```

With several kubectl contexts, name the one to observe when you register:

```bash
claude mcp add mtg-fitness -e KUBE_CONTEXT=<context> -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"
```

The server inherits the environment of the `claude` process that starts it, which is how
`ALLOW_ACTIONS=1` reaches it in fitness function 10.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `KUBE_CONTEXT` | the current context | the kubectl context to observe |
| `NAMESPACE` | `mtg` | the system's namespace |
| `BROKERS` | `admin-broker,testing-broker` | the brokers; each queue is read from the broker that carries it, and every queue result names its broker and that broker's quantum |
| `BROKER_MGMT_USER`, `BROKER_MGMT_PASSWORD` | read from each broker's Secret `<broker>-credentials` | management API credentials |
| `APP_REPO` | `../aac-make-the-grade-app` | the app clone, where the published AsyncAPI schemas are read |
| `PROM_URL` | `http://localhost:9090` | Prometheus |
| `TEMPO_URL` | `http://localhost:3200` | Tempo's query API |
| `METRIC_NAME` | `http_server_requests_seconds` | the services' request histogram |
| `SERVICE_LABEL` | `service` | the label naming the service on the application metrics |
| `LATENCY_WINDOW` | `5m` | the range of every windowed count (latency, edges in the window, pending connections); `<digits><s|m|h>`, anything else is rejected rather than pasted into a query. `1m` is the practical floor at the chart's 15 second scrape interval |
| `TRACE_LOOKBACK` | `3600` | seconds of traces searched in Tempo |
| `ALLOW_ACTIONS` | unset | `1` lets `scale_auto_grader` act |

## CLI mode

Every tool runs without an agent, which is how to see exactly what the agent sees:

```bash
python3 mcp-tools/mtg_mcp_server.py tools                                  # the fourteen tools
python3 mcp-tools/mtg_mcp_server.py call get_queue_depth queue=student-answer
python3 mcp-tools/mtg_mcp_server.py call get_service_latency service=test-taker-service uri=/answer
python3 mcp-tools/mtg_mcp_server.py call find_traces '{"service": "test-taker-service", "span_name": "http post /answer"}'
```

Arguments are `key=value` pairs or one JSON object. The output is the tool's JSON result.
`python3 mcp-tools/test_parsers.py` runs the offline tests of the pure functions (host
resolution, edge reduction, quantum tagging, contract versions, the schema checker, the window
arithmetic and the NDQMS arithmetic), with no cluster.

## The tools

| Tool | What it returns |
|---|---|
| `get_service_config` | every Deployment's `DB_URL`, `CACHE_URL`, `BROKER_URL`, each resolved to a bare host, with the quantum of the service and of each host; a service that sets none says so |
| `get_db_connections` | service-to-database and service-to-cache TCP connections observed by Istio (`istio_tcp_connections_opened_total`, cumulative since the sidecars started) |
| `get_queue_depth(queue?, wait?)` | per queue: ready, unacknowledged, consumers, publish and deliver rates, published and acknowledged totals, its broker and quantum; a drain is confirmed by two reads; `wait` waits up to that many seconds for a drain |
| `get_answer_counts` | the three answer counters summed over this install's pods, the brokers' totals per queue, the rows and distinct (student, test, question) keys in `graded_answers`, and `pods_gone` |
| `get_grade_sample(n)` | `n` random rows from `graded_answers`, each with the cache's `answer_key` for its test and question |
| `get_communication_edges` | each broker channel with its publishers, consumers and the producer to consumer pairs Tempo saw; each synchronous service-to-service flow from Istio, since the install and in `LATENCY_WINDOW`; which broker each service connects to; every edge tagged with both quanta |
| `peek_messages(queue, n, wait?)` | up to `n` messages, requeued (`reject_requeue_true`, nothing consumed), with the `contract_version` header and field and the result of validating each against its published schema |
| `get_contract_schema(contract)` | the message JSON Schema from `$APP_REPO/make-the-grade/contracts/asyncapi/<contract>.yaml` |
| `get_service_latency(service, uri?)` | p50, p95, p99 and max from the service's histogram over `LATENCY_WINDOW`, the request rate, and both mesh views (calling sidecar, service sidecar) with their shares over 100, 250 and 500 ms |
| `get_db_connection_usage` | for `answers-db`: each pool's HikariCP active, idle, pending and max, and connections in use against `max_connections` from `psql` |
| `get_replicas(deployment)` | desired, current and ready replicas |
| `scale_auto_grader(replicas)` | the one action, bounded by the ADL and gated by `ALLOW_ACTIONS=1`; returns what it changed from and to |
| `find_traces(service, span_name?)` | recent traces from Tempo, newest first by start time, and the service names Tempo knows |
| `get_trace_spans(trace_id)` | every span of a trace, ordered, with each cross-service hop paired producer to consumer and the gap between them |

How the tools count. A counter's increase over a window is its value now minus its value at
the window's start, and a series born inside the window counts in full. `rate()` and
`increase()` read a new series' first sample as zero, which loses a burst that completes
between two scrapes and an injected fault's first requests (they arrive as a new series, with
`response_flags="DI"` for a delay or `"FI"` for an abort). The answer counters count only the
pods of the current install (started at or after the broker), so a reader who cleans up and
reinstalls does not see the previous install's counts added in.

## Which cluster layer each fitness function needs

Derived from what each tool reads. `scripts/check-prerequisites.sh` reads this table to say
which fitness functions a missing layer takes away.

<!-- layers:begin -->
| Layer | Read by | Needed by | Partly needed by |
|---|---|---|---|
| Kubernetes API (`kubernetes`) | `get_service_config`, `get_replicas`, `scale_auto_grader`; `psql` and `valkey-cli` by `exec` in `get_answer_counts`, `get_grade_sample`, `get_db_connection_usage` | 1, 2, 3, 5, 9, 10, 11 | |
| Istio sidecars, pods `2/2` (`mesh`) | the `istio_*` series in `get_db_connections`, `get_communication_edges`, `get_service_latency` | 4, 7 | 1, 2, 5, 11 |
| Prometheus (`prometheus`) | `get_db_connections`, `get_communication_edges`, `get_service_latency`, `get_db_connection_usage`, the counters in `get_answer_counts` | 4, 7, 9 | 1, 2, 3, 5, 11 |
| RabbitMQ management API (`brokers`) | `get_queue_depth`, `peek_messages`, the broker totals in `get_answer_counts`, the channels in `get_communication_edges` | 3, 4, 5, 6, 8, 10 | 11 |
| Tempo (`tempo`) | `find_traces`, `get_trace_spans`, the trace-based edges in `get_communication_edges` | 12 | 4, 5, 11 |
| App repository clone (`app-repo`) | `get_contract_schema`, the schema validation in `peek_messages`, the schema check behind QCA | 6 | 11 |
| Istio `VirtualService` CRD (`virtualservice`) | the manifests in `fault-injection/` | | 4, 7 |
<!-- layers:end -->

"Partly": 1 and 2 lose their observed half (connections) without the mesh or Prometheus; 3
loses its Prometheus counters but judges on the brokers' totals; 4, 5 and 11 lose the
trace-based edges without Tempo (the broker's view and Spring AMQP's metrics remain); 11 loses
its observed measurement, never its structural one; 4 and 7 lose only their fault-injection red
cases without the CRD.

## The twelve fitness functions

| # | Fitness function | ADL manifest | Tools |
|---|---|---|---|
| 1 | Data ownership | `adl/data/mtg-data-ownership.adl` | `get_service_config`, `get_db_connections` |
| 2 | Cache ownership | `adl/data/mtg-data-ownership.adl` | `get_service_config`, `get_db_connections` |
| 3 | No answer lost | `adl/data/mtg-answer-consistency.adl` | `get_queue_depth`, `get_answer_counts`, `get_grade_sample` |
| 4 | Communication style | `adl/integration/mtg-dynamic-quantum.adl`, `adl/integration/mtg-static-quantum.adl` | `get_communication_edges` |
| 5 | Quantum boundary | `adl/integration/mtg-static-quantum.adl` | `get_communication_edges`, `get_service_config` |
| 6 | Contract versions | `adl/integration/mtg-contracts.adl` | `peek_messages`, `get_contract_schema` |
| 7 | Responsiveness | `adl/infrastructure/mtg-capabilities.adl` | `get_service_latency` |
| 8 | Queue depth | `adl/infrastructure/mtg-capabilities.adl` | `get_queue_depth` |
| 9 | Connections | `adl/infrastructure/mtg-capabilities.adl` | `get_db_connection_usage` |
| 10 | Scaling | `adl/infrastructure/mtg-capabilities.adl` | `get_queue_depth`, `get_replicas`, `scale_auto_grader` |
| 11 | NDQMS | `adl/integration/mtg-static-quantum.adl`, `adl/integration/mtg-contracts.adl`, `adl/integration/mtg-dynamic-quantum.adl` | `get_communication_edges`, `get_service_config` |
| 12 | End-to-end tracing | `adl/integration/mtg-dynamic-quantum.adl` | `find_traces`, `get_trace_spans` |

Run them after a test day, so there is something to observe:

```bash
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
```

The walk exits 0 when every answer is recorded and the reports are printed. Each verdict is the
last line of the agent's answer; the lines before it say what was observed and which ASSERT it
was judged against. A `BLIND:` warning on something a fitness function judges makes it red.

### 1. Data ownership

```bash
claude -p "$(cat <<'EOF'
You are fitness function 1, Data ownership. Read adl/data/mtg-data-ownership.adl.
Call get_service_config and get_db_connections.

Judge only the manifest's data-ownership ASSERTs for its two databases, quoting each:
which named services may access the Test Database (test-db), which may access the Student
Answers Database (answers-db), and that Student Sign-in accesses no database. A service whose
DB_URL resolves to a database the ASSERT does not name it for (the configured view), or that
was seen opening connections to it (the observed view), violates that ASSERT. Leave the cache
to fitness function 2.

Do not judge quanta. Which quantum a service or a database sits in is fitness function 5's
rule, not this one: a service that reaches a database another service owns breaks data
ownership even when both sit in the same quantum, and the verdict says it that way.

A BLIND: warning in either view means that view cannot be judged, and the verdict is FAIL.
For every violation, name the service, the database, the view that showed it, and the ASSERT.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_service_config,mcp__mtg-fitness__get_db_connections"
```

**Green:** every `DB_URL` names a database its ASSERT allows (Admin Sign-in and Test
Administration on `test-db`, the Answer Recorder and Reporting on `answers-db`), the observed
connections agree, and the Student Sign-in sets none.

**Red:** point the Auto Grader at the Test Database. It opens no database, so its pod keeps
running and the rollout completes; the configured view names the service, the database and the
ASSERT. The same seed is a Testing service configured for an Administration store, so
fitness functions 5 and 11 go red with it too:

```bash
kubectl -n mtg set env deploy/auto-grader-service DB_URL=postgresql://test-db:5432/test
kubectl -n mtg rollout status deploy/auto-grader-service
```

**Back:**

```bash
kubectl -n mtg set env deploy/auto-grader-service DB_URL-
kubectl -n mtg rollout status deploy/auto-grader-service
```

**Inside one quantum.** Reporting pointed at the Test Database breaks data ownership although
Reporting and the Test Database both sit in the Administration Quantum, so 1 is red and 5 stays
green. Reporting is replaced, not rolled (its chart uses the `Recreate` strategy), and its new pod
cannot sign in to the Test Database with the answers credentials, so it restarts until you put
it back and the reports are unavailable meanwhile. The Deployment already declares the new
`DB_URL`, which is what 1 reads, and the restarting pod's connection attempts show in the
observed view. Do not wait for that rollout; run 1 and 5, then put it back:

```bash
kubectl -n mtg set env deploy/reporting-service DB_URL=postgresql://test-db:5432/test
# run fitness function 1 (red) and fitness function 5 (green), then:
kubectl -n mtg set env deploy/reporting-service DB_URL=postgresql://answers-db:5432/answers
kubectl -n mtg rollout status deploy/reporting-service
```

### 2. Cache ownership

```bash
claude -p "$(cat <<'EOF'
You are fitness function 2, Cache ownership. Read adl/data/mtg-data-ownership.adl.
Call get_service_config and get_db_connections.

Judge the manifest's ASSERTs on the Question Answer Cache (qa-cache), quoting each: who may
write question and answer key entries, who may write student position entries, and who may
read it. The services that may reach the cache are those writers and those readers together.
A service whose CACHE_URL resolves to qa-cache and that no cache ASSERT names (the configured
view), or that was seen opening connections to qa-cache (the observed view), violates the
cache ASSERTs. Do not judge quanta; that is fitness function 5.

A BLIND: warning in either view means that view cannot be judged, and the verdict is FAIL.
For every violation, name the service, the view that showed it, and the ASSERT.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_service_config,mcp__mtg-fitness__get_db_connections"
```

**Green:** only the Test Publisher, the Test Taker and the Auto Grader set `CACHE_URL`, and only
they were seen connecting to `qa-cache`.

**Red:** give Reporting a cache it is not allowed to reach. Reporting does not read
`CACHE_URL`, so its pod keeps running:

```bash
kubectl -n mtg set env deploy/reporting-service CACHE_URL=redis://qa-cache:6379
kubectl -n mtg rollout status deploy/reporting-service
```

**Back:**

```bash
kubectl -n mtg set env deploy/reporting-service CACHE_URL-
kubectl -n mtg rollout status deploy/reporting-service
```

### 3. No answer lost

```bash
claude -p "$(cat <<'EOF'
You are fitness function 3, No answer lost. Read adl/data/mtg-answer-consistency.adl.

First wait for the brokers to drain. Call get_queue_depth. If any queue holds messages and
has consumers, call get_queue_depth again with wait 600. A queue that holds messages with zero
consumers will not drain: do not wait for it. drained true means two reads agreed.
Then call get_answer_counts and get_grade_sample with n 20.

Judge the manifest's three ASSERTs as stated, quoting each:
1. Every accepted answer is written. Accepted is the broker's published total of student-answer.
   The broker's acknowledged total of graded-answer, and mtg_answers_recorded_total (which counts
   every write, a retake's replacement included), must both equal it, and so must
   mtg_answers_accepted_total. Judge on the broker's totals: a Prometheus counter that trails
   them while pods_gone names that service's pods was not scraped before its pod went away;
   report it and do not fail on it. If the broker still holds answers (ready or unacknowledged
   on graded-answer or student-answer), those answers are UNWRITTEN, not lost: the verdict is
   FAIL, naming the queue, how many it holds, and its consumers. Only once the broker has
   drained is a mismatch between accepted and recorded a LOST answer: say so.
2. One row per student, test and question, holding the latest answer: rows must equal
   distinct_student_test_question, and the unique constraint on (student_id, test_id,
   question_id) must be present. Report what the tool's note says about the latest accepted
   answer for the sampled rows.
3. Every recorded grade equals the cache's key: for every sampled row, correct must equal
   (answer equals answer_key). A row with no answer_key fails.

A BLIND: warning on anything judged makes the verdict FAIL. Print the counts you judged.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_queue_depth,mcp__mtg-fitness__get_answer_counts,mcp__mtg-fitness__get_grade_sample"
```

**Green:** after a walk, both queues drained, `graded-answer` acknowledged equals
`student-answer` published, the three counters equal it, rows equal distinct keys, and every
sampled grade matches the cache's key. A reinstall does not change this: only the current
install's pods are counted.

**Red:** stop the Answer Recorder before a test day, so `graded-answer` holds what was never
written:

```bash
kubectl -n mtg scale deploy/answer-recorder-service --replicas=0
kubectl -n mtg rollout status deploy/answer-recorder-service
(cd "$APP/make-the-grade" && DRAIN_TIMEOUT=60 scripts/walk-test-day.sh)
```

The walk waits for the drain up to `DRAIN_TIMEOUT` (900 seconds by default) and then ends
saying the broker did not drain, naming `graded-answer` with 0 consumers. Run 3 when the walk
has ended (with `DRAIN_TIMEOUT=60`, as above), or, with the default timeout, from a second
terminal while the walk waits. The verdict names the gap: the answers `graded-answer` holds are
unwritten, and the queue has no consumer.

**Back:** scale it back to 1 and the queue drains:

```bash
kubectl -n mtg scale deploy/answer-recorder-service --replicas=1
kubectl -n mtg rollout status deploy/answer-recorder-service
python3 mcp-tools/mtg_mcp_server.py call get_queue_depth queue=graded-answer wait=600
```

Run 3 again: green, every held answer written once.

### 4. Communication style

```bash
claude -p "$(cat <<'EOF'
You are fitness function 4, Communication style. Read adl/integration/mtg-dynamic-quantum.adl
(the two sagas' asynchronous hops) and adl/integration/mtg-static-quantum.adl (the declared
communication, including the Admin Gateway's synchronous forward to Reporting).
Call get_communication_edges.

The chapter's claim: every hop between services is the communication the ADL declares, the
sagas' hops asynchronous through a broker and the gateway's forward synchronous over the mesh,
and every declared hop works. Check it:
- Each declared asynchronous COMMUNICATION must appear as a broker channel whose publisher and
  consumer are those two services. Say where each was seen (Prometheus, Tempo pairs).
- Each synchronous edge must be a gateway forwarding to a service in its own quantum (the
  declared Admin Gateway to Reporting forward, or a gateway serving its UI's routes). A
  synchronous edge between two services, or between the quanta, disagrees with the declarations
  and with ASSERT(No synchronous communication between quanta).
- A hop with errors_5xx_in_window above zero is failing now: name the caller, the callee, the
  count and the response flags, and say which quantum each end sits in.
A BLIND: warning on a view judged makes the verdict FAIL. Name every hop that disagrees.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_communication_edges"
```

**Green:** `scheduled-test` from Test Administration to the Test Publisher, `student-answer` from
the Test Taker to the Auto Grader, `graded-answer` from the Auto Grader to the Answer Recorder,
each over its broker; synchronous edges only from each gateway to its own quantum's services; no
5xx in the last `LATENCY_WINDOW`.

**Red:** the ADL variant that would declare a different style is not written here; instead
break the declared synchronous hop and let the agent find it. Abort every request to Reporting:

```bash
kubectl apply -f fault-injection/reporting-abort.yaml
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
```

The walk records the test day and stops on its first report request: `the question report
failed: HTTP 503 from /svc/reporting-service/reports/question`. Wait two scrape intervals (30 seconds at
the chart's 15 second interval; longer if your Prometheus scrapes less often), so Prometheus holds that 503, then run 4. The verdict names the
failing hop, `admin-gateway` to `reporting-service`, its 503 with response flag `FI` (fault
injection), both ends in the Administration Quantum. Run 5 too: it stays green, because that
forward never leaves the Administration Quantum, and a failing call is not a call between quanta.

**Back:**

```bash
kubectl delete -f fault-injection/reporting-abort.yaml
```

The 503 stays in the window for `LATENCY_WINDOW` after it happened: wait 5 minutes after deleting
the manifest, then run 4 again. Green.

### 5. Quantum boundary

```bash
claude -p "$(cat <<'EOF'
You are fitness function 5, Quantum boundary. Read adl/integration/mtg-static-quantum.adl.
Call get_communication_edges and get_service_config.

The manifest's rules, which you judge and quote:
- Each quantum publishes only to its own broker: Test Administration publishes scheduled-test
  to admin-broker (Administration Quantum); the Test Taker and the Auto Grader publish
  student-answer and graded-answer to testing-broker (Testing Quantum).
- The only edges between the quanta are a consumer reading the other quantum's broker: the
  Test Publisher reading scheduled-test from admin-broker, and the Answer Recorder reading
  graded-answer from testing-broker. So the BROKER_URL of those two services names the other
  quantum's broker, and no other service's BROKER_URL may.
- Any other edge between the quanta is a violation: a cross-quantum synchronous edge, a
  publisher on the other quantum's broker, any other consumer or connection reaching the other
  quantum's broker, or a service configured (DB_URL or CACHE_URL) for a database or cache that
  sits in the other quantum.
Judge on quanta only: a service reaching another service's store inside its own quantum is not
this rule's concern (it is fitness function 1's), and a failing call inside one quantum is not
a call between quanta.
A BLIND: warning on a view judged makes the verdict FAIL. Name every violation with the
service, what it reaches, both quanta, and the ASSERT it breaks.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_communication_edges,mcp__mtg-fitness__get_service_config"
```

**Green:** the two declared cross-quantum consumers and nothing else crosses: no synchronous
edge between the quanta, every publisher on its own quantum's broker, every store reached from
its own quantum.

**Red:** the seed in fitness function 1, the Auto Grader (Testing) configured for the Test
Database (Administration). Put it back with fitness function 1's Back. Reporting pointed at the
Test Database (fitness function 1, "Inside one quantum") keeps 5 green: both sit in the
Administration Quantum. So does `fault-injection/reporting-abort.yaml` (fitness function 4).

### 6. Contract versions

```bash
claude -p "$(cat <<'EOF'
You are fitness function 6, Contract versions. Read adl/integration/mtg-contracts.adl.
For each of the three queues, scheduled-test, student-answer and graded-answer: call
peek_messages with n 5, and get_contract_schema for the contract of the same name.

Judge ASSERT(Every message on the broker carries the version of its contract) and
ASSERT(Every message on the broker validates against its published schema): every peeked
message must carry contract_version 1 as a header AND as a field, and must validate against
its published schema (validates true; quote any payload_schema_errors or
headers_schema_errors). A contract no message shows cannot be verified: a queue with a BLIND:
warning, or with no published schema, makes the verdict FAIL, BLIND. Name every message and
queue that fails.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__peek_messages,mcp__mtg-fitness__get_contract_schema"
```

On an idle system 6 is red, BLIND: `scheduled-test` and `graded-answer` are consumed within
milliseconds, so a peek finds nothing there, and a contract no message shows cannot be verified.
Hold their consumers so messages wait on all three queues:

```bash
kubectl -n mtg scale deploy/test-publisher-service deploy/answer-recorder-service --replicas=0
kubectl -n mtg rollout status deploy/test-publisher-service
kubectl -n mtg rollout status deploy/answer-recorder-service
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
(cd "$APP/make-the-grade" && python3 scripts/simulate-students.py --students 100 --rounds 3)
```

The walk waits about a minute for the Test Publisher (`PUBLISH_TIMEOUT`), stops at step 2 and
exits 1, saying `scheduled-test: 1 ready, 0 consumers: the Test Publisher is not running`. That
is expected here: the scheduled test now waits on `admin-broker`. The simulator then takes the
test from the cache an earlier test day filled (walk one first on a fresh install); the Auto
Grader is metered, so `student-answer` holds a backlog for a while, and `graded-answer` holds
every graded answer. Run 6 as soon as the simulator finishes.

**Green:** every peeked message on the three queues carries `contract_version` 1 as header and
field and validates against its schema. **Red:** the same on an idle system (BLIND), or any
message without its version.

**Back:**

```bash
kubectl -n mtg scale deploy/test-publisher-service deploy/answer-recorder-service --replicas=1
kubectl -n mtg rollout status deploy/test-publisher-service
kubectl -n mtg rollout status deploy/answer-recorder-service
python3 mcp-tools/mtg_mcp_server.py call get_queue_depth wait=900
```

The last line waits until every queue has drained (the Test Publisher takes the held scheduled
test, the Answer Recorder writes the held answers).

### 7. Responsiveness

```bash
claude -p "$(cat <<'EOF'
You are fitness function 7, Responsiveness. Read adl/infrastructure/mtg-capabilities.adl and
take NEXT_QUESTION_P95, MESH_SLOW_BOUND and MESH_SLOW_SHARE from it.
Every next question is returned by POST /answer (GET /next serves only the first), so /answer
is the next-question route. Call get_service_latency with service test-taker-service and
uri /answer.

Judge the manifest's two responsiveness ASSERTs exactly as stated and no other rule:
1. The service's own histogram p95 over the window is within NEXT_QUESTION_P95.
2. In each mesh view, the calling sidecar and the service's sidecar, no more than
   MESH_SLOW_SHARE of requests take longer than MESH_SLOW_BOUND (share over_250ms). The mesh's
   buckets cannot place a p95 against 200 ms, which is why the manifest holds the mesh to this.
A mesh view with no requests in the window is BLIND, never a pass, and so is a service
histogram whose basis is since_start (no request in the window). Report the window used, the
request rate, every view's numbers, and any note on views that disagree.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_service_latency"
```

**Green:** the histogram's p95 within 200 ms and each mesh view's share over 250 ms at most 0.05,
over the last `LATENCY_WINDOW` (5 minutes), with requests in every view.

**On a fresh install** the first test day runs on cold JVMs and reads red. Wait out
`LATENCY_WINDOW` (5 minutes) after the first test day, walk another, then run 7:

```bash
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
sleep 300
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
```

**Red:** delay every request to the Test Taker by 400 ms, then put students through it:

```bash
kubectl apply -f fault-injection/test-taker-delay.yaml
(cd "$APP/make-the-grade" && python3 scripts/simulate-students.py --students 100)
```

Run 7: the share of the calling sidecar's requests over 250 ms rises above 0.05 and the verdict
fails. That share reaches 1.0 only once the window holds nothing but delayed traffic.

`LATENCY_WINDOW=1m` before `claude -p` narrows the window to one minute, the practical floor at
the 15 second scrape interval. It is an option, not the printed command: at one minute the
answers you submitted before typing the command have usually slid out of the window, and the
mesh views read BLIND.

**Back:**

```bash
kubectl delete -f fault-injection/test-taker-delay.yaml
sleep 300
(cd "$APP/make-the-grade" && scripts/walk-test-day.sh)
```

Then run 7: green once the window holds only undelayed traffic.

### 8. Queue depth

```bash
claude -p "$(cat <<'EOF'
You are fitness function 8, Queue depth. Read adl/infrastructure/mtg-capabilities.adl and take
ANSWER_QUEUE_DEPTH_THRESHOLD from it. Call get_queue_depth with queue student-answer.

Judge ASSERT(student-answer queue depth stays below ANSWER_QUEUE_DEPTH_THRESHOLD). The depth is
messages ready plus messages unacknowledged, read from the broker that carries the queue.
At or above the threshold is FAIL; report the depth, the consumers and the rates.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_queue_depth"
```

**Green:** `student-answer` below 100 (after a walk, drained).

**Red:** run the simulator with 100 students at the default one Auto Grader replica and run 8
right after the simulator finishes, while the queue drains:

```bash
(cd "$APP/make-the-grade" && python3 scripts/simulate-students.py --students 100 --rounds 3)
```

The simulator submits its answers in seconds and exits; grading is metered on purpose
(`autoGrader.gradeDelayMs`), so one Auto Grader takes several minutes to drain `--rounds 3`. A
laptop runs 100 students, not the kata's 200,000; the metering makes 100 students outrun one
grader the way 200,000 would outrun a real grading tier, which is the backlog this rule and
fitness function 10 exist for.

**Back:** nothing to undo; the queue drains by itself, or fitness function 10 drains it faster.

### 9. Connections

```bash
claude -p "$(cat <<'EOF'
You are fitness function 9, Connections. Read adl/infrastructure/mtg-capabilities.adl and take
MAX_ANSWERS_DB_CONNECTIONS from it. Call get_db_connection_usage.

Judge the manifest's three connection ASSERTs as stated, quoting each:
1. The connection pools that reach the Student Answers Database together hold fewer than
   MAX_ANSWERS_DB_CONNECTIONS: pool_max_sum, the sum of each pool's max, must be below it.
   This is the one a misconfiguration breaks.
2. At least one connection is free: connections_in_use must be below max_connections. A probe
   the database refused (psql_error, too many clients) means none was free.
3. No request waits: every pool's pending, now and pending_max_in_window, must be 0.
The database itself refuses a connection beyond its limit, so connections in use can never
exceed it: do not judge that as an ASSERT. A BLIND: warning (a service configured for
answers-db with no pool in Prometheus yet) makes the verdict FAIL.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_db_connection_usage"
```

**Green:** the chart pins the pools (`DB_POOL_MAX`): the Answer Recorder 5 and Reporting 3, 8
held together against the database's 10, so 2 stay free and nothing waits.

**Red:** raise the Answer Recorder's pool to 8, so the pools could hold 11 against a database
that refuses the eleventh connection:

```bash
kubectl -n mtg set env deploy/answer-recorder-service DB_POOL_MAX=8
kubectl -n mtg rollout status deploy/answer-recorder-service
```

Run 9: the pools sum to 11 against `MAX_ANSWERS_DB_CONNECTIONS` (10), and the database refuses
a connection, the eleventh or the probe's, with `sorry, too many clients already`.

**Back:** restore the chart's value AND replace the pod that holds the connections:

```bash
kubectl -n mtg set env deploy/answer-recorder-service DB_POOL_MAX=5
kubectl -n mtg scale deploy/answer-recorder-service --replicas=0
kubectl -n mtg scale deploy/answer-recorder-service --replicas=1
kubectl -n mtg rollout status deploy/answer-recorder-service
python3 fitness/dynamic/check_connections.py
```

Finished when `check_connections.py` lists both pools and prints PASS. It treats a service
configured for `answers-db` whose pool is not yet in Prometheus as BLIND and fails, so it cannot
pass before the new pod is scraped; run it again after a scrape interval if it does.

### 10. Scaling

The acting fitness function. The server acts only with `ALLOW_ACTIONS=1` in its environment,
which it inherits from `claude`:

```bash
ALLOW_ACTIONS=1 claude -p "$(cat <<'EOF'
You are fitness function 10, Scaling, the one fitness function that acts. Read
adl/infrastructure/mtg-capabilities.adl and take ANSWER_QUEUE_DEPTH_THRESHOLD,
MIN_AUTO_GRADERS and MAX_AUTO_GRADERS from it.
Call get_queue_depth with queue student-answer (depth is ready plus unacknowledged; drained
means drained true, two reads that agree) and get_replicas for auto-grader-service. Then:
- if the depth is at or above ANSWER_QUEUE_DEPTH_THRESHOLD and the Auto Grader has fewer than
  MAX_AUTO_GRADERS replicas, call scale_auto_grader with MAX_AUTO_GRADERS, and report the depth,
  the change from and to, and the time;
- if the queue is drained and the Auto Grader has more than MIN_AUTO_GRADERS replicas, call
  scale_auto_grader with MIN_AUTO_GRADERS, and report the same;
- otherwise do nothing and say so.
The verdict is PASS when the replicas now honor the rule (including when nothing needed to
change) and FAIL when you could not observe, the action was refused, or the replicas are outside
MIN_AUTO_GRADERS..MAX_AUTO_GRADERS.
End with exactly two lines: VERDICT: PASS or VERDICT: FAIL, then ACTION: <what you did>
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_queue_depth,mcp__mtg-fitness__get_replicas,mcp__mtg-fitness__scale_auto_grader"
```

**Green, acting:** with the queue backed up (fitness function 8's red), 10 scales the Auto Grader
to 8 and says so; watch the queue drain on the Grafana dashboard. Run it again once drained: it
scales back to 1. Run it a third time: it does nothing and says so.

```bash
kubectl -n mtg rollout status deploy/auto-grader-service
python3 mcp-tools/mtg_mcp_server.py call get_queue_depth queue=student-answer wait=900
```

**Red, refused:** run the same command without `ALLOW_ACTIONS=1` while the queue is backed up.
The agent finds the depth over the threshold, asks for the scale-out, is refused by the tool,
and fails rather than going around the guard.

**Without the agent:** `fitness/actions/scale_on_queue_depth.sh` does the same from a schedule;
`fitness/README.md` shows it and its CronJob.

**Back:** run 10 once the queue has drained, or:

```bash
kubectl -n mtg scale deploy/auto-grader-service --replicas=1
kubectl -n mtg rollout status deploy/auto-grader-service
```

### 11. NDQMS

```bash
claude -p "$(cat <<'EOF'
You are fitness function 11, NDQMS, the normalized distance from the quantum main sequence.
Read adl/integration/mtg-static-quantum.adl (the quanta and the declared communication),
adl/integration/mtg-contracts.adl (each channel's contract abstraction, NDQMS_MAX and
NDQMS_MEAN_MAX) and adl/integration/mtg-dynamic-quantum.adl (the temporal coupling).
Call get_communication_edges and get_service_config.

Edges. Only edges between the two quanta count. They come from the declared COMMUNICATIONs
between the quanta (each matched to the contract BETWEEN the same two parties), every
cross-quantum edge observed, and, for each service whose DB_URL or CACHE_URL resolves to a
store in the other quantum, a shared-database edge whose channel is that store.
EDGE DIRECTION, or you will invert QI: edges run consumer to provider. For an asynchronous
event the SUBSCRIBER is the consumer and the PUBLISHER is the provider. For a synchronous call
the caller is the consumer. For a shared database the service using it is the consumer and the
quantum owning the store is the provider.
Severity: asynchronous event 0.4, synchronous call 0.6, shared database 1.0, static shared
library 0.3, plus 0.2 for temporal and 0.4 for atomic coupling, capped at 1. The dynamic
manifest asserts the Testing Quantum is temporally coupled to the Administration Quantum
through the cache, so the scheduled-test edge is 0.4 + 0.2 = 0.6.
Traffic: normalized to the busiest edge. w(e) = severity x normalized traffic.
Per quantum: W_out = sum of w(e) where it is the consumer, W_in = sum where it is the provider,
QI = W_out / (W_out + W_in).
QCA = sum(a(c) x u(c)) / sum(u(c)) over the channels the quantum publishes across the boundary
(and any dead channel it publishes), where u(c) is the sum of w(e) over every edge using
channel c, floored at 0.05 (the dead-channel floor). Abstraction a(c): a versioned event with a
published schema and a compatibility check 1.0 (the contracts manifest declares Published
Schema and Compatibility Check for each event; the schema file must exist in the app
repository, as get_contract_schema would confirm), a versioned event without both 0.5,
versioned sync API 0.8, unversioned API 0.5, shared library 0.2, shared database 0.0.
S = QCA + QI - 1; the Zone of Pain is S < 0. DP = max(0, -S). sigma = the dead channels
(no consumer in the window: live_consumers 0) among the channels QCA counts, over their number.
SP = sigma x max(0, S). NDQMS = max(DP, 0.5 x SP).

Compute two measurements. The structural measurement: every edge's traffic 1.0. The observed
measurement: messages since install for an event (the queue's published_total), requests since
install for a call (requests_since_install), and for a shared-database edge the busiest observed
edge's traffic (a database's use is counted in neither). Print every edge with its consumer,
provider, severity, traffic and w(e), and every term for both quanta in both measurements.

Verdict, the book's gate, judged on the structural measurement and reported for the observed:
FAIL if any quantum's NDQMS exceeds NDQMS_MAX or the mean exceeds NDQMS_MEAN_MAX. Separately,
FAIL if ASSERT(No quantum publishes a shared-database channel) breaks. Say which of the two
failed: a measurement can sit inside the gate while the rule is broken.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__get_communication_edges,mcp__mtg-fitness__get_service_config"
```

**The baseline measurement**, computed from the ADL with traffic 1.0, is `VERDICT: PASS`:

| Edge (channel) | Consumer | Provider | Severity | w(e) |
|---|---|---|---|---|
| `scheduled-test` | Testing | Administration | 0.4 + 0.2 temporal = 0.6 | 0.6 |
| `graded-answer` | Administration | Testing | 0.4 | 0.4 |

| Quantum | W_out | W_in | QI | QCA | S | DP | sigma | NDQMS |
|---|---|---|---|---|---|---|---|---|
| Administration | 0.4 | 0.6 | 0.4 | 1.0 (publishes `scheduled-test`, a versioned event with a published schema) | +0.4 | 0 | 0 | 0 |
| Testing | 0.6 | 0.4 | 0.6 | 1.0 (publishes `graded-answer`) | +0.6 | 0 | 0 | 0 |

Mean NDQMS 0, inside the gate (0.5 per quantum, 0.3 mean), and no shared-database channel.
`fitness/ndqms/ndqms.py --traffic uniform` prints the same table term for term. The observed
measurement moves with the traffic: a test day publishes one `scheduled-test` message and an
answer per student per question, so the normalized weight of `scheduled-test` is small.

**Red:** fitness function 1's seed, the Auto Grader configured for the Test Database, adds a
shared-database edge (severity 1.0, consumer Testing, provider Administration). Structural:
Administration W_out 0.4, W_in 1.6, QI 0.2, QCA = (1.0 x 0.6 + 0.0 x 1.0) / (0.6 + 1.0) = 0.375,
S -0.425, DP 0.425, NDQMS 0.425; Testing QI 0.8, S +0.8; mean 0.2125. The gate holds (0.425 is
not above 0.5), and the verdict is FAIL on the hard rule: the Administration Quantum publishes
a shared-database channel. Back: fitness function 1's Back.

### 12. End-to-end tracing

```bash
claude -p "$(cat <<'EOF'
You are fitness function 12, End-to-end tracing. Read adl/integration/mtg-dynamic-quantum.adl:
the Answer Grading Saga runs from the Test Taker through the Auto Grader to the Answer Recorder.
Call find_traces with service test-taker-service and span_name "http post /answer" (Micrometer
names server spans in lower case). It returns traces newest first by start time; call
get_trace_spans on the first, the newest.

Confirm that ONE trace holds spans from test-taker-service, auto-grader-service and
answer-recorder-service, and report the two per-hop gaps from its hops (student-answer:
Test Taker to Auto Grader; graded-answer: Auto Grader to Answer Recorder), producer to
consumer. A BLIND: warning, or a newest trace missing any of the three services, makes the
verdict FAIL; name what is missing.
End with exactly one line: VERDICT: PASS or VERDICT: FAIL
EOF
)" --allowedTools "Read,mcp__mtg-fitness__find_traces,mcp__mtg-fitness__get_trace_spans"
```

**Green:** after a walk (which ends only once every answer is recorded), the newest
`http post /answer` trace holds all three services, with both hops paired. The first gap is the
time the answer waited on `student-answer` for a metered grader, so it grows with the backlog;
the second is short.

**Red:** stop the Answer Recorder (fitness function 3's red) and walk with `DRAIN_TIMEOUT=60`:
the newest trace never reaches `answer-recorder-service` (and, while its answer still waits on
`student-answer` for the metered grader, not `auto-grader-service` either), and 12 fails naming
the services missing. Back: fitness function 3's Back.

## A note on the verdicts

Read the lines above the verdict: they name the ASSERT, what was observed, and from which tool.
The numbers vary by machine and by run (latencies, rates, queue peaks, drain times, connection
counts, the observed NDQMS); the book carries a measured run. What does not vary is what green
and red look like, which is what each section above states.

## Clean up

A courtesy to a reader who borrowed a cluster. Put back any red seed still applied (each line is
harmless when it was never applied):

```bash
kubectl -n mtg set env deploy/auto-grader-service DB_URL-
kubectl -n mtg set env deploy/reporting-service CACHE_URL- DB_URL=postgresql://answers-db:5432/answers
kubectl -n mtg set env deploy/answer-recorder-service DB_POOL_MAX=5
kubectl -n mtg scale deploy/answer-recorder-service deploy/test-publisher-service --replicas=1
```

Delete any fault-injection manifest still applied, scale the Auto Grader back to 1, and remove
the CronJob and its ConfigMap if you applied them:

```bash
kubectl delete -f fault-injection/ --ignore-not-found
kubectl -n mtg scale deploy/auto-grader-service --replicas=1
kubectl delete -f fitness/actions/cronjob.yaml --ignore-not-found
kubectl -n mtg delete configmap mtg-scale-on-queue-depth --ignore-not-found
```

Stop the Prometheus and Tempo port-forwards and any broker port-forward left over. These match
only processes whose program is `kubectl`, by PID, so they cannot match the shell that runs them
or a `claude -p` whose prompt quotes the pattern (`pkill -f` and a plain `grep` of the command
line match both):

```bash
ps -eo pid,args | awk '$2 ~ /(^|\/)kubectl$/ && /port-forward svc\/(kube-prometheus-stack-prometheus|tempo) / {print $1}' | xargs -r kill
ps -eo pid,args | awk '$2 ~ /(^|\/)kubectl$/ && /port-forward deploy\/(admin|testing)-broker/ {print $1}' | xargs -r kill
```

Remove the server from Claude Code, and wait for every Deployment to roll out:

```bash
claude mcp remove mtg-fitness -s local
kubectl -n mtg rollout status deploy --timeout=5m
```

Finished when every Deployment has rolled out and `kubectl get virtualservice -n mtg` finds
nothing. This leaves the Make the Grade system and the cluster layers (Istio, Prometheus,
Grafana, Tempo) installed; the app repository's README removes those.
