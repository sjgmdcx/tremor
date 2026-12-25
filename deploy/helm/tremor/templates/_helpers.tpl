{{/* Names. Every object is named after the release so two charts never collide. */}}
{{- define "tremor.fullname" -}}
{{- if contains "tremor" .Release.Name -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-tremor" .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "tremor.runnerName" -}}{{ include "tremor.fullname" . }}-runner{{- end -}}
{{- define "tremor.jobName" -}}{{ include "tremor.fullname" . }}-job{{- end -}}
{{- define "tremor.consoleName" -}}{{ include "tremor.fullname" . }}-console{{- end -}}
{{- define "tremor.mcpName" -}}{{ include "tremor.fullname" . }}-mcp{{- end -}}
{{- define "tremor.steadybitName" -}}{{ include "tremor.fullname" . }}-steadybit{{- end -}}
{{- define "tremor.configName" -}}{{ include "tremor.fullname" . }}-config{{- end -}}

{{- define "tremor.labels" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* The labels the runner Deployment selects on. */}}
{{- define "tremor.runnerSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: runner
{{- end -}}

{{/* The labels the runner puts on every run Job's pod (tremor.controller.MANAGED_BY). */}}
{{- define "tremor.jobSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: run
{{- end -}}

{{/* The labels the Go runner puts on a recovery Job's pod (runner-go, RecoverJob). */}}
{{- define "tremor.recoverSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: recover
{{- end -}}

{{- define "tremor.consoleSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: console
{{- end -}}

{{- define "tremor.mcpSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: mcp
{{- end -}}

{{- define "tremor.steadybitSelector" -}}
app.kubernetes.io/name: tremor
app.kubernetes.io/component: steadybit
{{- end -}}

{{/* The fork's tool config as a mapping, unvalidated (empty when none is given). */}}
{{- define "tremor.forkConfig" -}}
{{- $cfg := dict -}}
{{- if .Values.config.toolConfig -}}
{{- $cfg = fromYaml .Values.config.toolConfig -}}
{{- if hasKey $cfg "Error" -}}
{{- fail (printf "config.toolConfig is not valid YAML: %s" (get $cfg "Error")) -}}
{{- end -}}
{{- end -}}
{{- toYaml $cfg -}}
{{- end -}}

{{/*
One setting from the values or the tool config. Both may set it only to the same
thing: a contradiction is refused rather than one silently winning.
*/}}
{{- define "tremor.setting" -}}
{{- $root := index . 0 -}}
{{- $key := index . 1 -}}
{{- $cfg := include "tremor.forkConfig" $root | fromYaml -}}
{{- $value := toString (default "" (get $root.Values $key)) -}}
{{- $fromCfg := toString (default "" (get $cfg $key)) -}}
{{- if and $value $fromCfg (ne $value $fromCfg) -}}
{{- fail (printf "%s is %q in the values but %q in config.toolConfig; set it in one place" $key $value $fromCfg) -}}
{{- end -}}
{{- default $fromCfg $value -}}
{{- end -}}

{{/* The owner (GitHub user or organisation), or empty when neither place sets it. */}}
{{- define "tremor.owner" -}}
{{- $owner := include "tremor.setting" (list . "owner") -}}
{{- if and $owner (not (regexMatch "^[A-Za-z0-9](?:[A-Za-z0-9]|-[A-Za-z0-9]){0,38}$" $owner)) -}}
{{- fail (printf "owner %q is not a GitHub user or organisation name" $owner) -}}
{{- end -}}
{{- if gt (len $owner) 39 -}}
{{- fail (printf "owner %q is longer than 39 characters" $owner) -}}
{{- end -}}
{{- $owner -}}
{{- end -}}

{{/*
The Experiment API group, resolved as Tremor resolves it (src/tremor/apigroup.py):
apiGroup, else tremor.<owner>.github.io, else the group the generated CRDs in
files/crds carry, which `uv run tremor manifests` writes from upstream's settings.
The runner is given the result as TREMOR_API_GROUP and passes it to every Job.
*/}}
{{- define "tremor.apiGroup" -}}
{{- $group := include "tremor.setting" (list . "apiGroup") -}}
{{- $owner := include "tremor.owner" . -}}
{{- if and (not $group) $owner -}}
{{- $group = printf "%s.%s.github.io" .Chart.Name (lower $owner) -}}
{{- end -}}
{{- if not $group -}}
{{- $crd := .Files.Get "files/crds/experiments.yaml" | fromYaml -}}
{{- $group = required "files/crds/experiments.yaml is missing or has no spec.group" $crd.spec.group -}}
{{- end -}}
{{- if ne $group (lower $group) -}}
{{- fail (printf "apiGroup %q must be lower-case" $group) -}}
{{- end -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+$" $group) -}}
{{- fail (printf "apiGroup %q must be a DNS name with a dot, such as tremor.example.com" $group) -}}
{{- end -}}
{{- if or (hasSuffix ".k8s.io" $group) (hasSuffix ".kubernetes.io" $group) -}}
{{- fail (printf "apiGroup %q is reserved for Kubernetes" $group) -}}
{{- end -}}
{{- if gt (len $group) 233 -}}
{{- fail (printf "apiGroup %q is too long for a CRD name" $group) -}}
{{- end -}}
{{- $group -}}
{{- end -}}

{{/* The image reference for the runner and its Jobs: by digest where one is given. */}}
{{- define "tremor.image" -}}
{{- $repo := required "image.repository is required (your fork's runner image, e.g. ghcr.io/your-org/tremor-runner)" .Values.image.repository -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" $repo .Values.image.digest -}}
{{- else if .Values.image.tag -}}
{{- printf "%s:%s" $repo .Values.image.tag -}}
{{- else -}}
{{- fail "image.digest is required (or image.tag for a local test): pin the runner image the image workflow published" -}}
{{- end -}}
{{- end -}}

{{/* "true" when the Go runner schedules the runs. Run Jobs are the Python image either way. */}}
{{- define "tremor.goRunner" -}}
{{- if eq .Values.runner.implementation "go" -}}true{{- end -}}
{{- end -}}

{{/* The image the runner Deployment itself uses. */}}
{{- define "tremor.runnerImage" -}}
{{- if include "tremor.goRunner" . -}}
{{- $go := .Values.runner.goImage -}}
{{- $repo := default (printf "%s-go" .Values.image.repository) $go.repository -}}
{{- if $go.digest -}}
{{- printf "%s@%s" $repo $go.digest -}}
{{- else if $go.tag -}}
{{- printf "%s:%s" $repo $go.tag -}}
{{- else -}}
{{- fail "runner.goImage.digest is required with runner.implementation: go (or runner.goImage.tag for a local test): pin the tremor-runner-go image the image workflow published" -}}
{{- end -}}
{{- else -}}
{{- include "tremor.image" . -}}
{{- end -}}
{{- end -}}

{{/* Where Litmus is, from the tool config. The defaults are LitmusConfig's in
src/tremor/toolconfig.py. */}}
{{- define "tremor.litmus" -}}
{{- $cfg := include "tremor.forkConfig" . | fromYaml -}}
{{- $litmus := default dict (get $cfg "litmus") -}}
namespace: {{ default "litmus" (get $litmus "namespace") }}
serviceAccount: {{ default "tremor-litmus" (get $litmus "serviceAccount") }}
{{- end -}}

{{/* Namespaces a fault may never be bound in. */}}
{{- define "tremor.checkNamespaces" -}}
{{- $root := index . 0 -}}
{{- $fault := index . 1 -}}
{{- range (index . 2) -}}
{{- if has . (list "kube-system" "kube-public" "kube-node-lease" $root.Release.Namespace) -}}
{{- fail (printf "faults.%s.namespaces: %s is protected; Tremor never injects there" $fault .) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The tool config: the fork's file with the keys this chart owns filled in. A file
that sets one of them to something else is refused rather than silently changed.
*/}}
{{- define "tremor.toolConfig" -}}
{{- $cfg := include "tremor.forkConfig" . | fromYaml -}}
{{- $owner := include "tremor.owner" . -}}
{{- if $owner -}}{{- $_ := set $cfg "owner" $owner -}}{{- end -}}
{{- $_ := set $cfg "apiGroup" (include "tremor.apiGroup" .) -}}
{{- $runner := dict -}}
{{- if hasKey $cfg "runner" -}}{{- $runner = get $cfg "runner" -}}{{- end -}}
{{- $want := dict "jobServiceAccount" (include "tremor.jobName" .) "configMap" (include "tremor.configName" .) -}}
{{- if .Values.credentials.existingSecret -}}
{{- $_ := set $want "credentialsSecret" .Values.credentials.existingSecret -}}
{{- end -}}
{{- range $key, $value := $want -}}
{{- if and (hasKey $runner $key) (ne (toString (get $runner $key)) $value) -}}
{{- fail (printf "config.toolConfig sets runner.%s to %q, but this chart creates %q; remove the key from the file" $key (get $runner $key) $value) -}}
{{- end -}}
{{- $_ := set $runner $key $value -}}
{{- end -}}
{{- $_ := set $cfg "runner" $runner -}}
{{- $ledger := dict -}}
{{- if hasKey $cfg "ledger" -}}{{- $ledger = get $cfg "ledger" -}}{{- end -}}
{{- if and (hasKey $ledger "namespace") (ne (toString (get $ledger "namespace")) .Release.Namespace) -}}
{{- fail (printf "config.toolConfig sets ledger.namespace to %q; the chart's runner keeps the ledger in its own namespace %q" (get $ledger "namespace") .Release.Namespace) -}}
{{- end -}}
{{- $_ := set $ledger "namespace" .Release.Namespace -}}
{{- $_ := set $cfg "ledger" $ledger -}}
{{- toYaml $cfg -}}
{{- end -}}

{{/* The image run Jobs use: runner.jobImage in the tool config, else the runner's own. */}}
{{- define "tremor.jobImage" -}}
{{- $runner := (include "tremor.toolConfig" . | fromYaml).runner -}}
{{- default (include "tremor.image" .) $runner.jobImage -}}
{{- end -}}

{{/* The Secret run Jobs read, or a name no Secret can have when none is configured. */}}
{{- define "tremor.credentialsSecret" -}}
{{- $runner := (include "tremor.toolConfig" . | fromYaml).runner -}}
{{- default "" $runner.credentialsSecret -}}
{{- end -}}

{{/* The claim run Jobs keep reports in, empty when reports.volume is not configured. */}}
{{- define "tremor.reportsClaim" -}}
{{- $reports := default dict (include "tremor.toolConfig" . | fromYaml).reports -}}
{{- default "" (default dict $reports.volume).claim -}}
{{- end -}}

{{/*
Where the console or the MCP pod reads reports: "volume" or "bucket", whichever the tool
config has. Takes the root and the pod's key in the values.
*/}}
{{- define "tremor.readsFrom" -}}
{{- $root := index . 0 -}}
{{- $pod := index . 1 -}}
{{- $reports := default dict (include "tremor.toolConfig" $root | fromYaml).reports -}}
{{- $from := (get $root.Values $pod).readFrom -}}
{{- if not (or $reports.volume $reports.bucket) -}}
{{- fail (printf "%s.enabled needs reports.volume or reports.bucket in config.toolConfig: without a store there is nothing to show" $pod) -}}
{{- end -}}
{{- if not $from -}}
{{- $from = ternary "volume" "bucket" (not (empty $reports.volume)) -}}
{{- end -}}
{{- if empty (get $reports $from) -}}
{{- fail (printf "%s.readFrom is %s but config.toolConfig has no reports.%s" $pod $from $from) -}}
{{- end -}}
{{- $from -}}
{{- end -}}

{{/*
Empty without console.signIn in the tool config. "published" when people open it at an
https URL, "local" when that URL is on localhost, for trying it over port-forward.
*/}}
{{- define "tremor.consoleSignIn" -}}
{{- $signIn := (default dict (include "tremor.toolConfig" . | fromYaml).console).signIn -}}
{{- if $signIn -}}
{{- ternary "published" "local" (hasPrefix "https://" (lower (toString $signIn.url))) -}}
{{- end -}}
{{- end -}}

{{/* "true" when the console may record approvals, refused unless it can sign them. */}}
{{- define "tremor.consoleApprovals" -}}
{{- if .Values.console.approvals.enabled -}}
{{- if not (include "tremor.consoleSignIn" .) -}}
{{- fail "console.approvals.enabled needs console.signIn in config.toolConfig, to know who approves" -}}
{{- end -}}
{{- if not (default dict (include "tremor.toolConfig" . | fromYaml).approvals).consoleKey -}}
{{- fail "console.approvals.enabled needs approvals.consoleKey in config.toolConfig: the public half of the console's signing key" -}}
{{- end -}}
{{- if not .Values.console.credentials.existingSecret -}}
{{- fail "console.approvals.enabled needs console.credentials.existingSecret: a Secret with TREMOR_CONSOLE_SIGNING_KEY" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/* The runner's metrics port, empty when telemetry.metrics is not configured. */}}
{{- define "tremor.metricsPort" -}}
{{- $telemetry := default dict (include "tremor.toolConfig" . | fromYaml).telemetry -}}
{{- if hasKey $telemetry "metrics" -}}
{{- default 9464 (default dict $telemetry.metrics).port | int -}}
{{- end -}}
{{- end -}}

{{/* The verdict endpoint's port, empty when verdictEndpoint is not configured. */}}
{{- define "tremor.verdictPort" -}}
{{- $cfg := include "tremor.toolConfig" . | fromYaml -}}
{{- if kindIs "map" (get $cfg "verdictEndpoint") -}}
{{- if not .Values.verdictEndpoint.credentials.existingSecret -}}
{{- fail "verdictEndpoint in config.toolConfig needs verdictEndpoint.credentials.existingSecret: a Secret with TREMOR_VERDICT_TOKEN" -}}
{{- end -}}
{{- default 9465 $cfg.verdictEndpoint.port | int -}}
{{- end -}}
{{- end -}}

{{/* "true" unless telemetry.events is false: may run Jobs write Events on their targets? */}}
{{- define "tremor.events" -}}
{{- $telemetry := default dict (include "tremor.toolConfig" . | fromYaml).telemetry -}}
{{- if ne (toString (get $telemetry "events")) "false" -}}true{{- end -}}
{{- end -}}
