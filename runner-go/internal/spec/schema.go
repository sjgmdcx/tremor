// Package spec reads what the runner is given: Experiments, approvals and run requests.
//
// Shapes, types and bounds are checked against JSON Schemas that `tremor manifests`
// generates from the Python models. Rules between fields are in rules.go.
package spec

import (
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"

	"github.com/santhosh-tekuri/jsonschema/v6"
	"golang.org/x/text/language"
	"golang.org/x/text/message"

	"tremor/runner-go/internal/pyjson"
)

//go:embed schemas/*.json
var files embed.FS

var english = message.NewPrinter(language.English)

var compiled = sync.OnceValue(func() map[string]*jsonschema.Schema {
	schemas := map[string]*jsonschema.Schema{}
	compiler := jsonschema.NewCompiler()
	for _, name := range []string{"experiment", "approval", "run-request", "tool-config"} {
		data, err := files.ReadFile("schemas/" + name + ".json")
		if err != nil {
			panic(err)
		}
		doc, err := pyjson.Decode(data)
		if err != nil {
			panic(err)
		}
		if err := compiler.AddResource(name+".json", doc); err != nil {
			panic(err)
		}
		schemas[name] = compiler.MustCompile(name + ".json")
	}
	return schemas
})

// Validate checks a value against one of the generated schemas.
func Validate(name string, value any) error {
	err := compiled()[name].Validate(value)
	var invalid *jsonschema.ValidationError
	if !errors.As(err, &invalid) {
		return err
	}
	var problems []string
	collect(invalid, &problems)
	slices.Sort(problems)
	return errors.New(strings.Join(slices.Compact(problems), "; "))
}

// collect keeps the innermost problems, which name the field that is wrong.
func collect(e *jsonschema.ValidationError, problems *[]string) {
	if len(e.Causes) == 0 {
		where := strings.Join(e.InstanceLocation, ".")
		if where != "" {
			where += ": "
		}
		*problems = append(*problems, where+e.ErrorKind.LocalizedString(english))
	}
	for _, cause := range e.Causes {
		collect(cause, problems)
	}
}

// Decode fills a struct from a value that Validate accepted.
func Decode(value any, into any) error {
	// Canonical writes 5.0 as 5, which a Go int takes.
	if err := json.Unmarshal([]byte(pyjson.Canonical(value)), into); err != nil {
		return fmt.Errorf("cannot read it: %w", err)
	}
	return nil
}
