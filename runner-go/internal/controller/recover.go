package controller

import (
	"time"

	"tremor/runner-go/internal/pyjson"
)

const (
	// RecoverSelector finds the recovery Jobs. They are not run Jobs, and never listed as such.
	RecoverSelector = "app.kubernetes.io/component=recover,app.kubernetes.io/name=tremor"

	recoverDeadline = 600
	recoverTTL      = 3600
)

// RecoverJob undoes the faults that dead runs left open. Undoing is the engine's work, so
// it runs `tremor recover` on the run Jobs' image. The account is the runner's, which may
// undo faults and not inject them.
func (s *Settings) RecoverJob(serviceAccount string, now time.Time) pyjson.Object {
	name := "tremor-recover-" + now.UTC().Format("20060102150405")
	labels := object{
		"app.kubernetes.io/name":      "tremor",
		"app.kubernetes.io/component": "recover",
	}
	args := list{"recover", "--ledger-namespace", s.Namespace, "--by", "tremor-runner"}
	image := s.jobImage()
	template, _ := s.pod(image, serviceAccount, labels, args, s.env(image, "tremor-runner"))
	return object{
		"apiVersion": "batch/v1",
		"kind":       "Job",
		"metadata":   object{"name": name, "namespace": s.Namespace, "labels": labels},
		"spec": object{
			// The runner decides whether to try again, by what is left in the ledger.
			"backoffLimit":            0,
			"activeDeadlineSeconds":   recoverDeadline,
			"ttlSecondsAfterFinished": recoverTTL,
			"template":                template,
		},
	}
}

// HasImage says whether there is an image to run Jobs with.
func (s *Settings) HasImage() bool { return s.jobImage() != "" }
