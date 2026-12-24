// Package config reads the tool config, the part of it that the runner uses. The run Jobs
// read the whole file again with Tremor itself.
package config

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"golang.org/x/crypto/ssh"
	"golang.org/x/sys/unix"
	"sigs.k8s.io/yaml"

	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/spec"
	"tremor/runner-go/internal/when"
)

const (
	pathEnv     = "TREMOR_CONFIG"
	apiGroupEnv = "TREMOR_API_GROUP"
	ownerEnv    = "TREMOR_OWNER"
	project     = "tremor"
)

// Approver is a person who may approve, and how they prove who they are.
type Approver struct {
	Name    string   `json:"name"`
	SSHKeys []string `json:"sshKeys"`
	SignIn  *string  `json:"signIn"`
}

// UnmarshalJSON also takes a bare name.
func (a *Approver) UnmarshalJSON(data []byte) error {
	if json.Unmarshal(data, &a.Name) == nil {
		return nil
	}
	type plain Approver
	return json.Unmarshal(data, (*plain)(a))
}

// Approvals is who may approve experiments.
type Approvals struct {
	Approvers  []*Approver `json:"approvers"`
	FourEyes   bool        `json:"fourEyes"`
	ValidHours int         `json:"validHours"`
	ConsoleKey *string     `json:"consoleKey"`
}

func key(name string) string { return strings.ToLower(strings.TrimSpace(name)) }

// Find is the approver with this name, whatever its case, or nil.
func (a *Approvals) Find(name string) *Approver {
	for _, approver := range a.Approvers {
		if key(approver.Name) == key(name) {
			return approver
		}
	}
	return nil
}

func keyBlob(line string) (string, error) {
	parsed, _, _, _, err := ssh.ParseAuthorizedKey([]byte(line))
	if err != nil {
		return "", fmt.Errorf("%s is not an SSH public key: %w", pyjson.Quote(line), err)
	}
	return base64.StdEncoding.EncodeToString(parsed.Marshal()), nil
}

func (a *Approvals) check() error {
	names, owners, signers := map[string]bool{}, map[string]string{}, 0
	for _, approver := range a.Approvers {
		if key(approver.Name) == "" {
			return errors.New("approver names must not be empty")
		}
		if names[key(approver.Name)] {
			return fmt.Errorf("approver %s is listed twice", pyjson.Quote(approver.Name))
		}
		names[key(approver.Name)] = true
		proofs := map[string]string{} // what it is, to how to call it
		for _, line := range approver.SSHKeys {
			blob, err := keyBlob(line)
			if err != nil {
				return err
			}
			proofs[blob] = "one SSH key"
		}
		if approver.SignIn != nil {
			proofs[key(*approver.SignIn)] = key(*approver.SignIn)
		}
		for proof, text := range proofs {
			if owner, taken := owners[proof]; taken {
				return fmt.Errorf("%s is listed for %s and %s; it can stand for one approver only", text, pyjson.Quote(owner), pyjson.Quote(approver.Name))
			}
			owners[proof] = approver.Name
		}
		if len(proofs) > 0 {
			signers++
		}
	}
	if a.ConsoleKey != nil {
		blob, err := keyBlob(*a.ConsoleKey)
		if err != nil {
			return err
		}
		if owner, taken := owners[blob]; taken {
			return fmt.Errorf("consoleKey is also %s's own key; give the console its own", pyjson.Quote(owner))
		}
	}
	if a.FourEyes && signers < 2 {
		return errors.New("fourEyes needs at least two approvers with sshKeys or signIn")
	}
	return nil
}

// Runner is the settings of the runner and the Jobs it starts.
type Runner struct {
	JobImage            string `json:"jobImage"`
	JobServiceAccount   string `json:"jobServiceAccount"`
	ConfigMap           string `json:"configMap"`
	CredentialsSecret   string `json:"credentialsSecret"`
	PollSeconds         int    `json:"pollSeconds"`
	RecoverEverySeconds int    `json:"recoverEverySeconds"`
	JobTTLSeconds       int    `json:"jobTtlSeconds"`
}

// Endpoint is a port the runner serves something on.
type Endpoint struct {
	Port int `json:"port"`
}

// Config is the tool config.
type Config struct {
	APIGroup      string             `json:"apiGroup"`
	Owner         string             `json:"owner"`
	Approvals     Approvals          `json:"approvals"`
	ChangeWindows when.ChangeWindows `json:"changeWindows"`
	Runner        Runner             `json:"runner"`
	Reports       struct {
		Volume *struct {
			Claim string `json:"claim"`
		} `json:"volume"`
	} `json:"reports"`
	Telemetry struct {
		Metrics *Endpoint `json:"metrics"`
	} `json:"telemetry"`
	VerdictEndpoint *Endpoint `json:"verdictEndpoint"`
}

func defaults() *Config {
	return &Config{
		Approvals: Approvals{ValidHours: 168},
		Runner: Runner{
			JobServiceAccount:   "tremor-job",
			ConfigMap:           "tremor-config",
			PollSeconds:         10,
			RecoverEverySeconds: 300,
			JobTTLSeconds:       86400,
		},
	}
}

var objectName = regexp.MustCompile(`^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$`)

// Parse validates a tool config that has been read.
func Parse(data pyjson.Object) (*Config, error) {
	if err := spec.Validate("tool-config", data); err != nil {
		return nil, err
	}
	c := defaults()
	if err := spec.Decode(data, c); err != nil {
		return nil, err
	}
	if metrics := c.Telemetry.Metrics; metrics != nil && metrics.Port == 0 {
		metrics.Port = 9464
	}
	if c.VerdictEndpoint != nil && c.VerdictEndpoint.Port == 0 {
		c.VerdictEndpoint.Port = 9465
	}
	return c, c.check()
}

func (c *Config) check() error {
	if err := c.Approvals.check(); err != nil {
		return fmt.Errorf("approvals: %w", err)
	}
	if err := c.ChangeWindows.Check(); err != nil {
		return err
	}
	for _, name := range []string{c.Runner.JobServiceAccount, c.Runner.ConfigMap, c.Runner.CredentialsSecret} {
		if name != "" && !objectName.MatchString(name) {
			return fmt.Errorf("runner: %s is not a valid Kubernetes object name", pyjson.Quote(name))
		}
	}
	if strings.ContainsAny(c.Runner.JobImage, " \t\r\n") {
		return errors.New("runner: jobImage must be an image reference without spaces")
	}
	if c.APIGroup != "" {
		if err := checkGroup(c.APIGroup); err != nil {
			return err
		}
	}
	if c.Owner != "" && !login.MatchString(c.Owner) {
		return fmt.Errorf("owner: %s is not a GitHub user or organisation name", pyjson.Quote(c.Owner))
	}
	if m, v := c.Telemetry.Metrics, c.VerdictEndpoint; m != nil && v != nil && m.Port == v.Port {
		return errors.New("verdictEndpoint.port and telemetry.metrics.port must differ")
	}
	return nil
}

func defaultPath() string {
	if named := os.Getenv(pathEnv); named != "" {
		return named
	}
	base := os.Getenv("XDG_CONFIG_HOME")
	if base == "" {
		home, _ := os.UserHomeDir()
		base = filepath.Join(home, ".config")
	}
	return filepath.Join(base, "tremor", "config.yaml")
}

// writableByOthers says whether users other than the owner could change the file. One on a
// read-only mount, such as a ConfigMap volume, cannot be changed whatever its mode says.
func writableByOthers(path string, info fs.FileInfo) bool {
	if info.Mode().Perm()&0o022 == 0 {
		return false
	}
	var mount unix.Statfs_t
	return unix.Statfs(path, &mount) != nil || mount.Flags&unix.ST_RDONLY == 0
}

// Load reads the tool config from a path, or from where Tremor looks if it is empty. A
// missing file gives the defaults.
func Load(path string) (*Config, error) {
	if path == "" {
		path = defaultPath()
	}
	info, err := os.Stat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return Parse(pyjson.Object{})
	}
	if err != nil {
		return nil, fmt.Errorf("cannot read tool config %s: %w", path, err)
	}
	if writableByOthers(path, info) {
		return nil, fmt.Errorf("%s is writable by other users; run chmod go-w %s before Tremor will use it", path, path)
	}
	text, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("cannot read tool config %s: %w", path, err)
	}
	asJSON, err := yaml.YAMLToJSONStrict(text)
	if err != nil {
		return nil, fmt.Errorf("cannot read tool config %s: %w", path, err)
	}
	data, err := pyjson.Decode(asJSON)
	if err != nil {
		return nil, fmt.Errorf("cannot read tool config %s: %w", path, err)
	}
	if data == nil {
		data = pyjson.Object{}
	}
	mapping, ok := data.(pyjson.Object)
	if !ok {
		return nil, fmt.Errorf("tool config %s must be a YAML mapping", path)
	}
	config, err := Parse(mapping)
	if err != nil {
		return nil, fmt.Errorf("invalid tool config %s: %w", path, err)
	}
	return config, nil
}

// --- the API group --------------------------------------------------------------------

const (
	// The longest plural, which prefixes the group in a CRD's name of at most 253.
	maxGroupLength = 253 - len("experimentapprovals.")
	maxLabelLength = 63
)

var (
	login    = regexp.MustCompile(`^[A-Za-z0-9](?:-?[A-Za-z0-9])*$`)
	dnsLabel = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	reserved = []string{"k8s.io", "kubernetes.io"}
)

func checkGroup(group string) error {
	labels := strings.Split(group, ".")
	if len(labels) < 2 {
		return fmt.Errorf("%s needs a dot: CRD groups are DNS names, such as tremor.example.com", pyjson.Quote(group))
	}
	if len(group) > maxGroupLength {
		return fmt.Errorf("%s is too long: at most %d characters", pyjson.Quote(group), maxGroupLength)
	}
	for _, label := range labels {
		if len(label) > maxLabelLength || !dnsLabel.MatchString(label) {
			return fmt.Errorf("%s is not a DNS name: use lower-case letters, digits, '-' and '.'", pyjson.Quote(group))
		}
	}
	if slices.ContainsFunc(reserved, func(r string) bool { return group == r || strings.HasSuffix(group, "."+r) }) {
		return fmt.Errorf("%s is reserved: Kubernetes keeps it for its own APIs", pyjson.Quote(group))
	}
	return nil
}

// ResolveGroup is the API group of the custom resources and where it came from: the
// environment, the tool config, or the owner in either. Unlike the Python runner this one
// has no built-in default, so that upstream's owner is written in one place only. The chart
// always sets the environment variable.
func (c *Config) ResolveGroup() (group, source string, err error) {
	if named := strings.TrimSpace(os.Getenv(apiGroupEnv)); named != "" {
		if err := checkGroup(named); err != nil {
			return "", "", fmt.Errorf("$%s: %w", apiGroupEnv, err)
		}
		return named, "env", nil
	}
	if c.APIGroup != "" {
		return c.APIGroup, "config", nil
	}
	owner := strings.TrimSpace(os.Getenv(ownerEnv))
	if owner == "" {
		owner = c.Owner
	}
	if owner == "" {
		return "", "", fmt.Errorf("no API group: set $%s, or owner or apiGroup in the tool config", apiGroupEnv)
	}
	if !login.MatchString(owner) || len(owner) > 39 {
		return "", "", fmt.Errorf("owner: %s is not a GitHub user or organisation name", pyjson.Quote(owner))
	}
	return fmt.Sprintf("%s.%s.github.io", project, strings.ToLower(owner)), "owner", nil
}
