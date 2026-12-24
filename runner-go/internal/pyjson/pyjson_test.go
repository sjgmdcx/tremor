package pyjson

import "testing"

func TestCanonicalMatchesPython(t *testing.T) {
	// The right-hand sides come from tremor.resources._canonical and json.dumps.
	cases := map[string]string{
		`{"b":1,"a":[1.0,2.5,true,null]}`: `{"a":[1,2.5,true,null],"b":1}`,
		`{"é":"<&>\u2028\u0001"}`:         "{\"é\":\"<&>\u2028\\u0001\"}",
		`1e20`:                            `100000000000000000000`,
		`0.00001`:                         `1e-05`,
		`0.0001`:                          `0.0001`,
		`-0.0`:                            `0`,
	}
	for in, want := range cases {
		value, err := Decode([]byte(in))
		if err != nil {
			t.Fatal(err)
		}
		if got := Canonical(value); got != want {
			t.Errorf("%s: got %s, want %s", in, got, want)
		}
	}
}

func TestQuoteIsPythonsRepr(t *testing.T) {
	cases := map[string]string{"demo": "'demo'", "it's": `"it's"`, "a\nb": `'a\nb'`, `it's "x"`: `'it\'s "x"'`}
	for in, want := range cases {
		if got := Quote(in); got != want {
			t.Errorf("%q: got %s, want %s", in, got, want)
		}
	}
}

func TestDecodePythonReadsNaNAsNull(t *testing.T) {
	got, err := DecodePython([]byte(`{"a": NaN, "b": -Infinity, "c": "say \"NaN\"", "d": [Infinity, 1]}`))
	if err != nil {
		t.Fatal(err)
	}
	if want := `{"a":null,"b":null,"c":"say \"NaN\"","d":[null,1]}`; Canonical(got) != want {
		t.Errorf("got %s, want %s", Canonical(got), want)
	}
}
