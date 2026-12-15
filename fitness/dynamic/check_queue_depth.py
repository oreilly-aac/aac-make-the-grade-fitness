#!/usr/bin/env python3
"""Fitness function 8 (Queue depth), with no agent.

ADL manifest: adl/infrastructure/mtg-capabilities.adl
ASSERT checked:
  ASSERT(student-answer queue depth stays below ANSWER_QUEUE_DEPTH_THRESHOLD)

Reads the queue from the broker that carries it, through the MCP server's get_queue_depth
(the broker's own count, disable_stats=true&enable_queue_totals=true). Depth is messages
ready plus messages unacknowledged.

  python3 fitness/dynamic/check_queue_depth.py [--queue student-answer] [--threshold 100]

Exit 0 and PASS when the depth is below the threshold, 1 and FAIL when it is at or above it
or the broker cannot be read.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "mcp-tools"))
import mtg_mcp_server as m  # noqa: E402


def main():
    default = int(m.const_number(m.adl_constants(m.ADL_CAPABILITIES).get("ANSWER_QUEUE_DEPTH_THRESHOLD", "100")))
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--queue", default="student-answer")
    parser.add_argument("--threshold", type=int, default=default,
                        help="ANSWER_QUEUE_DEPTH_THRESHOLD from the manifest (%d)" % default)
    args = parser.parse_args()
    try:
        result = m.tool_get_queue_depth({"queue": args.queue})
    except m.ToolError as error:
        print("cannot read %s: %s" % (args.queue, error))
        print("FAIL")
        return 1
    finally:
        m.close_forwards()
    q = result["queues"][0]
    depth = q["messages_ready"] + q["messages_unacknowledged"]
    print("%s on %s (%s quantum): %d ready, %d unacknowledged, %d consumer(s), depth %d, threshold %d"
          % (q["queue"], q["broker"], q["broker_quantum"], q["messages_ready"], q["messages_unacknowledged"],
             q["consumers"], depth, args.threshold))
    for warning in result["warnings"]:
        print(warning)
    if depth >= args.threshold:
        print("depth %d is at or above ANSWER_QUEUE_DEPTH_THRESHOLD %d: "
              "ASSERT(student-answer queue depth stays below ANSWER_QUEUE_DEPTH_THRESHOLD)" % (depth, args.threshold))
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
