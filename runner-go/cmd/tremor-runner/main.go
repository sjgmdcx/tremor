// Command tremor-runner is the in-cluster runner in Go. It takes the same arguments, tool
// config and environment as `tremor runner`, starts the same run Jobs and uses the same
// leader Lease. See docs/go-runner.md.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
	_ "time/tzdata" // the image has no zone files

	"tremor/runner-go/internal/cluster"
	"tremor/runner-go/internal/config"
	"tremor/runner-go/internal/controller"
	"tremor/runner-go/internal/listen"
	"tremor/runner-go/internal/loop"
	"tremor/runner-go/internal/metrics"
	"tremor/runner-go/internal/verdict"
)

const (
	// imageEnv is the Python image, which run Jobs and recovery Jobs use.
	imageEnv = "TREMOR_RUNNER_IMAGE"
	// accountEnv is the service account of this pod, for recovery Jobs.
	accountEnv = "TREMOR_SERVICE_ACCOUNT"

	exitUsage = 2
)

// version is set when the image is built.
var version = "dev"

func main() { os.Exit(run(os.Args[1:], os.Stdout, os.Stderr)) }

func run(args []string, stdout, stderr io.Writer) int {
	slog.SetDefault(slog.New(slog.NewTextHandler(stderr, nil)))
	fail := func(err error) int {
		fmt.Fprintf(stderr, "tremor runner: %v\n", err)
		return exitUsage
	}
	if len(args) > 0 && args[0] == "runner" {
		args = args[1:] // the image is started just like the Python one
	}
	flags := flag.NewFlagSet("tremor-runner", flag.ContinueOnError)
	flags.SetOutput(stderr)
	namespace := flags.String("namespace", "", "namespace of the resources (default: the pod's)")
	show := flags.Bool("version", false, "print the version and stop")
	if err := flags.Parse(args); errors.Is(err, flag.ErrHelp) {
		return 0
	} else if err != nil {
		return exitUsage
	}
	if *show {
		fmt.Fprintln(stdout, "tremor-runner", version)
		return 0
	}
	if flags.NArg() > 0 {
		return fail(fmt.Errorf("unexpected argument %q", flags.Arg(0)))
	}
	if *namespace == "" {
		if *namespace = cluster.PodNamespace(); *namespace == "" {
			return fail(errors.New("no namespace; pass --namespace outside a pod"))
		}
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	runner, err := prepare(ctx, *namespace, stdout)
	if err != nil {
		return fail(err)
	}
	runner.Serve(ctx)
	return 0
}

// prepare finds every problem that trying again cannot solve.
func prepare(ctx context.Context, namespace string, stdout io.Writer) (*loop.Runner, error) {
	settings, err := config.Load("")
	if err != nil {
		return nil, err
	}
	group, source, err := settings.ResolveGroup()
	if err != nil {
		return nil, err
	}
	fmt.Fprintf(stdout, "tremor runner: API group %s (from %s)\n", group, source)
	account := strings.TrimSpace(os.Getenv(accountEnv))
	if account == "" {
		return nil, fmt.Errorf("%s must name this pod's service account, which recovery Jobs use", accountEnv)
	}
	client, err := cluster.InCluster(namespace, group)
	if err != nil {
		return nil, err
	}
	if _, err := client.List(ctx, cluster.Experiments); cluster.HasStatus(err, http.StatusNotFound) {
		return nil, fmt.Errorf("this cluster serves no Experiment resource in API group %s. "+
			"Install the CRDs generated for this group (tremor manifests), or, if the group was "+
			"changed after installing, see 'Changing the API group' in docs/fork-guide.md", group)
	} // any other error is left to the loop, which tries again
	runner := &loop.Runner{
		Cluster: client,
		Settings: &controller.Settings{
			Namespace: namespace, Config: settings, APIGroup: group,
			DefaultImage: strings.TrimSpace(os.Getenv(imageEnv)),
		},
		Holder:         holder(),
		ServiceAccount: account,
		Clock:          time.Now,
	}
	if endpoint := settings.Telemetry.Metrics; endpoint != nil {
		runner.Metrics = metrics.New()
		if err := listen.Serve(endpoint.Port, runner.Metrics); err != nil {
			return nil, fmt.Errorf("cannot serve metrics: %w", err)
		}
		slog.Info("serving metrics", "port", endpoint.Port)
	}
	if endpoint := settings.VerdictEndpoint; endpoint != nil {
		tokens, err := verdict.Tokens(os.Getenv(verdict.TokenEnv))
		if err != nil {
			return nil, fmt.Errorf("cannot serve verdicts: %w", err)
		}
		handler := verdict.Handler(verdict.Cluster{Client: client}, tokens, time.Now)
		if err := listen.Serve(endpoint.Port, handler); err != nil {
			return nil, fmt.Errorf("cannot serve verdicts: %w", err)
		}
		slog.Info("serving verdicts", "port", endpoint.Port)
	}
	return runner, nil
}

func holder() string {
	if name := os.Getenv("HOSTNAME"); name != "" {
		return name
	}
	host, _ := os.Hostname()
	return fmt.Sprintf("tremor-runner-%s-%d", host, os.Getpid())
}
