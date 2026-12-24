# Moving from kube-monkey

[kube-monkey](https://github.com/asobti/kube-monkey) deletes pods of labelled workloads at random times on weekdays. Tremor does that with a [random schedule](runner.md#random-times), and adds what kube-monkey does not do: each kill checks the service first, watches it afterwards, respects PodDisruptionBudgets and the kill switch, and leaves a report.

`tremor kube-monkey` reads the labels you already have and writes one experiment for each workload:

```sh
kubectl get deployments,statefulsets,daemonsets -A -o yaml \
  | tremor kube-monkey - --start 10:00 --end 16:00 --time-zone Europe/Dublin
```

It also takes manifest files instead of `-`. It contacts no cluster itself and never overwrites a file. The files go to `experiments/NAMESPACE/WORKLOAD/loses-pods-at-random.yaml`, and the output lists the Helm values and namespace labels the in-cluster runner needs.

## What each label becomes

| kube-monkey label | In the experiment |
| --- | --- |
| `enabled: enabled` | `blastRadius.optInLabel: kube-monkey/enabled=enabled`, or the `identifier` label if the pods have only that one |
| `mtbf: "3"` | `schedule.random.oneDayIn: 3`: one weekday in three, on average |
| No `kill-mode` | `maxPods: 1` |
| `kill-mode: fixed` | `maxPods`, from `kill-value` |
| `kill-mode: fixed-percent` | `percent`, from `kill-value`, rounded down |
| `kill-mode: random-max-percent` | `percent` at the upper limit. Tremor hits a share exactly, so this kills more on average. Lower it if that is too much |
| `kill-mode: kill-all` | Left out |

A workload is left out, with the reason, if a run would take every pod it has, if it has one replica, no replica count or more than 10 pods to kill, if it is a DaemonSet, or if a label cannot be read. The command then exits 1. The window and the time zone come from the options, because kube-monkey keeps those in its own config and not in labels.

## What is different afterwards

- **The labels are read once.** kube-monkey looks at them every day. Here, `mtbf` and the kill mode become part of a file that somebody approves, so changing the label later changes nothing. Edit the experiment and approve it again.
- **Opting out stays live.** Take the opt-in label out of the pod template and the next run touches nothing. Removing it only from the Deployment's own labels does not opt out.
- **Two replicas or more.** Losing the only pod is an outage by design. Write an experiment by hand if that is what you want to test.

## The move

1. Run the command, read each file, and add a probe for what your users see. The generated one only counts available replicas.
2. Commit the files and [approve](approvals.md) them. One approval covers every run on the schedule.
3. Uninstall kube-monkey before the first approval reaches the cluster, or both will kill pods.

## Tested

The conversion is tested on manifests written from kube-monkey's documentation, not on a cluster that ran kube-monkey. CI runs a random schedule on kind, with labels of its own.
