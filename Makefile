# Local kind workflow for the first experiment. Needs Docker, kind and kubectl.
K8S_VERSION ?= v1.37.0
CLUSTER     ?= tremor
CHAOS_MESH_VERSION ?= 2.8.10
ENVOY_GATEWAY_VERSION ?= v1.10.1
ISTIO_VERSION ?= 1.32.2
LITMUS_VERSION ?= 3.31.0
LITMUS_CORE_CHART_VERSION ?= 3.31.1
GATEWAY_API_VERSION ?= v1.6.1

NODES_CLUSTER ?= tremor-nodes

.PHONY: check psa-check kind-up demo-up chaos-mesh-up experiment experiment-chaos-mesh abort-demo e2e e2e-chaos-mesh envoy-gateway-up e2e-envoy-gateway istio-up e2e-istio litmus-operator-up litmus-up e2e-litmus kind-down \
	toxiproxy-up e2e-toxiproxy \
	kind-nodes-up nodes-demo-up e2e-nodes e2e-runtime kind-nodes-down e2e-control-plane \
	helm-lint helm-image helm-up e2e-helm e2e-steps crds console console-check go-check go-runner go-parity actionkit actionkit-check

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run tremor manifests --check
	uv run pytest

# The web pages `tremor console` serves, built into the Python package. Needs Node 22.
# Install scripts stay off: nothing here needs one.
console: console/app/node_modules
	npm --prefix console/app run build

console-check: console/app/node_modules
	npm --prefix console/app run typecheck
	npm --prefix console/app test

console/app/node_modules: console/app/package-lock.json
	npm --prefix console/app ci --ignore-scripts --no-audit --no-fund
	touch $@

# The Go runner (runner-go). Needs Go.
go-check:
	cd runner-go && test -z "$$(gofmt -l .)" && go vet ./... && go test -race ./...

go-runner:
	cd runner-go && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o bin/tremor-runner ./cmd/tremor-runner

# Every unit test of the Python runner, with the Go runner doing the same work beside it.
go-parity:
	cd runner-go && go build -o bin/parity ./cmd/parity
	TREMOR_GO_PARITY=$(CURDIR)/runner-go/bin/parity uv run pytest -q

# A client made of Steadybit's published test kits, which stands in for its agent. Needs Go.
ACTIONKIT := $(CURDIR)/tests/actionkit/bin/actionkit

actionkit:
	cd tests/actionkit && go build -o bin/actionkit .

actionkit-check: actionkit
	cd tests/actionkit && test -z "$$(gofmt -l .)" && go vet ./...
	TREMOR_ACTIONKIT=$(ACTIONKIT) uv run pytest -q tests/unit/test_steadybit_kit.py

kind-up:
	kind create cluster --name $(CLUSTER) --image kindest/node:$(K8S_VERSION) \
		--config examples/kind/cluster.yaml --wait 120s

demo-up:
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/demo-app.yaml
	kubectl --context kind-$(CLUSTER) -n tremor-demo rollout status deploy/demo --timeout=120s
	kubectl --context kind-$(CLUSTER) -n tremor-demo rollout status deploy/fragile --timeout=120s

# Chaos Mesh is only needed for --engine chaos-mesh. Needs helm.
chaos-mesh-up:
	helm repo add chaos-mesh https://charts.chaos-mesh.org
	helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
		--kube-context kind-$(CLUSTER) --namespace chaos-mesh --create-namespace \
		--version $(CHAOS_MESH_VERSION) \
		--set chaosDaemon.runtime=containerd \
		--set chaosDaemon.socketPath=/run/containerd/containerd.sock \
		--set dashboard.create=false --set controllerManager.replicaCount=1 \
		--wait --timeout 5m

# Only needed for http-delay and http-abort on a route. Needs helm.
envoy-gateway-up:
	helm upgrade --install envoy-gateway oci://docker.io/envoyproxy/gateway-helm \
		--kube-context kind-$(CLUSTER) --namespace envoy-gateway-system --create-namespace \
		--version $(ENVOY_GATEWAY_VERSION) --wait --timeout 5m
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/envoy-gateway/app.yaml
	kubectl --context kind-$(CLUSTER) -n tremor-edge rollout status deploy/shop --timeout=120s
	kubectl --context kind-$(CLUSTER) -n tremor-edge wait gateway/edge \
		--for=condition=Programmed --timeout=180s

# Only needed for http-delay and http-abort on a service. Needs curl. The ambient profile
# runs sidecars as well. Its waypoints need the Gateway API resource definitions.
ISTIOCTL := .kind/istioctl-$(ISTIO_VERSION)
ISTIO_OS := $(subst Darwin,osx,$(subst Linux,linux,$(shell uname -s)))
ISTIO_ARCH := $(subst x86_64,amd64,$(subst aarch64,arm64,$(shell uname -m)))

$(ISTIOCTL):
	mkdir -p .kind
	curl -fsSL --retry 3 -o $@.tar.gz https://github.com/istio/istio/releases/download/$(ISTIO_VERSION)/istioctl-$(ISTIO_VERSION)-$(ISTIO_OS)-$(ISTIO_ARCH).tar.gz
	tar -xzf $@.tar.gz -C .kind istioctl
	mv .kind/istioctl $@

istio-up: $(ISTIOCTL)
	kubectl --context kind-$(CLUSTER) apply --server-side -f \
		https://github.com/kubernetes-sigs/gateway-api/releases/download/$(GATEWAY_API_VERSION)/standard-install.yaml
	$(ISTIOCTL) install --context kind-$(CLUSTER) --set profile=ambient --skip-confirmation
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/istio/app.yaml
	kubectl --context kind-$(CLUSTER) -n tremor-mesh rollout status deploy/checkout --timeout=180s
	kubectl --context kind-$(CLUSTER) -n tremor-mesh rollout status deploy/storefront --timeout=180s

litmus-operator-up:
	helm upgrade --install litmus litmus-core \
		--repo https://litmuschaos.github.io/litmus-helm \
		--kube-context kind-$(CLUSTER) --namespace litmus --create-namespace \
		--version $(LITMUS_CORE_CHART_VERSION) \
		--set policies.monitoring.disabled=true --wait --timeout 5m

# Only needed for --engine litmus. Needs helm. The pods Litmus starts run as an account that
# can look up pods in tremor-demo and no further.
litmus-up: demo-up litmus-operator-up
	helm upgrade --install litmus-experiments kubernetes-chaos \
		--repo https://litmuschaos.github.io/litmus-helm \
		--kube-context kind-$(CLUSTER) --namespace litmus \
		--version $(LITMUS_VERSION) --wait --timeout 5m
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/litmus/

# A shop behind Toxiproxy, only needed for the TCP faults.
toxiproxy-up:
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/toxiproxy/app.yaml
	kubectl --context kind-$(CLUSTER) -n tremor-tcp rollout status deploy/shop --timeout=120s
	kubectl --context kind-$(CLUSTER) -n tremor-tcp rollout status deploy/toxiproxy --timeout=120s

experiment: demo-up
	uv run tremor run examples/kind/demo-pod-delete.tremor.yaml --context kind-$(CLUSTER) --yes

experiment-chaos-mesh: demo-up chaos-mesh-up
	uv run tremor run examples/kind/demo-pod-delete.tremor.yaml --engine chaos-mesh --context kind-$(CLUSTER) --yes

abort-demo: demo-up
	uv run tremor run examples/kind/fragile-pod-delete.tremor.yaml --context kind-$(CLUSTER) --yes --expect aborted

e2e: demo-up
	TREMOR_KIND=1 uv run pytest -m kind -v

e2e-chaos-mesh: demo-up chaos-mesh-up
	TREMOR_CHAOS_MESH=1 uv run pytest -m chaos_mesh -v

e2e-envoy-gateway: envoy-gateway-up
	TREMOR_ENVOY_GATEWAY=1 uv run pytest -m envoy_gateway -v

e2e-istio: istio-up
	TREMOR_ISTIO=1 uv run pytest -m istio -v

e2e-litmus: litmus-up
	TREMOR_LITMUS=1 uv run pytest -m litmus -v

# The Job that clears a TCP fault if Tremor dies runs the runner image: see helm-image.
e2e-toxiproxy: toxiproxy-up
	TREMOR_TOXIPROXY=1 TREMOR_RUNNER_IMAGE=localhost/tremor-runner:ci uv run pytest -m toxiproxy -v

# Control-plane faults stop kube-scheduler and kube-controller-manager on the kind
# control plane and restore them with docker exec. Needs docker on this host.
e2e-control-plane: demo-up
	TREMOR_KIND_CONTROL_PLANE=1 uv run pytest -m kind_control_plane -v

# The example runner pod must be admitted by a namespace enforcing Pod Security
# "restricted". A server-side dry run is enough: admission runs, nothing is pulled.
psa-check:
	kubectl --context kind-$(CLUSTER) apply -f examples/runner/namespace.yaml
	kubectl --context kind-$(CLUSTER) apply -f examples/runner/pod.yaml --dry-run=server

kind-down:
	kind delete cluster --name $(CLUSTER)

# Node faults need their own cluster with two workers (examples/kind/nodes).
kind-nodes-up:
	kind create cluster --name $(NODES_CLUSTER) --image kindest/node:$(K8S_VERSION) \
		--config examples/kind/nodes/cluster.yaml --wait 180s

nodes-demo-up:
	kubectl --context kind-$(NODES_CLUSTER) apply -f examples/kind/nodes/app.yaml
	# Restart so the pods are spread over both workers again after an earlier drain.
	kubectl --context kind-$(NODES_CLUSTER) -n tremor-nodes rollout restart deploy/web
	kubectl --context kind-$(NODES_CLUSTER) -n tremor-nodes rollout status deploy/web --timeout=180s

e2e-nodes: nodes-demo-up
	TREMOR_KIND_NODES=1 uv run pytest -m kind_nodes -v

# Runtime outage and host stress through a real chaosd on a worker of the same cluster.
# chaosd is built from the tag below, statically so it runs on the node. The stressors
# are the versions that tag bundles (hack/dependency-versions.sh there).
# Needs curl, Docker, Go and openssl.
CHAOSD_VERSION ?= v1.7.0
CHAOSD_BIN ?= $(CURDIR)/.chaosd/chaosd

$(CHAOSD_BIN):
	rm -rf $(dir $(CHAOSD_BIN))src
	git clone --depth 1 --branch $(CHAOSD_VERSION) https://github.com/chaos-mesh/chaosd $(dir $(CHAOSD_BIN))src
	cd $(dir $(CHAOSD_BIN))src && CGO_ENABLED=1 GOTOOLCHAIN=auto go build -tags netgo,osusergo \
		-ldflags '-s -w -linkmode external -extldflags -static' -o $(CHAOSD_BIN) ./cmd

STRESS_NG_VERSION ?= v0.14.02
MEMSTRESS_VERSION ?= v0.4.0
STRESS_NG_BIN := $(dir $(CHAOSD_BIN))stress-ng
MEMSTRESS_BIN := $(dir $(CHAOSD_BIN))memStress

$(STRESS_NG_BIN):
	mkdir -p $(dir $@)
	curl -fsSL --retry 3 -o $@ https://github.com/chaos-mesh/stress-ng/releases/download/$(STRESS_NG_VERSION)/stress-ng-$(shell uname -m)
	chmod 755 $@

$(MEMSTRESS_BIN):
	mkdir -p $(dir $@)
	curl -fsSL --retry 3 -o $@.tar.gz https://github.com/chaos-mesh/memStress/releases/download/$(MEMSTRESS_VERSION)/memStress_$(MEMSTRESS_VERSION)-$(shell uname -m)-linux-gnu.tar.gz
	tar -xzf $@.tar.gz -C $(dir $@) memStress
	chmod 755 $@

e2e-runtime: nodes-demo-up $(CHAOSD_BIN) $(STRESS_NG_BIN) $(MEMSTRESS_BIN)
	TREMOR_KIND_RUNTIME=1 TREMOR_CHAOSD_BIN=$(CHAOSD_BIN) uv run pytest -m kind_runtime -v

kind-nodes-down:
	kind delete cluster --name $(NODES_CLUSTER)

# The Helm chart. helm-lint needs only helm; the rest need the kind cluster from kind-up.
HELM_NAMESPACE ?= tremor-system
# A docker-archive of the runner image tagged localhost/tremor-runner:ci, for example
# from the image workflow's artifact: skopeo copy oci:out/oci:tremor-runner \
#   docker-archive:runner.tar:localhost/tremor-runner:ci
RUNNER_ARCHIVE ?= runner.tar
# python or go. The Go runner needs localhost/tremor-runner-go:ci loaded as well.
RUNNER ?= python

helm-lint:
	helm lint --strict deploy/helm/tremor --namespace $(HELM_NAMESPACE) \
		--set image.repository=ghcr.io/example/tremor-runner --set image.tag=lint

helm-image:
	kind load image-archive $(RUNNER_ARCHIVE) --name $(CLUSTER)

# The key that signs the kind test's approvals.
.kind/approver:
	mkdir -p .kind
	ssh-keygen -q -t ed25519 -N "" -C kind-test -f $@

# The bearer token the kind test polls run verdicts with.
.kind/verdict-token:
	mkdir -p .kind
	openssl rand -hex 32 > $@

# The bearer token and the certificate of the MCP pod.
.kind/mcp-token:
	mkdir -p .kind
	openssl rand -hex 32 > $@

.kind/mcp.crt:
	mkdir -p .kind
	openssl req -x509 -newkey rsa:2048 -nodes -days 7 -keyout .kind/mcp.key -out $@ \
		-subj /CN=tremor-mcp -addext subjectAltName=DNS:tremor-mcp.$(HELM_NAMESPACE).svc

# The Steadybit extension's certificate, and the one its caller proves itself with.
.kind/steadybit.crt:
	mkdir -p .kind
	openssl req -x509 -newkey rsa:2048 -nodes -days 7 -keyout .kind/steadybit.key -out $@ \
		-subj /CN=tremor-steadybit \
		-addext subjectAltName=DNS:tremor-steadybit.$(HELM_NAMESPACE).svc.cluster.local

.kind/steadybit-agent.crt:
	mkdir -p .kind
	openssl req -x509 -newkey rsa:2048 -nodes -days 7 -keyout .kind/steadybit-agent.key -out $@ \
		-subj /CN=steadybit-agent

# Installs into a namespace that enforces Pod Security "restricted", as a fork should.
helm-up: demo-up toxiproxy-up .kind/approver .kind/verdict-token .kind/mcp-token .kind/mcp.crt \
		.kind/steadybit.crt .kind/steadybit-agent.crt
	kubectl --context kind-$(CLUSTER) create namespace $(HELM_NAMESPACE) --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) create namespace litmus --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) label namespace $(HELM_NAMESPACE) --overwrite \
		pod-security.kubernetes.io/enforce=restricted pod-security.kubernetes.io/enforce-version=latest
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) apply -f tests/integration/helm/reports-claim.yaml
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) create secret generic tremor-verdict \
		--from-file=TREMOR_VERDICT_TOKEN=.kind/verdict-token --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) create secret generic tremor-mcp \
		--from-file=TREMOR_MCP_TOKEN=.kind/mcp-token --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) create secret tls tremor-mcp-tls \
		--cert=.kind/mcp.crt --key=.kind/mcp.key --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) create secret tls tremor-steadybit-tls \
		--cert=.kind/steadybit.crt --key=.kind/steadybit.key --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	kubectl --context kind-$(CLUSTER) -n $(HELM_NAMESPACE) create secret generic steadybit-agent-ca \
		--from-file=ca.crt=.kind/steadybit-agent.crt --dry-run=client -o yaml | \
		kubectl --context kind-$(CLUSTER) apply -f -
	sed "s|APPROVER_PUBLIC_KEY|$$(cat .kind/approver.pub)|" \
		tests/integration/helm/tool-config.yaml > .kind/tool-config.yaml
	helm upgrade --install tremor deploy/helm/tremor --kube-context kind-$(CLUSTER) \
		--namespace $(HELM_NAMESPACE) -f tests/integration/helm/values-kind.yaml \
		--set-file config.toolConfig=.kind/tool-config.yaml \
		--set runner.implementation=$(RUNNER) --set runner.goImage.tag=ci --wait --timeout 5m

e2e-helm: helm-up actionkit
	TREMOR_KIND_HELM=1 TREMOR_ACTIONKIT=$(ACTIONKIT) TREMOR_KIND_RUNNER=$(RUNNER) TREMOR_OWNER=tremor-ci uv run pytest -m kind_helm -v

# Tremor runs as steps of a real Chaos Mesh Workflow and a real LitmusChaos ChaosEngine.
e2e-steps: helm-up chaos-mesh-up litmus-operator-up
	TREMOR_PLATFORM_STEPS=1 TREMOR_OWNER=tremor-ci uv run pytest -m platform_steps -v

# Regenerate the CRDs from src/tremor/resources.py, for kubectl and for the chart.
crds:
	uv run tremor manifests
