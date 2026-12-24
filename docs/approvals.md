# Approvals

An approval says that a person agreed to one exact version of an experiment. In the cluster it also has to prove who that person is. The runner and the run Job accept an `ExperimentApproval` only if someone in `approvals.approvers` signed it, either with their own SSH key or by signing in to the [console](console.md#sign-in).

On your own machine, `tremor approve --by NAME` and `tremor run --approved` work without a signature. There the name is a claim, and reports show it as "a name only, not authenticated".

## Set up approvers

```yaml
# config/tremor.yaml
approvals:
  approvers:
    - name: alice
      sshKeys:                     # lines from alice's .pub files
        - ssh-ed25519 AAAA... alice@laptop
    - name: bob
      signIn: bob@acme.example     # how the identity provider names bob
  fourEyes: false
  validHours: 168
  consoleKey: ssh-ed25519 AAAA...  # only for approving in the console
```

| Key | Meaning |
| --- | --- |
| `sshKeys` | Public keys that sign for this person: Ed25519, ECDSA (nistp256, 384, 521), or RSA of 2048 bits or more |
| `signIn` | Lets this person approve in the console once they have signed in as this |
| `fourEyes` | Two different people on the list must sign each approval |
| `validHours` | How long after signing an approval may still start a run. The default is a week. A [schedule's](runner.md#schedules) approval does not age |
| `consoleKey` | The public half of the key the console signs with |

A bare name in the list still works for `tremor approve --by`, and cannot approve in the cluster. `tremor config check` lists how each person can sign.

Whoever can change the tool config can add an approver, so review changes to it as you would review access to the cluster.

## Approve with an SSH key

```sh
tremor approve experiment.yaml --as-resource --by alice --namespace tremor-system \
  --sign-with ~/.ssh/id_ed25519 > approval.yaml
kubectl apply -f approval.yaml     # or commit it, for Flux or Argo CD to apply
```

`--sign-with` takes a private key, or a `.pub` file whose key is in your SSH agent. It runs `ssh-keygen`, which asks for the passphrase if there is one. Tremor never reads the private key.

## Two people

With `fourEyes: true` the first signature leaves the approval `Pending`. The second person reviews the same experiment and adds theirs to the same file:

```sh
tremor approve experiment.yaml --as-resource --by bob \
  --sign-with ~/.ssh/id_ed25519 --countersign approval.yaml
kubectl apply -f approval.yaml
```

They can also press Approve in the console. The rule counts approvers, not authors. Tremor cannot tell who wrote an experiment, so it does not stop an author from being one of the two. Branch protection does that.

## Runs on demand

`--on-demand-runs 10 --until 2027-03-31` signs an approval for 10 runs that other tools may ask for until that date. It starts nothing itself. See [Run requests](run-requests.md).

## What is checked

The runner checks before it creates a Job, so that you hear of a problem early. The Job checks again before it injects, and that is the check that counts. Each time:

1. The spec hash matches the Experiment as it is now.
2. Every signature is by someone on the list, with a key listed for them or the console's key for someone with `signIn`.
3. The signature covers this approval's name, experiment, hash, note, time and limits for runs on demand.
4. It is not older than `validHours`, or past `until` if it is for runs on demand, nor dated more than five minutes ahead.
5. There are two different signers, if `fourEyes` is on.

An approval that fails is `Refused` and the reason is in its status. One bad signature refuses the approval, even beside good ones. The API server also refuses any change to a stored approval other than adding a signature.

The report names each signer, how they signed and the fingerprint of the key. It keeps the signature itself out.

## Limits

- **A signature does not name a cluster.** A signed approval is good in any cluster that has the same Experiment and lists the same key, until `validHours` has passed. If staging and production must be approved apart, give them different experiment names or approver keys.
- **The console's key speaks for everyone who has `signIn`.** Whoever reads it can approve as any of them, or as two of them under `fourEyes`. Keep it in a Secret that few can read. Where that is not enough, give approvers `sshKeys` only.
- **A cluster administrator can get round it**, by changing the tool config or creating their own pod. Approvals guard against mistakes and against people with less access.
- **"Used once" is kept in the approval's status, not in the signature.** Someone who may delete and create approvals can put a used one back, and it can run again until `validHours` has passed. A schedule's approval does not age, so after deleting one to stop a schedule, also change or delete the Experiment. One for runs on demand gets its full number of runs back, until its `until`. Give people the right to delete approvals sparingly.
- Hardware-backed keys (`sk-ssh-ed25519`, `sk-ecdsa`) and SSH certificates are not accepted yet.
- `tremor approve` without `--as-resource`, `tremor remediate approve` and GitHub-hosted runs are not signed by Tremor.

## The signed message

For anyone who checks or makes signatures with other tools. The signature is what `ssh-keygen -Y sign -n tremor-approval` writes, over UTF-8 JSON with sorted keys, no spaces and no escaping of non-ASCII characters. Fields with no value are left out.

```json
{"approval":"demo-1","approvedAt":"2026-06-01T10:00:00Z","approvedBy":"alice","approver":"alice","experiment":"demo","method":"ssh","note":"reviewed","signedAt":"2026-06-01T10:00:00Z","specHash":"sha256:...","type":"tremor-approval/v1"}
```

An approval for runs on demand has one more field, in its place in the sorted order:

```json
"onDemand":{"maxRuns":10,"until":"2027-03-31T23:59:59Z"}
```

`method` is `ssh` or `console`. Times are UTC, to the second. Signatures must use SHA-256 or SHA-512, and the namespace must be `tremor-approval`, so a signature made for git or a file cannot be reused here.
