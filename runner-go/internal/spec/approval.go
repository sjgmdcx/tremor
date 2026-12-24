package spec

import (
	"fmt"
	"strings"
	"time"

	"tremor/runner-go/internal/pyjson"
)

const (
	ApprovalKind   = "ExperimentApproval"
	RunRequestKind = "ExperimentRunRequest"

	maxNameLength = 253
)

// Signature is one approver's proof.
type Signature struct {
	Approver string
	Method   string // ssh or console
	SignedAt time.Time
	Text     string
}

// OnDemand lets other tools ask for runs of the approved spec.
type OnDemand struct {
	MaxRuns int
	Until   time.Time
}

// Approval is an ExperimentApproval with the right shape. Whether it proves anything is
// for package signed to say.
type Approval struct {
	Name       string
	Experiment string
	SpecHash   string
	ApprovedBy string
	ApprovedAt *time.Time
	Note       string
	OnDemand   *OnDemand
	Signatures []Signature
}

func checkKind(obj pyjson.Object, kind string) error {
	if found, given := obj["kind"]; given && found != kind {
		return fmt.Errorf("kind must be %s", kind)
	}
	return nil
}

func name(field string, value any) (string, error) {
	text, _ := value.(string)
	text = strings.TrimSpace(text)
	if text == "" || len([]rune(text)) > maxNameLength {
		return "", fmt.Errorf("%s must have 1 to %d characters", field, maxNameLength)
	}
	return text, nil
}

// aware is a time that must say its zone.
func aware(field string, value any) (time.Time, error) {
	text, _ := value.(string)
	at, err := time.Parse(time.RFC3339Nano, strings.Replace(text, " ", "T", 1))
	if err != nil {
		return at, fmt.Errorf("%s: %s is not a time with a zone", field, pyjson.Quote(text))
	}
	return at, nil
}

// ParseApproval reads an ExperimentApproval from the API server.
func ParseApproval(obj pyjson.Object) (*Approval, error) {
	if err := checkKind(obj, ApprovalKind); err != nil {
		return nil, err
	}
	approval, err := parseApproval(obj)
	if err != nil {
		return nil, fmt.Errorf("invalid %s: %w", ApprovalKind, err)
	}
	return approval, nil
}

func parseApproval(obj pyjson.Object) (*Approval, error) {
	if err := Validate("approval", obj); err != nil {
		return nil, err
	}
	spec := pyjson.Obj(obj, "spec")
	approval := &Approval{
		Name:       pyjson.Str(obj, "metadata", "name"),
		Experiment: pyjson.Str(spec, "experiment"),
		SpecHash:   pyjson.Str(spec, "specHash"),
		Note:       pyjson.Str(spec, "note"),
	}
	var err error
	if approval.ApprovedBy, err = name("spec.approvedBy", spec["approvedBy"]); err != nil {
		return nil, err
	}
	if raw := spec["approvedAt"]; raw != nil {
		at, ok := pyjson.Time(raw)
		if !ok {
			return nil, fmt.Errorf("spec.approvedAt is not a time")
		}
		approval.ApprovedAt = &at
	}
	if limits := pyjson.Obj(spec, "onDemand"); limits != nil {
		until, err := aware("spec.onDemand.until", limits["until"])
		if err != nil {
			return nil, err
		}
		approval.OnDemand = &OnDemand{MaxRuns: pyjson.Int(limits, "maxRuns"), Until: until}
	}
	for _, raw := range pyjson.List(spec, "signatures") {
		signature := Signature{Method: pyjson.Str(raw, "method"), Text: pyjson.Str(raw, "signature")}
		if signature.Method == "" {
			signature.Method = "ssh"
		}
		if signature.Approver, err = name("spec.signatures.approver", pyjson.Get(raw, "approver")); err != nil {
			return nil, err
		}
		if signature.SignedAt, err = aware("spec.signatures.signedAt", pyjson.Get(raw, "signedAt")); err != nil {
			return nil, err
		}
		approval.Signatures = append(approval.Signatures, signature)
	}
	return approval, nil
}

// RunRequest asks for one run that an on-demand approval allows.
type RunRequest struct {
	Name        string
	UID         string
	RequestedBy string
	Cancel      bool
}

// ParseRunRequest reads an ExperimentRunRequest from the API server.
func ParseRunRequest(obj pyjson.Object) (*RunRequest, error) {
	if err := checkKind(obj, RunRequestKind); err != nil {
		return nil, err
	}
	err := Validate("run-request", obj)
	spec := pyjson.Obj(obj, "spec")
	if err == nil && spec["heartbeatAt"] != nil {
		_, err = aware("spec.heartbeatAt", spec["heartbeatAt"])
	}
	if err != nil {
		return nil, fmt.Errorf("invalid %s: %w", RunRequestKind, err)
	}
	return &RunRequest{
		Name:        pyjson.Str(obj, "metadata", "name"),
		UID:         pyjson.Str(obj, "metadata", "uid"),
		RequestedBy: pyjson.Str(spec, "requestedBy"),
		Cancel:      spec["cancel"] == true,
	}, nil
}
