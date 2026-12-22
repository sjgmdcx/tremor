# Live platform and vendor tests

These suites run Tremor against real clusters, AWS and Komodor, to check what fakes and kind cannot. They act on accounts you own and some of it costs money, so nothing here runs unless you ask for it by name.

**Status: none of the live suites has been run yet.** What each one would prove is listed below. Until someone runs it, treat that row as unverified. The cluster checks and the chaosd stress check do run in CI on kind, so the test code itself is exercised.

## Rules

- A suite runs only when `TREMOR_LIVE_SUITES` names it, for example `TREMOR_LIVE_SUITES=eks,fis`. There is no `all`. Naming a suite accepts its cost.
- No suite runs in CI (`CI` or `GITHUB_ACTIONS` set), even when it is named.
- A named suite with a missing setting fails. It does not skip, so a run that checked nothing cannot look like a pass.
- Use a cluster and an account that exist for testing. Never production.

## What each suite needs

| Suite | Settings | Marker |
| --- | --- | --- |
| `eks`, `gke`, `aks`, `openshift` | `TREMOR_LIVE_<SUITE>_CONTEXT`, a kubeconfig context. Optional `TREMOR_LIVE_<SUITE>_NODE`, a node to cordon and drain | `live_eks` and so on |
| `aws-vm` | `TREMOR_LIVE_AWS_REGION`, `TREMOR_LIVE_AWS_VM_INSTANCE`. Optional `TREMOR_LIVE_AWS_VM_CONTEXT`, if the instance is a node | `live_aws_vm` |
| `fis` | `TREMOR_LIVE_AWS_REGION`, `TREMOR_LIVE_FIS_TEMPLATE`, `TREMOR_LIVE_FIS_QUEUE_URL`. Optional `TREMOR_LIVE_FIS_ROLE_ARN`, the role `tremor fis` should run as | `live_fis` |
| `chaosd` | `TREMOR_LIVE_CHAOSD_CONTEXT`, `TREMOR_LIVE_CHAOSD_NODE`, `TREMOR_LIVE_CHAOSD_CONFIG`, a tool config file with a `chaosd` section | `live_chaosd` |
| `komodor` | `TREMOR_LIVE_KOMODOR_URL`, `TREMOR_KOMODOR_API_KEY` | `live_komodor` |

AWS credentials come from the usual AWS sources. The AWS suites need boto3, and so does `eks` when it has a node. boto3 is not a Tremor dependency, so add it for the run:

```sh
export TREMOR_LIVE_SUITES=eks
export TREMOR_LIVE_EKS_CONTEXT=my-test-cluster
uv run --with boto3 pytest tests/live -m live_eks -v
```

A node must carry the label `<API group>/chaos=allowed` before any suite touches it:

```sh
kubectl label node NODE tremor.<owner>.github.io/chaos=allowed
```

## What each suite does, and what it leaves behind

| Suite | Checks | Changes and cost |
| --- | --- | --- |
| Platforms | The context is the platform you said. Sign-in through your kubeconfig. `pod-delete`, and `tremor recover` after a killed run. The runner pod's security context is admitted for an unprivileged account. `control-plane-stop` is refused. With a node: cordon, drain, and that `node-stop` is refused | A namespace `tremor-live-<random>` with two tiny pods, deleted at the end. With a node, that node is cordoned and drained of the suite's own pods only. No cloud resources are created, but an autoscaler may add a node |
| `aws-vm` | The EC2 calls, the states they return and `tremor recover`'s start step. With a context, a whole `node-stop` run | Stops and starts one instance. Anything on its instance store is lost |
| `fis` | The real EventBridge event is understood, and a refuted run stops the experiment, as the runner role if you name it | Starts one FIS experiment, billed per action-minute, and stops the instances tagged `tremor-chaos=test` |
| `chaosd` | The kubelet sees CPU and memory load arrive, and sees it go after restore | One worker at 80 percent CPU, then 256 MiB of memory, a minute each |
| `komodor` | Your endpoint accepts an event and refuses a wrong key | One custom event named `tremor-live-check`. Look for it in Komodor: the test cannot see whether it is shown |

If a fault is still open when a cluster suite ends, the suite fails, keeps its namespace, which holds the [fault ledger](../README.md#fault-ledger-and-recovery), and prints the `tremor recover` command to run.

The AWS suites touch only what is tagged `tremor-chaos=test`, and `fis` refuses a template that does anything but stop such instances and start them again. The builds in [tremor-test-infrastructure](https://github.com/sjgmdcx/tremor-test-infrastructure) create both the instance and the template. Their outputs `test_instance_id`, `experiment_template_id`, `state_change_queue_url` and `tremor_runner_role_arn` (Terraform names) are the settings above. Both suites start the instance again at the end, but if the test process is killed, check it yourself. Destroy the stack when you have finished.

## Permissions

- **Cluster suites:** create and delete a namespace and what is in it, bind the `edit` role there, impersonate a service account, and list nodes and namespaces. With a node, patch nodes and evict pods. `chaosd` also needs `get` on `nodes/proxy`. A test cluster's administrator has all of these.
- **`aws-vm`:** `ec2:DescribeInstances`, `ec2:StopInstances`, `ec2:StartInstances`.
- **`fis`:** the same, plus `fis:GetExperimentTemplate`, `fis:StartExperiment`, `fis:GetExperiment`, `fis:StopExperiment`, and `sqs:ReceiveMessage` and `sqs:DeleteMessage` on the queue. `sts:AssumeRole` if you name a role.

## Platform notes

These come from vendor documentation and Tremor's source, not from a run.

- **EKS.** `node-stop` refuses nodes from managed node groups, Auto Scaling groups and Karpenter. For a full `node-stop` run, `aws-vm` needs a self-managed node on an instance outside any Auto Scaling group.
- **GKE Autopilot.** Google manages the nodes, so leave `TREMOR_LIVE_GKE_NODE` unset.
- **GKE and AKS.** There is no VM adapter, so `node-stop` is refused.
- **OpenShift.** The runner image has a fixed user ID, which the default `restricted-v2` constraint refuses. The suite grants its service account `nonroot-v2`, and an installation of the chart needs the same for the `tremor-runner` and `tremor-job` accounts. Nothing refuses `node-stop` on OpenShift machines in AWS, so check that no MachineHealthCheck would replace the node.
