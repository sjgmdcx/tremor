package when

import (
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"tremor/runner-go/internal/pyjson"
)

const (
	// Long enough to find 29 February on either side of a century without one.
	searchDays = 366*8 + 1
	// Long enough that the rarest random schedule all but certainly has a time in it.
	randomSearchDays = 366 * 200

	defaultStartingDeadline = 300
)

type field struct {
	label     string
	low, high int
	names     []string // the first stands for low
}

var fields = []field{
	{"minute", 0, 59, nil},
	{"hour", 0, 23, nil},
	{"day of month", 1, 31, nil},
	{"month", 1, 12, []string{"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}},
	{"day of week", 0, 7, []string{"sun", "mon", "tue", "wed", "thu", "fri", "sat"}},
}

func digits(text string) (int, bool) {
	if text == "" || strings.Trim(text, "0123456789") != "" {
		return 0, false
	}
	n, err := strconv.Atoi(text)
	return n, err == nil
}

func (f field) number(text string) (int, error) {
	value := slices.Index(f.names, strings.ToLower(text)) + f.low
	if value < f.low {
		var ok bool
		if value, ok = digits(text); !ok {
			return 0, fmt.Errorf("%s: %s is not a value", f.label, pyjson.Quote(text))
		}
	}
	if value < f.low || value > f.high {
		return 0, fmt.Errorf("%s: %s is not between %d and %d", f.label, text, f.low, f.high)
	}
	return value, nil
}

func (f field) parse(text string) (map[int]bool, error) {
	values := map[int]bool{}
	for part := range strings.SplitSeq(text, ",") {
		span, stepText, stepped := strings.Cut(part, "/")
		step := 1
		if stepped {
			var ok bool
			if step, ok = digits(stepText); !ok || step == 0 {
				return nil, fmt.Errorf("%s: %s has a step that is not 1 or more", f.label, pyjson.Quote(part))
			}
		}
		first, last := f.low, f.high
		var err error
		if start, end, ranged := strings.Cut(span, "-"); span == "*" {
			// every value
		} else if ranged {
			if first, err = f.number(start); err != nil {
				return nil, err
			}
			if last, err = f.number(end); err != nil {
				return nil, err
			}
			if f.label == "day of week" && strings.EqualFold(end, "sun") {
				last = 7
			}
			if last < first {
				return nil, fmt.Errorf("%s: %s runs backwards", f.label, pyjson.Quote(span))
			}
		} else {
			if first, err = f.number(span); err != nil {
				return nil, err
			}
			if !stepped {
				last = first
			}
		}
		for v := first; v <= last; v += step {
			values[v] = true
		}
	}
	return values, nil
}

type cron struct {
	times                  []int // minutes past midnight, in order
	days, months, weekdays map[int]bool
	// Cron's rule: with both day fields restricted, a day that matches either counts.
	eitherDay bool
}

func (c *cron) on(day Day) bool {
	if !c.months[int(day.month)] {
		return false
	}
	byDate, byWeekday := c.days[day.day], c.weekdays[(day.weekday()+1)%7]
	if c.eitherDay {
		return byDate || byWeekday
	}
	return byDate && byWeekday
}

func parseCron(text string) (*cron, error) {
	parts := strings.Fields(text)
	if len(parts) != len(fields) {
		return nil, fmt.Errorf("%s is not a cron schedule; give five fields: minute, hour, day of month, month, day of week", pyjson.Quote(text))
	}
	var parsed [5]map[int]bool
	for i, f := range fields {
		var err error
		if parsed[i], err = f.parse(parts[i]); err != nil {
			return nil, err
		}
	}
	c := &cron{
		days:      parsed[2],
		months:    parsed[3],
		weekdays:  map[int]bool{},
		eitherDay: !strings.HasPrefix(parts[2], "*") && !strings.HasPrefix(parts[4], "*"),
	}
	for d := range parsed[4] {
		c.weekdays[d%7] = true
	}
	for hour := range parsed[1] {
		for minute := range parsed[0] {
			c.times = append(c.times, hour*60+minute)
		}
	}
	slices.Sort(c.times)
	leap := Day{2024, time.January, 1}
	for i := range 366 * 4 {
		if c.on(leap.Add(i)) {
			return c, nil
		}
	}
	return nil, fmt.Errorf("%s never comes round: no such day exists", pyjson.Quote(text))
}

// RandomTimes is runs at random times inside a window on the days listed.
type RandomTimes struct {
	Days       []string `json:"days"`
	Start      string   `json:"start"`
	End        string   `json:"end"`
	OneDayIn   int      `json:"oneDayIn"`
	RunsPerDay int      `json:"runsPerDay"`
}

func (r *RandomTimes) check() error {
	if r.Days == nil {
		r.Days = Weekdays[:5]
	}
	r.OneDayIn, r.RunsPerDay = max(r.OneDayIn, 1), max(r.RunsPerDay, 1)
	if err := checkDays(r.Days); err != nil {
		return err
	}
	for _, clock := range []string{r.Start, r.End} {
		if err := checkClock(clock); err != nil {
			return err
		}
	}
	if minutesOf(r.End) <= minutesOf(r.Start) {
		return fmt.Errorf("end must be later than start, on the same day")
	}
	if r.MinutesPerRun() < 1 {
		return fmt.Errorf("the window has fewer minutes than runsPerDay")
	}
	return nil
}

// MinutesPerRun is the length of the part of the window each run has to itself.
func (r *RandomTimes) MinutesPerRun() int {
	return (minutesOf(r.End) - minutesOf(r.Start)) / r.RunsPerDay
}

// on draws the times from the date and the seed, as tremor.schedule.RandomTimes.on does.
func (r *RandomTimes) on(day Day, seed string) []int {
	if !slices.Contains(r.Days, Weekdays[day.weekday()]) {
		return nil
	}
	draw := func(what string, below int) int {
		digest := sha256.Sum256([]byte(seed + "/" + day.String() + "/" + what))
		return int(binary.BigEndian.Uint64(digest[:8]) % uint64(below))
	}
	if draw("day", r.OneDayIn) != 0 {
		return nil
	}
	first, length := minutesOf(r.Start), r.MinutesPerRun()
	times := make([]int, r.RunsPerDay)
	for i := range times {
		times[i] = first + i*length + draw(fmt.Sprintf("run %d", i), length)
	}
	return times
}

// Schedule is when the runner starts a recurring experiment. Call Check before the rest.
type Schedule struct {
	Cron                    *string      `json:"cron"`
	Random                  *RandomTimes `json:"random"`
	TimeZone                string       `json:"timeZone"`
	Until                   *string      `json:"until"`
	StartingDeadlineSeconds int          `json:"startingDeadlineSeconds"`

	cron  *cron
	zone  *time.Location
	until *Day
}

// Check validates the schedule and fills in its defaults.
func (s *Schedule) Check() error {
	if (s.Cron == nil) == (s.Random == nil) {
		return fmt.Errorf("schedule needs exactly one of cron or random")
	}
	var err error
	if s.Cron != nil {
		if s.cron, err = parseCron(*s.Cron); err != nil {
			return err
		}
	} else if err = s.Random.check(); err != nil {
		return err
	}
	if s.zone, err = LoadZone(s.TimeZone); err != nil {
		return err
	}
	if s.Until != nil {
		day, err := ParseDay(*s.Until)
		if err != nil {
			return err
		}
		s.until = &day
	}
	if s.StartingDeadlineSeconds == 0 {
		s.StartingDeadlineSeconds = defaultStartingDeadline
	}
	return nil
}

// LastDay is the last day a run may start, for messages.
func (s *Schedule) LastDay() string {
	if s.until == nil {
		return "None"
	}
	return s.until.String()
}

// on is the times on a day, in order and in UTC.
func (s *Schedule) on(day Day, seed string) []time.Time {
	if s.until != nil && day.After(*s.until) {
		return nil
	}
	var minutes []int
	if s.Random != nil {
		minutes = s.Random.on(day, seed)
	} else if s.cron.on(day) {
		minutes = s.cron.times
	}
	var times []time.Time
	for _, minute := range minutes {
		if at := utcOf(day, minute, s.zone); onTheClock(at, day, minute, s.zone) {
			times = append(times, at)
		}
	}
	return times
}

// NextAfter is the first time later than after, or false if the schedule has ended.
func (s *Schedule) NextAfter(after time.Time, seed string) (time.Time, bool) {
	limit := searchDays
	if s.Random != nil {
		limit = randomSearchDays
	}
	first := dayOf(after.In(s.zone))
	for offset := range limit {
		day := first.Add(offset)
		if s.until != nil && day.After(*s.until) {
			break
		}
		for _, at := range s.on(day, seed) {
			if at.After(after) {
				return at, true
			}
		}
	}
	return time.Time{}, false
}

// LatestDue is the newest time later than after that has come by now, or false.
func (s *Schedule) LatestDue(after, now time.Time, seed string) (time.Time, bool) {
	day, first := dayOf(now.In(s.zone)), dayOf(after.In(s.zone))
	if s.until != nil && day.After(*s.until) {
		day = *s.until
	}
	for ; !first.After(day); day = day.Add(-1) {
		times := s.on(day, seed)
		for _, at := range slices.Backward(times) {
			if at.After(after) && !at.After(now) {
				return at, true
			}
		}
	}
	return time.Time{}, false
}
