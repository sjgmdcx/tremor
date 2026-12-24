package signed

import (
	"errors"
	"fmt"
	"time"

	"golang.org/x/crypto/ssh"

	"tremor/runner-go/internal/config"
	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/spec"
)

const (
	// Namespace is what SSH signatures on approvals are made for (ssh-keygen -n).
	Namespace   = "tremor-approval"
	messageType = "tremor-approval/v1"
	// clockSkew is how far ahead of this clock a signature may be dated.
	clockSkew = 5 * time.Minute
)

// ErrIncomplete says that every signature is good, but the four-eyes rule needs one more.
var ErrIncomplete = errors.New("incomplete")

type incomplete struct{ text string }

func (e *incomplete) Error() string        { return e.text }
func (e *incomplete) Is(target error) bool { return target == ErrIncomplete }

// message is the exact bytes an approver signs.
func message(a *spec.Approval, s *spec.Signature) []byte {
	body := pyjson.Object{
		"type":       messageType,
		"approval":   a.Name,
		"experiment": a.Experiment,
		"specHash":   a.SpecHash,
		"approvedBy": a.ApprovedBy,
		"approver":   s.Approver,
		"method":     s.Method,
		"signedAt":   pyjson.Stamp(s.SignedAt),
	}
	if a.ApprovedAt != nil {
		body["approvedAt"] = pyjson.Stamp(*a.ApprovedAt)
	}
	if a.Note != "" {
		body["note"] = a.Note
	}
	if a.OnDemand != nil {
		body["onDemand"] = pyjson.Object{"maxRuns": a.OnDemand.MaxRuns, "until": pyjson.Stamp(a.OnDemand.Until)}
	}
	return []byte(pyjson.Canonical(body))
}

// keysFor is the keys that may have made a signature, and what to say if none did.
func keysFor(approver *config.Approver, s *spec.Signature, settings *config.Approvals) ([]ssh.PublicKey, string, error) {
	lines, refusal := approver.SSHKeys, fmt.Sprintf("none of %s's keys in the tool config signed this approval", approver.Name)
	if s.Method == "console" {
		if settings.ConsoleKey == nil {
			return nil, "", fmt.Errorf("the console signed this approval, but approvals.consoleKey is not set in the tool config")
		}
		if approver.SignIn == nil {
			return nil, "", fmt.Errorf("the console signed for %s, who has no signIn in approvals.approvers in the tool config", approver.Name)
		}
		lines, refusal = []string{*settings.ConsoleKey}, fmt.Sprintf("the console's key did not sign this approval for %s", approver.Name)
	}
	if len(lines) == 0 {
		return nil, "", fmt.Errorf("%s has no sshKeys in approvals.approvers in the tool config, so their signature cannot be checked", approver.Name)
	}
	keys := make([]ssh.PublicKey, len(lines))
	for i, line := range lines {
		var err error
		if keys[i], err = ParseKey(line); err != nil {
			return nil, "", err
		}
	}
	return keys, refusal, nil
}

func checkSignature(a *spec.Approval, s *spec.Signature, settings *config.Approvals) (*config.Approver, error) {
	approver := settings.Find(s.Approver)
	if approver == nil {
		return nil, fmt.Errorf("%s is not in approvals.approvers in the tool config", pyjson.Quote(s.Approver))
	}
	keys, refusal, err := keysFor(approver, s, settings)
	if err != nil {
		return nil, err
	}
	covered := message(a, s)
	var problem error
	for _, key := range keys {
		if problem = Verify(key, s.Text, covered, Namespace); problem == nil {
			return approver, nil
		}
	}
	return nil, fmt.Errorf("%s: %w", refusal, problem)
}

// Authenticate is nil if people who may approve did approve. Every signature must be good:
// one that is not refuses the approval, whatever the others say. standing is an approval
// of a schedule, which does not grow too old. One for on-demand runs lasts until the date
// signed in it instead.
func Authenticate(a *spec.Approval, settings *config.Approvals, now time.Time, standing bool) error {
	if a.OnDemand != nil && standing {
		return fmt.Errorf("%s has a schedule, so it cannot be approved for on-demand runs as well; make a second experiment without the schedule", pyjson.Quote(a.Experiment))
	}
	if len(a.Signatures) == 0 {
		return fmt.Errorf("approval %s is not signed, so %s is only a claim. Sign it with tremor approve --as-resource --sign-with KEY", pyjson.Quote(a.Name), pyjson.Quote(a.ApprovedBy))
	}
	signers := make([]*config.Approver, len(a.Signatures))
	for i := range a.Signatures {
		var err error
		if signers[i], err = checkSignature(a, &a.Signatures[i], settings); err != nil {
			return err
		}
	}
	people := map[string]bool{}
	for i, s := range a.Signatures {
		name := signers[i].Name
		if s.SignedAt.After(now.Add(clockSkew)) {
			return fmt.Errorf("%s's signature is dated in the future (%s)", name, pyjson.ISOSpace(s.SignedAt))
		}
		limit := time.Duration(settings.ValidHours) * time.Hour
		if !standing && a.OnDemand == nil && now.Sub(s.SignedAt) > limit {
			return fmt.Errorf("%s signed on %s, longer ago than approvals.validHours (%d) allows; approve it again", name, pyjson.Stamp(s.SignedAt), settings.ValidHours)
		}
		people[name] = true
	}
	if a.OnDemand != nil && !now.Before(a.OnDemand.Until) {
		return fmt.Errorf("approval %s for on-demand runs ended on %s", pyjson.Quote(a.Name), pyjson.Stamp(a.OnDemand.Until))
	}
	named := settings.Find(a.ApprovedBy)
	if named == nil || !people[named.Name] {
		return fmt.Errorf("approvedBy names %s, who did not sign the approval", pyjson.Quote(a.ApprovedBy))
	}
	if settings.FourEyes && len(people) < 2 {
		return &incomplete{fmt.Sprintf("signed by %s; approvals.fourEyes needs a second approver to sign it too", named.Name)}
	}
	return nil
}

// IsIncomplete says whether an approval only lacks a second signature.
func IsIncomplete(err error) bool { return errors.Is(err, ErrIncomplete) }
