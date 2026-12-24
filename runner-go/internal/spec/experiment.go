package spec

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"regexp"
	"strconv"
	"strings"

	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/when"
)

const (
	// Version of the custom resources.
	Version = "v1alpha1"
	// legacyVersion is the flat file format from before experiments were resources.
	legacyVersion = "tremor/v1alpha1"

	ExperimentKind = "Experiment"

	maxDurationSeconds    = 3600
	defaultRestoreSeconds = 120
)

// Experiment is what the runner needs from an Experiment that has passed every check. The
// run Job reads the rest itself.
type Experiment struct {
	Name           string
	FaultType      string
	Namespace      string
	Duration       int // seconds
	RestoreTimeout int // seconds
	Schedule       *when.Schedule
}

// SecondsNeeded is the longest a run should change anything: its fault window, then its
// restore.
func (e *Experiment) SecondsNeeded() int {
	if e.FaultType == external {
		return e.Duration
	}
	return e.Duration + e.RestoreTimeout
}

// BlastRadiusKey names what only one run at a time may touch.
func (e *Experiment) BlastRadiusKey() string {
	if nodeFaults[e.FaultType] || controlPlaneFaults[e.FaultType] {
		return "nodes"
	}
	return "namespace/" + e.Namespace
}

// Hash is the SHA-256 of an experiment's name and spec, as tremor.resources.spec_hash
// works it out. An approval names it.
func Hash(name string, spec pyjson.Object) string {
	text := pyjson.Canonical(pyjson.Object{"name": name, "spec": spec})
	digest := sha256.Sum256([]byte(text))
	return "sha256:" + hex.EncodeToString(digest[:])
}

// flat turns an Experiment resource into the flat document the schema describes.
func flat(doc pyjson.Object, group string) (pyjson.Object, error) {
	version, _ := doc["apiVersion"].(string)
	if version != group+"/"+Version {
		if version != legacyVersion {
			return nil, fmt.Errorf("apiVersion %s is not %s/%s, the API group this runner uses", version, group, Version)
		}
		return doc, nil
	}
	if kind := doc["kind"]; kind != ExperimentKind {
		return nil, fmt.Errorf("kind must be %s, not %v", ExperimentKind, kind)
	}
	meta, spec := pyjson.Obj(doc, "metadata"), pyjson.Obj(doc, "spec")
	if meta == nil {
		return nil, fmt.Errorf("metadata must be a mapping")
	}
	if spec == nil {
		return nil, fmt.Errorf("spec must be a mapping")
	}
	if _, found := meta["description"]; found {
		return nil, fmt.Errorf("metadata.description is not kept by Kubernetes; move it to spec.description")
	}
	name, _ := meta["name"].(string)
	if name == "" {
		return nil, fmt.Errorf("metadata.name is required")
	}
	flatMeta := pyjson.Object{"name": name}
	out := pyjson.Object{"apiVersion": legacyVersion, "kind": ExperimentKind, "metadata": flatMeta}
	for key, value := range spec {
		switch key {
		case "description":
			flatMeta["description"] = value
		case "apiVersion", "kind", "metadata":
			return nil, fmt.Errorf("spec.%s is not allowed; it belongs at the top level", key)
		default:
			out[key] = value
		}
	}
	return out, nil
}

// ParseExperiment validates an Experiment with every rule that tremor validate has.
func ParseExperiment(doc pyjson.Object, group string) (*Experiment, error) {
	doc, err := flat(doc, group)
	if err != nil {
		return nil, err
	}
	if err := Validate("experiment", doc); err != nil {
		return nil, err
	}
	var full document
	if err := Decode(doc, &full); err != nil {
		return nil, err
	}
	return full.check()
}

var durationForm = regexp.MustCompile(`^(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?$`)

// duration is seconds, written as 90, "90s", "2m" or "1m30s".
type duration int

func (d *duration) UnmarshalJSON(data []byte) error {
	value, err := pyjson.Decode(data)
	if err != nil {
		return err
	}
	text, isText := value.(string)
	seconds := 0
	if !isText {
		if seconds, err = strconv.Atoi(string(data)); err != nil {
			return fmt.Errorf("duration must be a number of seconds or a string like '2m'")
		}
	} else {
		text = strings.TrimSpace(text)
		match := durationForm.FindStringSubmatch(text)
		if text == "" || match == nil {
			return fmt.Errorf("cannot parse duration %s; use forms like 45s, 2m, 1m30s", pyjson.Quote(text))
		}
		for i, unit := range []int{3600, 60, 1} {
			if match[i+1] == "" {
				continue
			}
			n, err := strconv.Atoi(match[i+1])
			if err != nil || n > maxDurationSeconds {
				n = maxDurationSeconds + 1
			}
			seconds += n * unit
		}
	}
	if seconds <= 0 {
		return fmt.Errorf("duration must be positive")
	}
	if seconds > maxDurationSeconds {
		return fmt.Errorf("duration must not exceed %d seconds", maxDurationSeconds)
	}
	*d = duration(seconds)
	return nil
}
