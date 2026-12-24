package loop

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"k8s.io/client-go/rest"

	"tremor/runner-go/internal/cluster"
	"tremor/runner-go/internal/config"
	"tremor/runner-go/internal/controller"
	"tremor/runner-go/internal/metrics"
	"tremor/runner-go/internal/pyjson"
)

const (
	group     = "chaos.example.org"
	namespace = "tremor-system"
)

var start = time.Date(2026, 12, 21, 12, 0, 0, 0, time.UTC)

// apiServer is as much of an API server as the runner uses: objects by path, resource
// versions on writes, and label selectors.
type apiServer struct {
	mu      sync.Mutex
	objects map[string]pyjson.Object
	version int
	// down answers every request with this status.
	down int
}

func (s *apiServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	reply := func(code int, body any) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		_ = json.NewEncoder(w).Encode(body)
	}
	if s.down != 0 {
		reply(s.down, pyjson.Object{"message": "out of order"})
		return
	}
	data, _ := io.ReadAll(r.Body)
	body, _ := pyjson.DecodeObject(data)
	path := r.URL.Path
	current := s.objects[path]
	store := func(path string) {
		s.version++
		pyjson.Obj(body, "metadata")["resourceVersion"] = fmt.Sprint(s.version)
		s.objects[path] = body
		reply(200, body)
	}
	switch r.Method {
	case http.MethodGet:
		if current != nil {
			reply(200, current)
			return
		}
		if parts := strings.Split(path, "/namespaces/"+namespace+"/"); len(parts) == 2 && !strings.Contains(parts[1], "/") {
			items := []any{}
			for key, obj := range s.objects {
				if strings.HasPrefix(key, path+"/") && matches(obj, r.URL.Query().Get("labelSelector")) {
					items = append(items, obj)
				}
			}
			reply(200, pyjson.Object{"items": items})
			return
		}
		reply(404, pyjson.Object{"message": "not found"})
	case http.MethodPost:
		path += "/" + pyjson.Str(body, "metadata", "name")
		if s.objects[path] != nil {
			reply(409, pyjson.Object{"message": "exists"})
			return
		}
		store(path)
	case http.MethodPut, http.MethodDelete:
		want := pyjson.Str(body, "metadata", "resourceVersion")
		if r.Method == http.MethodDelete {
			want = pyjson.Str(body, "preconditions", "resourceVersion")
		}
		switch {
		case current == nil:
			reply(404, pyjson.Object{})
		case want != pyjson.Str(current, "metadata", "resourceVersion"):
			reply(409, pyjson.Object{})
		case r.Method == http.MethodDelete:
			delete(s.objects, path)
			reply(200, pyjson.Object{})
		default:
			store(path)
		}
	default:
		reply(405, pyjson.Object{})
	}
}

func matches(obj pyjson.Object, selector string) bool {
	for _, term := range strings.Split(selector, ",") {
		if key, value, ok := strings.Cut(term, "="); ok && pyjson.Str(obj, "metadata", "labels", key) != value {
			return false
		}
	}
	return true
}

func (s *apiServer) at(kind string) map[string]pyjson.Object {
	s.mu.Lock()
	defer s.mu.Unlock()
	found := map[string]pyjson.Object{}
	for path, obj := range s.objects {
		if rest, ok := strings.CutPrefix(path[strings.LastIndex(path, "/namespaces/")+len("/namespaces/"+namespace+"/"):], kind+"/"); ok {
			found[rest] = obj
		}
	}
	return found
}

func (s *apiServer) addFault(run string, heartbeat time.Time) string {
	path := "/api/v1/namespaces/" + namespace + "/configmaps/tremor-fault-" + run
	entry := pyjson.Canonical(pyjson.Object{
		"runId": run, "state": "open",
		"openedAt": pyjson.ISO(heartbeat), "expiresAt": pyjson.ISO(heartbeat.Add(time.Hour)),
	})
	s.objects[path] = pyjson.Object{
		"metadata": pyjson.Object{
			"name":        "tremor-fault-" + run,
			"labels":      pyjson.Object{"app.kubernetes.io/managed-by": "tremor", "tremor.dev/ledger": "fault"},
			"annotations": pyjson.Object{"tremor.dev/heartbeat": pyjson.ISO(heartbeat)},
		},
		"data": pyjson.Object{"entry.json": entry},
	}
	return path
}

type fixture struct {
	*testing.T
	server *apiServer
	now    time.Time
	url    string
}

func setUp(t *testing.T) *fixture {
	server := &apiServer{objects: map[string]pyjson.Object{}}
	serving := httptest.NewServer(server)
	t.Cleanup(serving.Close)
	return &fixture{t, server, start, serving.URL}
}

func (f *fixture) runner(holder string) *Runner {
	client, err := cluster.New(&rest.Config{Host: f.url}, namespace, group)
	if err != nil {
		f.Fatal(err)
	}
	settings, err := config.Parse(pyjson.Object{"runner": pyjson.Object{"jobImage": "tremor@sha256:1"}})
	if err != nil {
		f.Fatal(err)
	}
	return &Runner{
		Cluster:        client,
		Settings:       &controller.Settings{Namespace: namespace, Config: settings, APIGroup: group},
		Holder:         holder,
		ServiceAccount: "tremor-runner",
		Metrics:        metrics.New(),
		Clock:          func() time.Time { return f.now },
	}
}

func (f *fixture) pass(r *Runner) {
	f.Helper()
	if err := r.Pass(context.Background()); err != nil {
		f.Fatal(err)
	}
}

func (f *fixture) onlyJob() (string, pyjson.Object) {
	f.Helper()
	jobs := f.server.at("jobs")
	if len(jobs) != 1 {
		f.Fatalf("want one Job, got %d", len(jobs))
	}
	for name, job := range jobs {
		return name, job
	}
	return "", nil
}

func TestOnlyOneReplicaLeads(t *testing.T) {
	f := setUp(t)
	first, second := f.runner("a"), f.runner("b")
	f.pass(first)
	f.pass(second)
	if !first.leading || second.leading {
		t.Fatalf("leading: a %v, b %v", first.leading, second.leading)
	}
	f.now = f.now.Add(31 * time.Second) // a stopped renewing
	f.pass(second)
	f.pass(first)
	if first.leading || !second.leading {
		t.Fatalf("after a's Lease ran out, leading: a %v, b %v", first.leading, second.leading)
	}
}

func TestItWaitsForAPythonRunnerThatLeads(t *testing.T) {
	f := setUp(t)
	// As tremor.lease writes it.
	f.server.objects["/apis/coordination.k8s.io/v1/namespaces/"+namespace+"/leases/tremor-runner"] = pyjson.Object{
		"metadata": pyjson.Object{"name": "tremor-runner", "resourceVersion": "7"},
		"spec": pyjson.Object{
			"holderIdentity": "tremor-runner-python", "leaseDurationSeconds": 30,
			"acquireTime": "2026-12-21T11:00:00.000000Z", "renewTime": "2026-12-21T11:59:55.123456Z",
		},
	}
	r := f.runner("go")
	f.pass(r)
	if r.leading {
		t.Fatal("it leads beside the Python runner")
	}
	f.now = f.now.Add(26 * time.Second)
	f.pass(r)
	if !r.leading {
		t.Fatal("it does not take over once the Python runner has gone")
	}
}

func TestAnOrphanedFaultIsRecoveredBeforeAnythingElse(t *testing.T) {
	f := setUp(t)
	fault := f.server.addFault("dead", f.now.Add(-time.Hour))
	r := f.runner("a")
	f.pass(r)
	name, job := f.onlyJob()
	pod := pyjson.Obj(job, "spec", "template", "spec")
	container := pyjson.List(pod, "containers")[0]
	if got := pyjson.Canonical(pyjson.Get(container, "args")); got !=
		`["recover","--ledger-namespace","tremor-system","--by","tremor-runner"]` {
		t.Errorf("args are %s", got)
	}
	if pyjson.Str(pod, "serviceAccountName") != "tremor-runner" {
		t.Error("a recovery Job must use the runner's account, which may undo faults")
	}
	if got := pyjson.Str(job, "metadata", "labels", "app.kubernetes.io/component"); got != "recover" {
		t.Errorf("a recovery Job is labelled %q and could be taken for a run", got)
	}

	// Another replica takes over and waits for the same Job.
	f.now = f.now.Add(time.Minute)
	other := f.runner("b")
	f.pass(other)
	if again, _ := f.onlyJob(); again != name || other.recovering != name {
		t.Fatalf("b is waiting for %q, not %q", other.recovering, name)
	}

	job["status"] = pyjson.Object{"succeeded": 1}
	delete(f.server.objects, fault)
	f.pass(other)
	if other.recovering != "" || other.recoverDue {
		t.Error("recovery is over and it still waits")
	}
	f.onlyJob()
}

func TestAFailedRecoveryIsTriedAgainOnlyWhenDue(t *testing.T) {
	f := setUp(t)
	f.server.addFault("dead", f.now.Add(-time.Hour))
	r := f.runner("a")
	f.pass(r)
	r.scheduleRecovery(f.now) // Serve does this at the start
	_, job := f.onlyJob()
	job["status"] = pyjson.Object{"failed": 1}
	for range 5 {
		f.now = f.now.Add(10 * time.Second)
		f.pass(r)
	}
	f.onlyJob()
	f.now = f.now.Add(5 * time.Minute)
	f.pass(r)
	if jobs := f.server.at("jobs"); len(jobs) != 2 {
		t.Fatalf("want a second recovery Job after recoverEverySeconds, got %d in all", len(jobs))
	}
}

func TestARunThatJustDiedIsRecoveredOnceItsHeartbeatIsOld(t *testing.T) {
	f := setUp(t)
	f.server.addFault("dying", f.now)
	r := f.runner("a")
	f.pass(r)
	if jobs := f.server.at("jobs"); len(jobs) != 0 {
		t.Fatal("a fault with a fresh heartbeat was taken for an orphan")
	}
	f.now = f.now.Add(91 * time.Second)
	f.pass(r)
	f.onlyJob()
}

func TestAFailingAPIServerEndsThePassAndNotTheRunner(t *testing.T) {
	f := setUp(t)
	r := f.runner("a")
	f.pass(r)
	f.server.down = 500
	if err := r.Pass(context.Background()); err == nil {
		t.Fatal("the failure was not reported")
	}
	if r.leading {
		t.Error("it cannot know that it leads")
	}
	f.server.down = 0
	f.pass(r)
	if !r.leading {
		t.Error("it did not come back")
	}
}

func TestStoppingGivesUpTheLease(t *testing.T) {
	f := setUp(t)
	r := f.runner("a")
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { r.Serve(ctx); close(done) }()
	for len(f.server.at("leases")) == 0 {
		time.Sleep(time.Millisecond)
	}
	stop()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("it did not stop")
	}
	if leases := f.server.at("leases"); len(leases) != 0 {
		t.Error("the next leader has to wait for the Lease to run out")
	}
}
