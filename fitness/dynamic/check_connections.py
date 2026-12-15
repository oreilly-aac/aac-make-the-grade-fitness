#!/usr/bin/env python3
"""Fitness function 9 (Connections), with no agent.

ADL manifest: adl/infrastructure/mtg-capabilities.adl
ASSERTs checked:
  ASSERT(the connection pools that reach the Student Answers Database together hold fewer
         than MAX_ANSWERS_DB_CONNECTIONS connections)
  ASSERT(at least one Student Answers Database connection is free at MAX_CONCURRENT_STUDENTS)
  ASSERT(no request waits for a Student Answers Database connection at MAX_CONCURRENT_STUDENTS)

Reads, through the MCP server's get_db_connection_usage, each HikariCP pool configured for
answers-db (Prometheus) and pg_stat_activity with max_connections (psql in the pod).

Fails when the pools' maxima sum to the limit or more, when the connections in use reach the
limit (or the database refuses the probe's connection), when any pool reports a pending
connection now or in LATENCY_WINDOW, or when a service configured for answers-db has no
pool in Prometheus yet (BLIND: it cannot pass before the new pod is scraped).

Exit 0 and PASS, or 1 and FAIL.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "mcp-tools"))
import mtg_mcp_server as m  # noqa: E402


def main():
    limit = int(m.const_number(m.adl_constants(m.ADL_CAPABILITIES)["MAX_ANSWERS_DB_CONNECTIONS"]))
    try:
        usage = m.tool_get_db_connection_usage({})
    except m.ToolError as error:
        print("cannot observe answers-db: %s" % error)
        print("FAIL")
        return 1
    failed = False
    for pool in [p for p in usage["pools"] if p["pods"]]:
        print("pool  %-26s max %d, active %d, idle %d, pending %d (max in window %s), timeouts %d" % (
            pool["service"], pool["max"], pool["active"], pool["idle"], pool["pending"],
            "%d" % pool["pending_max_in_window"] if pool.get("pending_max_in_window") is not None else "n/a",
            pool["timeouts_total"]))
    for warning in usage["warnings"]:
        print(warning)
        if warning.startswith("BLIND:"):
            failed = True
    if usage["pool_max_sum"] >= limit:
        failed = True
        print("FAIL  the pools reaching answers-db hold up to %d connections, not fewer than "
              "MAX_ANSWERS_DB_CONNECTIONS (%d): ASSERT(the connection pools that reach the Student Answers "
              "Database together hold fewer than MAX_ANSWERS_DB_CONNECTIONS connections)" % (usage["pool_max_sum"], limit))
    else:
        print("ok    the pools hold up to %d connections, fewer than %d" % (usage["pool_max_sum"], limit))
    db = usage["answers_db"]
    if db.get("psql_error"):
        failed = True
        lines = db["psql_error"].splitlines()
        reason = next((l for l in lines if "FATAL" in l or "error" in l.lower()), lines[-1] if lines else "")
        print("FAIL  answers-db refused or failed the probe connection: %s" % reason.strip())
        if db.get("refused"):
            print("      no connection is free: ASSERT(at least one Student Answers Database connection is free "
                  "at MAX_CONCURRENT_STUDENTS)")
    else:
        in_use, maximum = db["connections_in_use"], db["max_connections"]
        if in_use >= min(limit, maximum):
            failed = True
            print("FAIL  %d connections in use of %d: ASSERT(at least one Student Answers Database connection is "
                  "free at MAX_CONCURRENT_STUDENTS)" % (in_use, maximum))
        else:
            print("ok    %d connections in use of max_connections %d" % (in_use, maximum))
    waiting = [p["service"] for p in usage["pools"]
               if p["pending"] > 0 or (p.get("pending_max_in_window") or 0) > 0]
    if waiting:
        failed = True
        print("FAIL  pending connections in %s: ASSERT(no request waits for a Student Answers Database "
              "connection at MAX_CONCURRENT_STUDENTS)" % ", ".join(waiting))
    else:
        print("ok    no pool reports a pending connection (now or in the last %s)" % usage["window"])
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
