#!/usr/bin/env python3
"""Fitness functions 1 (Data ownership) and 2 (Cache ownership), from the deployed configuration.

ADL manifest: adl/data/mtg-data-ownership.adl
ASSERTs checked:
  ASSERT(Test Database is only accessed by Test Administration and Admin Sign-in)
  ASSERT(Student Answers Database is only accessed by Answer Recorder and Reporting)
  ASSERT(Question and answer key entries in the Question Answer Cache are only written by Test Publisher)
  ASSERT(Student position entries in the Question Answer Cache are only written by Test Taker)
  ASSERT(Question Answer Cache is only read by Test Taker and Auto Grader)
  ASSERT(Student Sign-in accesses no database)

Reads every Deployment's DB_URL and CACHE_URL (kubectl get, through the MCP server's own
functions) and compares each resolved host with the services the ASSERTs allow. A service
configured for a store is a service that may reach it, so a configuration the ASSERTs do not
allow is a violation. The cache is reachable by the union of its writers and readers. No
cluster layer beyond Kubernetes.

Exit 0 and PASS when every Deployment honors the ASSERTs, 1 and FAIL otherwise.
"""

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "mcp-tools"))
import mtg_mcp_server as m  # noqa: E402


def ownership_rules(text):
    """{store id: (allowed service ids, [ASSERT text])} and [services that access no database]."""
    names = {}
    for match in re.finditer(r"DEFINE (?:SERVICE|DATABASE|CACHE)\s+(.+?)\s+AS\s+(\S+)", text):
        names[match.group(1).strip()] = match.group(2)
    flat = re.sub(r"\s+", " ", text)
    rules, no_db = {}, []
    for match in re.finditer(r"ASSERT\(([^)]*)\)", flat):
        sentence = match.group(1).strip()
        only = re.search(r"(.+?) (?:is|are) only (?:accessed|read|written) by (.+)$", sentence)
        if only:
            subject, allowed = only.group(1), only.group(2)
            store = next((ident for name, ident in names.items() if name in subject and
                          ident.endswith(("-db", "-cache"))), None)
            if store is None:
                continue
            services = [names[p.strip()] for p in re.split(r",| and ", allowed) if p.strip() in names]
            entry = rules.setdefault(store, (set(), []))
            entry[0].update(services)
            entry[1].append("ASSERT(%s)" % sentence)
            continue
        none = re.search(r"^(.+?) accesses no database$", sentence)
        if none and none.group(1).strip() in names:
            no_db.append((names[none.group(1).strip()], "ASSERT(%s)" % sentence))
    return rules, no_db


def main():
    rules, no_db = ownership_rules(m.read_text(m.ADL_OWNERSHIP))
    try:
        rows = m.service_config_rows()
    except m.ToolError as error:
        print("cannot read the deployed configuration: %s" % error)
        print("FAIL")
        return 1
    if not rows:
        print("BLIND: no Deployments in namespace %s" % m.namespace())
        print("FAIL")
        return 1
    failed = False
    print("adl/data/mtg-data-ownership.adl against the Deployments in namespace %s" % m.namespace())
    for row in rows:
        for var in ("DB_URL", "CACHE_URL"):
            host = row["resolved"].get(var)
            if host is None:
                continue
            if host not in rules:
                print("ok    %s %s -> %s (no ownership ASSERT names %s)" % (row["service"], var, host, host))
                continue
            allowed, asserts = rules[host]
            if row["service"] in allowed:
                print("ok    %s %s -> %s" % (row["service"], var, host))
            else:
                failed = True
                print("FAIL  %s %s -> %s, which only %s may access: %s" % (
                    row["service"], var, host, ", ".join(sorted(allowed)), " ".join(asserts)))
    for service, assert_text in no_db:
        row = next((r for r in rows if r["service"] == service), None)
        if row and "DB_URL" in row["resolved"]:
            failed = True
            print("FAIL  %s sets DB_URL -> %s: %s" % (service, row["resolved"]["DB_URL"], assert_text))
        else:
            print("ok    %s sets no DB_URL" % service)
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
