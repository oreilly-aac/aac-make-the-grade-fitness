#!/usr/bin/env bash
# Says which of the twelve fitness functions will work before you run one. Only observes;
# never installs or changes anything.
#
# Tier 1 (required): kubectl with a reachable context, python3 3.9 or later, the mtg namespace
# with every expected Deployment ready, the claude CLI with the mtg-fitness server registered.
# Tier 2 (per cluster layer, warnings only): each line names the fitness functions the layer
# enables, from the cluster-layer table in mcp-tools/README.md (the same table the README prints).
# The Prometheus, Tempo and management-API probes call the MCP server's CLI mode, so they read
# exactly what the tools read.
#
#   scripts/check-prerequisites.sh [--quiet]
#
# Exit 0 when tier 1 passes, 1 when it does not. Portable: bash 4, kubectl, curl, python3.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER="$ROOT/mcp-tools/mtg_mcp_server.py"
README="$ROOT/mcp-tools/README.md"
NAMESPACE="${NAMESPACE:-mtg}"
PROM_URL="${PROM_URL:-http://localhost:9090}"
TEMPO_URL="${TEMPO_URL:-http://localhost:3200}"
APP_REPO="${APP_REPO:-../aac-make-the-grade-app}"
QUIET=0
[[ "${1:-}" == "--quiet" ]] && QUIET=1

EXPECTED=(admin-signin-service test-admin-service reporting-service student-signin-service
          test-publisher-service test-taker-service auto-grader-service answer-recorder-service
          admin-gateway testing-gateway test-db answers-db qa-cache admin-broker testing-broker)

KUBECTL=(kubectl)
[[ -n "${KUBE_CONTEXT:-}" ]] && KUBECTL+=(--context "$KUBE_CONTEXT")

TIER1_FAILED=0
report() { # status message
  local status="$1"; shift
  if (( QUIET )) && [[ "$status" == ok || "$status" == skipped ]]; then return; fi
  printf '%-15s %s\n' "$status" "$*"
}

# ---- the cluster-layer table, read from mcp-tools/README.md ----------------------------------
declare -A FULL PART
if [[ -r "$README" ]]; then
  while IFS='|' read -r _ layer _reads full part _; do
    key="$(printf '%s' "$layer" | sed -n 's/.*`\([a-z-]*\)`.*/\1/p')"
    [[ -n "$key" ]] || continue
    FULL[$key]="$(printf '%s' "$full" | grep -o '[0-9][0-9]*' | tr '\n' ' ')"
    PART[$key]="$(printf '%s' "$part" | grep -o '[0-9][0-9]*' | tr '\n' ' ')"
  done < <(sed -n '/<!-- layers:begin -->/,/<!-- layers:end -->/p' "$README" | grep '^| *`\?[A-Za-z]')
fi
enables() { # key -> "enables 7, 9 (and part of 3)"
  local full part
  full="$(echo ${FULL[$1]:-} | sed 's/ /, /g')"; part="$(echo ${PART[$1]:-} | sed 's/ /, /g')"
  if [[ -z "$full" ]]; then printf 'part of fitness functions %s' "$part"; return; fi
  printf 'fitness functions %s%s' "$full" "${part:+, and part of $part}"
}
LOST_FULL=""; LOST_PART=""
layer_down() { LOST_FULL+=" ${FULL[$1]:-}"; LOST_PART+=" ${PART[$1]:-}"; }

# ---- tier 1 ----------------------------------------------------------------------------------
(( QUIET )) || echo "Tier 1: required"
if ! command -v kubectl >/dev/null; then
  report missing "kubectl is not on PATH"; TIER1_FAILED=1
else
  context="${KUBE_CONTEXT:-$(kubectl config current-context 2>/dev/null)}"
  if "${KUBECTL[@]}" get namespaces --request-timeout=10s >/dev/null 2>&1; then
    report ok "kubectl reaches context '$context'"
  else
    report "not responding" "kubectl cannot reach context '${context:-none}'"; TIER1_FAILED=1
  fi
fi
if ! command -v python3 >/dev/null; then
  report missing "python3 is not on PATH (the MCP server needs 3.9 or later)"; TIER1_FAILED=1
elif python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  report ok "python3 $(python3 -c 'import platform; print(platform.python_version())')"
else
  report missing "python3 3.9 or later (found $(python3 -c 'import platform; print(platform.python_version())'))"; TIER1_FAILED=1
fi
NS_OK=0
if (( TIER1_FAILED == 0 )) && "${KUBECTL[@]}" get namespace "$NAMESPACE" >/dev/null 2>&1; then
  NS_OK=1
  report ok "namespace $NAMESPACE"
  ready_list="$("${KUBECTL[@]}" -n "$NAMESPACE" get deployments \
    -o jsonpath='{range .items[*]}{.metadata.name} {.spec.replicas} {.status.readyReplicas}{"\n"}{end}' 2>/dev/null)"
  not_ready=()
  for d in "${EXPECTED[@]}"; do
    line="$(printf '%s\n' "$ready_list" | awk -v d="$d" '$1 == d')"
    read -r _ want have <<<"$line"
    if [[ -z "$line" ]]; then not_ready+=("$d (missing)")
    elif [[ "${have:-0}" -lt 1 || "${have:-0}" -lt "${want:-1}" ]]; then not_ready+=("$d (${have:-0}/${want} ready)"); fi
  done
  if (( ${#not_ready[@]} == 0 )); then
    report ok "all ${#EXPECTED[@]} Deployments ready (eight services, two gateways, two databases, the cache, two brokers)"
  else
    report missing "Deployments not ready: ${not_ready[*]}"; TIER1_FAILED=1
  fi
elif (( TIER1_FAILED == 0 )); then
  report missing "namespace $NAMESPACE (install Make the Grade from the app repository)"; TIER1_FAILED=1
else
  report skipped "namespace $NAMESPACE: kubectl is not usable"
fi
if ! command -v claude >/dev/null; then
  report missing "the claude CLI is not on PATH (https://code.claude.com/docs/en/setup)"; TIER1_FAILED=1
else
  if (cd "$ROOT" && claude mcp list 2>/dev/null) | grep -q '^mtg-fitness:'; then
    report ok "claude $(claude --version 2>/dev/null | head -1), mtg-fitness registered"
  else
    report missing "mtg-fitness is not registered with claude here: claude mcp add mtg-fitness -- python3 \"\$PWD/mcp-tools/mtg_mcp_server.py\""
    TIER1_FAILED=1
  fi
fi

# ---- tier 2 ----------------------------------------------------------------------------------
(( QUIET )) || echo "Tier 2: cluster layers (warnings only)"
if (( NS_OK == 0 )); then
  for key in mesh prometheus brokers tempo virtualservice app-repo; do layer_down "$key"; done
  report skipped "every cluster layer: the $NAMESPACE namespace is not there to observe"
else
  injection="$("${KUBECTL[@]}" get namespace "$NAMESPACE" -o jsonpath='{.metadata.labels.istio-injection}' 2>/dev/null)"
  pods_without="$("${KUBECTL[@]}" -n "$NAMESPACE" get pods --field-selector=status.phase=Running \
    -o jsonpath='{range .items[*]}{.metadata.name} {range .spec.containers[*]}{.name},{end}{range .spec.initContainers[*]}{.name},{end}{"\n"}{end}' 2>/dev/null \
    | grep -v 'istio-proxy' | awk '{print $1}' | tr '\n' ' ')"
  not_ready_pods="$("${KUBECTL[@]}" -n "$NAMESPACE" get pods --no-headers 2>/dev/null | awk '$3 == "Running" && $2 != "2/2" {print $1}' | tr '\n' ' ')"
  pods_without+="$not_ready_pods"
  if [[ "$injection" == enabled && -z "$pods_without" ]]; then
    report ok "Istio: namespace injected and every pod 2/2 ($(enables mesh))"
  else
    layer_down mesh
    report missing "Istio: injection '${injection:-off}'${pods_without:+, pods without a sidecar: $pods_without}($(enables mesh))"
  fi
  PF_HINT=0
  if out="$(PROM_URL="$PROM_URL" python3 "$SERVER" probe prometheus 2>&1)"; then
    report ok "${out#ok: } ($(enables prometheus))"
  else
    layer_down prometheus; PF_HINT=1
    report "not responding" "${out#not responding: } ($(enables prometheus))"
  fi
  if out="$(python3 "$SERVER" probe brokers 2>&1)"; then
    report ok "RabbitMQ ${out#ok: } ($(enables brokers))"
  else
    layer_down brokers
    report "not responding" "RabbitMQ management API: ${out#not responding: } ($(enables brokers))"
  fi
  if out="$(TEMPO_URL="$TEMPO_URL" python3 "$SERVER" probe tempo 2>&1)"; then
    report ok "${out#ok: } ($(enables tempo))"
  else
    layer_down tempo; PF_HINT=1
    report "not responding" "${out#not responding: } ($(enables tempo))"
  fi
  if "${KUBECTL[@]}" get crd virtualservices.networking.istio.io >/dev/null 2>&1; then
    report ok "Istio VirtualService CRD ($(enables virtualservice))"
  else
    layer_down virtualservice
    report missing "Istio VirtualService CRD ($(enables virtualservice))"
  fi
  app="$APP_REPO"; [[ "$app" == /* ]] || app="$ROOT/$app"
  if [[ -r "$app/make-the-grade/contracts/asyncapi/graded-answer.yaml" ]]; then
    report ok "app repository with the published schemas at $app ($(enables app-repo))"
  else
    layer_down app-repo
    report missing "the app repository at $app (clone aac-make-the-grade-app beside this one) ($(enables app-repo))"
  fi
  if (( PF_HINT )); then
    report hint "Prometheus and Tempo are read over port-forwards; when one is not responding, (re)start them:"
    report hint "  kubectl -n observability port-forward svc/kube-prometheus-stack-prometheus 9090:9090 &"
    report hint "  kubectl -n observability port-forward svc/tempo 3200:3200 &"
  fi
fi

# ---- the sentence ----------------------------------------------------------------------------
lost="$(printf '%s\n' $LOST_FULL | sort -n -u | tr '\n' ' ' | sed 's/ *$//')"
partly="$(printf '%s\n' $LOST_PART | sort -n -u | grep -v -x -F -f <(printf '%s\n' $lost) 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')"
working="$(for n in $(seq 1 12); do printf '%s\n' $lost | grep -q -x "$n" || printf '%s ' "$n"; done | sed 's/ *$//')"
echo
if (( TIER1_FAILED )); then
  echo "Tier 1 failed: no fitness function will work until the items marked missing or not responding are fixed."
  exit 1
fi
if [[ -z "$lost" && -z "$partly" ]]; then
  echo "All twelve fitness functions will work."
elif [[ -z "$lost" ]]; then
  echo "All twelve fitness functions will run; part of ${partly// /, } will not (the layer marked above)."
else
  echo "Fitness functions ${working// /, } will work; ${lost// /, } will not${partly:+, and part of ${partly// /, } will not}."
fi
exit 0
