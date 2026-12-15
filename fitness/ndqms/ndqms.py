#!/usr/bin/env python3
"""Fitness function 11 (NDQMS): the normalized distance from the quantum main sequence, every term.

ADL manifests: adl/integration/mtg-static-quantum.adl (the quanta and the declared edges),
adl/integration/mtg-contracts.adl (each channel's contract abstraction, NDQMS_MAX, NDQMS_MEAN_MAX)
and adl/integration/mtg-dynamic-quantum.adl (the temporal coupling).
ASSERTs checked:
  ASSERT(No quantum's NDQMS exceeds NDQMS_MAX and the mean NDQMS stays within NDQMS_MEAN_MAX)
  ASSERT(No quantum publishes a shared-database channel)

Edges run consumer to provider: for an event the subscriber is the consumer and the publisher
the provider; for a call the caller is the consumer. Severity: asynchronous event 0.4,
synchronous call 0.6, shared database 1.0, shared library 0.3, plus 0.2 temporal and 0.4 atomic,
capped at 1. w(e) = severity x traffic normalized to the busiest edge. Per quantum:
QI = W_out / (W_out + W_in); QCA = sum(a(c) x u(c)) / sum(u(c)) over the channels it publishes,
u(c) = the sum of w(e) over the edges using c, floored at 0.05; S = QCA + QI - 1; DP = max(0, -S);
SP = sigma x max(0, S), sigma = dead published channels / published channels;
NDQMS = max(DP, 0.5 x SP). The arithmetic is the MCP server's (mtg_mcp_server.ndqms).

  python3 fitness/ndqms/ndqms.py --traffic uniform     # the structural measurement (every edge 1.0)
  python3 fitness/ndqms/ndqms.py --traffic observed    # adds the observed measurement
  python3 fitness/ndqms/ndqms.py --offline             # the ADL alone, no cluster (uniform)
  python3 fitness/ndqms/ndqms.py --offline --assume-env auto-grader-service:DB_URL=postgresql://test-db:5432/test
  python3 fitness/ndqms/ndqms.py --chart ndqms.svg     # both measurements on the main sequence

The verdict is judged on the structural measurement and reported for the observed one, and,
separately, on the hard rule. Exit 0 and PASS, or 1 and FAIL naming which of the two failed.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "mcp-tools"))
import mtg_mcp_server as m  # noqa: E402

PINNED_CONFIG = {  # the chart's configuration, for --offline
    "admin-signin-service": {"DB_URL": "postgresql://test-db:5432/test"},
    "test-admin-service": {"DB_URL": "postgresql://test-db:5432/test", "BROKER_URL": "amqp://admin-broker:5672"},
    "reporting-service": {"DB_URL": "postgresql://answers-db:5432/answers"},
    "answer-recorder-service": {"DB_URL": "postgresql://answers-db:5432/answers",
                                "BROKER_URL": "amqp://testing-broker:5672"},
    "student-signin-service": {},
    "test-publisher-service": {"CACHE_URL": "redis://qa-cache:6379", "BROKER_URL": "amqp://admin-broker:5672"},
    "test-taker-service": {"CACHE_URL": "redis://qa-cache:6379", "BROKER_URL": "amqp://testing-broker:5672"},
    "auto-grader-service": {"CACHE_URL": "redis://qa-cache:6379", "BROKER_URL": "amqp://testing-broker:5672"},
}


def config_rows_from(configured):
    return [{"service": svc, "configured": dict(values),
             "resolved": {k: m.resolve_host(v) for k, v in values.items()}}
            for svc, values in sorted(configured.items())]


def apply_assumptions(configured, assumptions):
    for item in assumptions or []:
        try:
            service, assignment = item.split(":", 1)
            var, value = assignment.split("=", 1)
        except ValueError:
            raise SystemExit("--assume-env takes SERVICE:VAR=VALUE, not %r" % item)
        configured.setdefault(service, {})
        if value:
            configured[service][var] = value
        else:
            configured[service].pop(var, None)
    return configured


def observe():
    """The live configuration and the observed edges, through the MCP server's own tools."""
    return m.service_config_rows(), m.tool_get_communication_edges({})


def observed_traffic(edges, channels, comm):
    """Replace each edge's traffic with what was observed since the install: messages published
    on the queue for an event, requests for a call. A shared database's use is counted in neither,
    so a configured shared-database edge takes the busiest observed edge's traffic: it is never
    lighter than the heaviest coupling the system shows."""
    by_queue = {c["queue"]: c for c in comm["asynchronous_channels"]}
    observed = []
    for e in edges:
        e = dict(e)
        if e["kind"] == "asynchronous":
            e["traffic"] = float(by_queue[e["channel"]]["published_total"]) if e["channel"] in by_queue else 0.0
        elif e["kind"] == "synchronous":
            e["traffic"] = float(sum(x["requests_since_install"] for x in comm["synchronous_edges"]
                                     if x["caller_quantum"] == e["consumer_quantum"]
                                     and x["callee_quantum"] == e["provider_quantum"]))
        observed.append(e)
    busiest = max([e["traffic"] for e in observed if e["kind"] in ("asynchronous", "synchronous")] + [1.0])
    for e in observed:
        if e["kind"] in ("shared-database", "shared-library"):
            e["traffic"] = busiest
    live = {}
    for name, ch in channels.items():
        ch = dict(ch)
        if name in by_queue:
            ch["dead"] = by_queue[name]["live_consumers"] == 0
        live[name] = ch
    return observed, live


def fmt(value, places=3, signed=False):
    if value is None:
        return "-"
    return ("%+.*f" if signed else "%.*f") % (places, value)


def print_measurement(title, result):
    print("\n%s" % title)
    print("  %-16s %-15s %-15s %-16s %-10s %8s %8s %8s" % ("edge (channel)", "consumer", "provider", "kind",
                                                             "modifiers", "severity", "traffic", "w(e)"))
    for e in result["edges"]:
        print("  %-16s %-15s %-15s %-16s %-10s %8s %8s %8s" % (
            e["channel"], e["consumer_quantum"], e["provider_quantum"], e["kind"],
            ",".join(e.get("modifiers") or []) or "-", fmt(e["severity"], 2), fmt(e["normalized_traffic"]),
            fmt(e["weight"])))
    for q, t in result["quanta"].items():
        print("  %s quantum" % q.capitalize())
        for c in t["published_channels"]:
            print("    publishes %-14s class %-27s a(c) %s  u(c) %s%s" % (
                c["channel"], c["class"], fmt(c["abstraction"], 2), fmt(c["consumption"]),
                "  (dead)" if c["dead"] else ""))
        print("    W_out %s  W_in %s  QI %s  QCA %s  S %s  DP %s  sigma %s  SP %s  NDQMS %s%s" % (
            fmt(t["W_out"]), fmt(t["W_in"]), fmt(t["QI"]), fmt(t["QCA"]), fmt(t["S"], signed=True),
            fmt(t["DP"]), fmt(t["sigma"]), fmt(t["SP"]), fmt(t["NDQMS"]),
            "  (Zone of Pain)" if t["zone_of_pain"] else ""))
    print("  mean NDQMS %s (NDQMS_MAX %s, NDQMS_MEAN_MAX %s)" % (fmt(result["mean_NDQMS"], 4),
                                                                 result["NDQMS_MAX"], result["NDQMS_MEAN_MAX"]))


# ---------------------------------------------------------------------------------------------
# The chart: the quantum main sequence, standard library only
# ---------------------------------------------------------------------------------------------

W, H = 720, 600                    # 7.2 x 6 inches at 100 units per inch
LEFT, RIGHT, TOP, BOTTOM = 90, 30, 30, 100
QCA_MAX = 1.15
COLORS = ["#0072B2", "#E69F00"]   # blue and orange: apart for color-blind readers and in grayscale
CHAR_W, FONT = 6.4, 12


def px(qi, qca):
    return (LEFT + qi * (W - LEFT - RIGHT), TOP + (QCA_MAX - qca) / QCA_MAX * (H - TOP - BOTTOM))


def esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _overlaps(a, b):
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _crosses_diagonal(box):
    x0, y0 = px(0, 1)
    x1, y1 = px(1, 0)
    sides = set()
    for x, y in ((box[0], box[1]), (box[2], box[1]), (box[0], box[3]), (box[2], box[3])):
        # sign of the point against the line through (x0, y0) and (x1, y1)
        sides.add((x1 - x0) * (y - y0) - (y1 - y0) * (x - x0) > 0)
    return len(sides) > 1


def place_label(x, y, lines, taken, plot):
    """The nearest position around (x, y) where the label box overlaps no point, arrow, line or
    other label and stays inside the plot."""
    import math
    width = max(len(l) for l in lines) * CHAR_W
    height = len(lines) * (FONT + 3)
    candidates = []
    for distance in range(12, 140, 6):
        for step in range(16):
            a = 2 * math.pi * step / 16
            cx, cy = x + math.cos(a) * (distance + width / 2), y + math.sin(a) * (distance + height / 2)
            box = (cx - width / 2, cy - height / 2, cx + width / 2, cy + height / 2)
            candidates.append(box)
    fallback = None
    for box in candidates:
        inside = box[0] >= plot[0] + 2 and box[2] <= plot[2] - 2 and box[1] >= plot[1] + 2 and box[3] <= plot[3] - 2
        if not inside or any(_overlaps(box, t) for t in taken):
            continue
        if not _crosses_diagonal(box):
            taken.append(box)
            return box
        fallback = fallback or box
    best = fallback or (x + 12, y - height / 2, x + 12 + width, y + height / 2)
    taken.append(best)
    return best


def curve(sx, sy, ex, ey, bulge):
    """A quadratic curve from (sx, sy) to (ex, ey), its control point `bulge` px off the chord."""
    import math
    mx, my = (sx + ex) / 2, (sy + ey) / 2
    length = math.hypot(ex - sx, ey - sy) or 1.0
    nx, ny = -(ey - sy) / length, (ex - sx) / length
    if ny > 0:  # make a positive bulge point up the page
        nx, ny = -nx, -ny
    return mx + nx * bulge, my + ny * bulge


def curve_points(sx, sy, qx, qy, ex, ey, steps=24):
    return [((1 - t) ** 2 * sx + 2 * (1 - t) * t * qx + t ** 2 * ex,
             (1 - t) ** 2 * sy + 2 * (1 - t) * t * qy + t ** 2 * ey) for t in (i / steps for i in range(steps + 1))]


def chart_svg(structural, observed, offline):
    plot = (LEFT, TOP, W - RIGHT, H - BOTTOM)
    out = ['<svg xmlns="http://www.w3.org/2000/svg" width="7.2in" height="6in" viewBox="0 0 %d %d" '
           'font-family="Helvetica, Arial, sans-serif" font-size="%d">' % (W, H, FONT),
           '<rect x="0" y="0" width="%d" height="%d" fill="#ffffff"/>' % (W, H),
           '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
           'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#444444"/></marker></defs>']
    # the Zone of Pain: below the main sequence
    zx0, zy0 = px(0, 0)
    zx1, zy1 = px(0, 1)
    zx2, zy2 = px(1, 0)
    out.append('<polygon points="%.1f,%.1f %.1f,%.1f %.1f,%.1f" fill="#e9e9e9"/>' % (zx0, zy0, zx1, zy1, zx2, zy2))
    # grid and axes
    for i in range(0, 11, 2):
        v = i / 10.0
        gx, _ = px(v, 0)
        _, gy = px(0, v)
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#d0d0d0" stroke-width="0.6"/>' % (gx, TOP, gx, H - BOTTOM))
        out.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#d0d0d0" stroke-width="0.6"/>' % (LEFT, gy, W - RIGHT, gy))
        out.append('<text x="%.1f" y="%d" text-anchor="middle" fill="#333333">%.1f</text>' % (gx, H - BOTTOM + 18, v))
        out.append('<text x="%d" y="%.1f" text-anchor="end" fill="#333333">%.1f</text>' % (LEFT - 8, gy + 4, v))
    out.append('<rect x="%d" y="%d" width="%d" height="%d" fill="none" stroke="#555555" stroke-width="1"/>'
               % (LEFT, TOP, W - LEFT - RIGHT, H - TOP - BOTTOM))
    out.append('<text x="%.1f" y="%d" text-anchor="middle" fill="#111111">Quantum instability, QI = W_out / (W_out + W_in)</text>'
               % ((LEFT + W - RIGHT) / 2, H - BOTTOM + 40))
    cy = (TOP + H - BOTTOM) / 2
    out.append('<text x="22" y="%.1f" text-anchor="middle" fill="#111111" transform="rotate(-90 22 %.1f)">'
               'Quantum contract abstraction, QCA = sum(a(c) u(c)) / sum(u(c))</text>' % (cy, cy))
    # the main sequence
    out.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="#333333" stroke-width="1.5" stroke-dasharray="6 4"/>'
               % (zx1, zy1, zx2, zy2))
    mx, my = px(0.62, 0.38)
    import math
    angle = math.degrees(math.atan2(zy2 - zy1, zx2 - zx1))
    out.append('<text x="%.1f" y="%.1f" text-anchor="middle" fill="#333333" transform="rotate(%.2f %.1f %.1f)">'
               'main sequence, QCA + QI = 1</text>' % (mx, my - 8, angle, mx, my - 8))
    pain = px(0.2, 0.22)
    out.append('<text x="%.1f" y="%.1f" text-anchor="middle" fill="#333333">Zone of Pain (S &lt; 0)</text>' % pain)

    taken = [(px(0.62, 0.38)[0] - 110, px(0.62, 0.38)[1] - 30, px(0.62, 0.38)[0] + 110, px(0.62, 0.38)[1] + 14),
             (pain[0] - 70, pain[1] - 14, pain[0] + 70, pain[1] + 4)]
    quanta = list(structural["quanta"])
    points = []
    for index, q in enumerate(quanta):
        s = structural["quanta"][q]
        points.append((q, index, "circle", px(s["QI"], s["QCA"]), s))
        if observed is not None:
            o = observed["quanta"][q]
            points.append((q, index, "square", px(o["QI"], o["QCA"]), o))
    for _q, _i, _shape, (x, y), _t in points:
        taken.append((x - 9, y - 9, x + 9, y + 9))
    arrows = []
    for q, index, shape, (x, y), _t in points:
        if shape != "square":
            continue
        s = structural["quanta"][q]
        sx, sy = px(s["QI"], s["QCA"])
        length = math.hypot(x - sx, y - sy)
        if length <= 18:
            continue
        bulge = (40 if index % 2 == 0 else -40) * min(1.0, length / 200.0)
        qx, qy = curve(sx, sy, x, y, bulge)
        # trim the ends so the arrow starts and stops at the marks' edges
        pts = curve_points(sx, sy, qx, qy, x, y)
        start = next(p for p in pts if math.hypot(p[0] - sx, p[1] - sy) > 10)
        end = next(p for p in reversed(pts) if math.hypot(p[0] - x, p[1] - y) > 11)
        arrows.append('<path d="M%.1f,%.1f Q%.1f,%.1f %.1f,%.1f" fill="none" stroke="#444444" stroke-width="1.3" '
                      'marker-end="url(#arrow)"/>' % (start[0], start[1], qx, qy, end[0], end[1]))
        for cx_, cy_ in pts:
            taken.append((cx_ - 4, cy_ - 4, cx_ + 4, cy_ + 4))
    out.extend(arrows)
    for q, index, shape, (x, y), t in points:
        color = COLORS[index % len(COLORS)]
        if shape == "circle":
            out.append('<circle cx="%.2f" cy="%.2f" r="7" fill="%s" stroke="#ffffff" stroke-width="2" '
                       'data-quantum="%s" data-qi="%.6f" data-qca="%.6f"/>' % (x, y, color, q, t["QI"], t["QCA"]))
            lines = ["%s Quantum" % q.capitalize(), "structural S = %s" % fmt(t["S"], signed=True)]
        else:
            out.append('<rect x="%.2f" y="%.2f" width="13" height="13" fill="%s" stroke="#ffffff" stroke-width="2" '
                       'data-quantum="%s" data-qi="%.6f" data-qca="%.6f"/>' % (x - 6.5, y - 6.5, color, q, t["QI"], t["QCA"]))
            lines = ["%s Quantum" % q.capitalize(), "observed S = %s" % fmt(t["S"], signed=True)]
        box = place_label(x, y, lines, taken, plot)
        for n, line in enumerate(lines):
            out.append('<text x="%.1f" y="%.1f" fill="#111111"%s>%s</text>' % (
                box[0], box[1] + FONT + n * (FONT + 3), ' font-weight="bold"' if n == 0 else "", esc(line)))
    # legend, below the axis title
    ly = H - 30
    out.append('<circle cx="%d" cy="%d" r="6" fill="#777777"/>' % (LEFT + 6, ly - 4))
    out.append('<text x="%d" y="%d" fill="#111111">circle: structural measurement, every edge traffic 1.0</text>'
               % (LEFT + 18, ly))
    if observed is not None:
        out.append('<rect x="%d" y="%d" width="11" height="11" fill="#777777"/>' % (LEFT + 1, ly + 8))
        out.append('<text x="%d" y="%d" fill="#111111">square: observed measurement, messages and requests since '
                   'install</text>' % (LEFT + 18, ly + 18))
    else:
        out.append('<text x="%d" y="%d" fill="#111111">offline: the structural measurement only</text>'
                   % (LEFT + 18, ly + 18))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Fitness function 11, NDQMS, every term.")
    parser.add_argument("--traffic", choices=["uniform", "observed"], default="uniform")
    parser.add_argument("--offline", action="store_true", help="the ADL and the chart's pinned configuration, no cluster")
    parser.add_argument("--assume-env", action="append", metavar="SERVICE:VAR=VALUE",
                        help="override one service's configuration (offline or on top of the live one)")
    parser.add_argument("--chart", metavar="FILE.svg", help="draw both measurements on the quantum main sequence")
    parser.add_argument("--json", action="store_true", help="print the measurements as JSON")
    args = parser.parse_args()
    constants = m.adl_constants(m.ADL_CONTRACTS)
    ndqms_max = float(m.const_number(constants.get("NDQMS_MAX", "0.5")))
    mean_max = float(m.const_number(constants.get("NDQMS_MEAN_MAX", "0.3")))

    comm = None
    if args.offline:
        config = config_rows_from(apply_assumptions({k: dict(v) for k, v in PINNED_CONFIG.items()}, args.assume_env))
        observed_edges = None
    else:
        try:
            live, comm = observe()
        except m.ToolError as error:
            print("cannot observe the system: %s (use --offline for the ADL alone)" % error)
            print("FAIL")
            return 1
        finally:
            m.close_forwards()
        configured = {r["service"]: {k: v for k, v in r["configured"].items() if v} for r in live}
        config = config_rows_from(apply_assumptions(configured, args.assume_env))
        observed_edges = comm["asynchronous_edges"] + comm["synchronous_edges"]
        for warning in comm["warnings"]:
            print(warning)
    edges, channels, quanta, notes = m.structural_model(config, observed_edges)
    structural = m.ndqms(edges, channels, quanta, ndqms_max, mean_max)
    observed = None
    if not args.offline and (args.traffic == "observed" or args.chart):
        o_edges, o_channels = observed_traffic(edges, channels, comm)
        observed = m.ndqms(o_edges, o_channels, quanta, ndqms_max, mean_max)

    if args.json:
        print(json.dumps({"structural": structural, "observed": observed, "notes": notes}, indent=2))
    else:
        print("NDQMS from adl/integration/mtg-static-quantum.adl, mtg-contracts.adl and mtg-dynamic-quantum.adl%s"
              % (" (offline)" if args.offline else ""))
        for note in notes:
            print("note: %s" % note)
        print_measurement("Structural measurement (traffic 1.0 on every edge)", structural)
        if observed is not None:
            print_measurement("Observed measurement (messages and requests since install)", observed)
    if args.chart:
        with open(args.chart, "w", encoding="ascii") as handle:
            handle.write(chart_svg(structural, observed, args.offline))
        print("\nwrote %s" % args.chart)

    failed = []
    if structural["gate_failed"]:
        worst = max(structural["quanta"].items(), key=lambda kv: kv[1]["NDQMS"])
        failed.append("the gate: %s NDQMS %s, mean %s against NDQMS_MAX %s and NDQMS_MEAN_MAX %s "
                      "(structural measurement)" % (worst[0], fmt(worst[1]["NDQMS"]), fmt(structural["mean_NDQMS"], 4),
                                                    ndqms_max, mean_max))
    if structural["rule_failed"]:
        publishers = sorted({ch["provider_quantum"] for name, ch in channels.items() if ch["class"] == "shared-database"})
        failed.append("the hard rule: the %s quantum publishes a shared-database channel (%s): "
                      "ASSERT(No quantum publishes a shared-database channel)"
                      % (" and ".join(publishers), ", ".join(structural["shared_database_channels"])))
    if not failed:
        print("\ngate holds: every NDQMS at most %s and the mean %s at most %s; no shared-database channel"
              % (ndqms_max, fmt(structural["mean_NDQMS"], 4), mean_max))
        print("PASS")
        return 0
    print()
    for f in failed:
        print("failed %s" % f)
    print("FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
