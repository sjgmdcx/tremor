package spec

import (
	"fmt"
	"net/netip"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/when"
)

// The rules a JSON Schema cannot hold, in the order of src/tremor/schema.py. When one
// changes there, change it here: the unit tests run both and fail if they disagree.

const external = "external"

func set(names ...string) map[string]bool {
	out := map[string]bool{}
	for _, name := range names {
		out[name] = true
	}
	return out
}

var (
	nodeFaults         = set("node-cordon", "node-drain", "node-stop", "host-stress", "runtime-outage")
	controlPlaneFaults = set("control-plane-stop")
	httpFaults         = set("http-delay", "http-abort")
	tcpFaults          = set("tcp-latency", "tcp-bandwidth", "tcp-timeout", "tcp-reset")
	podFaults          = set("network-latency", "network-loss", "network-partition", "network-bandwidth",
		"pod-stress", "container-kill", "pod-delete")
	protectedNamespaces = set("kube-system", "kube-public", "kube-node-lease")
)

const (
	maxControlPlaneSeconds  = 600
	maxRuntimeOutageSeconds = 240
	maxRangeSamples         = 1000
	maxLatencyMs            = 30_000
	maxTimeoutMs            = 300_000
	maxResetMs              = 5_000
	minRateBits             = 8_000
	maxRateBits             = 10_000_000_000
)

var (
	hostForm    = regexp.MustCompile(`^[a-z0-9_.:\-]+$`)
	sizeForm    = regexp.MustCompile(`^([0-9]+)(B|KB|MB|GB|KiB|MiB|GiB)?$`)
	latencyForm = regexp.MustCompile(`^([0-9]{1,9})(ms|s)$`)
	rateForm    = regexp.MustCompile(`^([0-9]{1,12})(kbit|mbit|gbit)$`)
	labelForm   = regexp.MustCompile(`^([a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/)?` +
		labelName + `(=(` + labelName + `)?)?$`)
)

const labelName = `[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?`

type workload struct {
	Kind string `json:"kind"`
	Name string `json:"name"`
}

type probe struct {
	Type  string `json:"type"`
	Name  string `json:"name"`
	URL   string `json:"url"`
	Query string `json:"query"`
	Range *struct {
		Window duration  `json:"window"`
		Step   *duration `json:"step"`
	} `json:"range"`
	Check               string    `json:"check"`
	Namespace           *string   `json:"namespace"`
	Workload            *workload `json:"workload"`
	PodDisruptionBudget *string   `json:"podDisruptionBudget"`
	LabelSelector       *string   `json:"labelSelector"`
}

type fault struct {
	Type      string    `json:"type"`
	Stressor  string    `json:"stressor"`
	Load      *int      `json:"load"`
	Size      *string   `json:"size"`
	Component string    `json:"component"`
	Workload  *workload `json:"workload"`
	Peer      *struct {
		LabelSelector *string  `json:"labelSelector"`
		MaxPods       *int     `json:"maxPods"`
		CIDRs         []string `json:"cidrs"`
		APIServer     *bool    `json:"apiServer"`
	} `json:"peer"`
	Latency       string    `json:"latency"`
	Jitter        *string   `json:"jitter"`
	Rate          string    `json:"rate"`
	Delay         string    `json:"delay"`
	After         *string   `json:"after"`
	Service       *string   `json:"service"`
	Route         *workload `json:"route"`
	PatchExisting *bool     `json:"patchExisting"`
	Tool          string    `json:"tool"`
	Description   string    `json:"description"`
}

type document struct {
	Metadata struct {
		Name string `json:"name"`
	} `json:"metadata"`
	Hypothesis  string `json:"hypothesis"`
	SteadyState struct {
		AllowedHosts []string `json:"allowedHosts"`
		Probes       []probe  `json:"probes"`
	} `json:"steadyState"`
	Fault       fault `json:"fault"`
	BlastRadius struct {
		Namespace            string    `json:"namespace"`
		LabelSelector        *string   `json:"labelSelector"`
		WorkloadRef          *workload `json:"workloadRef"`
		OptInLabel           *string   `json:"optInLabel"`
		ExcludeLabels        []string  `json:"excludeLabels"`
		Percent              *int      `json:"percent"`
		PodDisruptionBudgets string    `json:"podDisruptionBudgets"`
	} `json:"blastRadius"`
	Nodes *struct {
		Names []string `json:"names"`
	} `json:"nodes"`
	AbortConditions []struct {
		Probe string `json:"probe"`
	} `json:"abortConditions"`
	Restore struct {
		TimeoutSeconds *int `json:"timeoutSeconds"`
	} `json:"restore"`
	Duration duration       `json:"duration"`
	Schedule *when.Schedule `json:"schedule"`
}

func (d *document) check() (*Experiment, error) {
	restore := defaultRestoreSeconds
	if d.Restore.TimeoutSeconds != nil {
		restore = *d.Restore.TimeoutSeconds
	}
	if d.Schedule != nil {
		if err := d.Schedule.Check(); err != nil {
			return nil, fmt.Errorf("schedule: %w", err)
		}
	}
	for _, rule := range []func() error{
		func() error { return notBlank("hypothesis", d.Hypothesis) },
		d.checkProbes,
		func() error { return d.Fault.check() },
		d.checkBlastRadius,
		d.checkTargets,
		func() error { return d.checkRandom(restore) },
		func() error { return d.checkLength(restore) },
		d.checkAbortConditions,
	} {
		if err := rule(); err != nil {
			return nil, err
		}
	}
	return &Experiment{
		Name:           d.Metadata.Name,
		FaultType:      d.Fault.Type,
		Namespace:      d.BlastRadius.Namespace,
		Duration:       int(d.Duration),
		RestoreTimeout: restore,
		Schedule:       d.Schedule,
	}, nil
}

func notBlank(field, text string) error {
	if strings.TrimSpace(text) == "" {
		return fmt.Errorf("%s must not be blank", field)
	}
	return nil
}

func optionalNotBlank(field string, text *string) error {
	if text == nil {
		return nil
	}
	return notBlank(field, *text)
}

func unique(what string, items []string) error {
	for i, item := range items {
		if slices.Contains(items[:i], item) {
			return fmt.Errorf("%s must be unique", what)
		}
	}
	return nil
}

// --- probes ---------------------------------------------------------------------------

func (d *document) checkProbes() error {
	allowed := map[string]bool{}
	for _, raw := range d.SteadyState.AllowedHosts {
		host := strings.ToLower(strings.TrimSpace(raw))
		if !hostForm.MatchString(host) || (strings.Contains(host, ":") && !isIPv6(host)) {
			return fmt.Errorf("allowedHosts entry %s must be a bare hostname or IP address (no scheme, port, path or wildcard)", pyjson.Quote(raw))
		}
		allowed[host] = true
	}
	var names []string
	for i := range d.SteadyState.Probes {
		p := &d.SteadyState.Probes[i]
		names = append(names, p.Name)
		if err := p.check(allowed); err != nil {
			return fmt.Errorf("probe %s: %w", pyjson.Quote(p.Name), err)
		}
	}
	return unique("probe names", names)
}

func isIPv6(host string) bool {
	addr, err := netip.ParseAddr(host)
	return err == nil && addr.Is6()
}

func probeHost(raw string) (string, error) {
	parsed, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return "", fmt.Errorf("invalid probe URL: %w", err)
	}
	if port := parsed.Port(); port != "" {
		if n, err := strconv.Atoi(port); err != nil || n > 65535 {
			return "", fmt.Errorf("invalid probe URL %s: bad port", pyjson.Quote(raw))
		}
	}
	if scheme := strings.ToLower(parsed.Scheme); scheme != "http" && scheme != "https" {
		return "", fmt.Errorf("probe URL %s must use http or https", pyjson.Quote(raw))
	}
	if parsed.Hostname() == "" {
		return "", fmt.Errorf("probe URL %s has no host", pyjson.Quote(raw))
	}
	if parsed.User != nil {
		return "", fmt.Errorf("probe URL %s must not contain credentials", pyjson.Quote(raw))
	}
	return strings.ToLower(parsed.Hostname()), nil
}

func (p *probe) check(allowed map[string]bool) error {
	if p.Type == "kubernetes" {
		return p.checkKubernetes()
	}
	host, err := probeHost(p.URL)
	if err != nil {
		return err
	}
	if !allowed[host] {
		return fmt.Errorf("it calls host %s, which is not in steadyState.allowedHosts", pyjson.Quote(host))
	}
	if p.Type != "prometheus" {
		return nil
	}
	if err := notBlank("query", p.Query); err != nil {
		return err
	}
	if p.Range != nil {
		step := 15
		if p.Range.Step != nil {
			step = int(*p.Range.Step)
		}
		if step > int(p.Range.Window) {
			return fmt.Errorf("range step must not be longer than window")
		}
		if int(p.Range.Window)/step+1 > maxRangeSamples {
			return fmt.Errorf("range may ask for at most %d samples; raise step", maxRangeSamples)
		}
	}
	return nil
}

func (p *probe) checkKubernetes() error {
	for _, f := range []struct {
		check, field string
		given        bool
	}{
		{"available-replicas", "workload", p.Workload != nil},
		{"disruptions-allowed", "podDisruptionBudget", p.PodDisruptionBudget != nil},
		{"restart-count", "labelSelector", p.LabelSelector != nil},
	} {
		if p.Check != f.check {
			if f.given {
				return fmt.Errorf("%s applies only to check %s", f.field, f.check)
			}
			continue
		}
		// The blast radius's selector says nothing about pods in another namespace.
		if !f.given && (p.Check != "restart-count" || p.Namespace != nil) {
			return fmt.Errorf("check %s needs %s", p.Check, f.field)
		}
	}
	return optionalNotBlank("labelSelector", p.LabelSelector)
}

// --- faults ---------------------------------------------------------------------------

func milliseconds(text string) (int, error) {
	match := latencyForm.FindStringSubmatch(text)
	if match == nil {
		return 0, fmt.Errorf("%s must be whole milliseconds or seconds, such as 200ms or 1s", pyjson.Quote(text))
	}
	n, _ := strconv.Atoi(match[1])
	if match[2] == "s" {
		n *= 1000
	}
	return n, nil
}

func inRange(field, text string, most int) (int, error) {
	ms, err := milliseconds(text)
	if err == nil && (ms < 1 || ms > most) {
		err = fmt.Errorf("%s must be between 1ms and %dms", field, most)
	}
	return ms, err
}

func (f *fault) check() error {
	if err := f.checkPeer(); err != nil {
		return err
	}
	switch f.Type {
	case "host-stress", "pod-stress":
		return f.checkStress()
	case "network-latency", "tcp-latency":
		latency, err := inRange("latency", f.Latency, maxLatencyMs)
		if err != nil {
			return err
		}
		if f.Jitter != nil {
			jitter, err := milliseconds(*f.Jitter)
			if err != nil {
				return err
			}
			if jitter > latency {
				return fmt.Errorf("jitter must not exceed latency")
			}
		}
	case "network-bandwidth", "tcp-bandwidth":
		match := rateForm.FindStringSubmatch(f.Rate)
		if match == nil {
			return fmt.Errorf("rate %s must be whole kbit, mbit or gbit per second, such as 1mbit", pyjson.Quote(f.Rate))
		}
		n, _ := strconv.Atoi(match[1])
		unit := map[string]int{"kbit": 1_000, "mbit": 1_000_000, "gbit": 1_000_000_000}[match[2]]
		if n > maxRateBits || n*unit < minRateBits || n*unit > maxRateBits {
			return fmt.Errorf("rate must be between 8kbit and 10gbit")
		}
	case "http-delay", "http-abort":
		if (f.Service == nil) == (f.Route == nil) {
			return fmt.Errorf("%s needs exactly one of service or route", f.Type)
		}
		if f.PatchExisting != nil && f.Service == nil {
			return fmt.Errorf("patchExisting applies only to service")
		}
		if f.Type == "http-delay" {
			_, err := inRange("delay", f.Delay, maxLatencyMs)
			return err
		}
	case "tcp-timeout", "tcp-reset":
		most := maxTimeoutMs
		if f.Type == "tcp-reset" {
			most = maxResetMs
		}
		if f.After != nil {
			_, err := inRange("after", *f.After, most)
			return err
		}
	case external:
		if err := notBlank("tool", f.Tool); err != nil {
			return err
		}
		return notBlank("description", f.Description)
	}
	return nil
}

func (f *fault) checkStress() error {
	if f.Stressor == "cpu" {
		if f.Load == nil {
			return fmt.Errorf("%s with stressor cpu needs load (1 to 100)", f.Type)
		}
		if f.Size != nil {
			return fmt.Errorf("size applies only to stressor memory")
		}
		return nil
	}
	if f.Load != nil {
		return fmt.Errorf("load applies only to stressor cpu")
	}
	empty := true
	if f.Size != nil {
		if match := sizeForm.FindStringSubmatch(*f.Size); match != nil {
			empty = f.Type == "pod-stress" && strings.Trim(match[1], "0") == ""
		}
	}
	if empty {
		return fmt.Errorf("%s with stressor memory needs a size, such as 256MiB", f.Type)
	}
	return nil
}

func (f *fault) checkPeer() error {
	peer := f.Peer
	if peer == nil {
		return nil
	}
	kinds := 0
	for _, given := range []bool{peer.LabelSelector != nil, peer.CIDRs != nil, peer.APIServer != nil} {
		if given {
			kinds++
		}
	}
	if peer.APIServer != nil && !*peer.APIServer {
		return fmt.Errorf("peer apiServer can only be true; leave it out otherwise")
	}
	if kinds != 1 {
		return fmt.Errorf("peer needs exactly one of labelSelector, cidrs or apiServer")
	}
	if peer.LabelSelector == nil && peer.MaxPods != nil {
		return fmt.Errorf("peer maxPods applies only to labelSelector")
	}
	var networks []string
	for _, raw := range peer.CIDRs {
		text := raw
		if !strings.Contains(text, "/") {
			addr, err := netip.ParseAddr(text)
			if err != nil {
				return fmt.Errorf("peer cidrs entry %s must be an IP address or range", pyjson.Quote(raw))
			}
			text = fmt.Sprintf("%s/%d", text, addr.BitLen())
		}
		network, err := netip.ParsePrefix(text)
		if err != nil || network.Masked() != network {
			return fmt.Errorf("peer cidrs entry %s must be an IP address or range, with no host bits set", pyjson.Quote(raw))
		}
		if network.Bits() == 0 {
			return fmt.Errorf("%s is every address; leave peer out for all traffic", pyjson.Quote(raw))
		}
		networks = append(networks, network.String())
	}
	if err := unique("peer cidrs", networks); err != nil {
		return err
	}
	return optionalNotBlank("peer labelSelector", peer.LabelSelector)
}

// --- targets --------------------------------------------------------------------------

func (d *document) checkBlastRadius() error {
	br := &d.BlastRadius
	if protectedNamespaces[br.Namespace] {
		return fmt.Errorf("namespace %s is protected and cannot be targeted", pyjson.Quote(br.Namespace))
	}
	if br.OptInLabel != nil && !labelForm.MatchString(*br.OptInLabel) {
		return fmt.Errorf("optInLabel %s must be key or key=value", pyjson.Quote(*br.OptInLabel))
	}
	for _, label := range br.ExcludeLabels {
		if !labelForm.MatchString(label) {
			return fmt.Errorf("excludeLabels entry %s must be key or key=value", pyjson.Quote(label))
		}
	}
	if err := unique("excludeLabels", br.ExcludeLabels); err != nil {
		return err
	}
	if br.LabelSelector != nil && br.WorkloadRef != nil {
		return fmt.Errorf("blastRadius needs exactly one of labelSelector or workloadRef")
	}
	return optionalNotBlank("blastRadius.labelSelector", br.LabelSelector)
}

func (d *document) checkTargets() error {
	br, kind := &d.BlastRadius, d.Fault.Type
	if kind == "attack-step" {
		// The blast radius is the decoy namespace. An attack step picks no pods.
		if br.LabelSelector != nil || br.WorkloadRef != nil {
			return fmt.Errorf("an attack-step blastRadius is its namespace only: no labelSelector or workloadRef, because the step acts on the decoy, not on pods")
		}
	} else if (br.LabelSelector == nil) == (br.WorkloadRef == nil) {
		return fmt.Errorf("blastRadius needs exactly one of labelSelector or workloadRef")
	}
	if nodeFaults[kind] {
		if d.Nodes == nil {
			return fmt.Errorf("fault %s needs nodes.names, listing each node", pyjson.Quote(kind))
		}
		if err := unique("node names", d.Nodes.Names); err != nil {
			return err
		}
	} else if d.Nodes != nil {
		return fmt.Errorf("nodes is only for node faults")
	}
	if br.Percent != nil && !podFaults[kind] {
		return fmt.Errorf("percent applies only to faults that pick pods, not %s", pyjson.Quote(kind))
	}
	if br.OptInLabel != nil && !podFaults[kind] {
		return fmt.Errorf("optInLabel applies only to faults that pick pods, not %s", pyjson.Quote(kind))
	}
	if kind == external || nodeFaults[kind] || controlPlaneFaults[kind] || httpFaults[kind] || tcpFaults[kind] {
		field := ""
		if len(br.ExcludeLabels) > 0 {
			field = "excludeLabels"
		} else if br.PodDisruptionBudgets == "ignore" {
			field = "podDisruptionBudgets: ignore"
		}
		if field != "" {
			return fmt.Errorf("%s does not apply to %s: Tremor does not pick its pods", field, pyjson.Quote(kind))
		}
	}
	if (kind == "scale-down" || kind == "rollout-restart") && br.WorkloadRef != nil && *br.WorkloadRef != *d.Fault.Workload {
		return fmt.Errorf("blastRadius.workloadRef must be the workload the fault acts on")
	}
	return nil
}

func (d *document) checkRandom(restore int) error {
	if d.Schedule == nil || d.Schedule.Random == nil {
		return nil
	}
	if d.BlastRadius.OptInLabel == nil {
		return fmt.Errorf("schedule.random needs blastRadius.optInLabel: only pods whose owners have labelled them may be hit at a time nobody chose")
	}
	needed, each := int(d.Duration)+restore, d.Schedule.Random.MinutesPerRun()
	if each*60 < needed {
		return fmt.Errorf("a run can take %ds, but runsPerDay leaves each one %d minute(s) of the window", needed, each)
	}
	return nil
}

func (d *document) checkLength(restore int) error {
	switch kind := d.Fault.Type; {
	case controlPlaneFaults[kind] && d.Duration > maxControlPlaneSeconds:
		return fmt.Errorf("control-plane faults must not run longer than %d seconds", maxControlPlaneSeconds)
	case kind == "runtime-outage" && d.Duration > maxRuntimeOutageSeconds:
		return fmt.Errorf("runtime-outage must not run longer than %d seconds", maxRuntimeOutageSeconds)
	case kind == external && len(d.SteadyState.Probes) == 0:
		return fmt.Errorf("an external fault needs at least one probe: watching is all Tremor does")
	case kind == external && restore != defaultRestoreSeconds:
		return fmt.Errorf("restore does not apply: Tremor cannot undo a fault another tool injects")
	}
	return nil
}

func (d *document) checkAbortConditions() error {
	for _, condition := range d.AbortConditions {
		if !slices.ContainsFunc(d.SteadyState.Probes, func(p probe) bool { return p.Name == condition.Probe }) {
			return fmt.Errorf("abort condition references unknown probe %s", pyjson.Quote(condition.Probe))
		}
	}
	return nil
}
