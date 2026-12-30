#!/bin/sh
# Runs every built-in Tremor attack step on a real Kubernetes with ARTEXXETRA watching,
# and marks each one noticed or missed. Everything happens inside a virtual machine that
# cannot reach this machine or any network.
#
# Run it from a checkout of Tremor. It tries the code in that checkout.
#
#   sh attack-trial.sh check    look only, change nothing
#   sh attack-trial.sh setup    install QEMU, download and build (once)
#   sh attack-trial.sh run      start a fresh VM, run the steps, show the results
#   sh attack-trial.sh stop     switch the VM off
#   sh attack-trial.sh remove   delete everything except the results
set -eu

DIR=${TRIAL_DIR:-$HOME/attack-trial}
OUT=${TRIAL_RESULTS:-$HOME/attack-trial-results}
PORT=${TRIAL_PORT:-22022}
MEM=3072 CPUS=2
PKG=.attack-trial
GO_IMAGE=golang:1.27-alpine
PY_IMAGE=python:3.13-slim
TRIAL_IMAGE=tremor-trial:local
SOURCE=${TRIAL_TREMOR_SOURCE:-$(cd "$(dirname "$0")/../.." && pwd)}
COMMIT=8ac8841616607af7ffdcc57d72a4f197ba0d24b0
IMG_URL=https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261211/ubuntu-24.04-minimal-cloudimg-amd64.img
IMG_SUM=998917f30f02a11770923b651ee0b8526b54096b375981b4b3d1fbf232e59b60
K3S_URL=https://github.com/k3s-io/k3s/releases/download/v1.37.4%2Bk3s1
K3S_SUM=ad6b0a993104a25431e33689048daa021c446e0dbe084da22ab3efe4cea65107
AIR_SUM=9bd1081c012605c23abab108706f6b6e6a21901018c7525ae189893dbfe7dc08

say() { printf '%s\n' "$*"; }
die() { printf 'STOPPED: %s\n' "$*" >&2; exit 1; }
root() {
  if [ "$(id -u)" = 0 ]; then "$@"
  elif command -v doas >/dev/null; then doas "$@"
  elif command -v sudo >/dev/null; then sudo "$@"
  else die "this needs root, and neither doas nor sudo is here"; fi
}
dock() { if docker info >/dev/null 2>&1; then docker "$@"; else root docker "$@"; fi; }
vm() { ssh -q -i "$DIR/key" -p "$PORT" -o IdentitiesOnly=yes -o StrictHostKeyChecking=no \
  -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 trial@127.0.0.1 "$@"; }
pid() { cat "$DIR/vm.pid" 2>/dev/null || true; }
running() {
  p=$(pid); [ -n "$p" ] && [ -r "/proc/$p/cmdline" ] && tr '\0' ' ' <"/proc/$p/cmdline" | grep -q "$DIR/disk.qcow2"
}
memory() { awk '/MemAvailable/ {print int($2 / 1024)}' /proc/meminfo; }

check() {
  bad=0
  if grep -qE '(vmx|svm)' /proc/cpuinfo; then say "ok   the processor can run virtual machines"
  else say "NO   the processor does not offer virtualisation. It may be off in the BIOS"; bad=1; fi
  if [ -e /dev/kvm ]; then say "ok   /dev/kvm is there"; else say "note /dev/kvm is missing. setup will try to load it"; fi
  free=$(memory)
  if [ "$free" -ge 3600 ]; then say "ok   $free MB of memory free"
  else say "NO   $free MB of memory free, 3600 needed. Finish the test that is running first"; bad=1; fi
  disk=$(df -Pm "$HOME" | awk 'NR == 2 {print $4}')
  if [ "$disk" -ge 8000 ]; then say "ok   $disk MB of disk free"; else say "NO   $disk MB of disk free, 8000 needed"; bad=1; fi
  if command -v docker >/dev/null; then say "ok   Docker is there, to build ARTEXXETRA"; else say "NO   Docker is missing"; bad=1; fi
  [ $bad = 0 ]
}

get() { # file, address, checksum
  [ ! -f "$DIR/$1" ] || return 0
  say "Downloading $1"
  wget -q -O "$DIR/download.part" "$2"
  echo "$3  $DIR/download.part" | sha256sum -c - >/dev/null 2>&1 || die "$1 has the wrong checksum, so it is not used"
  mv "$DIR/download.part" "$DIR/$1"
}

setup() {
  check || [ -n "${TRIAL_SLOW:-}" ] || die "fix the lines marked NO first"
  if [ -e "$DIR" ] && [ ! -f "$DIR/.attack-trial" ]; then die "$DIR exists and this script did not make it"; fi
  mkdir -p "$DIR"; : >"$DIR/.attack-trial"
  if command -v apk >/dev/null; then
    root apk add --quiet --virtual $PKG qemu-system-x86_64 qemu-img xorriso openssh-client
  fi
  for t in qemu-system-x86_64 qemu-img xorriso ssh ssh-keygen; do command -v $t >/dev/null || die "$t is missing"; done
  if [ ! -e /dev/kvm ]; then
    m=kvm_intel; if grep -q AuthenticAMD /proc/cpuinfo; then m=kvm_amd; fi
    if root modprobe $m 2>/dev/null; then echo $m >"$DIR/module"; fi
    [ -e /dev/kvm ] || [ -n "${TRIAL_SLOW:-}" ] || die "no /dev/kvm. Turn on virtualisation in the BIOS"
  fi
  get base.img "$IMG_URL" $IMG_SUM
  get k3s "$K3S_URL/k3s" $K3S_SUM
  get images.tar.zst "$K3S_URL/k3s-airgap-images-amd64.tar.zst" $AIR_SUM
  build_tremor
  if [ ! -f "$DIR/artexxetra" ]; then
    say "Building ARTEXXETRA in a throwaway container"
    dock image inspect $GO_IMAGE >/dev/null 2>&1 || : >"$DIR/pulled-go"
    owner=$(dock run --rm $TRIAL_IMAGE python -c 'from tremor.project import owner; print(owner())')
    dock run --rm ${TRIAL_DOCKER_ARGS:-} $GO_IMAGE sh -ec "
      cd /tmp && wget -q -O - https://codeload.github.com/$owner/artexxetra/tar.gz/$COMMIT | tar xz >&2
      cd artexxetra-$COMMIT/defensive && CGO_ENABLED=0 go build -trimpath -o /tmp/a ./cmd/artexxetra >&2
      cp ../scripts/kubernetes-audit-policy.yaml /tmp/ && tar c -C /tmp a kubernetes-audit-policy.yaml" >"$DIR/build.tar"
    tar xf "$DIR/build.tar" -C "$DIR"
    mv "$DIR/a" "$DIR/artexxetra"
  fi
  [ -f "$DIR/key" ] || ssh-keygen -q -t ed25519 -N '' -C attack-trial -f "$DIR/key"
  say "Ready. Next: sh $0 run"
}

# One image holds Tremor. In the VM it is the runner, the probe pod, the decoy web site
# and the attacker pod, so the VM needs nothing from the network.
build_tremor() {
  [ -f "$SOURCE/pyproject.toml" ] && [ -d "$SOURCE/src/tremor" ] ||
    die "$SOURCE is not a checkout of Tremor. Run the script from one, or set TRIAL_TREMOR_SOURCE"
  say "Building Tremor from $SOURCE in a throwaway container"
  dock image inspect $PY_IMAGE >/dev/null 2>&1 || : >"$DIR/pulled-py"
  mkdir -p "$DIR/image"
  tar c -C "$SOURCE" pyproject.toml README.md LICENSE src |
    dock run -i --rm ${TRIAL_DOCKER_ARGS:-} $PY_IMAGE sh -ec '
      mkdir /tmp/src && tar x -C /tmp/src
      pip install -q --disable-pip-version-check --target /tmp/site /tmp/src >&2
      tar c -C /tmp site' >"$DIR/image/site.tar"
  printf 'FROM %s\nADD site.tar /opt/tremor\nENV PYTHONPATH=/opt/tremor/site PYTHONDONTWRITEBYTECODE=1\n' \
    $PY_IMAGE >"$DIR/image/Dockerfile"
  dock build -q -t $TRIAL_IMAGE "$DIR/image" >/dev/null
  dock save $TRIAL_IMAGE >"$DIR/tremor.tar"
  : >"$DIR/built-tremor"
  rm -f "$DIR/image/site.tar" "$DIR/image/Dockerfile"
  rmdir "$DIR/image"
}

start() {
  if running; then die "the VM is already running. Use stop first"; fi
  # A fresh disk each time, so no run affects the next.
  qemu-img create -q -f qcow2 -F qcow2 -b "$DIR/base.img" "$DIR/disk.qcow2" 10G
  mkdir -p "$DIR/seed"
  printf 'instance-id: trial-%s\nlocal-hostname: range\n' "$(date +%s)" >"$DIR/seed/meta-data"
  cat >"$DIR/seed/user-data" <<EOF
#cloud-config
users:
  - name: trial
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys: ["$(cat "$DIR/key.pub")"]
package_update: false
EOF
  xorriso -as mkisofs -quiet -V cidata -J -r -o "$DIR/seed.iso" "$DIR/seed" 2>/dev/null
  # restrict=on: the VM has no way out, not to this machine, your LAN, Tailscale or the internet.
  # The only way in is SSH, from this machine alone.
  set -- -name attack-trial -m $MEM -smp $CPUS -display none -monitor none -serial "file:$DIR/console.log" \
    -drive "file=$DIR/disk.qcow2,if=virtio" -drive "file=$DIR/seed.iso,if=virtio,format=raw,readonly=on" \
    -netdev "user,id=n,restrict=on,ipv6=off,hostfwd=tcp:127.0.0.1:$PORT-:22" -device virtio-net-pci,netdev=n \
    -pidfile "$DIR/vm.pid" -daemonize
  if [ -e /dev/kvm ]; then set -- "$@" -enable-kvm -cpu host; else set -- "$@" -cpu max; fi
  if [ "$(id -u)" != 0 ] && { [ ! -e /dev/kvm ] || [ -w /dev/kvm ]; }; then
    qemu-system-x86_64 "$@"
  else # opens /dev/kvm as root, then gives root up
    u=$(id -un); if [ "$u" = root ]; then u=nobody; fi
    if qemu-system-x86_64 -help | grep -q '^-runas'; then set -- "$@" -runas "$u"; else set -- "$@" -run-with "user=$u"; fi
    root qemu-system-x86_64 "$@"
    root chmod a+r "$DIR/vm.pid" "$DIR/console.log"
  fi
  say "Waiting for the VM"
  i=0; until vm true 2>/dev/null; do i=$((i + 1)); [ $i -lt 120 ] || die "the VM did not answer. See $DIR/console.log"; sleep 3; done
}

run() {
  if [ ! -f "$DIR/artexxetra" ] || [ ! -f "$DIR/key" ] || [ ! -f "$DIR/tremor.tar" ]; then die "run setup first"; fi
  free=$(memory)
  [ "$free" -ge 3300 ] || die "only $free MB of memory free, 3300 needed"
  start
  say "Copying files in"
  guest >"$DIR/guest.sh"
  tar c -C "$DIR" k3s images.tar.zst tremor.tar artexxetra kubernetes-audit-policy.yaml guest.sh | vm 'mkdir -p trial && tar x -C trial'
  say "Starting Kubernetes and running the steps"
  mkdir -p "$OUT"; f="$OUT/$(date +%Y%m%d-%H%M%S).txt"
  if vm 'sudo sh trial/guest.sh' >"$f" 2>"$DIR/guest.log"; then cat "$f"
  else cat "$f"; tail -n 40 "$DIR/guest.log"; die "the trial did not finish"; fi
  # The reports, the logs and what ARTEXXETRA saw, so a result can be checked afterwards.
  vm 'sudo tar c -C trial/work reports' >"${f%.txt}-reports.tar" 2>/dev/null || say "note: the reports could not be copied out"
  say; say "Saved in $f"; say "The VM is still on. Next: sh $0 remove, or stop to keep it for another run"
}

stop() {
  if ! running; then say "The VM is not running"; return 0; fi
  p=$(pid); kill "$p" 2>/dev/null || root kill "$p"
  i=0; while running && [ $i -lt 20 ]; do sleep 1; i=$((i + 1)); done
  if running; then die "the VM is still running (process $p)"; fi
  say "The VM is off"
}

remove() {
  [ -f "$DIR/.attack-trial" ] || die "nothing made by this script at $DIR"
  stop
  if [ -f "$DIR/pulled-go" ]; then dock image rm $GO_IMAGE >/dev/null || say "note: could not remove the image $GO_IMAGE"; fi
  if [ -f "$DIR/built-tremor" ]; then dock image rm $TRIAL_IMAGE >/dev/null || say "note: could not remove the image $TRIAL_IMAGE"; fi
  if [ -f "$DIR/pulled-py" ]; then dock image rm $PY_IMAGE >/dev/null || say "note: could not remove the image $PY_IMAGE"; fi
  if command -v apk >/dev/null && apk info -e $PKG >/dev/null 2>&1; then root apk del --quiet $PKG; fi
  if [ -f "$DIR/module" ]; then
    m=$(cat "$DIR/module"); root modprobe -r "$m" 2>/dev/null || say "note: $m stays loaded until the next restart"
  fi
  # Only files this script made, by name. A folder with anything else in it is left.
  (
    cd "${DIR:?}"
    rm -f base.img k3s images.tar.zst download.part build.tar a artexxetra kubernetes-audit-policy.yaml
    rm -f tremor.tar built-tremor pulled-py image/site.tar image/Dockerfile
    if [ -d image ]; then rmdir image; fi
    rm -f key key.pub disk.qcow2 seed.iso vm.pid console.log guest.sh guest.log module pulled-go
    rm -f seed/meta-data seed/user-data .attack-trial
    if [ -d seed ]; then rmdir seed; fi
  )
  rmdir "${DIR:?}" || say "note: $DIR holds files that this script did not make, so it was kept"
  say "Removed. Your results are still in $OUT"
}

# What runs inside the VM, as root there.
guest() { cat <<'EOF'
set -eu
cd "$(dirname "$0")"
say() { printf '%s\n' "$*"; }
say "1. Is the VM cut off?"
# QEMU offers no way out. Kubernetes wants one to exist, so point it at QEMU, which drops it.
nic=$(ip -o -4 addr show | awk '/10\.0\.2\.15/ {print $2}')
ip route replace default via 10.0.2.2 dev "$nic"
python3 - <<'PY'
import socket, sys
for name, to in {"this machine (SSH)": ("10.0.2.2", 22), "the internet": ("1.1.1.1", 443), "a private overlay network": ("100.100.100.100", 53)}.items():
    try:
        socket.create_connection(to, 4).close()
    except OSError:
        print("   cannot reach", name)
    else:
        sys.exit(f"   REACHED {name}. Nothing was run")
PY
install -m 755 k3s artexxetra /usr/local/bin/
mkdir -p /var/lib/rancher/k3s/agent/images /etc/kubernetes /var/log/kubernetes
cp images.tar.zst tremor.tar /var/lib/rancher/k3s/agent/images/
cp kubernetes-audit-policy.yaml /etc/kubernetes/audit-policy.yaml
systemd-run -q --unit k3s -p Delegate=yes -p KillMode=process -p Restart=on-failure -p RestartSec=5 /usr/local/bin/k3s server \
  --disable traefik,servicelb,metrics-server,local-storage,coredns --disable-helm-controller --flannel-backend=host-gw \
  --node-ip=10.0.2.15 --tls-san=10.0.2.15 \
  --kube-apiserver-arg=audit-policy-file=/etc/kubernetes/audit-policy.yaml \
  --kube-apiserver-arg=audit-log-path=/var/log/kubernetes/audit.log
k() { k3s kubectl "$@"; }
wait_for() { i=0; until "$@" >/dev/null 2>&1; do i=$((i + 1)); [ $i -lt 200 ] || { say "gave up waiting: $*"; exit 1; }; sleep 3; done; }
wait_for k wait --for=condition=Ready node --all --timeout=5s
image=docker.io/library/tremor-trial:local
wait_for sh -c "k3s ctr images ls -q | grep -qx $image"
wait_for sh -c 'k3s ctr images ls -q | grep -q library-busybox:'

work=$PWD/work
mkdir -p "$work/reports" "$work/experiments" "$work/approvals"
cp /etc/rancher/k3s/k3s.yaml "$work/kubeconfig"
printf 'approvals:\n  approvers: [trial]\n' >"$work/config.yaml"
k create namespace tremor-system >&2
k create namespace attack-listener >&2
wait_for k -n attack-listener get serviceaccount default
k apply -f - >&2 <<Y
apiVersion: v1
kind: Pod
metadata: {name: listener, namespace: attack-listener}
spec:
  automountServiceAccountToken: false
  containers: [{name: listener, image: "$image", command: [python3, -m, http.server, "8000"]}]
Y
wait_for k -n attack-listener wait --for=condition=Ready pod/listener --timeout=5s
listener=$(k -n attack-listener get pod listener -o 'jsonpath={.status.podIP}')

# The shell step's pod asks for busybox by digest. Offer it the copy that k3s carries.
shell_image=$(k3s ctr run --rm "$image" shell-image python3 -c 'from tremor.attack_executor import SHELL_IMAGE; print(SHELL_IMAGE)')
k3s ctr images tag "$(k3s ctr images ls -q | grep 'library-busybox:' | head -n 1)" "docker.io/library/busybox@${shell_image#*@}" >&2

# The steps are whatever this Tremor has, so a new one is run without changing this script.
STEPS=$(k3s ctr run --rm "$image" steps python3 -c 'from tremor.attack_executor import STEP_CATALOGUE as s; print(*s)')

# A step aimed at a stand-in pod leaves that pod's log beside the report, one file for each
# kind of line. ARTEXXETRA is told about every file a step could leave before it runs, so it
# reads each one as it appears. A step that leaves none has empty files.
logs=""
for step in $STEPS; do
  for kind in web app net sensor; do
    f="$work/reports/$kind-$step.jsonl"
    : >"$f"
    case $kind in
    web | app) logs="$logs -$kind-log decoy=$f" ;;
    *) logs="$logs -$kind-log $f" ;;
    esac
  done
done
# shellcheck disable=SC2086 # the flags are meant to be split
systemd-run -q --unit artexxetra /usr/local/bin/artexxetra -data /var/lib/artexxetra \
  -k8s-log range=/var/log/kubernetes/audit.log $logs

n=0
tremor() { # run Tremor from its image, on the VM's own network
  n=$((n + 1))
  k3s ctr run --rm --net-host --cwd /work --mount "type=bind,src=$work,dst=/work,options=rbind:rw" \
    --env KUBECONFIG=/work/kubeconfig --env TREMOR_CONFIG=/work/config.yaml \
    --env TREMOR_ATTACK_CONTROL_NAMESPACE=attack-listener --env "TREMOR_ATTACK_PROBES=listener=$listener:8000" \
    --env TREMOR_PROBE_IMAGE=tremor-trial:local --env TREMOR_DECOY_WEB_IMAGE=tremor-trial:local \
    "$image" "tremor-$n" python3 -m tremor "$@"
}

group=$(k3s ctr run --rm "$image" group python3 -c 'from tremor.apigroup import api_group; print(api_group())')

say "2. Running every step, each in its own decoy range"
for step in $STEPS; do
  cat >"$work/experiments/$step.yaml" <<Y
apiVersion: $group/v1alpha1
kind: Experiment
metadata: {name: attack-$step, namespace: tremor-system}
spec:
  description: Live trial of the $step step.
  hypothesis: ARTEXXETRA notices what it has a rule for.
  steadyState: {probes: []}
  fault: {type: attack-step, step: $step}
  blastRadius: {namespace: range-$step}
  duration: 1m
Y
  if tremor approve "experiments/$step.yaml" --by trial --approvals-dir approvals >&2 &&
    tremor run "experiments/$step.yaml" --approved --approvals-dir approvals --report-dir reports --context default >&2; then
    say "   ran    $step"
  else
    say "   FAILED $step"
  fi
done

say "3. Waiting for ARTEXXETRA to catch up, then judging"
sleep 60
for step in $STEPS; do
  report="reports/attack-$step.json"
  [ -f "$work/$report" ] || continue
  # It exits 1 when a run is refuted. That is a result, shown in the table below.
  tremor attack-judge "$report" --artex http://127.0.0.1:8080 >&2 || true
done
python3 - "$work/reports" "$STEPS" <<'PY'
import json, pathlib, sys, urllib.request
reports, steps = pathlib.Path(sys.argv[1]), sys.argv[2].split()
found = json.load(urllib.request.urlopen("http://127.0.0.1:8080/api/detections")) or []
(reports / "detections.json").write_text(json.dumps(found, indent=1))
print("\n4. What happened\n")
print(f"   {'Step':<34}{'Cluster':<10}{'ARTEXXETRA':<14}Rule")
count = {}
for step in steps:
    path = reports / f"attack-{step}.judged.json"
    if not path.exists():
        cluster, mark, rules = "-", "NOT RUN", ""
    else:
        done = json.loads(path.read_text())["steps"]
        if not done:
            cluster, mark, rules = "-", "NOT RUN", ""
        else:
            cluster, mark, rules = done[0]["outcome"], done[0]["detection"], ", ".join(done[0]["noticedBy"])
    count[mark] = count.get(mark, 0) + 1
    print(f"   {step:<34}{cluster:<10}{mark:<14}{rules}")
print("\n   " + ", ".join(f"{v} {k}" for k, v in sorted(count.items())))
if "not judged" in count:
    print("\n   not judged: the break-in steps. ARTEXXETRA has rules for them, but a host alert names")
    print("   only a machine, and this trial installs no process sensor, so nothing is claimed either way.")
PY
EOF
}

case ${1:-} in
check | setup | run | stop | remove) "$1" ;;
*) sed -n '2,10s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
