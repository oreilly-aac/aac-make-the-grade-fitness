#!/usr/bin/env python3
"""Make the Grade fitness MCP server: eyes on the running system for an AI agent.

The agent is the fitness function. This server only observes and returns raw facts; the
reasoning (does this honor the ADL?) is the agent's. It speaks MCP (JSON-RPC 2.0 over stdio)
directly, with the Python standard library only, and observes the cluster with:

  - kubectl (get, and exec into pods to run psql, valkey-cli)
  - each RabbitMQ broker's management API over urllib, through a kubectl port-forward that
    this process opens and closes on every exit path (stdin closing, SIGTERM, SIGINT, normal
    exit; the child is also bound to this process's life with PR_SET_PDEATHSIG on Linux)
  - Prometheus and Tempo over urllib

Exactly one tool changes anything: scale_auto_grader. It refuses to run unless
ALLOW_ACTIONS=1, and refuses any replica count outside MIN_AUTO_GRADERS..MAX_AUTO_GRADERS as
read from adl/infrastructure/mtg-capabilities.adl on every call.

Configuration (environment, with defaults):
  KUBE_CONTEXT          kubectl context (default: the current context)
  NAMESPACE             mtg
  BROKERS               admin-broker,testing-broker
  BROKER_MGMT_USER      read from Secret <broker>-credentials (key username) when unset
  BROKER_MGMT_PASSWORD  read from Secret <broker>-credentials (key password) when unset
  APP_REPO              ../aac-make-the-grade-app, relative to this repository's root
  PROM_URL              http://localhost:9090
  TEMPO_URL             http://localhost:3200
  METRIC_NAME           http_server_requests_seconds
  SERVICE_LABEL         service
  LATENCY_WINDOW        5m; the PromQL range every windowed count uses. <digits><s|m|h>.
                        1m is the practical floor at the chart's 15 second scrape interval.
  TRACE_LOOKBACK        3600 (seconds of traces searched in Tempo)
  ALLOW_ACTIONS         unset; 1 enables scale_auto_grader

Run as an MCP server (what Claude Code starts):
  python3 mcp-tools/mtg_mcp_server.py
Exercise one tool without an agent:
  python3 mcp-tools/mtg_mcp_server.py call get_queue_depth queue=student-answer
  python3 mcp-tools/mtg_mcp_server.py call get_service_latency '{"service": "test-taker-service"}'
Probe one layer (used by scripts/check-prerequisites.sh):
  python3 mcp-tools/mtg_mcp_server.py probe prometheus|tempo|brokers
"""

import atexit
import base64
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = "mtg-fitness"
SERVER_VERSION = "1.0.0"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADL_DIR = os.path.join(REPO_ROOT, "adl")
ADL_CAPABILITIES = os.path.join(ADL_DIR, "infrastructure", "mtg-capabilities.adl")
ADL_STATIC = os.path.join(ADL_DIR, "integration", "mtg-static-quantum.adl")
ADL_DYNAMIC = os.path.join(ADL_DIR, "integration", "mtg-dynamic-quantum.adl")
ADL_CONTRACTS = os.path.join(ADL_DIR, "integration", "mtg-contracts.adl")
ADL_OWNERSHIP = os.path.join(ADL_DIR, "data", "mtg-data-ownership.adl")

AUTO_GRADER = "auto-grader-service"
CONFIG_VARS = ("DB_URL", "CACHE_URL", "BROKER_URL")


class ToolError(Exception):
    """A tool could not observe what it was asked to observe."""


# ---------------------------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------------------------

def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def namespace():
    return env("NAMESPACE", "mtg")


def broker_names():
    return [b.strip() for b in env("BROKERS", "admin-broker,testing-broker").split(",") if b.strip()]


def app_repo():
    path = env("APP_REPO", "../aac-make-the-grade-app")
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(REPO_ROOT, path))


def prom_url():
    return env("PROM_URL", "http://localhost:9090").rstrip("/")


def tempo_url():
    return env("TEMPO_URL", "http://localhost:3200").rstrip("/")


def metric_name():
    return env("METRIC_NAME", "http_server_requests_seconds")


def service_label():
    return env("SERVICE_LABEL", "service")


def trace_lookback():
    raw = env("TRACE_LOOKBACK", "3600")
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        raise ToolError("TRACE_LOOKBACK must be a whole number of seconds, not %r" % raw)
    return int(raw)


WINDOW_RE = re.compile(r"^([1-9][0-9]*)([smh])$")


def parse_window(raw):
    """LATENCY_WINDOW as (text, seconds). Rejects anything that is not <digits><s|m|h>, so a
    malformed value is never pasted into a PromQL query."""
    match = WINDOW_RE.match(raw or "")
    if not match:
        raise ToolError("LATENCY_WINDOW must be <digits><s|m|h>, for example 5m or 90s; got %r" % raw)
    seconds = int(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]
    return raw, seconds


def latency_window():
    return parse_window(env("LATENCY_WINDOW", "5m"))


def actions_allowed():
    return env("ALLOW_ACTIONS") == "1"


# ---------------------------------------------------------------------------------------------
# The ADL: constants, quanta, communications, contracts
# ---------------------------------------------------------------------------------------------

def read_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def adl_constants(path):
    """DEFINE CONST NAME = value lines, values as written (for example '200ms', '0.05', '8')."""
    constants = {}
    for match in re.finditer(r"DEFINE CONST\s+([A-Z0-9_]+)\s*=\s*(\S+)", read_text(path)):
        constants[match.group(1)] = match.group(2)
    return constants


def const_number(value):
    """'200ms' -> 0.2 (seconds), '250ms' -> 0.25, '0.05' -> 0.05, '8' -> 8."""
    text = str(value).strip()
    if text.endswith("ms"):
        return float(text[:-2]) / 1000.0
    if text.endswith("s") and re.fullmatch(r"[0-9.]+s", text):
        return float(text[:-1])
    number = float(text)
    return int(number) if number.is_integer() else number


def quantum_key(quantum_name):
    """'Administration Quantum' -> 'administration'."""
    return quantum_name.replace("Quantum", "").strip().lower()


def parse_static_adl(text):
    """Return (members, names): members maps an id (admin-broker, test-db, reporting-service)
    to its quantum key; names maps an ADL display name (Test Administration) to its id."""
    members, names = {}, {}
    pattern = re.compile(r"DEFINE (SERVICE|DATABASE|CACHE|BROKER|GATEWAY)\s+(.+?)\s+AS\s+(\S+)"
                         r"(?:\s+WITHIN\s+(.+?Quantum))?\s*$", re.M)
    for match in pattern.finditer(text):
        kind, display, ident, quantum = match.groups()
        names[display.strip()] = ident
        if quantum:
            members[ident] = quantum_key(quantum)
    return members, names


PINNED_QUANTA = {
    "admin-signin-service": "administration", "test-admin-service": "administration",
    "reporting-service": "administration", "answer-recorder-service": "administration",
    "admin-gateway": "administration", "test-db": "administration",
    "answers-db": "administration", "admin-broker": "administration",
    "student-signin-service": "testing", "test-publisher-service": "testing",
    "test-taker-service": "testing", "auto-grader-service": "testing",
    "testing-gateway": "testing", "qa-cache": "testing", "testing-broker": "testing",
}


def quanta_map():
    """Quantum of every service, gateway, store and broker, from the static quantum ADL."""
    try:
        members, _ = parse_static_adl(read_text(ADL_STATIC))
        if members:
            return members
    except OSError:
        pass
    return dict(PINNED_QUANTA)


def quantum_of(name, quanta=None):
    quanta = quanta if quanta is not None else quanta_map()
    return quanta.get(name)


def tag_edge(source, destination, quanta=None):
    """Quantum tagging of an edge from the two service names."""
    quanta = quanta if quanta is not None else quanta_map()
    sq, dq = quanta.get(source), quanta.get(destination)
    return {"source_quantum": sq, "destination_quantum": dq,
            "cross_quantum": bool(sq and dq and sq != dq)}


def store_kind(ident):
    """'database', 'cache' or 'broker' for a store id from the static ADL, else None."""
    text = read_text(ADL_STATIC)
    match = re.search(r"DEFINE (DATABASE|CACHE|BROKER)\s+.+?\s+AS\s+%s\b" % re.escape(ident), text)
    return match.group(1).lower() if match else None


def parse_communications(text, names):
    """DEFINE COMMUNICATION A TO B AS style -> [(id_a, id_b, style)]."""
    result = []
    for match in re.finditer(r"DEFINE COMMUNICATION\s+(?:MtgNS\.)?(.+?)\s+TO\s+(?:MtgNS\.)?(.+?)\s+AS\s+(\w+)",
                             text):
        a, b, style = match.group(1).strip(), match.group(2).strip(), match.group(3).strip()
        result.append((names.get(a, a), names.get(b, b), style))
    return result


def parse_contracts(text, names):
    """The contracts ADL: each contract's parties and capabilities, and the NDQMS constants."""
    contracts = {}
    for match in re.finditer(r"DEFINE CONTRACT\s+(\S+)\s+BETWEEN\s+\{([^}]*)\}\s+AS\s+([A-Z-]+)", text):
        parties = [names.get(p.strip(), p.strip()) for p in match.group(2).split(",")]
        contracts[match.group(1)] = {"parties": parties, "form": match.group(3), "capabilities": {}}
    for match in re.finditer(r"DEFINE CAPABILITY\s+(.+?)\s+AS\s+(\S+)\s+FOR\s+(\S+)", text):
        capability, value, contract = match.group(1).strip(), match.group(2), match.group(3)
        contracts.setdefault(contract, {"parties": [], "form": None, "capabilities": {}})
        contracts[contract]["capabilities"][capability] = value
    return contracts


def parse_temporal(text):
    """'X Quantum is temporally coupled to Y Quantum' -> [(x, y)]: X depends in time on Y."""
    return [(quantum_key(m.group(1)), quantum_key(m.group(2)))
            for m in re.finditer(r"(\w+ Quantum) is temporally coupled to (\w+ Quantum)", text)]


def parse_atomic(text):
    return [(quantum_key(m.group(1)), quantum_key(m.group(2)))
            for m in re.finditer(r"(\w+ Quantum) is atomically coupled to (\w+ Quantum)", text)]


# ---------------------------------------------------------------------------------------------
# Pure helpers: configuration resolution, contract versions, edges
# ---------------------------------------------------------------------------------------------

def resolve_host(url):
    """A DB_URL, CACHE_URL or BROKER_URL reduced to a bare host.

    jdbc:postgresql://user:pass@test-db:5432/test -> test-db
    postgresql://answers-db:5432/answers          -> answers-db
    redis://:secret@qa-cache:6379/0               -> qa-cache
    """
    if url is None:
        return None
    text = url.strip()
    if text.lower().startswith("jdbc:"):
        text = text[5:]
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0]
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    if text.startswith("["):  # [ipv6]:port
        return text[1:text.index("]")] if "]" in text else text
    host = text.split(":", 1)[0]
    # a fully qualified service name (test-db.mtg.svc.cluster.local) names the same host
    return host.split(".", 1)[0] if host.endswith(".svc.cluster.local") or ".svc" in host else host


def extract_contract_version(message):
    """From a message peeked through the management API: the contract_version header and
    field, or their absence."""
    properties = message.get("properties") or {}
    headers = properties.get("headers") or {}
    header_present = "contract_version" in headers
    payload = message.get("payload")
    body, parse_error = None, None
    if isinstance(payload, (dict, list)):
        body = payload
    elif isinstance(payload, str):
        text = payload
        if message.get("payload_encoding") == "base64":
            try:
                text = base64.b64decode(payload).decode("utf-8")
            except (ValueError, UnicodeDecodeError) as error:
                parse_error = "payload is not base64 UTF-8: %s" % error
                text = None
        if text is not None:
            try:
                body = json.loads(text)
            except ValueError as error:
                parse_error = "payload is not JSON: %s" % error
    field_present = isinstance(body, dict) and "contract_version" in body
    return {
        "header_present": header_present,
        "header": headers.get("contract_version") if header_present else None,
        "field_present": field_present,
        "field": body.get("contract_version") if field_present else None,
        "body": body,
        "parse_error": parse_error,
    }


def edges_from_istio(results, ns, quanta=None):
    """Reduce istio_requests_total samples to a normalized synchronous edge list.

    results: [{"metric": {...labels}, "value": count}], already counted over a window.
    A request aborted by fault injection is recorded with destination_workload="unknown", so the
    edge is named by the destination service when the workload is unknown. Traffic from outside
    the namespace's workloads (a port-forward, Prometheus) and to services outside the
    namespace (Tempo) is left out."""
    quanta = quanta if quanta is not None else quanta_map()
    edges = {}
    for row in results:
        labels = row["metric"]
        source = labels.get("source_workload", "unknown")
        if source == "unknown" or labels.get("source_workload_namespace", ns) not in (ns, "unknown"):
            continue
        destination = labels.get("destination_workload", "unknown")
        if destination in ("unknown", ""):
            destination = labels.get("destination_service_name") or \
                labels.get("destination_service", "unknown").split(".", 1)[0]
        dest_ns = labels.get("destination_service_namespace") or labels.get("destination_workload_namespace")
        if dest_ns not in (ns, "unknown", None) or destination == "unknown":
            continue
        reporter = labels.get("reporter", "unknown")
        code = labels.get("response_code", "")
        flags = labels.get("response_flags", "-")
        count = float(row["value"])
        key = (source, destination)
        edge = edges.setdefault(key, {
            "caller": source, "callee": destination, "style": "synchronous",
            "by_reporter": {}})
        edge.update({"caller_quantum": quanta.get(source), "callee_quantum": quanta.get(destination),
                     "cross_quantum": tag_edge(source, destination, quanta)["cross_quantum"]})
        view = edge["by_reporter"].setdefault(reporter, {"requests": 0.0, "errors_5xx": 0.0,
                                                         "response_codes": {}, "response_flags": {}})
        view["requests"] += count
        if code.startswith("5"):
            view["errors_5xx"] += count
        view["response_codes"][code] = view["response_codes"].get(code, 0.0) + count
        if flags and flags != "-":
            view["response_flags"][flags] = view["response_flags"].get(flags, 0.0) + count
    out = []
    for edge in edges.values():
        views = edge["by_reporter"]
        # the calling sidecar sees every request, injected aborts included; the callee's
        # sidecar sees only what reached it. Take the larger of the two.
        edge["requests"] = max(v["requests"] for v in views.values())
        edge["errors_5xx"] = max(v["errors_5xx"] for v in views.values())
        out.append(edge)
    return sorted(out, key=lambda e: (e["caller"], e["callee"]))


def edges_from_queues(queues, publishers, consumers, quanta=None):
    """Reduce a RabbitMQ queues payload and the observed publishers and consumers to a
    normalized asynchronous edge list: one edge per (publisher, consumer) on each queue.

    queues: [{"name", "broker", ...}] as listed by each broker's management API.
    publishers / consumers: {queue: [service, ...]}."""
    quanta = quanta if quanta is not None else quanta_map()
    edges = []
    for queue in sorted(queues, key=lambda q: q["name"]):
        name, broker = queue["name"], queue.get("broker")
        for producer in sorted(set(publishers.get(name, []))):
            for consumer in sorted(set(consumers.get(name, []))):
                tags = tag_edge(producer, consumer, quanta)
                edges.append({
                    "producer": producer, "consumer": consumer, "channel": name,
                    "broker": broker, "broker_quantum": quanta.get(broker),
                    "producer_quantum": tags["source_quantum"],
                    "consumer_quantum": tags["destination_quantum"],
                    "cross_quantum": tags["cross_quantum"], "style": "asynchronous",
                })
    return edges


# ---------------------------------------------------------------------------------------------
# NDQMS arithmetic, shared by the agent's command (as stated in the README), ndqms.py and the
# offline tests. Edges run consumer to provider.
# ---------------------------------------------------------------------------------------------

SEVERITY = {"asynchronous": 0.4, "synchronous": 0.6, "shared-database": 1.0, "shared-library": 0.3}
MODIFIER = {"temporal": 0.2, "atomic": 0.4}
ABSTRACTION = {
    "versioned-event-published": 1.0,  # versioned event, published schema, compatibility check
    "versioned-event": 0.5,            # versioned event without both: the book's 0.5 class
    "versioned-sync-api": 0.8,
    "unversioned-api": 0.5,
    "shared-library": 0.2,
    "shared-database": 0.0,
}
DEAD_CHANNEL_FLOOR = 0.05


def channel_abstraction(contract, schema_exists):
    """Abstraction score of one channel from the contracts ADL entry and whether the published
    schema file exists in the app repository."""
    capabilities = (contract or {}).get("capabilities", {})
    declared = capabilities.get("Contract Abstraction")
    if declared == "versioned-event":
        if capabilities.get("Published Schema") and capabilities.get("Compatibility Check") and schema_exists:
            return "versioned-event-published", ABSTRACTION["versioned-event-published"]
        return "versioned-event", ABSTRACTION["versioned-event"]
    if declared in ABSTRACTION:
        return declared, ABSTRACTION[declared]
    return "unversioned-api (undeclared)", ABSTRACTION["unversioned-api"]


def ndqms(edges, channels, quanta, ndqms_max=0.5, mean_max=0.3):
    """The normalized distance from the quantum main sequence.

    edges: [{"channel", "consumer_quantum", "provider_quantum", "kind", "modifiers", "traffic"}]
           kind is a SEVERITY key; for an event the subscriber is the consumer and the
           publisher the provider; for a call the caller is the consumer.
    channels: {channel: {"provider_quantum", "abstraction", "class", "dead"}} every channel a
           quantum publishes across its boundary, and every dead published channel.
    quanta: the quantum keys to report, every one of them.
    """
    busiest = max([e["traffic"] for e in edges] + [0.0])
    rows = []
    for e in edges:
        severity = SEVERITY[e["kind"]] + sum(MODIFIER[m] for m in e.get("modifiers", []))
        severity = min(1.0, severity)
        normalized = (e["traffic"] / busiest) if busiest > 0 else 0.0
        rows.append(dict(e, severity=round(severity, 6), normalized_traffic=round(normalized, 6),
                         weight=round(severity * normalized, 6)))
    result = {"edges": rows, "quanta": {}}
    for q in quanta:
        w_out = sum(r["weight"] for r in rows if r["consumer_quantum"] == q)
        w_in = sum(r["weight"] for r in rows if r["provider_quantum"] == q)
        qi = w_out / (w_out + w_in) if (w_out + w_in) > 0 else 0.0
        published = []
        for name, ch in sorted(channels.items()):
            if ch["provider_quantum"] != q:
                continue
            raw = sum(r["weight"] for r in rows if r["channel"] == name)
            published.append({"channel": name, "class": ch["class"], "abstraction": ch["abstraction"],
                              "dead": bool(ch.get("dead")), "consumption_raw": round(raw, 6),
                              "consumption": round(max(DEAD_CHANNEL_FLOOR, raw), 6)})
        total_u = sum(c["consumption"] for c in published)
        qca = (sum(c["abstraction"] * c["consumption"] for c in published) / total_u) if total_u > 0 else 0.0
        s = qca + qi - 1.0
        dead = sum(1 for c in published if c["dead"])
        sigma = dead / len(published) if published else 0.0
        dp = max(0.0, -s)
        sp = sigma * max(0.0, s)
        value = max(dp, 0.5 * sp)
        result["quanta"][q] = {
            "W_out": round(w_out, 6), "W_in": round(w_in, 6), "QI": round(qi, 6),
            "published_channels": published, "QCA": round(qca, 6), "S": round(s, 6),
            "zone_of_pain": s < 0, "DP": round(dp, 6), "dead_channels": dead,
            "sigma": round(sigma, 6), "SP": round(sp, 6), "NDQMS": round(value, 6),
        }
    values = [v["NDQMS"] for v in result["quanta"].values()]
    mean = sum(values) / len(values) if values else 0.0
    shared_db = sorted({name for name, ch in channels.items() if ch["class"] == "shared-database"})
    result.update({
        "mean_NDQMS": round(mean, 6), "NDQMS_MAX": ndqms_max, "NDQMS_MEAN_MAX": mean_max,
        "gate_failed": any(v > ndqms_max for v in values) or mean > mean_max,
        "shared_database_channels": shared_db,
        "rule_failed": bool(shared_db),
    })
    return result


def structural_model(config_rows=None, observed=None):
    """Build the NDQMS edges and channels for this system from the ADL, the deployed
    configuration (a service configured for a store in the other quantum is a shared-database
    edge), and optionally the observed edges (an undeclared edge between the quanta counts too).

    Returns (edges, channels, quanta, notes). Every edge's traffic is 1.0 here; callers that
    want the observed measurement replace it."""
    members, names = parse_static_adl(read_text(ADL_STATIC))
    quanta = sorted(set(members.values()))
    contracts = parse_contracts(read_text(ADL_CONTRACTS), names)
    dynamic_text = read_text(ADL_DYNAMIC)
    temporal = set(parse_temporal(dynamic_text))
    atomic = set(parse_atomic(dynamic_text))
    communications = parse_communications(read_text(ADL_STATIC), names)
    notes = []

    def modifiers(consumer_q, provider_q, kind):
        mods = []
        if (consumer_q, provider_q) in temporal and kind == "asynchronous":
            mods.append("temporal")
        if (consumer_q, provider_q) in atomic:
            mods.append("atomic")
        return mods

    def contract_for(a, b):
        for name, contract in contracts.items():
            if set(contract["parties"]) == {a, b}:
                return name
        return None

    edges, channels = [], {}

    def add_channel(name, provider_q, dead=False):
        if name in channels:
            return
        contract = contracts.get(name)
        schema_path = os.path.join(app_repo(), "make-the-grade", "contracts", "asyncapi", name + ".yaml")
        cls, score = channel_abstraction(contract, os.path.exists(schema_path))
        channels[name] = {"provider_quantum": provider_q, "abstraction": score, "class": cls, "dead": dead}

    for a, b, style in communications:
        qa, qb = members.get(a), members.get(b)
        if not qa or not qb or qa == qb:
            continue
        channel = contract_for(a, b) or "%s->%s" % (a, b)
        if style == "asynchronous":  # a publishes, b subscribes: b consumes from a
            consumer_q, provider_q, kind = qb, qa, "asynchronous"
        else:  # a calls b: a is the consumer
            consumer_q, provider_q, kind = qa, qb, "synchronous"
        edges.append({"channel": channel, "consumer_quantum": consumer_q, "provider_quantum": provider_q,
                      "kind": kind, "modifiers": modifiers(consumer_q, provider_q, kind), "traffic": 1.0,
                      "declared": True, "endpoints": [a, b]})
        add_channel(channel, provider_q)

    for edge in (observed or []):
        if not edge.get("cross_quantum"):
            continue
        if edge["style"] == "asynchronous":
            channel, consumer_q, provider_q = edge["channel"], edge["consumer_quantum"], edge["producer_quantum"]
            kind = "asynchronous"
        else:
            channel = contract_for(edge["caller"], edge["callee"]) or "%s->%s" % (edge["caller"], edge["callee"])
            consumer_q, provider_q, kind = edge["caller_quantum"], edge["callee_quantum"], "synchronous"
        if any(e["channel"] == channel and e["consumer_quantum"] == consumer_q for e in edges):
            continue
        edges.append({"channel": channel, "consumer_quantum": consumer_q, "provider_quantum": provider_q,
                      "kind": kind, "modifiers": modifiers(consumer_q, provider_q, kind), "traffic": 1.0,
                      "declared": False})
        add_channel(channel, provider_q)
        notes.append("undeclared edge between the quanta observed: %s" % channel)

    for row in (config_rows or []):
        service_q = members.get(row["service"])
        for var in ("DB_URL", "CACHE_URL"):
            host = (row.get("resolved") or {}).get(var)
            store_q = members.get(host) if host else None
            if not service_q or not store_q or store_q == service_q:
                continue
            edges.append({"channel": host, "consumer_quantum": service_q, "provider_quantum": store_q,
                          "kind": "shared-database", "modifiers": modifiers(service_q, store_q, "shared-database"),
                          "traffic": 1.0, "declared": False, "endpoints": [row["service"], host]})
            if host not in channels:
                channels[host] = {"provider_quantum": store_q, "abstraction": ABSTRACTION["shared-database"],
                                  "class": "shared-database", "dead": False}
            notes.append("%s is configured (%s) for %s in the %s quantum: a shared-database edge"
                         % (row["service"], var, host, store_q))
    return edges, channels, quanta, notes


# ---------------------------------------------------------------------------------------------
# A small YAML reader (the AsyncAPI subset) and a JSON Schema checker
# ---------------------------------------------------------------------------------------------

def _scalar(text):
    text = text.strip()
    if text.startswith(("'", '"')):
        quote = text[0]
        end = text.rfind(quote)
        inner = text[1:end] if end > 0 else text[1:]
        return inner.replace("''", "'") if quote == "'" else inner
    if " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    if text in ("", "~", "null"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if text == "{}":
        return {}
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(part) for part in inner.split(",")] if inner else []
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", text):
        return float(text)
    return text


def _split_key(content):
    if content.startswith(("'", '"')):
        quote = content[0]
        end = content.index(quote, 1)
        key, rest = content[1:end], content[end + 1:]
        return key, rest[1:].strip() if rest.startswith(":") else rest.strip()
    match = re.match(r"^([^:#]+?)\s*:(?:\s+(.*)|\s*)$", content)
    if not match:
        return None, None
    return match.group(1).strip(), (match.group(2) or "").strip()


def parse_yaml(text):
    """Block mappings, block sequences, scalars, flow lists and | / > block scalars: enough for
    the AsyncAPI documents in the app repository."""
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            lines.append((None, "", raw))
        else:
            lines.append((len(raw) - len(raw.lstrip(" ")), stripped, raw))
    pos = [0]

    def skip_blank():
        while pos[0] < len(lines) and lines[pos[0]][0] is None:
            pos[0] += 1

    def block_scalar(parent_indent, style):
        collected = []
        while pos[0] < len(lines):
            indent, content, raw = lines[pos[0]]
            if indent is not None and indent <= parent_indent:
                break
            collected.append(raw)
            pos[0] += 1
        while collected and not collected[-1].strip():
            collected.pop()
        margin = min((len(l) - len(l.lstrip(" ")) for l in collected if l.strip()), default=0)
        body = [l[margin:] for l in collected]
        joined = "\n".join(body) if style.startswith("|") else " ".join(b.strip() for b in body)
        return joined if style.endswith("-") else joined + "\n"

    def parse_value_after_key(indent, rest):
        if rest in ("|", "|-", ">", ">-"):
            return block_scalar(indent, rest)
        if rest:
            return _scalar(rest)
        skip_blank()
        if pos[0] >= len(lines):
            return None
        next_indent, next_content, _ = lines[pos[0]]
        if next_indent > indent:
            return parse_block(next_indent)
        if next_indent == indent and (next_content.startswith("- ") or next_content == "-"):
            return parse_block(next_indent)
        return None

    def parse_block(indent):
        skip_blank()
        if pos[0] >= len(lines):
            return None
        content = lines[pos[0]][1]
        if content.startswith("- ") or content == "-":
            return parse_sequence(indent)
        return parse_mapping(indent)

    def parse_mapping(indent):
        result = {}
        while True:
            skip_blank()
            if pos[0] >= len(lines):
                break
            line_indent, content, _ = lines[pos[0]]
            if line_indent != indent or content.startswith("- ") or content == "-":
                break
            key, rest = _split_key(content)
            if key is None:
                raise ValueError("cannot read YAML line: %r" % content)
            pos[0] += 1
            result[key] = parse_value_after_key(indent, rest)
        return result

    def parse_sequence(indent):
        result = []
        while True:
            skip_blank()
            if pos[0] >= len(lines):
                break
            line_indent, content, raw = lines[pos[0]]
            if line_indent != indent or not (content.startswith("- ") or content == "-"):
                break
            item = content[2:].strip() if content != "-" else ""
            if not item:
                pos[0] += 1
                result.append(parse_block(lines[pos[0]][0]) if pos[0] < len(lines) else None)
                continue
            key, rest = _split_key(item) if not item.startswith(("'", '"', "[", "{")) else (None, None)
            if key is not None:
                # "- key: value" opens a mapping indented two past the dash
                lines[pos[0]] = (indent + 2, item, raw)
                result.append(parse_mapping(indent + 2))
            else:
                pos[0] += 1
                result.append(_scalar(item))
        return result

    skip_blank()
    return parse_block(lines[pos[0]][0]) if pos[0] < len(lines) else None


def resolve_ref(document, node, depth=0):
    """Follow local $ref pointers (#/components/...) through a parsed document."""
    if depth > 20:
        return node
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/"):
            target = document
            for part in node["$ref"][2:].split("/"):
                target = target[part]
            return resolve_ref(document, target, depth + 1)
        return {k: resolve_ref(document, v, depth + 1) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve_ref(document, v, depth + 1) for v in node]
    return node


JSON_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def validate_schema(instance, schema, path="$"):
    """The JSON Schema keywords the published schemas use: type, required, properties, items,
    enum (and const). Returns a list of error strings, empty when the instance validates."""
    errors = []
    if not isinstance(schema, dict):
        return errors
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(JSON_TYPES.get(t, lambda v: True)(instance) for t in types):
            errors.append("%s: expected %s, got %s" % (path, "/".join(types), type(instance).__name__))
            return errors
    if "enum" in schema and instance not in schema["enum"]:
        errors.append("%s: %r is not one of %r" % (path, instance, schema["enum"]))
    if "const" in schema and instance != schema["const"]:
        errors.append("%s: %r is not %r" % (path, instance, schema["const"]))
    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                errors.append("%s: required property %s is missing" % (path, name))
        for name, sub in (schema.get("properties") or {}).items():
            if name in instance:
                errors.extend(validate_schema(instance[name], sub, "%s.%s" % (path, name)))
    if isinstance(instance, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(instance):
            errors.extend(validate_schema(item, schema["items"], "%s[%d]" % (path, index)))
    return errors


# ---------------------------------------------------------------------------------------------
# Histogram arithmetic
# ---------------------------------------------------------------------------------------------

def _le(value):
    return float("inf") if value in ("+Inf", "Inf", "inf") else float(value)


def cumulative_buckets(counts_by_le):
    """{le: count} -> [(le, cumulative)] sorted and made monotonic."""
    ordered = sorted(((_le(k), float(v)) for k, v in counts_by_le.items()), key=lambda kv: kv[0])
    out, running = [], 0.0
    for le, count in ordered:
        running = max(running, count)
        out.append((le, running))
    return out


def quantile_from_buckets(q, buckets):
    """histogram_quantile's linear interpolation, over [(le, cumulative)]. None when empty."""
    if not buckets or buckets[-1][1] <= 0:
        return None
    total = buckets[-1][1]
    rank = q * total
    prev_le, prev_count = 0.0, 0.0
    for le, count in buckets:
        if count >= rank:
            if le == float("inf"):
                return prev_le
            if count == prev_count:
                return le
            return prev_le + (le - prev_le) * (rank - prev_count) / (count - prev_count)
        prev_le, prev_count = le, count
    return buckets[-1][0] if buckets[-1][0] != float("inf") else prev_le


def count_at_or_below(bound, buckets):
    """Requests at or below `bound`, interpolated linearly inside the bucket that holds it."""
    prev_le, prev_count = 0.0, 0.0
    for le, count in buckets:
        if bound <= le:
            if le == float("inf") or le == prev_le:
                return prev_count
            return prev_count + (count - prev_count) * (bound - prev_le) / (le - prev_le)
        prev_le, prev_count = le, count
    return buckets[-1][1] if buckets else 0.0


def share_over(bound, buckets):
    if not buckets or buckets[-1][1] <= 0:
        return None
    total = buckets[-1][1]
    return max(0.0, 1.0 - count_at_or_below(bound, buckets) / total)


def window_delta(now_value, start_value):
    """A counter's increase over a window: value now minus value at the window's start; a series
    born inside the window (no start value) counts in full, and a reset counts from zero.
    Unlike increase(), a series whose first sample already holds the whole count is not lost."""
    if start_value is None:
        return now_value, True
    if now_value < start_value:
        return now_value, False
    return now_value - start_value, False


# ---------------------------------------------------------------------------------------------
# kubectl
# ---------------------------------------------------------------------------------------------

def kubectl_base():
    base = ["kubectl"]
    if env("KUBE_CONTEXT"):
        base += ["--context", env("KUBE_CONTEXT")]
    return base


def kubectl(args, timeout=60, stdin=None, namespaced=True, check=True):
    cmd = kubectl_base() + (["-n", namespace()] if namespaced else []) + list(args)
    try:
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ToolError("kubectl is not on PATH")
    except subprocess.TimeoutExpired:
        raise ToolError("kubectl %s timed out after %ss" % (" ".join(args[:3]), timeout))
    if check and proc.returncode != 0:
        raise ToolError("kubectl %s failed: %s" % (" ".join(args[:4]), proc.stderr.strip()[:400]))
    return proc


def kubectl_json(args, timeout=60):
    return json.loads(kubectl(list(args) + ["-o", "json"], timeout=timeout).stdout)


def deployments():
    return kubectl_json(["get", "deployments"]).get("items", [])


def pods():
    return kubectl_json(["get", "pods"]).get("items", [])


def main_container(deployment_name):
    deploy = kubectl_json(["get", "deployment", deployment_name])
    containers = deploy["spec"]["template"]["spec"]["containers"]
    return containers[0]["name"], deploy


def container_env(deploy):
    out = {}
    for container in deploy["spec"]["template"]["spec"]["containers"]:
        for item in container.get("env", []) or []:
            if "value" in item:
                out[item["name"]] = item["value"]
            elif "valueFrom" in item:
                out[item["name"]] = None
    return out


def exec_in(deployment_name, command, stdin=None, timeout=60, check=True):
    container, _ = main_container(deployment_name)
    args = ["exec"] + (["-i"] if stdin is not None else []) + ["deploy/" + deployment_name, "-c", container, "--"]
    return kubectl(args + list(command), stdin=stdin, timeout=timeout, check=check)


def psql(deployment_name, sql_statements, timeout=60):
    """Run SQL with psql inside the database pod; returns (rows per statement, error)."""
    _, deploy = main_container(deployment_name)
    db_env = container_env(deploy)
    user = db_env.get("POSTGRES_USER") or deployment_name.replace("-db", "")
    database = db_env.get("POSTGRES_DB") or user
    command = ["psql", "-U", user, "-d", database, "-X", "-q", "-t", "-A", "-F", "\t", "-v", "ON_ERROR_STOP=1"]
    for statement in sql_statements:
        command += ["-c", statement]
    proc = exec_in(deployment_name, command, timeout=timeout, check=False)
    if proc.returncode != 0:
        return None, (proc.stderr.strip() or proc.stdout.strip())[:500]
    return [line.split("\t") for line in proc.stdout.splitlines() if line.strip()], None


# ---------------------------------------------------------------------------------------------
# Port-forwards to the brokers' management APIs, closed on every exit path
# ---------------------------------------------------------------------------------------------

_FORWARDS = {}
_FORWARD_LOCK = threading.Lock()


def _bind_to_parent():
    """In the child: receive SIGTERM when this server dies, however it dies (Linux)."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


class PortForward:
    def __init__(self, target, remote_port):
        self.target, self.remote_port = target, remote_port
        self.process, self.local_port = None, None

    def start(self, timeout=20):
        cmd = kubectl_base() + ["-n", namespace(), "port-forward", self.target, "0:%d" % self.remote_port]
        kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True, "stdin": subprocess.DEVNULL}
        if sys.platform.startswith("linux"):
            kwargs["preexec_fn"] = _bind_to_parent
        try:
            self.process = subprocess.Popen(cmd, **kwargs)
        except FileNotFoundError:
            raise ToolError("kubectl is not on PATH")
        found = {}

        def reader():
            for line in self.process.stdout:
                match = re.search(r"Forwarding from 127\.0\.0\.1:(\d+)", line)
                if match and "port" not in found:
                    found["port"] = int(match.group(1))

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + timeout
        while time.time() < deadline and "port" not in found:
            if self.process.poll() is not None:
                error = self.process.stderr.read().strip()
                raise ToolError("port-forward to %s failed: %s" % (self.target, error[:300]))
            time.sleep(0.05)
        if "port" not in found:
            self.stop()
            raise ToolError("port-forward to %s did not open within %ss" % (self.target, timeout))
        self.local_port = found["port"]
        return self

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process = None


def forward(target, remote_port):
    with _FORWARD_LOCK:
        key = (target, remote_port)
        existing = _FORWARDS.get(key)
        if existing and existing.alive():
            return existing
        if existing:
            existing.stop()
        _FORWARDS[key] = PortForward(target, remote_port).start()
        return _FORWARDS[key]


def close_forwards():
    with _FORWARD_LOCK:
        for pf in list(_FORWARDS.values()):
            pf.stop()
        _FORWARDS.clear()


atexit.register(close_forwards)


def _on_signal(signum, _frame):
    close_forwards()
    sys.exit(128 + signum)


# ---------------------------------------------------------------------------------------------
# RabbitMQ management API
# ---------------------------------------------------------------------------------------------

_CREDENTIALS = {}


def broker_credentials(broker):
    if broker in _CREDENTIALS:
        return _CREDENTIALS[broker]
    user, password = env("BROKER_MGMT_USER"), env("BROKER_MGMT_PASSWORD")
    if not user or not password:
        try:
            data = kubectl_json(["get", "secret", broker + "-credentials"]).get("data", {})
        except ToolError as error:
            raise ToolError("cannot read Secret %s-credentials for the management API: %s" % (broker, error))
        decode = lambda key: base64.b64decode(data[key]).decode() if key in data else None
        user = user or decode("username") or "mtg"
        password = password or decode("password")
    if not password:
        raise ToolError("no management password for %s (set BROKER_MGMT_PASSWORD)" % broker)
    _CREDENTIALS[broker] = (user, password)
    return _CREDENTIALS[broker]


def mgmt(broker, path, method="GET", body=None, timeout=20):
    """One management API call, through a port-forward to deploy/<broker> on 15672."""
    user, password = broker_credentials(broker)
    last_error = None
    for attempt in range(2):
        pf = forward("deploy/" + broker, 15672)
        url = "http://127.0.0.1:%d%s" % (pf.local_port, path)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode())
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode() or "null")
        except urllib.error.HTTPError as error:
            raise ToolError("%s management API %s %s: HTTP %s" % (broker, method, path.split("?")[0], error.code))
        except (urllib.error.URLError, ConnectionError, OSError) as error:
            last_error = error
            with _FORWARD_LOCK:  # the forward dropped: reopen it once
                stale = _FORWARDS.pop(("deploy/" + broker, 15672), None)
            if stale:
                stale.stop()
    raise ToolError("%s management API unreachable: %s" % (broker, last_error))


def broker_queues():
    """Every queue on every broker: {queue: broker}. Raises when no broker answers."""
    located, errors = {}, []
    for broker in broker_names():
        try:
            for q in mgmt(broker, "/api/queues/%2F?disable_stats=true&enable_queue_totals=true") or []:
                located[q["name"]] = broker
        except ToolError as error:
            errors.append(str(error))
    if not located and errors:
        raise ToolError("; ".join(errors))
    return located, errors


def read_queue(broker, queue):
    """The broker's own depth (not its lagging statistics), live consumers, and the totals and
    rates from the statistics."""
    q = urllib.parse.quote(queue, safe="")
    depth = mgmt(broker, "/api/queues/%%2F/%s?disable_stats=true&enable_queue_totals=true" % q)
    stats = mgmt(broker, "/api/queues/%%2F/%s" % q)
    message_stats = stats.get("message_stats") or {}
    consumers = stats.get("consumers")
    if consumers is None:
        consumers = sum(1 for c in mgmt(broker, "/api/consumers/%2F") or [] if c.get("queue", {}).get("name") == queue)
    return {
        "queue": queue,
        "messages_ready": int(depth.get("messages_ready") or 0),
        "messages_unacknowledged": int(depth.get("messages_unacknowledged") or 0),
        "consumers": int(consumers or 0),
        "publish_rate": (message_stats.get("publish_details") or {}).get("rate", 0.0),
        "deliver_rate": (message_stats.get("deliver_get_details") or {}).get("rate", 0.0),
        "published_total": int(message_stats.get("publish") or 0),
        "acknowledged_total": int(message_stats.get("ack") or 0),
        "delivered_total": int(message_stats.get("deliver_get") or 0),
    }


# ---------------------------------------------------------------------------------------------
# Prometheus and Tempo
# ---------------------------------------------------------------------------------------------

def http_json(url, timeout=20):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")[:300]
        raise ToolError("HTTP %s from %s: %s" % (error.code, url.split("?")[0], body))
    except (urllib.error.URLError, ConnectionError, OSError, ValueError) as error:
        raise ToolError("no answer from %s: %s" % (url.split("?")[0], error))


def prom(query, at=None):
    params = {"query": query}
    if at is not None:
        params["time"] = "%.3f" % at
    data = http_json("%s/api/v1/query?%s" % (prom_url(), urllib.parse.urlencode(params)))
    if data.get("status") != "success":
        raise ToolError("Prometheus rejected %s: %s" % (query, data.get("error")))
    return data["data"]["result"]


def prom_alternatives(names):
    """A PromQL regex alternation of plain names (letters, digits, - _ . :), dots escaped."""
    for name in names:
        if not SAFE_ID.match(name):
            raise ToolError("not a plain name: %r" % name)
    return "|".join(n.replace(".", "\\\\.") for n in names)


def prom_value(sample):
    value = float(sample["value"][1])
    return None if value != value else value  # NaN is never a measurement


def label_key(metric):
    return tuple(sorted((k, v) for k, v in metric.items() if k != "__name__"))


def window_counts(selector, seconds, now=None):
    """Every series of a counter over the last `seconds`: value now (its last sample in the
    window, so a series whose pod went away still counts) minus its value at the window's start,
    a series born inside the window counting in full. Returns [(labels, delta, born)]."""
    now = now if now is not None else time.time()
    rng = "%ds" % max(1, int(seconds))
    last = prom("last_over_time(%s[%s])" % (selector, rng), now)
    start = {label_key(s["metric"]): prom_value(s) for s in prom(selector, now - seconds)}
    out = []
    for sample in last:
        value = prom_value(sample)
        if value is None:
            continue
        delta, born = window_delta(value, start.get(label_key(sample["metric"])))
        out.append((sample["metric"], delta, born))
    return out


def tempo_search(traceql, lookback, limit=50, end=None):
    end = int(end if end is not None else time.time())
    params = {"q": traceql, "start": end - int(lookback), "end": end, "limit": limit}
    data = http_json("%s/api/search?%s" % (tempo_url(), urllib.parse.urlencode(params)), timeout=30)
    return data.get("traces") or []


def tempo_newest(traceql, lookback, limit=50):
    """Tempo's search does not return the newest traces first, and a limit cuts an arbitrary
    subset. Walk back from now in slices that double, stop at the first slice with a hit, then
    narrow to the newest start found until nothing newer comes back."""
    now = int(time.time())
    end, size, found = now, 60, []
    while now - end < lookback:
        start = max(now - lookback, end - size)
        found = tempo_search(traceql, end - start, limit, end=end)
        if found:
            break
        end, size = start, size * 2
    seen = {t["traceID"]: t for t in found}
    for _ in range(10):
        if not seen:
            break
        newest = max(int(t.get("startTimeUnixNano", 0)) for t in seen.values()) // 1_000_000_000
        more = [t for t in tempo_search(traceql, max(1, now - newest + 1), limit, end=now) if t["traceID"] not in seen]
        if not more:
            break
        seen.update({t["traceID"]: t for t in more})
    return sorted(seen.values(), key=lambda t: int(t.get("startTimeUnixNano", 0)), reverse=True)


def tempo_services():
    try:
        data = http_json("%s/api/v2/search/tag/resource.service.name/values" % tempo_url())
        return sorted(v.get("value") for v in data.get("tagValues", []))
    except ToolError:
        data = http_json("%s/api/search/tag/service.name/values" % tempo_url())
        return sorted(data.get("tagValues", []))


def _span_id(value):
    if not value:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{16}", value):
        return value.lower()
    try:
        return base64.b64decode(value).hex()
    except ValueError:
        return value


def _attr_value(value):
    for key in ("stringValue", "intValue", "boolValue", "doubleValue"):
        if key in value:
            return value[key]
    return None


def flatten_trace(data):
    """A Tempo trace (OTLP JSON) as a flat list of spans, ordered by start time."""
    spans = []
    for batch in data.get("batches") or data.get("resourceSpans") or []:
        resource = {a["key"]: _attr_value(a["value"]) for a in (batch.get("resource") or {}).get("attributes", [])}
        for scope in batch.get("scopeSpans") or batch.get("instrumentationLibrarySpans") or []:
            for span in scope.get("spans", []):
                attributes = {a["key"]: _attr_value(a["value"]) for a in span.get("attributes", [])}
                start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
                spans.append({
                    "service": resource.get("service.name"), "name": span.get("name"),
                    "kind": (span.get("kind") or "").replace("SPAN_KIND_", "").lower(),
                    "span_id": _span_id(span.get("spanId")), "parent_span_id": _span_id(span.get("parentSpanId")),
                    "start_unix_nano": start, "duration_ms": round((end - start) / 1e6, 3),
                    "end_unix_nano": end, "attributes": attributes,
                    "links": [_span_id(l.get("spanId")) for l in span.get("links", []) or []],
                })
    return sorted(spans, key=lambda s: s["start_unix_nano"])


def pair_hops(spans):
    """Cross-service hops: a consumer span whose parent (or link) is a producer span in another
    service, with the gap from the producer's end to the consumer's start."""
    by_id = {s["span_id"]: s for s in spans}
    hops = []
    for consumer in spans:
        if consumer["kind"] != "consumer":
            continue
        parents = [consumer["parent_span_id"]] + consumer["links"]
        producer = next((by_id[p] for p in parents if p in by_id and by_id[p]["kind"] == "producer"), None)
        if producer is None:
            continue
        channel = consumer["attributes"].get("messaging.destination.name") or \
            producer["attributes"].get("messaging.rabbitmq.destination.routing_key")
        hops.append({
            "producer": producer["service"], "consumer": consumer["service"], "channel": channel,
            "producer_span": producer["name"], "consumer_span": consumer["name"],
            "gap_ms": round((consumer["start_unix_nano"] - producer["end_unix_nano"]) / 1e6, 3),
            "gap_from_publish_start_ms": round((consumer["start_unix_nano"] - producer["start_unix_nano"]) / 1e6, 3),
        })
    return hops


def fetch_trace(trace_id):
    return http_json("%s/api/traces/%s" % (tempo_url(), urllib.parse.quote(trace_id)), timeout=30)


# ---------------------------------------------------------------------------------------------
# Shared observations
# ---------------------------------------------------------------------------------------------

def service_config_rows():
    quanta = quanta_map()
    rows = []
    for deploy in sorted(deployments(), key=lambda d: d["metadata"]["name"]):
        name = deploy["metadata"]["name"]
        values = container_env(deploy)
        configured = {var: values[var] for var in CONFIG_VARS if var in values}
        resolved = {var: resolve_host(v) if v is not None else "(from a Secret or ConfigMap)"
                    for var, v in configured.items()}
        row = {"service": name, "quantum": quanta.get(name), "configured": configured, "resolved": resolved,
               "resolved_quantum": {var: quanta.get(host) for var, host in resolved.items()}}
        if not configured:
            row["note"] = "%s sets none of DB_URL, CACHE_URL, BROKER_URL" % name
        rows.append(row)
    return rows


def services_configured_for(host):
    return sorted(r["service"] for r in service_config_rows()
                  if host in (r.get("resolved") or {}).values())


def install_start():
    """When the current install began: the earliest broker start (process_start_time_seconds)."""
    starts = prom('process_start_time_seconds{namespace="%s",broker=~"%s"}'
                  % (namespace(), prom_alternatives(broker_names())))
    values = [prom_value(s) for s in starts if prom_value(s)]
    return min(values) if values else None


INSTALL_GRACE_SECONDS = 60  # an app pod's JVM can start a few seconds before RabbitMQ does


# ---------------------------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------------------------

def tool_get_service_config(_args):
    rows = service_config_rows()
    result = {"namespace": namespace(), "services": rows,
              "lines": ["%s (%s): %s" % (r["service"], r["quantum"],
                                         ", ".join("%s -> %s" % (k, v) for k, v in r["resolved"].items())
                                         or "sets none of DB_URL, CACHE_URL, BROKER_URL") for r in rows],
              "warnings": []}
    if not rows:
        result["warnings"].append("BLIND: no Deployments in namespace %s" % namespace())
    return result


def tool_get_db_connections(_args):
    quanta = quanta_map()
    stores = sorted(k for k in quanta if store_kind(k) in ("database", "cache"))
    selector = ('istio_tcp_connections_opened_total{namespace="%s",reporter="source",destination_service_name=~"%s"}'
                % (namespace(), prom_alternatives(stores)))
    rows = {}
    for sample in prom(selector):
        labels = sample["metric"]
        source = labels.get("source_workload", "unknown")
        destination = labels.get("destination_service_name")
        key = (source, destination)
        row = rows.setdefault(key, {"service": source, "store": destination, "store_kind": store_kind(destination),
                                    "connections_opened": 0.0, "pods": [],
                                    **{k: v for k, v in tag_edge(source, destination, quanta).items()}})
        row["connections_opened"] += prom_value(sample) or 0.0
        row["pods"].append(labels.get("pod"))
    result = {
        "connections": sorted(rows.values(), key=lambda r: (r["store"], r["service"])),
        "note": "istio_tcp_connections_opened_total is cumulative since each sidecar started; a "
                "connection opened by a pod that has since been replaced is not in this view.",
        "warnings": [],
    }
    if not rows:
        result["warnings"].append("BLIND: Prometheus answered but holds no istio_tcp_connections_opened_total "
                                  "series to a database or the cache in namespace %s (no sidecars, or no "
                                  "connection since they started)" % namespace())
    return result


def _queue_snapshot(only=None):
    located, errors = broker_queues()
    quanta = quanta_map()
    names = [only] if only else sorted(located)
    out = []
    for name in names:
        broker = located.get(name)
        if broker is None:
            raise ToolError("queue %s is on none of the brokers %s" % (name, ", ".join(broker_names())))
        row = read_queue(broker, name)
        row.update({"broker": broker, "broker_quantum": quanta.get(broker)})
        out.append(row)
    return out, errors


def _drained(rows):
    return all(r["messages_ready"] == 0 and r["messages_unacknowledged"] == 0 for r in rows)


def tool_get_queue_depth(args):
    queue = args.get("queue") or None
    wait = max(0, min(int(args.get("wait") or 0), 1800))
    started = time.time()
    rows, errors = _queue_snapshot(queue)
    confirmed = False
    while True:
        if _drained(rows):
            time.sleep(2)  # a drain is confirmed by a second read before anything acts on it
            second, errors = _queue_snapshot(queue)
            if _drained(second):
                rows, confirmed = second, True
                break
            rows = second
        if time.time() - started >= wait:
            break
        time.sleep(min(5, max(0.5, wait - (time.time() - started))))
        rows, errors = _queue_snapshot(queue)
    result = {
        "queues": rows,
        "drained": confirmed,
        "drain_confirmed_by_two_reads": confirmed,
        "waited_seconds": round(time.time() - started, 1),
        "note": "depth is read with disable_stats=true&enable_queue_totals=true, the broker's own count; "
                "rates and totals come from its statistics, which lag 4 to 5 seconds.",
        "warnings": ["management API: %s" % e for e in errors],
    }
    if not rows:
        result["warnings"].append("BLIND: the brokers answered but hold no queues")
    return result


def _current_install_pods(services, since_seconds):
    """Pods of the given services and their JVM start, with whether each belongs to the current
    install (started at or after the broker, less a short grace)."""
    start = install_start()
    rng = "%ds" % int(since_seconds + 3600)
    samples = prom('max_over_time(process_start_time_seconds{namespace="%s",%s=~"%s"}[%s])'
                   % (namespace(), service_label(), prom_alternatives(services), rng))
    pods_info = {}
    for sample in samples:
        pod = sample["metric"].get("pod")
        pods_info[pod] = {"service": sample["metric"].get(service_label()), "started": prom_value(sample),
                          "current_install": start is None or (prom_value(sample) or 0) >= start - INSTALL_GRACE_SECONDS}
    return start, pods_info


def tool_get_answer_counts(_args):
    warnings = []
    now = time.time()
    start = install_start()
    if start is None:
        raise ToolError("Prometheus holds no process_start_time_seconds for the brokers %s, so the current "
                        "install cannot be told from an earlier one" % ", ".join(broker_names()))
    since = now - start + INSTALL_GRACE_SECONDS
    counters = ["mtg_answers_accepted_total", "mtg_answers_graded_total", "mtg_answers_recorded_total"]
    services = ["test-taker-service", "auto-grader-service", "answer-recorder-service"]
    _, pods_info = _current_install_pods(services, since)
    running = {p["metadata"]["name"] for p in pods() if p.get("status", {}).get("phase") == "Running"}
    prometheus = {}
    pods_gone, excluded = set(), set()
    for counter in counters:
        total, per_pod = 0.0, {}
        for labels, delta, _born in window_counts('%s{namespace="%s"}' % (counter, namespace()), since, now):
            pod = labels.get("pod")
            info = pods_info.get(pod)
            if info is not None and not info["current_install"]:
                excluded.add(pod)
                continue
            per_pod[pod] = per_pod.get(pod, 0.0) + delta
            total += delta
            if pod not in running:
                pods_gone.add(pod)
        prometheus[counter] = {"sum": total, "per_pod": per_pod}
        if not per_pod:
            warnings.append("BLIND: Prometheus answered but holds no %s series for this install" % counter)
    broker_totals = {}
    for q in _queue_snapshot(None)[0]:
        broker_totals[q["queue"]] = {k: q[k] for k in ("broker", "broker_quantum", "published_total",
                                                       "acknowledged_total", "messages_ready",
                                                       "messages_unacknowledged", "consumers")}
    # the statistics lag the broker by seconds: right after a drain, read them once more
    if any(t["messages_ready"] == 0 and t["messages_unacknowledged"] == 0 and
           t["published_total"] != t["acknowledged_total"] for t in broker_totals.values()):
        time.sleep(6)
        for q in _queue_snapshot(None)[0]:
            broker_totals[q["queue"]].update({k: q[k] for k in ("published_total", "acknowledged_total",
                                                               "messages_ready", "messages_unacknowledged")})
    rows, error = psql("answers-db", [
        "SELECT count(*) FROM graded_answers",
        "SELECT count(*) FROM (SELECT DISTINCT student_id, test_id, question_id FROM graded_answers) d",
    ])
    database = {"rows": None, "distinct_student_test_question": None}
    if error:
        warnings.append("answers-db: psql failed: %s" % error)
    else:
        database = {"rows": int(rows[0][0]), "distinct_student_test_question": int(rows[1][0])}
        if database["rows"] == 0:
            warnings.append("BLIND: answers-db answered but graded_answers holds zero rows")
    return {
        "prometheus_counters": {k: v["sum"] for k, v in prometheus.items()},
        "prometheus_counters_per_pod": {k: v["per_pod"] for k, v in prometheus.items()},
        "broker_totals": broker_totals,
        "answers_db": database,
        "pods_gone": sorted(pods_gone),
        "pods_excluded_previous_install": sorted(excluded),
        "install_started_unix": start,
        "note": "Counters count only pods that started at or after the broker did (the current install), "
                "including pods removed since, whose last scraped value is used. A counter trails when a "
                "replica is removed before its last scrape (see pods_gone); the broker's totals are "
                "complete. mtg_answers_recorded_total counts every write, a retake's replacement included.",
        "warnings": warnings,
    }


SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")


def tool_get_grade_sample(args):
    n = max(1, min(int(args.get("n") or 10), 100))
    warnings = []
    rows, error = psql("answers-db", [
        "SELECT student_id, test_id, question_id, answer, correct, recorded_at FROM graded_answers "
        "ORDER BY random() LIMIT %d" % n,
    ])
    if error:
        raise ToolError("answers-db: psql failed: %s" % error)
    constraint, _ = psql("answers-db", [
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'graded_answers'::regclass "
        "AND contype IN ('u', 'p')"])
    sample = [{"student_id": r[0], "test_id": r[1], "question_id": r[2], "answer": r[3],
               "correct": r[4] in ("t", "true"), "recorded_at": r[5]} for r in rows]
    keys = []
    for row in sample:
        key = "mtg:test:%s:q:%s" % (row["test_id"], row["question_id"])
        row["cache_key"] = key
        keys.append(key if SAFE_ID.match(key) else None)
    commands = "".join("HGET %s answer_key\n" % k for k in keys if k)
    output = exec_in("qa-cache", ["valkey-cli"], stdin=commands, timeout=60).stdout.splitlines() if commands else []
    answers = iter(output)
    for row, key in zip(sample, keys):
        value = next(answers, None) if key else None
        row["answer_key"] = value if value not in (None, "", "(nil)") else None
        if row["answer_key"] is None:
            warnings.append("cache holds no answer_key for %s" % row["cache_key"])
        else:
            row["key_says_correct"] = row["answer"] == row["answer_key"]
    if not sample:
        warnings.append("BLIND: answers-db answered but graded_answers holds zero rows")
    return {
        "sample": sample,
        "unique_constraints": [c[0] for c in (constraint or [])],
        "note": "Each row is the latest write for its student, test and question (the Answer Recorder "
                "upserts). An accepted answer is not retained anywhere once it is consumed, so the latest "
                "accepted answer for a key is observable only while it is still queued; once the broker is "
                "drained, a row that is the latest write and a recorded count equal to accepted is the evidence.",
        "warnings": warnings,
    }


def _tempo_pairs(queue, lookback, max_traces=3):
    """Producer to consumer pairs Tempo saw on one queue, from a few recent traces."""
    traces = tempo_newest('{kind=consumer && span.messaging.destination.name="%s"}' % queue, lookback, limit=10)
    pairs = {}
    for trace in traces[:max_traces]:
        try:
            spans = flatten_trace(fetch_trace(trace["traceID"]))
        except ToolError:
            continue
        for hop in pair_hops(spans):
            if hop["channel"] != queue:
                continue
            key = (hop["producer"], hop["consumer"])
            pairs[key] = pairs.get(key, 0) + 1
    return [{"producer": p, "consumer": c, "traces": n} for (p, c), n in sorted(pairs.items())]


def tool_get_communication_edges(_args):
    warnings = []
    quanta = quanta_map()
    ns = namespace()
    window_text, window_s = latency_window()
    now = time.time()
    lookback = trace_lookback()

    # --- asynchronous: the broker channels -----------------------------------------------------
    queues, errors = [], []
    try:
        queues, errors = _queue_snapshot(None)
    except ToolError as error:
        warnings.append("BLIND: the brokers' management APIs did not answer: %s" % error)
    warnings.extend("management API: %s" % e for e in errors)
    start = None
    try:
        start = install_start()
    except ToolError as error:
        warnings.append("Prometheus: %s" % error)
    since = (now - start + INSTALL_GRACE_SECONDS) if start else window_s
    publishers, consumers, metric_counts = {}, {}, {}
    prom_ok = True
    try:
        for labels, delta, _ in window_counts('spring_rabbit_template_seconds_count{namespace="%s"}' % ns, since, now):
            queue = labels.get("messaging_rabbitmq_destination_routing_key")
            svc = labels.get(service_label())
            if queue and svc:
                publishers.setdefault(queue, {}).setdefault(svc, 0.0)
                publishers[queue][svc] += delta
        for labels, delta, _ in window_counts('spring_rabbit_listener_seconds_count{namespace="%s"}' % ns, since, now):
            queue = labels.get("messaging_destination_name")
            svc = labels.get(service_label())
            if queue and svc:
                consumers.setdefault(queue, {}).setdefault(svc, 0.0)
                consumers[queue][svc] += delta
    except ToolError as error:
        prom_ok = False
        warnings.append("Prometheus: %s" % error)

    tempo_ok = True
    channels = []
    for q in queues:
        name = q["queue"]
        entry = {"queue": name, "broker": q["broker"], "broker_quantum": q["broker_quantum"],
                 "published_total": q["published_total"], "acknowledged_total": q["acknowledged_total"],
                 "live_consumers": q["consumers"], "publishers": [], "consumers": [], "tempo_pairs": []}
        try:
            entry["tempo_pairs"] = _tempo_pairs(name, lookback) if tempo_ok else []
        except ToolError as error:
            tempo_ok = False
            warnings.append("Tempo: %s" % error)
        for svc, count in sorted((publishers.get(name) or {}).items()):
            entry["publishers"].append({"service": svc, "quantum": quanta.get(svc), "messages": count,
                                        "source": "prometheus"})
        for svc, count in sorted((consumers.get(name) or {}).items()):
            entry["consumers"].append({"service": svc, "quantum": quanta.get(svc), "messages": count,
                                       "source": "prometheus"})
        # Spring AMQP's metrics appear only after a pod's first message: fall back to Tempo
        if not entry["publishers"]:
            for pair in entry["tempo_pairs"]:
                if pair["producer"] not in [p["service"] for p in entry["publishers"]]:
                    entry["publishers"].append({"service": pair["producer"], "quantum": quanta.get(pair["producer"]),
                                                "messages": None, "source": "tempo"})
        if not entry["consumers"]:
            for pair in entry["tempo_pairs"]:
                if pair["consumer"] not in [c["service"] for c in entry["consumers"]]:
                    entry["consumers"].append({"service": pair["consumer"], "quantum": quanta.get(pair["consumer"]),
                                               "messages": None, "source": "tempo"})
        for pair in entry["tempo_pairs"]:
            pair.update({"producer_quantum": quanta.get(pair["producer"]), "consumer_quantum": quanta.get(pair["consumer"]),
                         "cross_quantum": tag_edge(pair["producer"], pair["consumer"], quanta)["cross_quantum"]})
        for p in entry["publishers"]:
            p["publishes_to_other_quantums_broker"] = bool(p["quantum"] and entry["broker_quantum"]
                                                           and p["quantum"] != entry["broker_quantum"])
        for c in entry["consumers"]:
            c["reads_other_quantums_broker"] = bool(c["quantum"] and entry["broker_quantum"]
                                                    and c["quantum"] != entry["broker_quantum"])
        if not entry["publishers"] and not entry["consumers"]:
            warnings.append("BLIND: no publisher or consumer of %s is in Prometheus or Tempo (no message since "
                            "the pods started and no trace in the last %ss)" % (name, lookback))
        channels.append(entry)
    async_edges = edges_from_queues(
        [{"name": c["queue"], "broker": c["broker"]} for c in channels],
        {c["queue"]: [p["service"] for p in c["publishers"]] for c in channels},
        {c["queue"]: [x["service"] for x in c["consumers"]] for c in channels}, quanta)
    for edge in async_edges:
        edge["messages_since_install"] = next(c["published_total"] for c in channels if c["queue"] == edge["channel"])

    # --- synchronous: the mesh --------------------------------------------------------------------
    sync_edges = []
    if prom_ok:
        try:
            selector = 'istio_requests_total{namespace="%s"}' % ns
            install_rows = [{"metric": l, "value": d} for l, d, _ in window_counts(selector, since, now)]
            window_rows = [{"metric": l, "value": d} for l, d, _ in window_counts(selector, window_s, now)]
            installed = edges_from_istio(install_rows, ns, quanta)
            recent = {(e["caller"], e["callee"]): e for e in edges_from_istio(window_rows, ns, quanta)}
            for edge in installed:
                r = recent.get((edge["caller"], edge["callee"]))
                sync_edges.append({
                    "caller": edge["caller"], "callee": edge["callee"], "style": "synchronous",
                    "caller_quantum": edge["caller_quantum"], "callee_quantum": edge["callee_quantum"],
                    "cross_quantum": edge["cross_quantum"],
                    "requests_since_install": edge["requests"], "errors_5xx_since_install": edge["errors_5xx"],
                    "requests_in_window": r["requests"] if r else 0.0,
                    "errors_5xx_in_window": r["errors_5xx"] if r else 0.0,
                    "window_by_reporter": r["by_reporter"] if r else {},
                })
            if not sync_edges:
                warnings.append("BLIND: Prometheus answered but holds no istio_requests_total series between "
                                "workloads of namespace %s since the install (no sidecars, or no request)" % ns)
        except ToolError as error:
            warnings.append("BLIND: synchronous view unavailable: %s" % error)

    # --- which broker each service connects to (TCP, through the mesh) ----------------------------
    broker_connections = []
    if prom_ok:
        try:
            for sample in prom('sum by (source_workload, destination_service_name) (istio_tcp_connections_opened_total'
                               '{namespace="%s",reporter="source",destination_service_name=~"%s"})'
                               % (ns, prom_alternatives(broker_names()))):
                svc, broker = sample["metric"].get("source_workload"), sample["metric"].get("destination_service_name")
                tags = tag_edge(svc, broker, quanta)
                broker_connections.append({"service": svc, "broker": broker, "service_quantum": tags["source_quantum"],
                                           "broker_quantum": tags["destination_quantum"],
                                           "cross_quantum": tags["cross_quantum"],
                                           "connections_opened": prom_value(sample)})
        except ToolError as error:
            warnings.append("Prometheus: %s" % error)
    return {
        "asynchronous_channels": channels,
        "asynchronous_edges": async_edges,
        "synchronous_edges": sync_edges,
        "broker_connections": sorted(broker_connections, key=lambda r: (r["broker"], r["service"])),
        "window": {"latency_window": window_text, "since_install_seconds": round(since)},
        "note": "An asynchronous edge runs from the publisher to the consumer of one queue; publishers and "
                "consumers come from Spring AMQP's metrics since the install, else from Tempo's spans. A "
                "synchronous edge counts every istio_requests_total series since the install and in the "
                "window (value now minus value at the window's start, a series born inside the window in "
                "full); a request aborted by fault injection is named by its destination service.",
        "warnings": warnings,
    }


def tool_get_contract_schema(args):
    contract = args.get("contract")
    if not contract or not SAFE_ID.match(contract):
        raise ToolError("name a contract: scheduled-test, student-answer or graded-answer")
    path = os.path.join(app_repo(), "make-the-grade", "contracts", "asyncapi", contract + ".yaml")
    if not os.path.exists(path):
        return {"contract": contract, "path": path, "exists": False,
                "warnings": ["BLIND: no published schema at %s (is APP_REPO the app clone?)" % path]}
    document = parse_yaml(read_text(path))
    messages = ((document.get("components") or {}).get("messages") or {})
    if not messages:
        return {"contract": contract, "path": path, "exists": True, "warnings": ["no message in the schema"]}
    message = resolve_ref(document, next(iter(messages.values())))
    info = document.get("info") or {}
    return {
        "contract": contract, "path": path, "exists": True,
        "asyncapi": document.get("asyncapi"), "version": info.get("version"),
        "contract_abstraction": info.get("x-contract-abstraction"),
        "compatibility_check": info.get("x-compatibility-check"),
        "payload_schema": message.get("payload"),
        "headers_schema": message.get("headers"),
        "warnings": [],
    }


def tool_peek_messages(args):
    queue = args.get("queue")
    if not queue:
        raise ToolError("name a queue")
    n = max(1, min(int(args.get("n") or 5), 100))
    wait = max(0, min(int(args.get("wait") or 0), 1800))
    located, errors = broker_queues()
    broker = located.get(queue)
    if broker is None:
        raise ToolError("queue %s is on none of the brokers %s" % (queue, ", ".join(broker_names())))
    started = time.time()
    path = "/api/queues/%%2F/%s/get" % urllib.parse.quote(queue, safe="")
    while True:
        messages = mgmt(broker, path, method="POST",
                        body={"count": n, "ackmode": "reject_requeue_true", "encoding": "auto", "truncate": 500000})
        if messages or time.time() - started >= wait:
            break
        time.sleep(min(2, max(0.2, wait - (time.time() - started))))
    schema = tool_get_contract_schema({"contract": queue})
    out = []
    for message in messages or []:
        version = extract_contract_version(message)
        entry = {
            "routing_key": message.get("routing_key"), "exchange": message.get("exchange"),
            "redelivered": message.get("redelivered"),
            "headers": (message.get("properties") or {}).get("headers") or {},
            "contract_version_header": version["header"], "contract_version_header_present": version["header_present"],
            "contract_version_field": version["field"], "contract_version_field_present": version["field_present"],
            "payload": version["body"],
        }
        if version["parse_error"]:
            entry["payload_error"] = version["parse_error"]
        if schema.get("exists") and schema.get("payload_schema"):
            entry["payload_schema_errors"] = validate_schema(version["body"], schema["payload_schema"])
            entry["headers_schema_errors"] = validate_schema(entry["headers"], schema.get("headers_schema") or {})
            entry["validates"] = not entry["payload_schema_errors"] and not entry["headers_schema_errors"]
        out.append(entry)
    warnings = ["management API: %s" % e for e in errors] + list(schema.get("warnings", []))
    if not out:
        warnings.append("BLIND: %s on %s holds no message to peek, so its contract cannot be verified from a "
                        "message" % (queue, broker))
    return {"queue": queue, "broker": broker, "broker_quantum": quanta_map().get(broker),
            "ackmode": "reject_requeue_true (nothing consumed)", "messages": out,
            "schema_path": schema.get("path"), "waited_seconds": round(time.time() - started, 1),
            "warnings": warnings}


def _histogram_view(series_rows, scale=1.0):
    """[(labels, count)] of _bucket series -> cumulative buckets in seconds."""
    by_le = {}
    for labels, count in series_rows:
        le = labels.get("le")
        if le is None:
            continue
        key = _le(le) * scale if _le(le) != float("inf") else float("inf")
        by_le[key] = by_le.get(key, 0.0) + count
    return cumulative_buckets({("+Inf" if k == float("inf") else repr(k)): v for k, v in by_le.items()})


def _quantiles(buckets):
    return {name: (round(v * 1000, 3) if v is not None else None)
            for name, v in (("p50_ms", quantile_from_buckets(0.5, buckets)),
                            ("p95_ms", quantile_from_buckets(0.95, buckets)),
                            ("p99_ms", quantile_from_buckets(0.99, buckets)))}


def _shares(buckets):
    return {"over_%dms" % b: (round(share_over(b / 1000.0, buckets), 4) if share_over(b / 1000.0, buckets) is not None
                              else None) for b in (100, 250, 500)}


def tool_get_service_latency(args):
    service = args.get("service")
    if not service or not SAFE_ID.match(service):
        raise ToolError("name a service, for example test-taker-service")
    uri = args.get("uri")
    if uri is not None and not re.fullmatch(r"[A-Za-z0-9_/{}.\-]+", uri):
        raise ToolError("uri %r is not a route" % uri)
    window_text, window_s = latency_window()
    now = time.time()
    ns, metric, label = namespace(), metric_name(), service_label()
    match = '%s="%s",namespace="%s"' % (label, service, ns) + (',uri="%s"' % uri if uri else "")
    notes, warnings = [], []

    rows = window_counts("%s_bucket{%s}" % (metric, match), window_s, now)
    count_rows = window_counts("%s_count{%s}" % (metric, match), window_s, now)
    born_counts = sum(d for _, d, born in count_rows if born and d > 0)
    in_window = sum(d for _, d, _ in count_rows)
    buckets = _histogram_view([(l, d) for l, d, _ in rows])
    basis = "window"
    if born_counts > 0:
        notes.append("%d of the %d requests in the window are in series created inside it (a route's first "
                     "request, or a new status or fault label); they are counted in full, value now minus "
                     "value at the window's start, where rate() or increase() would read them as zero."
                     % (born_counts, in_window))
    if in_window <= 0:
        cumulative = prom("%s_bucket{%s}" % (metric, match), now)
        buckets = _histogram_view([(s["metric"], prom_value(s) or 0.0) for s in cumulative])
        basis = "since_start"
        if not cumulative:
            warnings.append("BLIND: Prometheus answered but holds no %s series for %s%s" %
                            (metric, service, " uri " + uri if uri else ""))
        else:
            notes.append("No request reached %s in the last %s, so the quantiles are computed over the "
                         "cumulative buckets since the pods started, labeled since_start." % (service, window_text))
    total = buckets[-1][1] if buckets else 0.0
    service_view = dict(_quantiles(buckets), basis=basis, requests=total,
                        request_rate_per_s=round(in_window / window_s, 4),
                        share=_shares(buckets))
    max_samples = prom("max(%s_max{%s})" % (metric, match), now)
    service_view["max_ms"] = (round(prom_value(max_samples[0]) * 1000, 3)
                              if max_samples and prom_value(max_samples[0]) is not None else None)

    mesh = {}
    for reporter, view_name in (("source", "calling_sidecar"), ("destination", "service_sidecar")):
        # source_workload "unknown" is the kubelet's health probes and port-forwards, not callers
        selector = ('istio_request_duration_milliseconds_bucket{namespace="%s",reporter="%s",'
                    'destination_service_name="%s",source_workload!="unknown"}' % (ns, reporter, service))
        mesh_rows = window_counts(selector, window_s, now)
        mesh_buckets = _histogram_view([(l, d) for l, d, _ in mesh_rows], scale=0.001)
        requests = mesh_buckets[-1][1] if mesh_buckets else 0.0
        mesh[view_name] = {"reporter": reporter, "requests": requests,
                           "request_rate_per_s": round(requests / window_s, 4),
                           "share": _shares(mesh_buckets) if requests > 0 else None,
                           "callers": sorted({l.get("source_workload", "unknown") for l, d, _ in mesh_rows if d > 0})}
        if requests <= 0:
            warnings.append("BLIND: the %s view (reporter=%s) holds no request to %s in the last %s"
                            % (view_name, reporter, service, window_text))
    notes.append("The mesh views leave out requests with no calling workload (health probes, port-forwards).")
    if uri:
        notes.append("Istio has no route label: the two mesh views count every request to %s, not only %s."
                     % (service, uri))
    views = {"service_histogram": service_view["share"]["over_250ms"] if basis == "window" else None}
    views.update({k: (v["share"] or {}).get("over_250ms") for k, v in mesh.items()})
    seen = sorted(k for k, v in views.items() if v)
    unseen = sorted(k for k, v in views.items() if v is not None and not v)
    if seen and unseen:
        notes.append("The views disagree: %s see requests over 250 ms, %s do not. Views that agree: %s; %s."
                     % (", ".join(seen), ", ".join(unseen), " and ".join(seen), " and ".join(unseen)))
    return {
        "service": service, "uri": uri, "window": window_text, "window_seconds": window_s,
        "service_histogram": service_view, "mesh": mesh,
        "share_over_250ms_by_view": views,
        "notes": notes, "warnings": warnings,
    }


def tool_get_db_connection_usage(_args):
    warnings = []
    services = services_configured_for("answers-db")
    window_text, window_s = latency_window()
    pools = {}
    if services:
        sel = '{namespace="%s",%s=~"%s"}' % (namespace(), service_label(), prom_alternatives(services))
        for metric, key in (("hikaricp_connections_active", "active"), ("hikaricp_connections_idle", "idle"),
                            ("hikaricp_connections_pending", "pending"), ("hikaricp_connections_max", "max"),
                            ("hikaricp_connections_timeout_total", "timeouts_total")):
            for sample in prom("sum by (%s, pod) (%s%s)" % (service_label(), metric, sel)):
                svc, pod = sample["metric"].get(service_label()), sample["metric"].get("pod")
                pool = pools.setdefault(svc, {"service": svc, "pods": {}})
                pool["pods"].setdefault(pod, {})[key] = prom_value(sample)
        for sample in prom("max by (%s) (max_over_time(hikaricp_connections_pending%s[%ds]))"
                           % (service_label(), sel, window_s)):
            svc = sample["metric"].get(service_label())
            pools.setdefault(svc, {"service": svc, "pods": {}})["pending_max_in_window"] = prom_value(sample)
    for svc in services:
        if svc not in pools or not pools[svc]["pods"]:
            warnings.append("BLIND: %s is configured for answers-db but its pool is not in Prometheus yet" % svc)
    for pool in pools.values():
        for key in ("active", "idle", "pending", "max", "timeouts_total"):
            pool[key] = sum((p.get(key) or 0.0) for p in pool["pods"].values())
        pool["held"] = pool["active"] + pool["idle"]
    rows, error = psql("answers-db", ["SELECT count(*) FROM pg_stat_activity WHERE datname = 'answers'",
                                      "SHOW max_connections"], timeout=30)
    database = {}
    if error:
        database = {"psql_error": error}
        if "too many clients" in error:
            database["refused"] = True
    else:
        in_use = int(rows[0][0])
        database = {"pg_stat_activity_answers": in_use, "including_this_probe": 1,
                    "connections_in_use": in_use - 1, "max_connections": int(rows[1][0])}
    return {
        "services_configured_for_answers_db": services,
        "pools": [pools[s] for s in sorted(pools)],
        "pool_max_sum": sum(p["max"] for p in pools.values()),
        "pool_held_sum": sum(p["held"] for p in pools.values()),
        "pending_sum": sum(p["pending"] for p in pools.values()),
        "answers_db": database,
        "window": window_text,
        "note": "pool max is each HikariCP pool's configured maximum; held is active plus idle. The database "
                "refuses a connection beyond max_connections, so connections in use cannot exceed it; a "
                "refused probe is reported as psql_error.",
        "warnings": warnings,
    }


def tool_get_replicas(args):
    name = args.get("deployment") or AUTO_GRADER
    if not SAFE_ID.match(name):
        raise ToolError("not a deployment name: %r" % name)
    deploy = kubectl_json(["get", "deployment", name])
    status = deploy.get("status", {})
    return {"deployment": name, "desired": deploy["spec"].get("replicas", 0),
            "current": status.get("replicas", 0), "ready": status.get("readyReplicas", 0),
            "updated": status.get("updatedReplicas", 0), "available": status.get("availableReplicas", 0),
            "warnings": []}


def auto_grader_bounds():
    constants = adl_constants(ADL_CAPABILITIES)
    try:
        return int(const_number(constants["MIN_AUTO_GRADERS"])), int(const_number(constants["MAX_AUTO_GRADERS"]))
    except KeyError as missing:
        raise ToolError("%s does not define %s" % (ADL_CAPABILITIES, missing))


def tool_scale_auto_grader(args):
    try:
        replicas = int(args.get("replicas"))
    except (TypeError, ValueError):
        raise ToolError("replicas must be a whole number")
    low, high = auto_grader_bounds()
    if replicas > high:
        raise ToolError("refused: %d replicas is above MAX_AUTO_GRADERS (%d) in adl/infrastructure/mtg-capabilities.adl"
                        % (replicas, high))
    if replicas < low:
        raise ToolError("refused: %d replicas is below MIN_AUTO_GRADERS (%d) in adl/infrastructure/mtg-capabilities.adl"
                        % (replicas, low))
    if not actions_allowed():
        raise ToolError("refused: scale_auto_grader changes the system and runs only with ALLOW_ACTIONS=1 in the "
                        "server's environment")
    before = tool_get_replicas({"deployment": AUTO_GRADER})
    kubectl(["scale", "deployment/" + AUTO_GRADER, "--replicas=%d" % replicas])
    return {"deployment": AUTO_GRADER, "from": before["desired"], "to": replicas,
            "changed": before["desired"] != replicas,
            "bounds": {"MIN_AUTO_GRADERS": low, "MAX_AUTO_GRADERS": high},
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "warnings": []}


def tool_find_traces(args):
    service = args.get("service")
    if not service or not SAFE_ID.match(service):
        raise ToolError("name a service, for example test-taker-service")
    span_name = args.get("span_name")
    if span_name is not None and '"' in span_name:
        raise ToolError("span_name may not contain a double quote")
    query = '{resource.service.name="%s"%s}' % (service, ' && name="%s"' % span_name if span_name else "")
    lookback = trace_lookback()
    traces = tempo_newest(query, lookback, limit=50)
    known = tempo_services()
    out = [{"trace_id": t.get("traceID"), "root_service": t.get("rootServiceName"),
            "root_span": t.get("rootTraceName"), "duration_ms": t.get("durationMs"),
            "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t.get("startTimeUnixNano", 0)) / 1e9)),
            "start_unix_nano": int(t.get("startTimeUnixNano", 0))} for t in traces[:20]]
    warnings = []
    if not known:
        warnings.append("BLIND: Tempo answered but knows no service names")
    elif not out:
        warnings.append("BLIND: Tempo holds no trace for %s%s in the last %ss"
                        % (service, " span " + span_name if span_name else "", lookback))
    return {"service": service, "span_name": span_name, "traces": out, "sorted": "newest first by start time",
            "known_services": known, "warnings": warnings}


def tool_get_trace_spans(args):
    trace_id = args.get("trace_id")
    if not trace_id or not re.fullmatch(r"[0-9a-fA-F]{1,32}", trace_id):
        raise ToolError("trace_id must be hexadecimal")
    spans = flatten_trace(fetch_trace(trace_id))
    for span in spans:
        span.pop("end_unix_nano", None)
    return {"trace_id": trace_id, "services": sorted({s["service"] for s in spans if s["service"]}),
            "spans": spans, "hops": pair_hops(flatten_trace(fetch_trace(trace_id))),
            "warnings": [] if spans else ["BLIND: Tempo returned the trace with no spans"]}


def _string(description):
    return {"type": "string", "description": description}


def _integer(description):
    return {"type": "integer", "description": description}


TOOLS = {
    "get_service_config": (tool_get_service_config, "For every Deployment in the namespace: the DB_URL, CACHE_URL and "
                           "BROKER_URL it sets, each resolved to a bare host and tagged with the quantum of the "
                           "service and of the host. A service that sets none says so.", {}, []),
    "get_db_connections": (tool_get_db_connections, "Service-to-database and service-to-cache TCP connections actually "
                           "observed by Istio (istio_tcp_connections_opened_total, cumulative since the sidecars "
                           "started).", {}, []),
    "get_queue_depth": (tool_get_queue_depth, "For each queue on each broker (or the named one): messages ready, "
                        "unacknowledged, consumers, publish and deliver rates and totals, the broker and its quantum. "
                        "A drain is confirmed by two reads. Optional wait (seconds) waits for a drain.",
                        {"queue": _string("one queue, for example student-answer"),
                         "wait": _integer("seconds to wait for the queues to drain (0 to 1800)")}, []),
    "get_answer_counts": (tool_get_answer_counts, "mtg_answers_accepted_total, mtg_answers_graded_total and "
                          "mtg_answers_recorded_total summed over this install's pods, the broker's published and "
                          "acknowledged totals per queue, and the rows and distinct (student, test, question) keys "
                          "in graded_answers.", {}, []),
    "get_grade_sample": (tool_get_grade_sample, "n random rows from graded_answers (student, test, question, answer, "
                         "correct) and, for each, the answer_key in the cache hash mtg:test:<test_id>:q:<question_id>.",
                         {"n": _integer("rows to sample (default 10, at most 100)")}, []),
    "get_communication_edges": (tool_get_communication_edges, "The inter-service hops observed at runtime: each broker "
                                "channel with its publishers, consumers and the producer to consumer pairs Tempo saw, "
                                "each synchronous service-to-service HTTP flow from Istio, and which broker each "
                                "service connects to, every edge tagged with the quantum of each end.", {}, []),
    "peek_messages": (tool_peek_messages, "Up to n messages from a queue with ackmode reject_requeue_true (nothing is "
                      "consumed): headers, the contract_version header and field or their absence, and the result "
                      "of validating each against its published schema. Optional wait (seconds) waits for a message.",
                      {"queue": _string("scheduled-test, student-answer or graded-answer"),
                       "n": _integer("messages to peek (default 5)"),
                       "wait": _integer("seconds to wait for a message (0 to 1800)")}, ["queue"]),
    "get_contract_schema": (tool_get_contract_schema, "The published AsyncAPI schema of a contract from the app "
                            "repository ($APP_REPO/make-the-grade/contracts/asyncapi/<contract>.yaml): the message "
                            "payload's JSON Schema and its headers schema.",
                            {"contract": _string("scheduled-test, student-answer or graded-answer")}, ["contract"]),
    "get_service_latency": (tool_get_service_latency, "p50, p95, p99 and max from the service's own request histogram "
                            "over LATENCY_WINDOW (optionally for one uri), with the request rate, plus both Istio "
                            "views (calling sidecar, service sidecar) with their shares of requests over 100, 250 "
                            "and 500 ms.", {"service": _string("for example test-taker-service"),
                                            "uri": _string("a route, for example /answer")}, ["service"]),
    "get_db_connection_usage": (tool_get_db_connection_usage, "For answers-db: each pool's HikariCP active, idle, "
                                "pending and max from Prometheus, and the connections in pg_stat_activity with "
                                "max_connections from psql in the pod.", {}, []),
    "get_replicas": (tool_get_replicas, "Desired, current and ready replicas of a Deployment.",
                     {"deployment": _string("default auto-grader-service")}, []),
    "scale_auto_grader": (tool_scale_auto_grader, "THE ONE ACTION. Scales auto-grader-service. Refuses without "
                          "ALLOW_ACTIONS=1 and refuses any count outside MIN_AUTO_GRADERS..MAX_AUTO_GRADERS from "
                          "adl/infrastructure/mtg-capabilities.adl. Returns what it changed from and to.",
                          {"replicas": _integer("the replica count")}, ["replicas"]),
    "find_traces": (tool_find_traces, "Recent traces from Tempo for a service (and span name), newest first by start "
                    "time: id, root service and span, duration; plus the service names Tempo knows.",
                    {"service": _string("for example test-taker-service"),
                     "span_name": _string("for example http post /answer")}, ["service"]),
    "get_trace_spans": (tool_get_trace_spans, "Every span of one trace, ordered by start, with cross-service hops "
                        "paired producer to consumer and the gap between them.",
                        {"trace_id": _string("hexadecimal trace id")}, ["trace_id"]),
}


def call_tool(name, args):
    if name not in TOOLS:
        raise ToolError("no tool named %s" % name)
    result = TOOLS[name][0](args or {})
    result.setdefault("warnings", [])
    return result


def tool_list():
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": props, "required": required}}
            for name, (_fn, description, props, required) in TOOLS.items()]


# ---------------------------------------------------------------------------------------------
# MCP over stdio
# ---------------------------------------------------------------------------------------------

def _reply(message_id, result=None, error=None):
    payload = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def handle(message):
    method, message_id = message.get("method"), message.get("id")
    if message_id is None:
        return  # a notification
    if method == "initialize":
        requested = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
        _reply(message_id, {"protocolVersion": requested, "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                            "instructions": "Read-only observations of Make the Grade. Every result is raw fact "
                                            "with a warnings list; a warning beginning BLIND: means the source "
                                            "answered with nothing to observe, which must fail, not pass."})
    elif method == "ping":
        _reply(message_id, {})
    elif method == "tools/list":
        _reply(message_id, {"tools": tool_list()})
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            result = call_tool(params.get("name"), params.get("arguments") or {})
            _reply(message_id, {"content": [{"type": "text", "text": json.dumps(result, indent=1, default=str)}],
                                "isError": False})
        except ToolError as error:
            _reply(message_id, {"content": [{"type": "text", "text": "ERROR: %s" % error}], "isError": True})
        except Exception as error:  # report, never crash the session
            _reply(message_id, {"content": [{"type": "text", "text": "ERROR: %s: %s" % (type(error).__name__, error)}],
                                "isError": True})
    elif method in ("resources/list", "prompts/list"):
        _reply(message_id, {method.split("/")[0]: []})
    else:
        _reply(message_id, error={"code": -32601, "message": "method not found: %s" % method})


def serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            _reply(None, error={"code": -32700, "message": "parse error"})
            continue
        handle(message)
    close_forwards()  # stdin closed: Claude Code ended the session


# ---------------------------------------------------------------------------------------------
# CLI mode
# ---------------------------------------------------------------------------------------------

def parse_cli_args(items):
    if len(items) == 1 and items[0].strip().startswith("{"):
        return json.loads(items[0])
    args = {}
    for item in items:
        if "=" not in item:
            raise SystemExit("arguments are key=value or one JSON object, not %r" % item)
        key, value = item.split("=", 1)
        args[key] = int(value) if re.fullmatch(r"-?[0-9]+", value) else value
    return args


def probe(layer):
    """One line per layer for scripts/check-prerequisites.sh; exit 0 when it answers."""
    try:
        if layer == "prometheus":
            series = prom('up{job=~"mtg/.*"}')
            if not series:
                print("not responding: Prometheus at %s answered but holds no up{job=~\"mtg/.*\"} series" % prom_url())
                return 1
            print("ok: Prometheus at %s, %d up{job=~\"mtg/.*\"} series" % (prom_url(), len(series)))
        elif layer == "tempo":
            services = tempo_services()
            if "test-taker-service" not in services:
                print("not responding: Tempo at %s answered but does not know test-taker-service" % tempo_url())
                return 1
            print("ok: Tempo at %s knows %d services, test-taker-service among them" % (tempo_url(), len(services)))
        elif layer == "brokers":
            located, errors = broker_queues()
            if errors:
                print("not responding: %s" % "; ".join(errors))
                return 1
            print("ok: management API of %s, %d queues" % (", ".join(broker_names()), len(located)))
        else:
            print("unknown layer %s (prometheus, tempo, brokers)" % layer)
            return 2
    except ToolError as error:
        print("not responding: %s" % error)
        return 1
    finally:
        close_forwards()
    return 0


def main(argv):
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    if len(argv) >= 2 and argv[1] == "call":
        if len(argv) < 3:
            print("usage: mtg_mcp_server.py call <tool> [key=value ...]\ntools: %s" % ", ".join(TOOLS))
            return 2
        try:
            result = call_tool(argv[2], parse_cli_args(argv[3:]))
            print(json.dumps(result, indent=2, default=str))
            return 0
        except ToolError as error:
            print("ERROR: %s" % error, file=sys.stderr)
            return 1
        finally:
            close_forwards()
    if len(argv) >= 2 and argv[1] == "probe":
        return probe(argv[2] if len(argv) > 2 else "")
    if len(argv) >= 2 and argv[1] in ("tools", "list"):
        for tool in tool_list():
            print("%-26s %s" % (tool["name"], tool["description"]))
        return 0
    if len(argv) >= 2:
        print(__doc__)
        return 2
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
