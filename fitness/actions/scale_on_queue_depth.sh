#!/usr/bin/env bash
# Fitness function 10 (Scaling), with no model in the loop: for a cron job or a pipeline.
#
# ADL manifest: adl/infrastructure/mtg-capabilities.adl
# ASSERTs acted on:
#   ASSERT(Auto Grader scales out to MAX_AUTO_GRADERS when student-answer queue depth
#          reaches ANSWER_QUEUE_DEPTH_THRESHOLD and scales in to MIN_AUTO_GRADERS once the
#          queue drains)
#   ASSERT(Auto Grader never runs fewer than MIN_AUTO_GRADERS or more than MAX_AUTO_GRADERS
#          replicas)
#
# Reads the student-answer depth (messages ready plus unacknowledged, the broker's own count).
# At or above THRESHOLD with fewer than MAX_REPLICAS Auto Graders, scales out to MAX_REPLICAS.
# Drained (0 ready and 0 unacknowledged on two reads) with more than MIN_AUTO_GRADERS, scales
# in to MIN_AUTO_GRADERS. Otherwise changes nothing and says so: running it again is harmless.
# MIN_AUTO_GRADERS and MAX_AUTO_GRADERS are read from the manifest on every run; a MAX_REPLICAS
# outside them is refused, naming the constant.
#
# Two ways to run, chosen automatically:
#   - from the repository root on a workstation: the depth through the MCP server's CLI mode
#     (python3 mcp-tools/mtg_mcp_server.py call get_queue_depth), the scale with kubectl
#   - inside the cluster (fitness/actions/cronjob.yaml): the depth from the broker's management
#     API at BROKER_MGMT_URL, the scale through the Deployment's scale subresource with the
#     pod's service account, which may get and patch that one subresource and nothing else
#
# Environment:
#   THRESHOLD     default ANSWER_QUEUE_DEPTH_THRESHOLD from the manifest (100)
#   MAX_REPLICAS  default MAX_AUTO_GRADERS from the manifest (8)
#   QUEUE         student-answer        DEPLOYMENT  auto-grader-service      NAMESPACE  mtg
#   ADL_FILE      adl/infrastructure/mtg-capabilities.adl (relative to the repository root)
#   BROKER_MGMT_URL, BROKER_MGMT_USER, BROKER_MGMT_PASSWORD   in-cluster only
#
# Exit 0 when it did what the rule asks (including nothing), 1 when it could not observe or act.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." 2>/dev/null && pwd)"
NAMESPACE="${NAMESPACE:-mtg}"
QUEUE="${QUEUE:-student-answer}"
DEPLOYMENT="${DEPLOYMENT:-auto-grader-service}"
ADL_FILE="${ADL_FILE:-$ROOT/adl/infrastructure/mtg-capabilities.adl}"
TOKEN_FILE=/var/run/secrets/kubernetes.io/serviceaccount/token

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "$*"; log "FAIL"; exit 1; }

adl_const() { # NAME -> value from the manifest
  sed -n "s/^[[:space:]]*DEFINE CONST $1[[:space:]]*=[[:space:]]*\([0-9][0-9]*\).*/\1/p" "$ADL_FILE" | head -1
}
[[ -r "$ADL_FILE" ]] || die "cannot read the manifest $ADL_FILE"
MIN_AUTO_GRADERS="$(adl_const MIN_AUTO_GRADERS)"
MAX_AUTO_GRADERS="$(adl_const MAX_AUTO_GRADERS)"
ADL_THRESHOLD="$(adl_const ANSWER_QUEUE_DEPTH_THRESHOLD)"
[[ -n "$MIN_AUTO_GRADERS" && -n "$MAX_AUTO_GRADERS" ]] || die "$ADL_FILE defines no MIN_AUTO_GRADERS or MAX_AUTO_GRADERS"
THRESHOLD="${THRESHOLD:-${ADL_THRESHOLD:-100}}"
MAX_REPLICAS="${MAX_REPLICAS:-$MAX_AUTO_GRADERS}"
if (( MAX_REPLICAS > MAX_AUTO_GRADERS )); then
  die "refused: MAX_REPLICAS=$MAX_REPLICAS is above MAX_AUTO_GRADERS ($MAX_AUTO_GRADERS) in the manifest"
fi
if (( MAX_REPLICAS < MIN_AUTO_GRADERS )); then
  die "refused: MAX_REPLICAS=$MAX_REPLICAS is below MIN_AUTO_GRADERS ($MIN_AUTO_GRADERS) in the manifest"
fi

IN_CLUSTER=0
[[ -n "${KUBERNETES_SERVICE_HOST:-}" && -r "$TOKEN_FILE" && -n "${BROKER_MGMT_URL:-}" ]] && IN_CLUSTER=1

json_int() { # KEY < json -> first integer value of "KEY"
  grep -o "\"$1\"[[:space:]]*:[[:space:]]*[0-9]*" | head -1 | grep -o '[0-9]*$'
}

read_depth() { # sets READY UNACKED
  local body
  if (( IN_CLUSTER )); then
    body="$(curl -sf -u "$BROKER_MGMT_USER:$BROKER_MGMT_PASSWORD" \
      "$BROKER_MGMT_URL/api/queues/%2F/$QUEUE?disable_stats=true&enable_queue_totals=true")" \
      || die "the management API at $BROKER_MGMT_URL did not answer for $QUEUE"
  else
    body="$(cd "$ROOT" && python3 mcp-tools/mtg_mcp_server.py call get_queue_depth queue="$QUEUE")" \
      || die "could not read $QUEUE through the MCP server's CLI mode"
  fi
  READY="$(printf '%s' "$body" | json_int messages_ready)"
  UNACKED="$(printf '%s' "$body" | json_int messages_unacknowledged)"
  [[ -n "$READY" && -n "$UNACKED" ]] || die "no depth for $QUEUE in the broker's answer"
}

api() { # METHOD [BODY]: the Deployment's scale subresource with the service account
  local url="https://kubernetes.default.svc/apis/apps/v1/namespaces/$NAMESPACE/deployments/$DEPLOYMENT/scale"
  curl -sf --cacert /var/run/secrets/kubernetes.io/serviceaccount/ca.crt \
    -H "Authorization: Bearer $(cat "$TOKEN_FILE")" -X "$1" \
    ${2:+-H 'Content-Type: application/merge-patch+json' --data "$2"} "$url"
}

read_replicas() {
  if (( IN_CLUSTER )); then
    api GET | tr -d '\n' | grep -o '"spec"[[:space:]]*:[[:space:]]*{[^}]*}' | json_int replicas
  else
    kubectl -n "$NAMESPACE" get deployment "$DEPLOYMENT" -o jsonpath='{.spec.replicas}'
  fi
}

scale_to() {
  if (( IN_CLUSTER )); then
    api PATCH "{\"spec\":{\"replicas\":$1}}" >/dev/null
  else
    kubectl -n "$NAMESPACE" scale deployment "$DEPLOYMENT" --replicas="$1" >/dev/null
  fi
}

read_depth
DEPTH=$((READY + UNACKED))
REPLICAS="$(read_replicas)"
[[ -n "$REPLICAS" ]] || die "could not read the replicas of $DEPLOYMENT"
log "$QUEUE depth $DEPTH ($READY ready, $UNACKED unacknowledged), threshold $THRESHOLD; $DEPLOYMENT has $REPLICAS replica(s), bounds $MIN_AUTO_GRADERS..$MAX_AUTO_GRADERS"

if (( DEPTH >= THRESHOLD )); then
  if (( REPLICAS < MAX_REPLICAS )); then
    scale_to "$MAX_REPLICAS" || die "scaling $DEPLOYMENT to $MAX_REPLICAS failed"
    log "ACTION: scaled $DEPLOYMENT out from $REPLICAS to $MAX_REPLICAS (depth $DEPTH >= $THRESHOLD)"
  else
    log "ACTION: none; depth $DEPTH >= $THRESHOLD and $DEPLOYMENT already has $REPLICAS replicas (MAX_REPLICAS $MAX_REPLICAS)"
  fi
elif (( DEPTH == 0 )); then
  sleep 3   # a drain is confirmed by a second read before anything acts on it
  read_depth
  if (( READY + UNACKED == 0 && REPLICAS > MIN_AUTO_GRADERS )); then
    scale_to "$MIN_AUTO_GRADERS" || die "scaling $DEPLOYMENT to $MIN_AUTO_GRADERS failed"
    log "ACTION: scaled $DEPLOYMENT in from $REPLICAS to $MIN_AUTO_GRADERS ($QUEUE drained on two reads)"
  elif (( READY + UNACKED == 0 )); then
    log "ACTION: none; $QUEUE is drained and $DEPLOYMENT has $REPLICAS replica(s) (MIN_AUTO_GRADERS $MIN_AUTO_GRADERS)"
  else
    log "ACTION: none; $QUEUE read 0 and then $((READY + UNACKED)), so it is not drained"
  fi
else
  log "ACTION: none; depth $DEPTH is below $THRESHOLD and not drained"
fi
log "PASS"
exit 0
