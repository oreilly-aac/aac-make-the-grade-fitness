# Fault injection

Istio `VirtualService` manifests that make specific fitness functions fail on purpose, so a
reader can watch a fitness function go red and come back. Each manifest's header names the
fitness function it fails and the command that recovers.

| Manifest | What it does | Fails | Recover |
|---|---|---|---|
| `test-taker-delay.yaml` | a fixed 400 ms delay on 100 percent of requests to `test-taker-service`; the system keeps working, slower | 7. Responsiveness, against the 200 ms p95 and the 250 ms mesh bound | `kubectl delete -f fault-injection/test-taker-delay.yaml` |
| `reporting-abort.yaml` | HTTP 503 on 100 percent of requests to `reporting-service`, so the Admin Gateway's forward to Reporting fails | 4. Communication style, which names the failing hop | `kubectl delete -f fault-injection/reporting-abort.yaml` |
| `signin-delay.yaml` | a 2 second delay on `student-signin-service`, to show the Student UI under a slow sign-in | none: no fitness function reads it | `kubectl delete -f fault-injection/signin-delay.yaml` |

```bash
kubectl apply -f fault-injection/reporting-abort.yaml
kubectl delete -f fault-injection/reporting-abort.yaml
kubectl get virtualservice -n mtg            # finds nothing once every manifest is removed
```

The faults are injected by the calling sidecar, so Istio records an aborted request with
`response_flags="FI"` and `destination_workload="unknown"`, and a delayed one with
`response_flags="DI"`; the MCP server names the edge by its destination service and counts these
new series in full. The procedures, including when to run the fitness function after applying a
manifest, are in `mcp-tools/README.md`.

Fitness function 5 (Quantum boundary) stays green under `reporting-abort.yaml`: the Admin
Gateway's forward to Reporting runs inside the Administration Quantum, and a failing call inside
one quantum is not a call between the quanta.

The broker hops are TCP (AMQP), which Istio's HTTP fault injection does not touch. The
asynchronous stressor is not a manifest: it is the queue backlog from a test day, the simulator's
100 students outrunning one metered Auto Grader (fitness functions 8 and 10).
