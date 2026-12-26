#!/bin/sh
# Tries the Python and the Go runner on a kind cluster of its own, with the images the
# image workflow published and signed. See docs/go-runner.md.
#
#   sh tests/trial/runner-trial.sh check     look only, change nothing
#   sh tests/trial/runner-trial.sh up        make the cluster and load both images
#   sh tests/trial/runner-trial.sh python    install with the Python runner and measure it
#   sh tests/trial/runner-trial.sh go        switch to the Go runner and measure it
#   sh tests/trial/runner-trial.sh results   show both side by side
#   sh tests/trial/runner-trial.sh suite go  the chart's own test suite, as in CI (optional)
#   sh tests/trial/runner-trial.sh down      delete the cluster, keep the results
set -eu

cd "$(dirname "$0")/../.."

# Both images are of this commit, so are the chart and the command line used here.
COMMIT=76e8bbcdd9e9
# The images are published under this clone's GitHub owner, from its origin remote.
REGISTRY=ghcr.io/$(git remote get-url origin | sed -n 's#.*github\.com[:/]\([^/]*\)/.*#\1#p' | tr 'A-Z' 'a-z')
PY_IMAGE=$REGISTRY/tremor-runner@sha256:aed54c82dd49a493ac86cc3de8d5394344664fc3b22018ea3dec9c7cae30f3fa
GO_IMAGE=$REGISTRY/tremor-runner-go@sha256:88cfb68e6e40e53bddd40dab125b79f5cdf5530c55159caa6d45c1124a3e109f

CLUSTER=tremor-trial
NODE=$CLUSTER-control-plane
NS=tremor-system
DEMO=tremor-demo
OUT=${TRIAL_RESULTS:-$HOME/tremor-runner-trial}
IDLE_SECONDS=${TRIAL_IDLE_SECONDS:-120}
# Read from the chart's values, which make helm-up installs with.
TREMOR_OWNER=$(sed -n 's/^owner: *//p' tests/integration/helm/values-kind.yaml)
export TREMOR_OWNER
GROUP=tremor.$TREMOR_OWNER.github.io
# Some distributions pin Go to its installed version. Only the suite needs Go.
export GOTOOLCHAIN=auto

say() { printf '%s\n' "$*"; }
die() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
k() { kubectl --context "kind-$CLUSTER" "$@"; }
exists() { kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; }

check() {
  bad=0
  for tool in docker kind kubectl helm uv make curl openssl ssh-keygen; do
    if command -v $tool >/dev/null; then say "ok   $tool"; else say "NO   $tool is missing"; bad=1; fi
  done
  if command -v go >/dev/null; then say "ok   go, for the optional suite: $(go version)"
  else say "note go is missing. Only the optional suite needs it"; fi
  if docker info >/dev/null 2>&1; then
    say "ok   Docker $(docker version --format '{{.Server.Version}}') answers"
    say "     $(kind version 2>&1)"
  else say "NO   Docker does not answer. Is it started, and may this user use it?"; bad=1; fi
  if command -v helm >/dev/null; then say "     Helm $(helm version --short 2>/dev/null)"; fi
  if command -v kubectl >/dev/null; then say "     $(kubectl version --client 2>/dev/null | head -n 1)"; fi
  free=$(awk '/MemAvailable/ {print int($2 / 1024)}' /proc/meminfo)
  if exists; then say "note the trial cluster is already up"
  elif [ "$free" -ge 3000 ]; then say "ok   $free MB of memory free"
  else say "NO   $free MB of memory free, 3000 wanted"; bad=1; fi
  disk=$(df -Pm "$HOME" | awk 'NR == 2 {print $4}')
  if [ "$disk" -ge 6000 ]; then say "ok   $disk MB of disk free"; else say "NO   $disk MB of disk free, 6000 wanted"; bad=1; fi
  inotify=$(cat /proc/sys/fs/inotify/max_user_instances)
  if [ "$inotify" -ge 512 ]; then say "ok   inotify instances: $inotify"
  else say "NO   inotify instances: $inotify. Run: sudo sysctl fs.inotify.max_user_instances=512"; bad=1; fi
  others=$(kind get clusters 2>/dev/null | grep -vx "$CLUSTER" | tr '\n' ' ' || true)
  if [ -n "$others" ]; then say "note other kind clusters: $others"; fi
  holder=$(docker ps --filter publish=30080-30084 --format '{{.Names}}' 2>/dev/null | tr '\n' ' ')
  if ! exists && [ -n "$holder" ]; then
    say "NO   ports 30080 to 30084 are in use by: $holder. To free them for now: docker stop $holder"; bad=1
  fi
  if git diff --quiet "$COMMIT" HEAD -- src deploy 2>/dev/null; then say "ok   the chart matches the images"
  else say "note could not confirm that the chart matches the images' commit $COMMIT"; fi
  if [ $bad = 0 ]; then say "Ready. Next: sh $0 up"; else say "Fix the lines marked NO first."; return 1; fi
}

up() {
  if exists; then say "The cluster is already there."
  else check || exit 1; make kind-up CLUSTER=$CLUSTER; fi
  # The node pulls the images itself, so nothing depends on how this host stores images.
  for pair in "$PY_IMAGE tremor-runner" "$GO_IMAGE tremor-runner-go"; do
    image=${pair% *} name=localhost/${pair#* }:ci
    say "Loading ${pair#* }"
    docker exec $NODE ctr -n k8s.io images pull "$image" >/dev/null
    docker exec $NODE ctr -n k8s.io images tag --force "$image" "$name" >/dev/null
    docker exec $NODE crictl inspecti "$name" >/dev/null || die "the node does not see $name"
  done
  say "Ready. Next: sh $0 python"
}

record() { printf '%s\t%s\n' "$1" "$2" >>"$OUT/$impl.tsv"; say "     $1: $2"; }

# experiment NAME DURATION FAULT. Not to be used in a pipeline, which would lose $approval.
experiment() {
  cat >"$OUT/$1.yaml" <<END
apiVersion: $GROUP/v1alpha1
kind: Experiment
metadata:
  name: $1
  namespace: $NS
spec:
  description: Runner trial, $1.
  hypothesis: The demo service keeps answering, and is back at three pods within 90 seconds.
  steadyState:
    allowedHosts: [demo.$DEMO.svc.cluster.local]
    intervalSeconds: 2
    probes:
      - name: demo-responds
        type: http
        url: http://demo.$DEMO.svc.cluster.local/
        expectStatus: 200
        timeoutSeconds: 2
        toleratedFailures: 2
  abortConditions:
    - {probe: demo-responds, consecutiveFailures: 3}
  duration: $2
  restore: {timeoutSeconds: 90}
$3
END
  k apply -f "$OUT/$1.yaml" >/dev/null
  approval=$1-$(date +%s)
  uv run --locked --quiet tremor approve "$OUT/$1.yaml" --as-resource --by ci --sign-with .kind/approver \
    --approval-name "$approval" --namespace $NS >"$OUT/approval.yaml" 2>"$OUT/approve.log" ||
    { cat "$OUT/approve.log"; die "could not approve $1"; }
  k apply -f "$OUT/approval.yaml" >/dev/null
}

status() { k -n $NS get "experimentapprovals.$GROUP" "$approval" -o "jsonpath={.status.$1}"; }
replicas() { k -n $DEMO get deploy/demo -o 'jsonpath={.spec.replicas}'; }

# finish NAME: wait for the run to end and record its verdict
finish() {
  i=0
  while :; do
    case $(status phase) in Completed | Failed | Refused) break ;; esac
    i=$((i + 1)); [ $i -lt 150 ] || die "$approval did not finish. See: kubectl -n $NS describe experimentapprovals.$GROUP $approval"
    sleep 2
  done
  verdict=$(status verdict) restored=$(status restoreOk)
  record "$1" "$(status phase), verdict ${verdict:-none}, restored by the run: ${restored:-no}"
}

POD_DELETE="  fault: {type: pod-delete, gracePeriodSeconds: 0}
  blastRadius: {namespace: $DEMO, labelSelector: app=demo, maxPods: 1}"
SCALE_DOWN="  fault:
    type: scale-down
    workload: {kind: Deployment, name: demo}
    replicas: 2
  blastRadius:
    namespace: $DEMO
    workloadRef: {kind: Deployment, name: demo}
    maxPods: 1"

# Kill the run's process with no warning, while the fault is in place. Deleting the pod
# would not do: the kubelet sends SIGTERM first, and Tremor uses it to restore.
kill_test() {
  experiment trial-killed 120s "$SCALE_DOWN"
  i=0
  until [ "$(replicas)" = 2 ]; do
    i=$((i + 1)); [ $i -lt 90 ] || die "the fault never started: $(status phase) $(status message)"
    sleep 1
  done
  sleep 5
  pod=$(k -n $NS get pods -l "job-name=$(status job)" -o 'jsonpath={.items[0].metadata.name}')
  [ -n "$pod" ] || die "cannot find the run's pod"
  container=$(docker exec $NODE crictl ps -q --label "io.kubernetes.pod.name=$pod")
  pid=$(docker exec $NODE crictl inspect -o go-template --template '{{.info.pid}}' "$container")
  [ "$(replicas)" = 2 ] || die "the run ended before it could be killed"
  docker exec $NODE kill -9 "$pid"
  killed=$(date +%s)
  say "     killed the run. Waiting for the runner to undo its fault, 10 minutes at most"
  until [ "$(replicas)" = 3 ]; do
    [ $(($(date +%s) - killed)) -lt 600 ] || { record "Undone after a killed run" "NOT within 600 s"; return; }
    sleep 1
  done
  record "Undone after a killed run" "$(($(date +%s) - killed)) s"
  k -n $DEMO rollout status deploy/demo --timeout=120s >/dev/null
  # With either runner, a dead run keeps its target locked until the run would have timed
  # out, here for up to 14 minutes. The fault is undone, so do not make the next runner wait.
  for lease in $(k -n $NS get leases -o "jsonpath={.items[?(@.spec.holderIdentity=='$(status job)')].metadata.name}"); do
    k -n $NS delete lease "$lease" >/dev/null
  done
}

SELECT=app.kubernetes.io/name=tremor,app.kubernetes.io/component=runner

# Working set, the figure kubectl top shows, straight from the kubelet.
figures() {
  leader=$(k -n $NS get lease tremor-runner -o 'jsonpath={.spec.holderIdentity}')
  k get --raw "/api/v1/nodes/$NODE/proxy/stats/summary" | uv run --locked --quiet python -c '
import json, sys
leader, ns = sys.argv[1:]
for pod in json.load(sys.stdin)["pods"]:
    name = pod["podRef"]["name"]
    if pod["podRef"]["namespace"] != ns or not name.startswith("tremor-runner-"):
        continue
    used = sum(c["memory"]["workingSetBytes"] for c in pod["containers"]) / 2**20
    print("{}={:.0f}MiB".format("leader" if name in leader else "standby", used))
' "$leader" $NS | sort | tr '\n' ' '
}

measure() {
  impl=$1
  exists || die "run up first"
  mkdir -p "$OUT"; : >"$OUT/$impl.tsv"
  say "Installing the chart with the $impl runner"
  make helm-up CLUSTER=$CLUSTER RUNNER="$impl" >"$OUT/$impl-install.log" 2>&1 ||
    { tail -n 20 "$OUT/$impl-install.log"; die "the install failed. Full log: $OUT/$impl-install.log"; }
  k label namespace $DEMO "$GROUP/chaos=allowed" --overwrite >/dev/null
  # Fresh pods, so an earlier attempt does not count in the figures.
  k -n $NS rollout restart deploy/tremor-runner >/dev/null
  k -n $NS rollout status deploy/tremor-runner --timeout=180s >/dev/null
  record "Images from commit" "$COMMIT"
  record "Kubernetes" "$(k get node $NODE -o 'jsonpath={.status.nodeInfo.kubeletVersion} on kind, {.status.nodeInfo.kernelVersion}')"
  record "Runner image" "$(k -n $NS get deploy/tremor-runner -o 'jsonpath={.spec.template.spec.containers[0].image}')"

  say "Running pod-delete"
  experiment trial-pod-delete 20s "$POD_DELETE"
  finish pod-delete
  say "Running scale-down"
  experiment trial-scale-down 20s "$SCALE_DOWN"
  finish scale-down
  say "Running scale-down again, to kill it halfway"
  kill_test
  finish "The killed run"

  say "Leaving the runner idle for $IDLE_SECONDS s"
  sleep "$IDLE_SECONDS"
  record "Memory, idle" "$(figures)"
  record "Runner restarts" "$(k -n $NS get pods -l $SELECT -o 'jsonpath={.items[*].status.containerStatuses[0].restartCount}')"
  k -n $NS logs -l "app.kubernetes.io/component in (runner,recover)" --tail=-1 --prefix >"$OUT/$impl-runner.log" 2>&1 || true
  record "Log lines with error, traceback or panic" "$(grep -ciE 'error|traceback|panic' "$OUT/$impl-runner.log" || true)"
  say "Done. Everything is in $OUT"
}

results() {
  for impl in python go; do
    [ -s "$OUT/$impl.tsv" ] || { say "($impl has not run yet)"; continue; }
    say ""; say "== $impl"; cat "$OUT/$impl.tsv"
    grep -iE 'error|traceback|panic' "$OUT/$impl-runner.log" 2>/dev/null | cut -c1-240 | tail -n 5 || true
  done
}

suite() {
  case ${1:-} in python | go) ;; *) die "say which: suite python, or suite go" ;; esac
  mkdir -p "$OUT"
  TREMOR_KIND_CONTEXT=kind-$CLUSTER make e2e-helm CLUSTER=$CLUSTER RUNNER="$1" >"$OUT/$1-suite.log" 2>&1 ||
    { tail -n 30 "$OUT/$1-suite.log"; die "the suite failed. Full log: $OUT/$1-suite.log"; }
  tail -n 3 "$OUT/$1-suite.log"
}

case ${1:-} in
  check) check ;;
  up) up ;;
  python | go) measure "$1" ;;
  results) results ;;
  suite) suite "${2:-}" ;;
  down) kind delete cluster --name $CLUSTER; say "Deleted. The results are still in $OUT" ;;
  *) sed -n '2,12s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
