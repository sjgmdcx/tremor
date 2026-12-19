# Local kind workflow for the first experiment. Needs Docker, kind and kubectl.
K8S_VERSION ?= v1.37.0
CLUSTER     ?= tremor

.PHONY: check kind-up demo-up experiment e2e kind-down

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest

kind-up:
	kind create cluster --name $(CLUSTER) --image kindest/node:$(K8S_VERSION) --wait 120s

demo-up:
	kubectl --context kind-$(CLUSTER) apply -f examples/kind/demo-app.yaml
	kubectl --context kind-$(CLUSTER) -n tremor-demo rollout status deploy/demo --timeout=120s

experiment: demo-up
	uv run tremor run examples/kind/demo-pod-delete.tremor.yaml --context kind-$(CLUSTER) --yes

e2e: demo-up
	TREMOR_KIND=1 uv run pytest -m kind -v

kind-down:
	kind delete cluster --name $(CLUSTER)
