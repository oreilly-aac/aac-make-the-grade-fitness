# Make the Grade: the fitness functions

### Architecture as Code - Specifying Architecture for Humans and Agents

Companion repository for the book *Architecture as Code* by [Neal Ford](https://nealford.com/),
[Mark Richards](https://www.developertoarchitect.com/mark-richards.html) and
[Jonathan Johnson](https://www.dijure.com/) (O'Reilly). This repository governs
**Make the Grade**, the standardized-testing system the book's closing chapter builds; the
system itself is in [`aac-make-the-grade-app`](https://github.com/oreilly-aac/aac-make-the-grade-app).

The split is deliberate. That repository is what runs; this one is what holds it to the
architecture. Fitness functions are day 2 operations: they run against a system that is
already deployed, they have their own lifecycle, and they live apart from the code they
judge. Install the system from its repository, then come here.

> **The AI agent is the fitness function.** You give Claude Code an ADL (the architecture's
> rules) plus MCP tools that let it observe the running system, and the agent itself judges
> whether the deployed reality honors the architecture: it reads the rules, observes the
> system, and reports a verdict. For the rules that are cheap to code, a deterministic
> script does the same job on a schedule, with no model in the loop. And one fitness
> function here does more than report: it acts.

**New to these terms?** A **fitness function** is a check that fails when a running system
drifts from its intended architecture. An **ADL** (Architecture Definition Language) is a
short text description of the architecture's rules. **MCP** (Model Context Protocol) is how
the agent calls small tools to observe the system. **NDQMS**, normalized distance from the
quantum main sequence, is the book's instrument for measuring how well a system's quanta are
coupled; the chapter measures it in full on this system.

## What is here

| Path | What it is | Who maintains it |
|---|---|---|
| [`adl/`](adl/README.md) | the ADL for the whole system, one file per intersection of the book: structure, data, static and dynamic and contract coupling, engineering metrics, infrastructure capabilities | the authors; the book quotes these verbatim |
| `mcp-tools/` | the read-only MCP server that gives the agent eyes on the running system, its offline tests, and its README with the exact `claude -p` command for every fitness function | generated from `prompts/generate-fitness.md`, except `mcp-tools/README.md`, which the authors maintain and the generator receives as input |
| `fitness/` | the deterministic counterparts: scripts that check the cheap rules with no agent, the NDQMS calculator, and the one action, scaling the Auto Grader on queue depth | generated from the same prompt |
| `fault-injection/` | Istio `VirtualService` manifests that inject delay and faults so the runtime fitness functions have something to fail on | generated from the same prompt |
| `scripts/check-prerequisites.sh` | observes the system, the cluster layers, the port-forwards and the agent, and says which fitness functions will work, by number | generated from the same prompt |
| `prompts/generate-fitness.md` | the prompt that generated the four generated entries above, published as provenance | the authors |

The ADL is hand-written and canonical. The generated directories are regenerated from the
prompt, never hand-edited; when a tool needs to change, the prompt changes.

**Generated code.** `mcp-tools/`, `fitness/`, `fault-injection/` and `scripts/` were written
by an AI coding agent, [Claude Code](https://code.claude.com/) running Anthropic's Claude Opus
5.5 model, from the prompt in `prompts/`, in one session against the running system on
2026-11-06 (Claude Code 2.1.318). The authors wrote the ADL, the prompt and this README.

## Prerequisites

1. **The system, running.** Install Make the Grade from its repository into the `mtg`
   namespace and walk one test day, so there is something to observe.
2. **The agent:** [Claude Code](https://code.claude.com/docs/en/setup), and Python 3.9 or
   later for the MCP server, which is standard library only with nothing to `pip install`.
   `kubectl` on the path, pointed at the cluster that runs the system (its current context,
   or the context you name with `KUBE_CONTEXT` below).
3. **The cluster layers the runtime fitness functions read**, installed from the system
   repository's `kubernetes-setup/`: Istio for who talked to whom and for fault injection,
   kube-prometheus-stack for the latency, queue and connection metrics, Tempo for traces.
   The table in `mcp-tools/README.md` says which fitness functions need which layer, so
   you install a layer only when one calls for it.

### New to Kubernetes?

You do not need to know Kubernetes, Helm or Istio to read the book, but running this system
uses all three. If they are new to you, start here:

- *Kubernetes: Up and Running*, the O'Reilly book, is a good first read on what Kubernetes is
  and how `kubectl` works with it:
  https://learning.oreilly.com/library/view/kubernetes-up-and/9781098110192/
- Interactive O'Reilly labs that run in your browser, with nothing to install:
  - Kubernetes basics (clusters, pods, deployments, services, `kubectl`): https://www.dijure.com/labs/lab_basics/
  - Helm, the package manager this system installs with: https://www.dijure.com/labs/lab_helm/
  - Istio, the service mesh the fitness functions read and inject faults through: https://www.dijure.com/labs/lab_istio-intro/
  - Prometheus and Grafana, the metrics and dashboard layer: https://www.dijure.com/labs/lab_prometheus-grafana/
  - The full collection: https://www.dijure.com/labs/

Check before you run anything. The script only observes; it exits nonzero only when the
system itself is not running, and otherwise tells you which of the twelve fitness functions
the cluster can support today and what to install for the rest:

```bash
scripts/check-prerequisites.sh
```

## Register the eyes

From the root of this repository:

```bash
claude mcp add mtg-fitness -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"
```

The registration is local to this directory, so run the fitness functions from here.
`claude mcp get mtg-fitness` shows it. If `claude mcp add` says the server already exists,
remove it with `claude mcp remove mtg-fitness -s local` and add it again. With several
kubectl contexts, name the one to observe at registration:
`claude mcp add mtg-fitness -e KUBE_CONTEXT=<context> -- python3 "$PWD/mcp-tools/mtg_mcp_server.py"`. If your cluster's credentials live in a kubeconfig file other than the default, pass
the file the same way: `-e KUBECONFIG=<path>`.

Each fitness function is one `claude -p` command, which means one call to a language model,
billed like any other use of your agent. Running all twelve, with their red cases, is a few
dozen calls. Run from a script rather than a terminal, end each command with `< /dev/null`,
or `claude -p` waits three seconds for input it will never get.

The server registers under the exact name `mtg-fitness`, so its tools are addressed as
`mcp__mtg-fitness__<tool>`; the book prints that name. It reads Prometheus and Tempo over
two port-forwards, started in the background here; restart them if Prometheus or Tempo
restarts, because a port-forward ends with its pod:

```bash
kubectl -n observability port-forward svc/kube-prometheus-stack-prometheus 9090:9090 &
kubectl -n observability port-forward svc/tempo 3200:3200 &
```

Every setting (`NAMESPACE`, `PROM_URL`, `TEMPO_URL`, `LATENCY_WINDOW`, each broker's
management credentials) has a default and an environment override, listed in
`mcp-tools/README.md`. Any tool runs without an agent too:

```bash
python3 mcp-tools/mtg_mcp_server.py call get_queue_depth
```

## The fitness functions

Twelve, in the order the chapter walks them. Each is one `claude -p` command in
`mcp-tools/README.md` that reads an ADL manifest from `adl/`, calls the tools it needs, and ends
in one line, `VERDICT: PASS` or `VERDICT: FAIL`. Green on a healthy system; red when you
break something, and the README says how to break each one and how to put it back.

| # | Fitness function | ADL manifest | What it observes |
|---|---|---|---|
| 1 | Data ownership | `adl/data/mtg-data-ownership.adl` | which database each service is configured to reach, and which it was seen reaching |
| 2 | Cache ownership | `adl/data/mtg-data-ownership.adl` | which services reach the cache, from configuration and from the connections the mesh saw |
| 3 | No answer lost | `adl/data/mtg-answer-consistency.adl` | answers accepted, graded and recorded, and the rows in the answers database, once the broker is drained; a sample of grades against the keys in the cache |
| 4 | Communication style | `adl/integration/mtg-dynamic-quantum.adl` and `adl/integration/mtg-static-quantum.adl` | every hop, asynchronous over the broker or synchronous over the mesh, against the two sagas |
| 5 | Quantum boundary | `adl/integration/mtg-static-quantum.adl` | that each quantum publishes only to its own broker, that the only edges between the quanta are the Test Publisher reading `scheduled-test` from the Administration Broker and the Answer Recorder reading `graded-answer` from the Testing Broker, and that no service is configured for a store in the other quantum |
| 6 | Contract versions | `adl/integration/mtg-contracts.adl` | that every message on every queue carries its contract version and validates against its published AsyncAPI schema |
| 7 | Responsiveness | `adl/infrastructure/mtg-capabilities.adl` | the Test Taker's latency inside the service, at its caller and at its own sidecar: the p95 against the 200 ms threshold and the mesh share over 250 ms against 0.05, with the request rate so "fast" can be told from "idle" |
| 8 | Queue depth | `adl/infrastructure/mtg-capabilities.adl` | the `student-answer` queue against the threshold of 100 |
| 9 | Connections | `adl/infrastructure/mtg-capabilities.adl` | that the pools reaching the answers database together hold fewer than its limit of 10, that at least one connection stays free, and that no request waits for one |
| 10 | Scaling | `adl/infrastructure/mtg-capabilities.adl` | the queue depth, and then scales the Auto Grader out to drain it and back in when it has |
| 11 | NDQMS | `adl/integration/mtg-static-quantum.adl`, `adl/integration/mtg-contracts.adl` and `adl/integration/mtg-dynamic-quantum.adl` | every edge between the quanta with its severity and traffic, each quantum's instability and contract abstraction, and the distance |
| 12 | End-to-end tracing | `adl/integration/mtg-dynamic-quantum.adl` | one student's answer as one trace from the Test Taker through the Auto Grader to the Answer Recorder, across two broker hops |

## A test day, governed

The chapter's story, in the order to run it:

1. **Baseline.** With the system freshly installed, walk one test day, wait five minutes,
   and walk another: the first day runs on cold JVMs, and fitness function 7 reads red until
   its five-minute window holds only warm traffic. Then run all twelve. Every one is green
   except 6, which is red on an idle system (BLIND) until you run its procedure in
   `mcp-tools/README.md`, and fitness function 11 gives the baseline measurement.
2. **The backlog.** Run the simulator with 100 students (`--rounds 3` for a longer run).
   Answers arrive faster than one Auto Grader grades. Watch the queue climb on the
   Grafana dashboard, then run fitness function 8: red. Run 9: the pool holds.
3. **Fault injection.** Apply `fault-injection/test-taker-delay.yaml`, run the simulator so
   delayed requests fill the window, wait 30 seconds for two scrapes, then run 7: red.
   Apply `fault-injection/reporting-abort.yaml`, walk a test day (its report request fails
   with a 503), wait 30 seconds for two scrapes, then run 4: the Admin Gateway's forward to Reporting is failing, and the fitness function
   says so. Run 5: still green, because that forward never leaves the Administration
   quantum. Remove the
   manifests to recover. The broker hops are TCP, which Istio's HTTP fault injection does
   not touch; the backlog in step 2 is the stressor for those.
4. **The fitness function that acts.** With the queue backed up, run fitness function 10.
   It observes the depth, scales the Auto Grader out, and reports what it did; the queue
   drains on the dashboard; run it again once drained and it scales back in. The
   deterministic counterpart, `fitness/actions/scale_on_queue_depth.sh`, does the same from
   a schedule with no model in the loop.
5. **Measure the distance again.** Run 11 again after the day. The observed measurement
   moves with the traffic, and the chapter shows what moved and why.

## The deterministic counterparts

An agent on every commit costs money and energy, and its answers can vary between runs. For
the rules that are cheap to code, `fitness/` holds a script that checks the same thing the
same way every time and exits 0 or 1, for a pipeline or a schedule:

| Script | Same rule as |
|---|---|
| `fitness/static/check_data_boundaries.py` | 1 and 2, from the deployed configuration |
| `fitness/dynamic/check_queue_depth.py` | 8 |
| `fitness/dynamic/check_connections.py` | 9 |
| `fitness/actions/scale_on_queue_depth.sh` | 10 |
| `fitness/ndqms/ndqms.py` | 11, from the same tools, printing every term |

Keep the agent for the rules that are hard to code, and for a new rule written as a
sentence.

## Clean up

When you are finished, `mcp-tools/README.md` closes with the commands that put back any
red seed or fault you left applied, stop the port-forwards and remove the `mtg-fitness`
server from Claude Code. They leave the system running; the app repository's README
removes it.

Apache 2.0. See [LICENSE](LICENSE).
