#!/usr/bin/env python3
"""Offline unit tests for the pure functions of mtg_mcp_server.py. No cluster, no network.

    python3 mcp-tools/test_parsers.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mtg_mcp_server as m  # noqa: E402


class ResolveHost(unittest.TestCase):
    def test_plain_urls(self):
        self.assertEqual(m.resolve_host("postgresql://test-db:5432/test"), "test-db")
        self.assertEqual(m.resolve_host("postgresql://answers-db:5432/answers"), "answers-db")
        self.assertEqual(m.resolve_host("redis://qa-cache:6379"), "qa-cache")
        self.assertEqual(m.resolve_host("amqp://testing-broker:5672"), "testing-broker")

    def test_jdbc_prefix(self):
        self.assertEqual(m.resolve_host("jdbc:postgresql://test-db:5432/test"), "test-db")
        self.assertEqual(m.resolve_host("jdbc:postgresql://answers-db/answers?sslmode=disable"), "answers-db")

    def test_credentials(self):
        self.assertEqual(m.resolve_host("postgresql://test:secret@test-db:5432/test"), "test-db")
        self.assertEqual(m.resolve_host("jdbc:postgresql://answers:p@ss@answers-db:5432/answers"), "answers-db")
        self.assertEqual(m.resolve_host("redis://:secret@qa-cache:6379/0"), "qa-cache")
        self.assertEqual(m.resolve_host("amqp://mtg:pw@admin-broker:5672/"), "admin-broker")

    def test_qualified_name_and_none(self):
        self.assertEqual(m.resolve_host("postgresql://test-db.mtg.svc.cluster.local:5432/test"), "test-db")
        self.assertIsNone(m.resolve_host(None))


class QuantumTagging(unittest.TestCase):
    def setUp(self):
        self.quanta = m.quanta_map()

    def test_adl_membership(self):
        self.assertEqual(self.quanta["answer-recorder-service"], "administration")
        self.assertEqual(self.quanta["test-publisher-service"], "testing")
        self.assertEqual(self.quanta["admin-broker"], "administration")
        self.assertEqual(self.quanta["testing-broker"], "testing")
        self.assertEqual(self.quanta["qa-cache"], "testing")
        self.assertEqual(self.quanta["admin-gateway"], "administration")
        self.assertEqual(self.quanta, m.PINNED_QUANTA)

    def test_tags(self):
        self.assertTrue(m.tag_edge("auto-grader-service", "answer-recorder-service", self.quanta)["cross_quantum"])
        self.assertFalse(m.tag_edge("admin-gateway", "reporting-service", self.quanta)["cross_quantum"])
        self.assertFalse(m.tag_edge("test-taker-service", "auto-grader-service", self.quanta)["cross_quantum"])
        unknown = m.tag_edge("someone", "reporting-service", self.quanta)
        self.assertIsNone(unknown["source_quantum"])
        self.assertFalse(unknown["cross_quantum"])


def istio(source, dest_workload, dest_service, code, value, reporter="source", flags="-"):
    return {"metric": {"source_workload": source, "source_workload_namespace": "mtg",
                       "destination_workload": dest_workload, "destination_service_name": dest_service,
                       "destination_service_namespace": "mtg", "response_code": code,
                       "response_flags": flags, "reporter": reporter}, "value": value}


class IstioEdges(unittest.TestCase):
    def test_reduce(self):
        rows = [
            istio("admin-gateway", "reporting-service", "reporting-service", "200", 4),
            istio("admin-gateway", "reporting-service", "reporting-service", "200", 4, reporter="destination"),
            # an injected abort: the workload is unknown, the destination service is not
            istio("admin-gateway", "unknown", "reporting-service", "503", 1, flags="FI"),
            istio("testing-gateway", "test-taker-service", "test-taker-service", "200", 600, reporter="destination"),
            istio("unknown", "test-taker-service", "test-taker-service", "200", 9, reporter="destination"),
            {"metric": dict(istio("test-taker-service", "tempo", "tempo", "200", 5)["metric"],
                            destination_service_namespace="observability"), "value": 5},
        ]
        edges = m.edges_from_istio(rows, "mtg")
        self.assertEqual([(e["caller"], e["callee"]) for e in edges],
                         [("admin-gateway", "reporting-service"), ("testing-gateway", "test-taker-service")])
        report = edges[0]
        self.assertEqual(report["requests"], 5)
        self.assertEqual(report["errors_5xx"], 1)
        self.assertEqual(report["by_reporter"]["source"]["response_flags"], {"FI": 1.0})
        self.assertFalse(report["cross_quantum"])
        self.assertEqual(report["caller_quantum"], "administration")
        self.assertEqual(edges[1]["requests"], 600)


class QueueEdges(unittest.TestCase):
    def test_reduce(self):
        queues = [{"name": "student-answer", "broker": "testing-broker"},
                  {"name": "scheduled-test", "broker": "admin-broker"},
                  {"name": "graded-answer", "broker": "testing-broker"}]
        publishers = {"scheduled-test": ["test-admin-service"], "student-answer": ["test-taker-service"],
                      "graded-answer": ["auto-grader-service", "auto-grader-service"]}
        consumers = {"scheduled-test": ["test-publisher-service"], "student-answer": ["auto-grader-service"],
                     "graded-answer": ["answer-recorder-service"]}
        edges = m.edges_from_queues(queues, publishers, consumers)
        self.assertEqual([(e["channel"], e["producer"], e["consumer"], e["cross_quantum"]) for e in edges], [
            ("graded-answer", "auto-grader-service", "answer-recorder-service", True),
            ("scheduled-test", "test-admin-service", "test-publisher-service", True),
            ("student-answer", "test-taker-service", "auto-grader-service", False),
        ])
        self.assertEqual(edges[0]["broker_quantum"], "testing")
        self.assertEqual(edges[0]["consumer_quantum"], "administration")
        self.assertEqual(edges[1]["broker_quantum"], "administration")

    def test_queue_without_consumer_has_no_edge(self):
        edges = m.edges_from_queues([{"name": "graded-answer", "broker": "testing-broker"}],
                                    {"graded-answer": ["auto-grader-service"]}, {})
        self.assertEqual(edges, [])


class ContractVersion(unittest.TestCase):
    def test_header_and_field(self):
        message = {"properties": {"headers": {"contract_version": 1}}, "payload_encoding": "string",
                   "payload": '{"contract_version": 1, "student_id": "s-001"}'}
        v = m.extract_contract_version(message)
        self.assertEqual((v["header_present"], v["header"], v["field_present"], v["field"]), (True, 1, True, 1))

    def test_absent(self):
        v = m.extract_contract_version({"properties": {}, "payload": '{"student_id": "s-001"}',
                                        "payload_encoding": "string"})
        self.assertEqual((v["header_present"], v["field_present"]), (False, False))
        self.assertIsNone(v["header"])

    def test_base64_and_garbage(self):
        import base64
        body = base64.b64encode(b'{"contract_version": 2}').decode()
        v = m.extract_contract_version({"properties": {"headers": {"contract_version": 2}},
                                        "payload_encoding": "base64", "payload": body})
        self.assertEqual(v["field"], 2)
        v = m.extract_contract_version({"properties": {}, "payload": "not json", "payload_encoding": "string"})
        self.assertIsNotNone(v["parse_error"])


SCHEMA_YAML = """
asyncapi: 3.0.0
info:
  title: graded-answer
  description: |
    Two lines
    of text.
components:
  messages:
    gradedAnswer:
      headers:
        type: object
        required:
          - contract_version
      payload:
        $ref: '#/components/schemas/Graded'
  schemas:
    Graded:
      type: object
      required: [contract_version, answer, correct]
      properties:
        contract_version:
          type: integer
          const: 1
        answer:
          type: string
        correct:
          type: boolean
        kind:
          enum: [a, b]
        items:
          type: array
          items:
            type: object
            required:
              - id
"""


class SchemaChecker(unittest.TestCase):
    def setUp(self):
        document = m.parse_yaml(SCHEMA_YAML)
        self.document = document
        message = m.resolve_ref(document, document["components"]["messages"]["gradedAnswer"])
        self.schema = message["payload"]

    def test_yaml(self):
        self.assertEqual(self.document["info"]["description"], "Two lines\nof text.\n")
        self.assertEqual(self.schema["required"], ["contract_version", "answer", "correct"])

    def test_valid(self):
        self.assertEqual(m.validate_schema({"contract_version": 1, "answer": "42", "correct": True,
                                            "items": [{"id": 1}]}, self.schema), [])

    def test_invalid(self):
        errors = m.validate_schema({"contract_version": 2, "answer": 42, "kind": "c", "items": [{}]}, self.schema)
        joined = " ".join(errors)
        self.assertIn("required property correct", joined)
        self.assertIn("$.answer: expected string", joined)
        self.assertIn("$.contract_version: 2 is not 1", joined)
        self.assertIn("$.kind", joined)
        self.assertIn("$.items[0]: required property id", joined)

    def test_real_schemas_when_present(self):
        root = os.path.join(m.app_repo(), "make-the-grade", "contracts", "asyncapi")
        if not os.path.isdir(root):
            self.skipTest("app repository not cloned beside this one")
        for name in ("scheduled-test", "student-answer", "graded-answer"):
            document = m.parse_yaml(m.read_text(os.path.join(root, name + ".yaml")))
            message = m.resolve_ref(document, next(iter(document["components"]["messages"].values())))
            self.assertIn("contract_version", message["payload"]["required"])


class Window(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(m.parse_window("5m"), ("5m", 300))
        self.assertEqual(m.parse_window("90s"), ("90s", 90))
        self.assertEqual(m.parse_window("1h"), ("1h", 3600))
        for bad in ("", "5", "5m]", "0m", "1d", "5m) or vector(1", "-1m"):
            with self.assertRaises(m.ToolError):
                m.parse_window(bad)

    def test_delta(self):
        self.assertEqual(m.window_delta(600, None), (600, True))   # born inside the window: in full
        self.assertEqual(m.window_delta(600, 100), (500, False))
        self.assertEqual(m.window_delta(20, 100), (20, False))     # a reset counts from zero

    def test_quantiles(self):
        buckets = m.cumulative_buckets({"0.1": 50, "0.25": 90, "0.5": 100, "+Inf": 100})
        self.assertAlmostEqual(m.quantile_from_buckets(0.5, buckets), 0.1)
        self.assertAlmostEqual(m.quantile_from_buckets(0.95, buckets), 0.375)
        self.assertAlmostEqual(m.share_over(0.25, buckets), 0.10)
        self.assertIsNone(m.quantile_from_buckets(0.95, m.cumulative_buckets({"+Inf": 0})))


class AdlConstants(unittest.TestCase):
    def test_capabilities(self):
        c = m.adl_constants(m.ADL_CAPABILITIES)
        self.assertEqual(m.const_number(c["NEXT_QUESTION_P95"]), 0.2)
        self.assertEqual(m.const_number(c["MESH_SLOW_BOUND"]), 0.25)
        self.assertEqual(m.const_number(c["MESH_SLOW_SHARE"]), 0.05)
        self.assertEqual(m.auto_grader_bounds(), (1, 8))
        self.assertEqual(m.const_number(c["ANSWER_QUEUE_DEPTH_THRESHOLD"]), 100)
        self.assertEqual(m.const_number(c["MAX_ANSWERS_DB_CONNECTIONS"]), 10)

    def test_refuses_above_max_without_actions(self):
        os.environ.pop("ALLOW_ACTIONS", None)
        with self.assertRaises(m.ToolError) as raised:
            m.tool_scale_auto_grader({"replicas": 9})
        self.assertIn("MAX_AUTO_GRADERS", str(raised.exception))
        os.environ["ALLOW_ACTIONS"] = "1"
        try:
            with self.assertRaises(m.ToolError) as raised:
                m.tool_scale_auto_grader({"replicas": 9})
            self.assertIn("MAX_AUTO_GRADERS", str(raised.exception))
            with self.assertRaises(m.ToolError) as raised:
                m.tool_scale_auto_grader({"replicas": 0})
            self.assertIn("MIN_AUTO_GRADERS", str(raised.exception))
        finally:
            os.environ.pop("ALLOW_ACTIONS", None)


def config_row(service, **resolved):
    return {"service": service, "resolved": resolved}


HEALTHY_CONFIG = [
    config_row("admin-signin-service", DB_URL="test-db"),
    config_row("test-admin-service", DB_URL="test-db", BROKER_URL="admin-broker"),
    config_row("reporting-service", DB_URL="answers-db"),
    config_row("answer-recorder-service", DB_URL="answers-db", BROKER_URL="testing-broker"),
    config_row("test-publisher-service", CACHE_URL="qa-cache", BROKER_URL="admin-broker"),
    config_row("test-taker-service", CACHE_URL="qa-cache", BROKER_URL="testing-broker"),
    config_row("auto-grader-service", CACHE_URL="qa-cache", BROKER_URL="testing-broker"),
]


def measure(config):
    edges, channels, quanta, _ = m.structural_model(config)
    # the published schemas are confirmed in the app repository; offline, assume they exist
    for name, ch in channels.items():
        if ch["class"] == "versioned-event":
            ch.update({"class": "versioned-event-published", "abstraction": 1.0})
    return m.ndqms(edges, channels, quanta)


class Ndqms(unittest.TestCase):
    def test_uniform_baseline(self):
        r = measure(HEALTHY_CONFIG)
        by_channel = {e["channel"]: e for e in r["edges"]}
        self.assertEqual(sorted(by_channel), ["graded-answer", "scheduled-test"])
        st = by_channel["scheduled-test"]
        self.assertEqual((st["consumer_quantum"], st["provider_quantum"], st["severity"]),
                         ("testing", "administration", 0.6))
        self.assertEqual(st["modifiers"], ["temporal"])
        ga = by_channel["graded-answer"]
        self.assertEqual((ga["consumer_quantum"], ga["provider_quantum"], ga["severity"]),
                         ("administration", "testing", 0.4))
        a, t = r["quanta"]["administration"], r["quanta"]["testing"]
        self.assertEqual((a["W_out"], a["W_in"], a["QI"], a["QCA"], a["S"]), (0.4, 0.6, 0.4, 1.0, 0.4))
        self.assertEqual((t["W_out"], t["W_in"], t["QI"], t["QCA"], t["S"]), (0.6, 0.4, 0.6, 1.0, 0.6))
        self.assertEqual((a["NDQMS"], t["NDQMS"], r["mean_NDQMS"]), (0.0, 0.0, 0.0))
        self.assertFalse(r["gate_failed"])
        self.assertFalse(r["rule_failed"])

    def test_auto_grader_on_test_db(self):
        config = [c for c in HEALTHY_CONFIG if c["service"] != "auto-grader-service"]
        config.append(config_row("auto-grader-service", DB_URL="test-db", CACHE_URL="qa-cache",
                                 BROKER_URL="testing-broker"))
        r = measure(config)
        db = next(e for e in r["edges"] if e["channel"] == "test-db")
        self.assertEqual((db["kind"], db["consumer_quantum"], db["provider_quantum"], db["severity"]),
                         ("shared-database", "testing", "administration", 1.0))
        a, t = r["quanta"]["administration"], r["quanta"]["testing"]
        self.assertAlmostEqual(a["W_out"], 0.4)
        self.assertAlmostEqual(a["W_in"], 1.6)
        self.assertAlmostEqual(a["QI"], 0.2)
        self.assertAlmostEqual(a["QCA"], 0.375)
        self.assertAlmostEqual(a["S"], -0.425)
        self.assertAlmostEqual(a["DP"], 0.425)
        self.assertAlmostEqual(a["NDQMS"], 0.425)
        self.assertAlmostEqual(t["QI"], 0.8)
        self.assertAlmostEqual(t["S"], 0.8)
        self.assertAlmostEqual(r["mean_NDQMS"], 0.2125)
        self.assertFalse(r["gate_failed"])   # 0.425 is not above 0.5, the mean not above 0.3
        self.assertTrue(r["rule_failed"])    # the Administration Quantum publishes a shared database
        self.assertEqual(r["shared_database_channels"], ["test-db"])

    def test_dead_channel_and_floor(self):
        edges = [{"channel": "c1", "consumer_quantum": "b", "provider_quantum": "a", "kind": "asynchronous",
                  "modifiers": [], "traffic": 10.0},
                 {"channel": "c2", "consumer_quantum": "b", "provider_quantum": "a", "kind": "asynchronous",
                  "modifiers": [], "traffic": 0.0}]
        channels = {"c1": {"provider_quantum": "a", "abstraction": 1.0, "class": "x", "dead": False},
                    "c2": {"provider_quantum": "a", "abstraction": 0.5, "class": "y", "dead": True}}
        r = m.ndqms(edges, channels, ["a", "b"])
        a = r["quanta"]["a"]
        self.assertEqual(a["published_channels"][1]["consumption"], 0.05)  # floored
        self.assertAlmostEqual(a["QCA"], (1.0 * 0.4 + 0.5 * 0.05) / 0.45, places=5)
        self.assertEqual(a["sigma"], 0.5)
        self.assertAlmostEqual(a["S"], a["QCA"] + 0.0 - 1.0, places=5)
        b = r["quanta"]["b"]
        self.assertEqual((b["QI"], b["QCA"]), (1.0, 0.0))  # publishes nothing across the boundary

    def test_severity_cap(self):
        edges = [{"channel": "x", "consumer_quantum": "b", "provider_quantum": "a", "kind": "shared-database",
                  "modifiers": ["temporal", "atomic"], "traffic": 1.0}]
        r = m.ndqms(edges, {"x": {"provider_quantum": "a", "abstraction": 0.0, "class": "shared-database",
                                 "dead": False}}, ["a", "b"])
        self.assertEqual(r["edges"][0]["severity"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
