package controller

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"

	"tremor/runner-go/internal/config"
	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/spec"
)

const (
	// deadlineMargin is kept free for restore and the report after the fault window ends.
	deadlineMargin = 600
	configDir      = "/etc/tremor"
	reportsDir     = "/var/lib/tremor/reports"
	nonroot        = 65532
	tmpDir         = "/tmp"

	// RunSelector finds the run Jobs.
	RunSelector = "app.kubernetes.io/component=run,app.kubernetes.io/name=tremor"
)

// Settings is what the runner was started with.
type Settings struct {
	Namespace string
	Config    *config.Config
	APIGroup  string
	// DefaultImage is the image for run Jobs when the tool config names none.
	DefaultImage string
}

func (s *Settings) jobImage() string {
	if s.Config.Runner.JobImage != "" {
		return s.Config.Runner.JobImage
	}
	return s.DefaultImage
}

func leaseName(key string) string {
	digest := sha256.Sum256([]byte(key))
	return "tremor-blast-" + hex.EncodeToString(digest[:])[:16]
}

func jobName(experiment, uid string) string {
	digest := sha256.Sum256([]byte(uid))
	short := strings.TrimRight(experiment[:min(len(experiment), 40)], "-")
	return "tremor-" + short + "-" + hex.EncodeToString(digest[:])[:10]
}

type (
	object = pyjson.Object
	list   = []any
)

// pod is a Job's pod template, passing Pod Security "restricted". Run Jobs and recovery
// Jobs are both this, with the same image and mounts.
func (s *Settings) pod(image, serviceAccount string, labels object, args, env list) (template, container object) {
	container = object{
		"name":  "tremor",
		"image": image,
		"args":  args,
		"env":   env,
		"volumeMounts": list{
			object{"name": "config", "mountPath": configDir, "readOnly": true},
			object{"name": "tmp", "mountPath": tmpDir},
		},
		"resources": object{
			"requests": object{"cpu": "50m", "memory": "128Mi"},
			"limits":   object{"memory": "512Mi"},
		},
		"terminationMessagePath":   "/dev/termination-log",
		"terminationMessagePolicy": "File",
		"securityContext": object{
			"allowPrivilegeEscalation": false,
			"readOnlyRootFilesystem":   true,
			"runAsNonRoot":             true,
			"capabilities":             object{"drop": list{"ALL"}},
			"seccompProfile":           object{"type": "RuntimeDefault"},
		},
	}
	return object{
		"metadata": object{"labels": labels},
		"spec": object{
			"serviceAccountName":           serviceAccount,
			"automountServiceAccountToken": true,
			"restartPolicy":                "Never",
			"enableServiceLinks":           false,
			"securityContext": object{
				"runAsNonRoot":   true,
				"runAsUser":      nonroot,
				"runAsGroup":     nonroot,
				"seccompProfile": object{"type": "RuntimeDefault"},
			},
			"containers": list{container},
			"volumes": list{
				object{"name": "config", "configMap": object{"name": s.Config.Runner.ConfigMap}},
				object{"name": "tmp", "emptyDir": object{"sizeLimit": "256Mi"}},
			},
		},
	}, container
}

func (s *Settings) env(image, startedBy string) list {
	return list{
		object{"name": "TREMOR_CONFIG", "value": configDir + "/config.yaml"},
		// The runner's own group, so a Job never resolves a different one.
		object{"name": "TREMOR_API_GROUP", "value": s.APIGroup},
		// Some faults need a clean-up Job, which runs this same image.
		object{"name": "TREMOR_RUNNER_IMAGE", "value": image},
		object{"name": "TREMOR_STARTED_BY", "value": startedBy},
		object{"name": "HOME", "value": tmpDir},
	}
}

// buildJob is the Job for one approved run: the one tremor.controller.build_job makes.
func (s *Settings) buildJob(exp *parsed, approval object, job, image, key, request string) object {
	runner := &s.Config.Runner
	name, approvalName := pyjson.Str(exp.obj, "metadata", "name"), pyjson.Str(approval, "metadata", "name")
	labels := object{
		"app.kubernetes.io/name":      "tremor",
		"app.kubernetes.io/component": "run",
		s.APIGroup + "/experiment":    name,
		s.APIGroup + "/approval":      approvalName,
	}
	args := list{"run-resource", name, "--approval", approvalName, "--job-name", job, "--namespace", s.Namespace}
	if request != "" {
		args = append(args, "--request", request)
	}
	template, container := s.pod(image, runner.JobServiceAccount, labels, args,
		s.env(image, "tremor-runner (approval "+approvalName+")"))
	if runner.CredentialsSecret != "" {
		container["envFrom"] = list{
			object{"secretRef": object{"name": runner.CredentialsSecret, "optional": true}},
		}
	}
	if volume := s.Config.Reports.Volume; volume != nil {
		podSpec := pyjson.Obj(template, "spec")
		podSpec["volumes"] = append(pyjson.List(podSpec, "volumes"),
			object{"name": "reports", "persistentVolumeClaim": object{"claimName": volume.Claim}})
		container["volumeMounts"] = append(pyjson.List(container, "volumeMounts"),
			object{"name": "reports", "mountPath": reportsDir})
		// A new volume belongs to root; this gives it to the container's group.
		security := pyjson.Obj(podSpec, "securityContext")
		security["fsGroup"], security["fsGroupChangePolicy"] = nonroot, "OnRootMismatch"
	}
	return object{
		"apiVersion": "batch/v1",
		"kind":       "Job",
		"metadata": object{
			"name":        job,
			"namespace":   s.Namespace,
			"labels":      labels,
			"annotations": object{s.APIGroup + "/blast-radius": key},
			"ownerReferences": list{object{
				"apiVersion":         s.APIGroup + "/" + spec.Version,
				"kind":               spec.ExperimentKind,
				"name":               name,
				"uid":                pyjson.Str(exp.obj, "metadata", "uid"),
				"controller":         true,
				"blockOwnerDeletion": false,
			}},
		},
		"spec": object{
			// A chaos run is never retried by Kubernetes: a retry is a new approval.
			"backoffLimit":            0,
			"activeDeadlineSeconds":   exp.exp.Duration + exp.exp.RestoreTimeout + deadlineMargin,
			"ttlSecondsAfterFinished": runner.JobTTLSeconds,
			"template":                template,
		},
	}
}

// Finished says whether a Job has ended, either way.
func Finished(job object) bool {
	status := pyjson.Obj(job, "status")
	if pyjson.Truthy(status["succeeded"]) || pyjson.Truthy(status["failed"]) {
		return true
	}
	for _, condition := range pyjson.List(status, "conditions") {
		kind := pyjson.Str(condition, "type")
		if (kind == "Complete" || kind == "Failed") && pyjson.Str(condition, "status") == "True" {
			return true
		}
	}
	return false
}

func active(job object) bool {
	return pyjson.Truthy(pyjson.Get(job, "status", "active")) && !Finished(job)
}
