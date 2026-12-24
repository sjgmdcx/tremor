// Command parity lets the Python unit tests call this module. It is a test tool and in no
// image. tests/unit/go_runner.py is the other end and describes the exchange: one JSON
// message a line, where a call may ask back for what it would ask the API server.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"time"
	_ "time/tzdata"

	"tremor/runner-go/internal/cluster"
	"tremor/runner-go/internal/config"
	"tremor/runner-go/internal/controller"
	"tremor/runner-go/internal/ledger"
	"tremor/runner-go/internal/metrics"
	"tremor/runner-go/internal/pyjson"
	"tremor/runner-go/internal/signed"
	"tremor/runner-go/internal/spec"
	"tremor/runner-go/internal/verdict"
	"tremor/runner-go/internal/when"
)

type object = pyjson.Object

var (
	in  = bufio.NewReader(os.Stdin)
	out = json.NewEncoder(os.Stdout)
	// kept is the metrics of each test, by id.
	kept = map[string]*metrics.Runner{}
)

func receive() (object, error) {
	line, err := in.ReadBytes('\n')
	if err != nil {
		return nil, err
	}
	return pyjson.DecodeObject(line)
}

func send(message object) {
	if err := out.Encode(message); err != nil {
		fmt.Fprintln(os.Stderr, "parity:", err)
		os.Exit(1)
	}
}

// ask has Python answer in place of the API server.
func ask(name string, args ...any) (any, error) {
	if args == nil {
		args = []any{}
	}
	send(object{"ask": name, "args": args})
	reply, err := receive()
	if err != nil {
		return nil, err
	}
	if text, failed := reply["error"].(string); failed {
		if status := pyjson.Int(reply, "status"); status != 0 {
			return nil, &cluster.StatusError{Code: status, Message: text}
		}
		return nil, errors.New(text)
	}
	return reply["ok"], nil
}

func objects(value any) []object {
	var found []object
	for _, item := range pyjson.List(value) {
		found = append(found, item.(object))
	}
	return found
}

// fake is the tests' fake cluster.
type fake struct{ namespace string }

func (f fake) ReadHalt(context.Context) (*cluster.Halt, error) {
	found, err := ask("read_halt", f.namespace)
	if err != nil || found == nil {
		return nil, err
	}
	return &cluster.Halt{
		Reason: pyjson.Str(found, "reason"), By: pyjson.Str(found, "by"), At: pyjson.Str(found, "at"),
	}, nil
}

var asks = map[string][2]string{
	cluster.Experiments: {"list_experiments", "patch_experiment_status"},
	cluster.Approvals:   {"list_approvals", "patch_approval_status"},
	cluster.RunRequests: {"list_run_requests", "patch_run_request_status"},
}

func (f fake) List(_ context.Context, plural string) ([]object, error) {
	found, err := ask(asks[plural][0], f.namespace)
	return objects(found), err
}

func (f fake) PatchStatus(_ context.Context, plural, name string, patch object) error {
	_, err := ask(asks[plural][1], f.namespace, name, patch)
	return err
}

func (f fake) Jobs(context.Context, string) ([]object, error) {
	found, err := ask("list_jobs", f.namespace)
	return objects(found), err
}

func (f fake) CreateJob(_ context.Context, body object) (bool, error) {
	created, err := ask("create_job", f.namespace, body)
	return created == true, err
}

func (f fake) JobMessage(_ context.Context, job string) (string, error) {
	message, err := ask("job_message", f.namespace, job)
	text, _ := message.(string)
	return text, err
}

func (f fake) DeleteRunRequest(_ context.Context, name, uid string) error {
	_, err := ask("delete_run_request", f.namespace, name, uid)
	return err
}

func (f fake) ReadLease(_ context.Context, name string) (object, error) {
	lease, err := ask("read_lease", f.namespace, name)
	return pyjson.Obj(lease), err
}

// Get and Live are the tests' fake verdict store.
func (f fake) Get(_ context.Context, plural, name string) (object, error) {
	method := "get_experiment"
	if plural == cluster.Approvals {
		method = "get_approval"
	}
	found, err := ask(method, name)
	return pyjson.Obj(found), err
}

func (f fake) Live(_ context.Context, experiment string) (*verdict.Live, error) {
	found, err := ask("read_live", experiment)
	if err != nil || found == nil {
		return nil, err
	}
	at, _ := pyjson.Time(pyjson.Get(found, "at"))
	live := &verdict.Live{Job: pyjson.Str(found, "job"), Verdict: pyjson.Str(found, "verdict"), At: at}
	if is, known := pyjson.Get(found, "steady").(bool); known {
		live.Steady = &is
	}
	return live, nil
}

func timeOf(args object, key string) time.Time {
	at, ok := pyjson.Time(args[key])
	if !ok {
		panic(fmt.Sprintf("%s is not a time: %v", key, args[key]))
	}
	return at
}

func problem(err error) any {
	if err == nil {
		return nil
	}
	return err.Error()
}

func found(at time.Time, ok bool) any {
	if !ok {
		return nil
	}
	return pyjson.ISO(at)
}

func schedule(args object) (*when.Schedule, error) {
	var s when.Schedule
	if err := spec.Decode(args["schedule"], &s); err != nil {
		return nil, err
	}
	return &s, s.Check()
}

func call(method string, args object) (any, error) {
	ctx := context.Background()
	text := func(key string) string { return pyjson.Str(args, key) }
	switch method {
	case "reconcile":
		settings, err := config.Parse(pyjson.Obj(args, "config"))
		if err != nil {
			return nil, err
		}
		return controller.Reconcile(ctx, fake{text("namespace")}, &controller.Settings{
			Namespace: text("namespace"), Config: settings,
			APIGroup: text("apiGroup"), DefaultImage: text("defaultImage"),
		}, timeOf(args, "now"))
	case "spec_hash":
		return spec.Hash(text("name"), pyjson.Obj(args, "spec")), nil
	case "validate":
		_, err := spec.ParseExperiment(pyjson.Obj(args, "doc"), text("apiGroup"))
		return problem(err), nil
	case "next_after":
		s, err := schedule(args)
		if err != nil {
			return nil, err
		}
		return found(s.NextAfter(timeOf(args, "after"), text("seed"))), nil
	case "latest_due":
		s, err := schedule(args)
		if err != nil {
			return nil, err
		}
		return found(s.LatestDue(timeOf(args, "after"), timeOf(args, "now"), text("seed"))), nil
	case "refusal":
		var windows when.ChangeWindows
		if err := spec.Decode(args["windows"], &windows); err != nil {
			return nil, err
		}
		if err := windows.Check(); err != nil {
			return nil, err
		}
		refusal := windows.Refuse(timeOf(args, "start"), pyjson.Int(args, "seconds"))
		if refusal == nil {
			return nil, nil
		}
		return object{"message": refusal.Message, "status": refusal.Status}, nil
	case "verify":
		key, err := signed.ParseKey(text("key"))
		if err != nil {
			return nil, err
		}
		return problem(signed.Verify(key, text("signature"), []byte(text("message")), text("namespace"))), nil
	case "authenticate":
		settings, err := config.Parse(object{"approvals": args["settings"]})
		if err != nil {
			return nil, err
		}
		approval, err := spec.ParseApproval(pyjson.Obj(args, "approval"))
		if err != nil {
			return nil, err
		}
		err = signed.Authenticate(approval, &settings.Approvals, timeOf(args, "now"), args["standing"] == true)
		return object{"refused": problem(err), "incomplete": signed.IsIncomplete(err)}, nil
	case "load_config":
		_, err := config.Load(text("path"))
		return problem(err), nil
	case "judge":
		options := verdict.Options{
			Approval: text("approval"), Require: text("require"), MaxAge: verdict.DefaultMaxAge,
		}
		if args["max_age"] != nil {
			options.MaxAge = time.Duration(pyjson.Int(args, "max_age")) * time.Second
		}
		answer, err := verdict.Judge(ctx, fake{}, text("experiment"), options, timeOf(args, "now"))
		if err != nil {
			return nil, err
		}
		return object{"code": answer.Code, "body": answer.Body}, nil
	case "metrics_new":
		id := fmt.Sprint(len(kept))
		kept[id] = metrics.New()
		return id, nil
	}
	return callMetrics(method, args)
}

func callMetrics(method string, args object) (any, error) {
	m := kept[pyjson.Str(args, "id")]
	switch method {
	case "metrics_observe":
		var result controller.Result
		data, err := json.Marshal(args)
		if err != nil {
			return nil, err
		}
		if err := json.Unmarshal(data, &result); err != nil {
			return nil, err
		}
		m.Observe(&result)
	case "metrics_read_ledger":
		found, err := ask("list_ledger")
		var open []ledger.Entry
		for _, item := range pyjson.List(found) {
			beat, _ := pyjson.Time(pyjson.Get(item, "heartbeat"))
			entry, err := ledger.Parse(pyjson.Str(item, "entry"), beat)
			if err != nil {
				return nil, err
			}
			if entry != nil {
				open = append(open, *entry)
			}
		}
		m.Ledger(open, err, timeOf(args, "now"))
	case "metrics_set_leading":
		m.SetLeading(args["leading"] == true)
	case "metrics_render":
		return m.Render(), nil
	default:
		return nil, fmt.Errorf("no such call: %s", method)
	}
	return nil, nil
}

func main() {
	for {
		message, err := receive()
		if err != nil {
			return
		}
		if done, err := call(pyjson.Str(message, "call"), pyjson.Obj(message, "args")); err != nil {
			send(object{"failed": err.Error()})
		} else {
			send(object{"done": done})
		}
	}
}
