# Local kind workflow for the first experiment. Needs Docker, kind and kubectl.
K8S_VERSION ?= v1.37.0
CLUSTER     ?= tremor
CHAOS_MESH_VERSION ?= 2.8.10

NODES_CLUSTER ?= tremor-nodes

.PHONY: check psa-check kind-up demo-up chaos-mesh-up experiment experiment-chaos-mesh abort-demo e2e e2e-chaos-mesh kind-down \
	kind-nodes-up nodes-demo-up e2e-nodes kind-nodes-down e2e-control-plane

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run tremor manifests --check
	uv run pytest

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

kind-nodes-down:
	kind delete cluster --name $(NODES_CLUSTER)
