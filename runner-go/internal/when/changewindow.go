package when

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"time"

	"tremor/runner-go/internal/pyjson"
)

// openingDays is how far ahead a refusal looks for the next time the run could start.
const openingDays = 400

// AllowedWindow is a time of day in which runs may start.
type AllowedWindow struct {
	Name  string   `json:"name"`
	Days  []string `json:"days"`
	Start string   `json:"start"`
	End   string   `json:"end"`
}

func (w *AllowedWindow) check() error {
	if w.Days == nil {
		w.Days = Weekdays
	}
	for _, clock := range []string{w.Start, w.End} {
		if err := checkClock(clock); err != nil {
			return err
		}
	}
	if w.Start == "24:00" {
		return fmt.Errorf("start cannot be 24:00; use 00:00 on the next day")
	}
	if w.Start == w.End {
		return fmt.Errorf("start and end are the same; use 00:00 to 24:00 for a whole day")
	}
	return nil
}

type span struct{ opens, closes time.Time }

func (w *AllowedWindow) on(day Day, zone *time.Location) (span, bool) {
	if !slices.Contains(w.Days, Weekdays[day.weekday()]) {
		return span{}, false
	}
	start, end := minutesOf(w.Start), minutesOf(w.End)
	if end < start {
		end += 1440
	}
	return span{utcOf(day, start, zone), utcOf(day, end, zone)}, true
}

// Freeze is whole days on which nothing may run, first and last included.
type Freeze struct {
	Name   string  `json:"name"`
	From   string  `json:"from"`
	To     string  `json:"to"`
	Reason *string `json:"reason"`

	first, last Day
}

func (f *Freeze) check() error {
	var err error
	if f.first, err = ParseDay(f.From); err != nil {
		return err
	}
	if f.last, err = ParseDay(f.To); err != nil {
		return err
	}
	if f.first.After(f.last) {
		return fmt.Errorf("to (%s) is before from (%s)", f.last, f.first)
	}
	return nil
}

func (f *Freeze) span(zone *time.Location) span {
	return span{utcOf(f.first, 0, zone), utcOf(f.last, 1440, zone)}
}

func (f *Freeze) describe() string {
	note := ""
	if f.Reason != nil && *f.Reason != "" {
		note = ": " + *f.Reason
	}
	return fmt.Sprintf("freeze %s (%s to %s)%s", pyjson.Quote(f.Name), f.first, f.last, note)
}

// ChangeWindows is when runs may start. With neither windows nor freezes, at any time.
type ChangeWindows struct {
	TimeZone string           `json:"timeZone"`
	Allowed  []*AllowedWindow `json:"allowed"`
	Freezes  []*Freeze        `json:"freezes"`

	zone *time.Location
}

// Check validates the settings. Call it before the rest.
func (c *ChangeWindows) Check() error {
	var err error
	if c.zone, err = LoadZone(c.TimeZone); err != nil {
		return err
	}
	seen := map[string]bool{}
	for _, w := range c.Allowed {
		if err := w.check(); err != nil {
			return fmt.Errorf("changeWindows.allowed: %w", err)
		}
		if seen["w/"+w.Name] {
			return fmt.Errorf("changeWindows.allowed: the name %s is used twice", pyjson.Quote(w.Name))
		}
		seen["w/"+w.Name] = true
	}
	for _, f := range c.Freezes {
		if err := f.check(); err != nil {
			return fmt.Errorf("changeWindows.freezes: %w", err)
		}
		if seen["f/"+f.Name] {
			return fmt.Errorf("changeWindows.freezes: the name %s is used twice", pyjson.Quote(f.Name))
		}
		seen["f/"+f.Name] = true
	}
	return nil
}

// open is the allowed windows around start to end, with ones that touch joined.
func (c *ChangeWindows) open(start, end time.Time) []span {
	var spans []span
	last := dayOf(end.In(c.zone))
	for day := dayOf(start.In(c.zone)).Add(-1); !day.After(last); day = day.Add(1) {
		for _, w := range c.Allowed {
			if s, ok := w.on(day, c.zone); ok {
				spans = append(spans, s)
			}
		}
	}
	slices.SortFunc(spans, func(a, b span) int {
		return cmp.Or(a.opens.Compare(b.opens), a.closes.Compare(b.closes))
	})
	var joined []span
	for _, s := range spans {
		if n := len(joined); n > 0 && !s.opens.After(joined[n-1].closes) {
			if s.closes.After(joined[n-1].closes) {
				joined[n-1].closes = s.closes
			}
		} else {
			joined = append(joined, s)
		}
	}
	return joined
}

// Blocked is why a run that needs this many seconds may not start then, empty if it may.
func (c *ChangeWindows) Blocked(start time.Time, seconds int) string {
	end := start.Add(time.Duration(seconds) * time.Second)
	for _, freeze := range c.Freezes {
		s := freeze.span(c.zone)
		if !start.Before(s.opens) && start.Before(s.closes) {
			return freeze.describe() + " is in force"
		}
		if start.Before(s.opens) && s.opens.Before(end) {
			return fmt.Sprintf("the run needs up to %ds and %s begins before that", seconds, freeze.describe())
		}
	}
	if len(c.Allowed) == 0 {
		return ""
	}
	for _, s := range c.open(start, end) {
		if !start.Before(s.opens) && start.Before(s.closes) {
			if !end.After(s.closes) {
				return ""
			}
			return fmt.Sprintf("the run needs up to %ds and the change window closes before that, at %s", seconds, show(s.closes, c.zone))
		}
	}
	names := make([]string, len(c.Allowed))
	for i, w := range c.Allowed {
		names[i] = w.Name
	}
	return fmt.Sprintf("%s is outside the allowed change windows (%s)", show(start, c.zone), strings.Join(names, ", "))
}

// openings is every time after start when a window opens or a freeze ends, in order.
func (c *ChangeWindows) openings(start time.Time) []time.Time {
	limit := start.AddDate(0, 0, openingDays)
	var times []time.Time
	for _, freeze := range c.Freezes {
		if ends := freeze.span(c.zone).closes; ends.After(start) && !ends.After(limit) {
			times = append(times, ends)
		}
	}
	first := dayOf(start.In(c.zone))
	for offset := range openingDays {
		for _, w := range c.Allowed {
			if s, ok := w.on(first.Add(offset), c.zone); ok && s.opens.After(start) {
				times = append(times, s.opens)
			}
		}
	}
	slices.SortFunc(times, time.Time.Compare)
	return times
}

// Refusal is why a run may not start now, and when it next could.
type Refusal struct {
	Message string
	// Status is the refusal field of an approval's status.
	Status pyjson.Object
}

// Refuse is nil if a run that needs this many seconds may start then.
func (c *ChangeWindows) Refuse(start time.Time, seconds int) *Refusal {
	reason := c.Blocked(start, seconds)
	if reason == "" {
		return nil
	}
	status := pyjson.Object{"by": "change-window"}
	for _, at := range c.openings(start) {
		if c.Blocked(at, seconds) == "" {
			status["nextOpening"] = pyjson.Stamp(at)
			return &Refusal{fmt.Sprintf("%s; the next opening is %s", reason, show(at, c.zone)), status}
		}
	}
	return &Refusal{fmt.Sprintf("%s; there is no opening in the next %d days", reason, openingDays), status}
}
