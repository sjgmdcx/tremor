import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import { daysSince, plural, when } from "./format";
import { type Kind, type Suggestion, suggest, WHY } from "./insights";
import {
  Chip,
  Code,
  Columns,
  Empty,
  Facts,
  Page,
  Problem,
  Section,
  Small,
  StoreWarning,
  Strip,
  type Tone,
} from "./parts";
import { experimentHref, runHref } from "./routes";
import { useRuns } from "./useRuns";

const TONES: Record<Kind, Tone> = {
  "Fix first": "refuted",
  Blocked: "neutral",
  "Raise the bar": "restore",
  Stale: "neutral",
  "Early signal": "line",
};

const KEY = "tremor-dismissed";
const DAYS = 30;

/** Suggestion ids and when each was dismissed. Kept in this browser. */
function dismissed(): Record<string, string> {
  try {
    const kept: unknown = JSON.parse(window.localStorage.getItem(KEY) ?? "{}");
    return kept && typeof kept === "object" ? (kept as Record<string, string>) : {};
  } catch {
    return {};
  }
}

export function Insights() {
  const loaded = useRuns();
  const [hidden, setHidden] = useState(dismissed);
  const [chosen, setChosen] = useState("");
  const list = loaded.data;
  const now = Date.now();
  const all = suggest(list?.runs ?? [], now);
  const shown = all.filter(({ id }) => !hidden[id] || daysSince(hidden[id], now) > DAYS);
  const selected = shown.find(({ id }) => id === chosen) ?? shown[0];
  const recent = (list?.runs ?? []).filter((run) => !run.dryRun && daysSince(run.startedAt, now) < DAYS);
  const keep = (next: Record<string, string>) => {
    setHidden(next);
    try {
      window.localStorage.setItem(KEY, JSON.stringify(next));
    } catch {
      // Storage may be off. It is then hidden until the page reloads.
    }
  };
  return (
    <Page
      title="Recommended next"
      lead={
        list &&
        `${plural(shown.length, "suggestion")}. ${plural(recent.length, "run")} of ${plural(new Set(recent.map((r) => r.experiment)).size, "experiment")} in the last ${DAYS} days. Each comes from a fixed rule over the stored runs and links to its evidence.`
      }
    >
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {selected ? (
            <Columns>
              <Box component="section" aria-label="Suggestions" sx={{ display: "grid", gap: 1.5 }}>
                {shown.map((item) => (
                  <Card
                    key={item.id}
                    item={item}
                    selected={item === selected}
                    select={() => setChosen(item.id)}
                    dismiss={() => keep({ ...hidden, [item.id]: new Date(now).toISOString() })}
                  />
                ))}
              </Box>
              <Evidence item={selected} />
            </Columns>
          ) : (
            <Empty title="Nothing to suggest right now">
              Suggestions appear once an experiment has a few runs behind it.
            </Empty>
          )}
          {shown.length < all.length && (
            <Box>
              <Button onClick={() => keep({})}>
                Show {plural(all.length - shown.length, "dismissed suggestion")}
              </Button>
            </Box>
          )}
        </>
      )}
    </Page>
  );
}

function Card({ item, selected, select, dismiss }: {
  item: Suggestion;
  selected: boolean;
  select: () => void;
  dismiss: () => void;
}) {
  return (
    <Paper
      component="article"
      sx={{
        p: "18px 22px",
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        ...(selected && { border: "2px solid", borderColor: "primary.main", p: "17px 21px" }),
      }}
    >
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, alignItems: "center" }}>
        <Chip tone={TONES[item.kind]}>{item.kind}</Chip>
        <Small>{item.basis}</Small>
      </Box>
      <Typography variant="h2">{item.title}</Typography>
      <Typography sx={{ fontSize: 14, lineHeight: "21px" }} color="textSecondary">
        {item.why}
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
        <Button size="small" variant="contained" href={experimentHref(item.row)}>
          Open the experiment
        </Button>
        <Button size="small" variant="outlined" onClick={select} aria-pressed={selected}>
          See the evidence
        </Button>
        <Button size="small" variant="outlined" onClick={dismiss}>
          Dismiss for {DAYS} days
        </Button>
      </Box>
    </Paper>
  );
}

function Evidence({ item }: { item: Suggestion }) {
  const runs = item.row.runs.filter((run) => !run.dryRun);
  return (
    <Section title="Evidence">
      <Typography variant="h3">{item.row.name}, last 10 runs</Typography>
      <Strip runs={item.row.recent} />
      <Facts
        facts={[
          ["Rule", <Code key="rule">{item.rule}</Code>],
          [
            "Runs behind it",
            <span key="runs">
              {plural(runs.length, "run")} stored. Latest:{" "}
              {runs.slice(0, 4).map((run, index) => (
                <span key={run.id}>
                  {index > 0 && ", "}
                  <Link href={runHref(run.id)}>{when(run.startedAt)}</Link>
                </span>
              ))}
            </span>,
          ],
        ]}
      />
      <Box sx={{ bgcolor: "var(--rail)", borderRadius: "16px", p: "16px 20px" }}>
        <Small>
          <Box component="strong" sx={{ color: "text.primary" }}>
            Why you are seeing this.
          </Box>{" "}
          {WHY[item.rule]} The thresholds are a judgement, not yet tuned on real history.
        </Small>
      </Box>
    </Section>
  );
}
