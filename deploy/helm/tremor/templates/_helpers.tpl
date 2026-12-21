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

{{/*
The Experiment API group, read from the generated CRDs in files/crds. It comes from
owner or apiGroup in the tool config (see docs/fork-guide.md): set it there and run
`uv run tremor manifests`, which regenerates files/crds.
*/}}
{{- define "tremor.apiGroup" -}}
{{- $crd := .Files.Get "files/crds/experiments.yaml" | fromYaml -}}
{{- required "files/crds/experiments.yaml is missing or has no spec.group" $crd.spec.group -}}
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
{{- $cfg := dict -}}
{{- if .Values.config.toolConfig -}}
{{- $cfg = fromYaml .Values.config.toolConfig -}}
{{- if hasKey $cfg "Error" -}}
{{- fail (printf "config.toolConfig is not valid YAML: %s" (get $cfg "Error")) -}}
{{- end -}}
{{- end -}}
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
