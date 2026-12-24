// Package when works out times: schedules, random times and change windows. It is
// tremor.localtime, tremor.schedule and tremor.changewindow in Go.
package when

import (
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata" // the image has no time zone files

	"tremor/runner-go/internal/pyjson"
)

// Weekdays in the order Python counts them, from Monday.
var Weekdays = []string{"mon", "tue", "wed", "thu", "fri", "sat", "sun"}

var clockForm = regexp.MustCompile(`^(([01][0-9]|2[0-3]):[0-5][0-9]|24:00)$`)

// Day is a calendar date with no zone.
type Day struct {
	year  int
	month time.Month
	day   int
}

func dayOf(at time.Time) Day {
	y, m, d := at.Date()
	return Day{y, m, d}
}

// ParseDay reads YYYY-MM-DD, with or without the midnight a YAML reader may add.
func ParseDay(text string) (Day, error) {
	at, err := time.Parse("2006-01-02", strings.TrimSuffix(text, "T00:00:00Z"))
	if err != nil {
		return Day{}, fmt.Errorf("%s is not a date; write it as YYYY-MM-DD", pyjson.Quote(text))
	}
	return dayOf(at), nil
}

func (d Day) midnightUTC() time.Time { return time.Date(d.year, d.month, d.day, 0, 0, 0, 0, time.UTC) }

// Add moves by whole days.
func (d Day) Add(days int) Day { return dayOf(d.midnightUTC().AddDate(0, 0, days)) }

// After says whether d is later than other.
func (d Day) After(other Day) bool { return d.midnightUTC().After(other.midnightUTC()) }

func (d Day) String() string { return d.midnightUTC().Format("2006-01-02") }

// weekday counts from Monday, as Python does.
func (d Day) weekday() int { return (int(d.midnightUTC().Weekday()) + 6) % 7 }

// LoadZone finds an IANA time zone. An empty name means UTC, the default everywhere.
func LoadZone(name string) (*time.Location, error) {
	if name == "" {
		return time.UTC, nil
	}
	zone, err := time.LoadLocation(name)
	if err != nil || name == "Local" {
		return nil, fmt.Errorf("%s is not a known time zone; use an IANA name such as Europe/Dublin", pyjson.Quote(name))
	}
	return zone, nil
}

func checkClock(text string) error {
	if !clockForm.MatchString(text) {
		return fmt.Errorf("%s is not a time; write it as HH:MM, from 00:00 to 24:00", pyjson.Quote(text))
	}
	return nil
}

func minutesOf(clock string) int {
	hours, minutes, _ := strings.Cut(clock, ":")
	h, _ := strconv.Atoi(hours)
	m, _ := strconv.Atoi(minutes)
	return h*60 + m
}

func checkDays(days []string) error {
	for i, day := range days {
		if slices.Contains(days[:i], day) {
			return fmt.Errorf("days must be unique")
		}
	}
	return nil
}

// utcOf is a wall-clock minute of a day in UTC. 1440 is midnight at the end of the day. A
// time that happens twice when the clocks go back is the first one. For one that the
// clocks skip it uses the offset from before, and onTheClock tells that it is not there.
//
// time.Date does not say which of two offsets it picks, so it is not used for this.
func utcOf(day Day, minute int, zone *time.Location) time.Time {
	wall := day.midnightUTC().Add(time.Duration(minute) * time.Minute)
	offsetAt := func(at time.Time) time.Duration {
		_, seconds := at.In(zone).Zone()
		return time.Duration(seconds) * time.Second
	}
	before, after := offsetAt(wall.Add(-24*time.Hour)), offsetAt(wall.Add(24*time.Hour))
	first := wall.Add(-before)
	if before == after || offsetAt(first) == before {
		return first
	}
	if second := wall.Add(-after); offsetAt(second) == after {
		return second
	}
	return first
}

func onTheClock(at time.Time, day Day, minute int, zone *time.Location) bool {
	local := at.In(zone)
	return dayOf(local) == day && local.Hour()*60+local.Minute() == minute
}

func show(at time.Time, zone *time.Location) string {
	return at.In(zone).Format("2006-01-02 15:04 MST")
}
