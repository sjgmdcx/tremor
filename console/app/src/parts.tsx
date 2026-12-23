import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Paper from "@mui/material/Paper";
import Typography from "@mui/material/Typography";
import { type ReactNode, useEffect } from "react";
import type { Outcome, Run } from "./api";
import { OUTCOMES } from "./format";
import type { Loaded } from "./useLoad";

const TONES: Record<Outcome, "held" | "refuted" | "neutral" | "fault"> = {
  held: "held",
  expected: "held",
  refuted: "refuted",
  inconclusive: "neutral",
  refused: "neutral",
  "dry-run": "neutral",
  "in-progress": "fault",
};

export function OutcomeChip({ outcome }: { outcome: Outcome }) {
  const tone = TONES[outcome] ?? "neutral";
  return (
    <Box
      component="span"
      sx={{
        display: "inline-block",
        px: 1.25,
        py: 0.25,
        borderRadius: 1,
        fontSize: 13,
        fontWeight: 600,
        whiteSpace: "nowrap",
        bgcolor: `var(--${tone}-bg)`,
        color: `var(--${tone})`,
      }}
    >
      {OUTCOMES[outcome] ?? outcome}
    </Box>
  );
}

const count = (runs: Run[], ...outcomes: Outcome[]) =>
  runs.filter((run) => outcomes.includes(run.outcome)).length;

/** The last runs of an experiment, oldest first. A tall bar is a refuted run. */
export function Strip({ runs }: { runs: Run[] }) {
  const held = count(runs, "held", "expected");
  const refuted = count(runs, "refuted");
  const other = runs.length - held - refuted;
  const label = `Last ${runs.length}: ${held} held, ${refuted} refuted${other ? `, ${other} other` : ""}`;
  return (
    <Box
      role="img"
      aria-label={label}
      title={label}
      sx={{ display: "flex", alignItems: "flex-end", gap: "4px", height: 26 }}
    >
      {runs.map((run) => {
        const tone = TONES[run.outcome];
        const look =
          tone === "refuted"
            ? { height: 24, bgcolor: "var(--mark-fail)" }
            : tone === "held"
              ? { height: 7, bgcolor: "var(--mark-ok)" }
              : { height: 13, border: "1.5px dashed", borderColor: "text.secondary" };
        return <Box key={run.id} component="span" sx={{ width: 8, borderRadius: "2px", ...look }} />;
      })}
    </Box>
  );
}

export function Page({ title, lead, actions, children }: {
  title: string;
  lead?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
}) {
  useEffect(() => {
    document.title = `${title} - Tremor console`;
  }, [title]);
  return (
    <Box
      component="main"
      sx={{ flex: 1, minWidth: 0, maxWidth: 1280, px: { xs: 2, md: 4 }, py: { xs: 3, md: 4 } }}
    >
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 2, alignItems: "flex-end", mb: 3 }}>
        <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
          <Typography variant="h1">{title}</Typography>
          {lead && (
            <Typography color="textSecondary" sx={{ mt: 0.5, maxWidth: 780 }}>
              {lead}
            </Typography>
          )}
        </Box>
        {actions}
      </Box>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>{children}</Box>
    </Box>
  );
}

export function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Paper component="section" sx={{ p: { xs: 2, md: 3 }, minWidth: 0 }}>
      <Typography variant="h2" sx={{ mb: 1.5 }}>
        {title}
      </Typography>
      {children}
    </Paper>
  );
}

export function Empty({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Paper sx={{ p: 4, textAlign: "center" }}>
      <Typography variant="h2">{title}</Typography>
      <Typography color="textSecondary" sx={{ mt: 1 }}>
        {children}
      </Typography>
    </Paper>
  );
}

export function RefreshButton({ loaded }: { loaded: Loaded<unknown> }) {
  return (
    <Button variant="outlined" onClick={loaded.reload} loading={loaded.loading}>
      Refresh
    </Button>
  );
}

/** What is wrong, above whatever could still be shown. */
export function Problem({ loaded }: { loaded: Loaded<unknown> }) {
  if (loaded.problem) return <Alert severity="error">{loaded.problem}</Alert>;
  if (!loaded.data) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", p: 6 }}>
        <CircularProgress aria-label="Loading" />
      </Box>
    );
  }
  return null;
}

export function StoreWarning({ error }: { error: string | null }) {
  return error ? (
    <Alert severity="warning">The report store could not be read just now: {error}</Alert>
  ) : null;
}

