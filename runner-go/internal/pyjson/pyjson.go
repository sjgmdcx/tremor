// Package pyjson handles JSON the way the Python side of Tremor does, where the two have
// to produce the same bytes: spec hashes, signed messages and texts people compare.
package pyjson

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"math/big"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// Object is a JSON object as the API server sends it.
type Object = map[string]any

// Decode reads one JSON value and keeps its numbers exactly as written.
func Decode(data []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return nil, err
	}
	if dec.More() {
		return nil, fmt.Errorf("extra data after the JSON value")
	}
	return value, nil
}

// DecodeObject is Decode for a value that must be an object.
func DecodeObject(data []byte) (Object, error) {
	value, err := Decode(data)
	if err != nil {
		return nil, err
	}
	obj, ok := value.(Object)
	if !ok {
		return nil, fmt.Errorf("expected a JSON object")
	}
	return obj, nil
}

// Normal turns any value that can be JSON into the shape Decode gives.
func Normal(value any) any {
	data, err := json.Marshal(value)
	if err != nil {
		panic(fmt.Sprintf("not a JSON value: %v", err)) // only for values this program built
	}
	out, err := Decode(data)
	if err != nil {
		panic(fmt.Sprintf("not a JSON value: %v", err))
	}
	return out
}

// Copy is a deep copy of an object, in the shape Decode gives.
func Copy(obj Object) Object {
	if obj == nil {
		return nil
	}
	return Normal(obj).(Object)
}

// Canonical is json.dumps(value, sort_keys=True, separators=(",", ":"),
// ensure_ascii=False), with whole floats written as integers: 5.0 becomes 5, because the
// API server does not keep the difference.
func Canonical(value any) string {
	var out strings.Builder
	write(&out, value)
	return out.String()
}

func write(out *strings.Builder, value any) {
	switch v := value.(type) {
	case nil:
		out.WriteString("null")
	case bool:
		out.WriteString(strconv.FormatBool(v))
	case string:
		writeString(out, v)
	case json.Number:
		out.WriteString(number(v))
	case []any:
		out.WriteByte('[')
		for i, item := range v {
			if i > 0 {
				out.WriteByte(',')
			}
			write(out, item)
		}
		out.WriteByte(']')
	case Object:
		keys := make([]string, 0, len(v))
		for key := range v {
			keys = append(keys, key)
		}
		slices.Sort(keys) // by bytes, which for UTF-8 is by code point, as in Python
		out.WriteByte('{')
		for i, key := range keys {
			if i > 0 {
				out.WriteByte(',')
			}
			writeString(out, key)
			out.WriteByte(':')
			write(out, v[key])
		}
		out.WriteByte('}')
	default:
		write(out, Normal(v))
	}
}

func number(n json.Number) string {
	text := n.String()
	if !strings.ContainsAny(text, ".eE") {
		if text == "-0" {
			return "0"
		}
		return text
	}
	f, err := n.Float64()
	if err != nil {
		return text
	}
	if f == math.Trunc(f) {
		whole, _ := big.NewFloat(f).Int(nil)
		return whole.String()
	}
	return Float(f)
}

// Float is repr() of a Python float.
func Float(f float64) string {
	if f == math.Trunc(f) && math.Abs(f) < 1e16 {
		return strconv.FormatFloat(f, 'f', 1, 64)
	}
	if size := math.Abs(f); size >= 1e-4 && size < 1e16 {
		return strconv.FormatFloat(f, 'f', -1, 64)
	}
	return strconv.FormatFloat(f, 'e', -1, 64)
}

func writeString(out *strings.Builder, text string) {
	out.WriteByte('"')
	for _, r := range text {
		switch {
		case r == '"' || r == '\\':
			out.WriteByte('\\')
			out.WriteRune(r)
		case r == '\n':
			out.WriteString(`\n`)
		case r == '\r':
			out.WriteString(`\r`)
		case r == '\t':
			out.WriteString(`\t`)
		case r == '\b':
			out.WriteString(`\b`)
		case r == '\f':
			out.WriteString(`\f`)
		case r < 0x20:
			fmt.Fprintf(out, `\u%04x`, r)
		default:
			out.WriteRune(r)
		}
	}
	out.WriteByte('"')
}

// Quote is repr() of a Python string, for texts both runners show.
func Quote(text string) string {
	quote := '\''
	if strings.Contains(text, "'") && !strings.Contains(text, `"`) {
		quote = '"'
	}
	var out strings.Builder
	out.WriteRune(quote)
	for _, r := range text {
		switch {
		case r == quote || r == '\\':
			out.WriteByte('\\')
			out.WriteRune(r)
		case r == '\n':
			out.WriteString(`\n`)
		case r == '\r':
			out.WriteString(`\r`)
		case r == '\t':
			out.WriteString(`\t`)
		case r < 0x20 || r == 0x7f:
			fmt.Fprintf(&out, `\x%02x`, r)
		default:
			out.WriteRune(r)
		}
	}
	out.WriteRune(quote)
	return out.String()
}

// First is the first n characters of a text, as text[:n] in Python.
func First(text string, n int) string {
	if utf8.RuneCountInString(text) <= n {
		return text
	}
	return string([]rune(text)[:n])
}

// --- values out of objects ----------------------------------------------------------

// Get follows keys through nested objects. It is nil if any is missing.
func Get(value any, keys ...string) any {
	for _, key := range keys {
		obj, ok := value.(Object)
		if !ok {
			return nil
		}
		value = obj[key]
	}
	return value
}

// Str is Get for a string, empty if it is something else.
func Str(value any, keys ...string) string {
	text, _ := Get(value, keys...).(string)
	return text
}

// Obj is Get for an object, nil if it is something else.
func Obj(value any, keys ...string) Object {
	obj, _ := Get(value, keys...).(Object)
	return obj
}

// List is Get for a list, nil if it is something else.
func List(value any, keys ...string) []any {
	list, _ := Get(value, keys...).([]any)
	return list
}

// Int is Get for a whole number, 0 if it is something else.
func Int(value any, keys ...string) int {
	switch n := Get(value, keys...).(type) {
	case json.Number:
		if i, err := strconv.Atoi(number(n)); err == nil {
			return i
		}
	case int:
		return n
	}
	return 0
}

// Truthy is bool(value) in Python.
func Truthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return v != ""
	case json.Number:
		f, err := v.Float64()
		return err != nil || f != 0
	case int:
		return v != 0
	case []any:
		return len(v) > 0
	case Object:
		return len(v) > 0
	}
	return true
}

// --- times ----------------------------------------------------------------------------

// Stamp is the time to the second in UTC, as Kubernetes writes it.
func Stamp(at time.Time) string { return at.UTC().Format("2006-01-02T15:04:05Z") }

// ISO is datetime.isoformat() for a time with a zone.
func ISO(at time.Time) string { return isoWith(at, "T") }

// ISOSpace is str() of a datetime.
func ISOSpace(at time.Time) string { return isoWith(at, " ") }

func isoWith(at time.Time, separator string) string {
	text := at.Format("2006-01-02" + separator + "15:04:05")
	if micros := at.Nanosecond() / 1000; micros != 0 {
		text += fmt.Sprintf(".%06d", micros)
	}
	return text + at.Format("-07:00")
}

var layouts = []string{
	"2006-01-02T15:04:05.999999999Z07:00",
	"2006-01-02 15:04:05.999999999Z07:00",
	"2006-01-02T15:04:05.999999999",
	"2006-01-02 15:04:05.999999999",
	"2006-01-02T15:04Z07:00",
	"2006-01-02T15:04",
	"2006-01-02",
}

// Time reads an ISO 8601 time. One without a zone is in UTC.
func Time(value any) (time.Time, bool) {
	text, ok := value.(string)
	if !ok || text == "" {
		return time.Time{}, false
	}
	for _, layout := range layouts {
		if at, err := time.Parse(layout, text); err == nil {
			return at, true
		}
	}
	return time.Time{}, false
}

var notNumbers = regexp.MustCompile(`"(?:[^"\\]|\\.)*"|-?\bInfinity\b|\bNaN\b`)

// DecodePython reads an object that json.dumps wrote. It may have NaN and Infinity in it,
// which are not JSON and are read as null.
func DecodePython(data []byte) (Object, error) {
	return DecodeObject(notNumbers.ReplaceAllFunc(data, func(token []byte) []byte {
		if token[0] == '"' {
			return token
		}
		return []byte("null")
	}))
}
