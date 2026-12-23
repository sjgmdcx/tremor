import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { type ChangeEvent, Fragment, type ReactNode, useEffect } from "react";
import type { Outcome, Run } from "./api";
import { OUTCOMES, shortUid, symptom } from "./format";
import { MONO } from "./theme";
import type { Loaded } from "./useLoad";
import { useMe } from "./useMe";
import { useRuns } from "./useRuns";

const TONES: Record<Outcome, Tone> = {
  held: "held",
  expected: "held",
  refuted: "refuted",
  inconclusive: "neutral",
  refused: "neutral",
  "dry-run": "neutral",
  "in-progress": "fault",
};

export type Tone = "held" | "refuted" | "neutral" | "fault" | "restore" | "line";

export function Chip({ tone = "neutral", big, children }: {
  tone?: Tone;
  big?: boolean;
  children: ReactNode;
}) {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: big ? 1.75 : 1.5,
        py: big ? 0.75 : "3px",
        borderRadius: "8px",
        fontSize: big ? 15 : 13,
        lineHeight: 1.5,
        fontWeight: 600,
        whiteSpace: "nowrap",
        ...(tone === "line"
          ? { border: "1px dashed var(--line3)" }
          : { bgcolor: `var(--${tone}-bg)`, color: `var(--${tone})` }),
      }}
    >
      {children}
    </Box>
  );
}

export function OutcomeChip({ outcome, big = false }: { outcome: Outcome; big?: boolean }) {
  return (
    <Chip tone={TONES[outcome] ?? "neutral"} big={big}>
      {OUTCOMES[outcome] ?? outcome}
    </Chip>
  );
}

/** What the probes saw, from a fixed list. Not a diagnosis. */
export function Symptoms({ names }: { names: string[] }) {
  if (!names.length) return <Small>None</Small>;
  return (
    <Chips>
      {names.map((name) => (
        <Box
          key={name}
          component="span"
          sx={{
            px: 1.5,
            py: "3px",
            borderRadius: "8px",
            border: "1px solid var(--line2)",
            fontSize: 13,
            fontWeight: 500,
            color: "text.secondary",
            whiteSpace: "nowrap",
          }}
        >
          {symptom(name)}
        </Box>
      ))}
    </Chips>
  );
}

export const Chips = ({ children }: { children: ReactNode }) => (
  <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, alignItems: "center" }}>{children}</Box>
);

export const Small = ({ children }: { children: ReactNode }) => (
  <Typography variant="body2" component="div" color="textSecondary">
    {children}
  </Typography>
);

export const Code = ({ children }: { children: ReactNode }) => (
  <Box component="code" sx={{ fontFamily: MONO, fontSize: 13, overflowWrap: "anywhere" }}>
    {children}
  </Box>
);

/** Name a cluster by its context, and by its UID where the context is not enough. */
export function Cluster({ of, tellApart }: {
  of: { context: string | null; cluster: string | null };
  tellApart: boolean;
}) {
  return (
    <>
      <Box component="span" sx={{ fontFamily: MONO, fontSize: 13, whiteSpace: "nowrap" }}>
        {of.context ?? "-"}
      </Box>
      {tellApart && of.cluster && (
        <Box title={of.cluster}>
          <Small>{shortUid(of.cluster)}</Small>
        </Box>
      )}
    </>
  );
}

const count = (runs: Run[], ...outcomes: Outcome[]) =>
  runs.filter((run) => outcomes.includes(run.outcome)).length;

/** The last runs of an experiment, oldest first. A tall bar is a refuted run. */
export function Strip({ runs }: { runs: Run[] }) {
  if (!runs.length) return <Small>No runs yet</Small>;
  const held = count(runs, "held", "expected");
  const refuted = count(runs, "refuted");
  const other = runs.length - held - refuted;
  const label = `Last ${runs.length}: ${held} held, ${refuted} refuted${other ? `, ${other} other` : ""}`;
  return (
    <Box
      role="img"
      aria-label={label}
      title={label}
      sx={{
        display: "flex",
        alignItems: "flex-end",
        gap: "4px",
        height: 28,
        pb: "2px",
        borderBottom: "1px solid var(--line2)",
        width: "max-content",
        minWidth: 60,
      }}
    >
      {runs.map((run) => {
        const tone = TONES[run.outcome];
        const look =
          tone === "refuted"
            ? { height: 24, bgcolor: "var(--mark-fail)" }
            : tone === "held"
              ? { height: 6, bgcolor: "var(--mark-ok)" }
              : { height: 12, border: "1.5px dashed", borderColor: "var(--line3)" };
        return <Box key={run.id} component="span" sx={{ width: 8, borderRadius: "2px", ...look }} />;
      })}
    </Box>
  );
}

export function StripKey() {
  const mark = { display: "inline-block", width: 8, mr: 0.75, borderRadius: "2px", verticalAlign: "middle" };
  return (
    <Box
      aria-hidden
      sx={{ display: "flex", flexWrap: "wrap", gap: "8px 24px", fontSize: 13, color: "text.secondary", alignItems: "center" }}
    >
      <span>
        <Box component="i" sx={{ ...mark, height: 6, bgcolor: "var(--mark-ok)" }} />
        Held: small tick
      </span>
      <span>
        <Box component="i" sx={{ ...mark, height: 22, bgcolor: "var(--mark-fail)" }} />
        Refuted: spike
      </span>
      <span>
        <Box component="i" sx={{ ...mark, height: 12, border: "1.5px dashed var(--line3)" }} />
        Anything else: outline
      </span>
    </Box>
  );
}

/** Which cluster the runs are from and who is reading them, top right on every page. */
function TopBar() {
  const { user } = useMe();
  const runs = useRuns().data?.runs ?? [];
  const clusters = new Set(runs.map((run) => run.cluster ?? run.context ?? "not recorded"));
  const first = runs[0];
  return (
    <Box
      sx={{
        display: "flex",
        flexWrap: "wrap",
        justifyContent: "flex-end",
        gap: "8px 16px",
        minHeight: 44,
        alignItems: "center",
        pt: 1.75,
      }}
    >
      {first && (
        <Chip>
          {clusters.size > 1 ? `${clusters.size} clusters` : (first.context ?? "Cluster not recorded")}
        </Chip>
      )}
      {user && (
        <Link href="#/settings" color="textSecondary" sx={{ fontSize: 14 }}>
          Signed in as {user}
        </Link>
      )}
    </Box>
  );
}

export interface Crumb {
  text: string;
  href?: string;
}

function Crumbs({ crumbs }: { crumbs: Crumb[] }) {
  return (
    <Box
      component="nav"
      aria-label="Breadcrumb"
      sx={{ display: "flex", flexWrap: "wrap", gap: 1, fontSize: 14, color: "text.secondary" }}
    >
      {crumbs.map(({ text, href }, index) => (
        <Fragment key={text}>
          {index > 0 && <span aria-hidden>/</span>}
          {href ? <Link href={href}>{text}</Link> : <span>{text}</span>}
        </Fragment>
      ))}
    </Box>
  );
}

export function Page({ title, lead, actions, crumbs, chips, children }: {
  title: string;
  lead?: ReactNode;
  actions?: ReactNode;
  crumbs?: Crumb[];
  chips?: ReactNode;
  children: ReactNode;
}) {
  useEffect(() => {
    document.title = `${title} - Tremor console`;
  }, [title]);
  return (
    <Box
      component="main"
      sx={{ flex: 1, minWidth: 0, maxWidth: 1360, px: { xs: 2, md: 4 }, pb: 7 }}
    >
      <TopBar />
      <Box sx={{ display: "flex", flexDirection: "column", gap: 3, pt: 2.5 }}>
        {crumbs && <Crumbs crumbs={crumbs} />}
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: "12px 24px", alignItems: "flex-end" }}>
          <Box sx={{ flex: "1 1 320px", minWidth: 0, display: "flex", flexDirection: "column", gap: 1 }}>
            {chips}
            <Typography
              variant="h1"
              sx={{ maxWidth: 900, "@media (max-width: 760px)": { fontSize: 26, lineHeight: "32px" } }}
            >
              {title}
            </Typography>
            {lead && (
              <Typography component="div" color="textSecondary" sx={{ maxWidth: 780 }}>
                {lead}
              </Typography>
            )}
          </Box>
          {actions && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1, alignItems: "center" }}>{actions}</Box>
          )}
        </Box>
        {children}
      </Box>
    </Box>
  );
}

const SURFACES = {
  plain: {},
  quiet: { bgcolor: "var(--rail)", borderColor: "transparent", borderRadius: "16px", p: "16px 20px" },
  fault: { bgcolor: "var(--fault-bg)", color: "var(--fault)", borderColor: "transparent" },
  evidence: { border: "2px solid", borderColor: "primary.main" },
};

export function Section({ title, note, surface = "plain", children }: {
  title: string;
  /** Said beside the title. */
  note?: string;
  surface?: keyof typeof SURFACES;
  children: ReactNode;
}) {
  return (
    <Paper
      component="section"
      sx={{
        p: { xs: 2, md: "20px 24px" },
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        ...SURFACES[surface],
      }}
    >
      <Box sx={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "baseline", gap: 1 }}>
        <Typography variant="h2">{title}</Typography>
        {note && <Small>{note}</Small>}
      </Box>
      {children}
    </Paper>
  );
}

/** Cards side by side, as many as fit. */
export const Cards = ({ min = 280, children }: { min?: number; children: ReactNode }) => (
  <Box
    sx={{
      display: "grid",
      gap: 2,
      alignItems: "start",
      gridTemplateColumns: `repeat(auto-fit, minmax(min(100%, ${min}px), 1fr))`,
    }}
  >
    {children}
  </Box>
);

/** A wide column and a narrow one, stacked where there is no room. */
export const Columns = ({ children }: { children: [ReactNode, ReactNode] }) => (
  <Box
    sx={{
      display: "grid",
      gap: 3,
      alignItems: "start",
      gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "minmax(0, 1.4fr) minmax(0, 1fr)" },
    }}
  >
    {children}
  </Box>
);

export function Facts({ facts }: { facts: [string, ReactNode][] }) {
  return (
    <Box
      component="dl"
      sx={{
        m: 0,
        display: "grid",
        gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "150px minmax(0, 1fr)" },
        gap: { xs: 0, sm: "10px 12px" },
        fontSize: 14,
        lineHeight: "20px",
        "& dt": { color: "text.secondary" },
        "& dd": { m: 0, mb: { xs: 1.25, sm: 0 }, overflowWrap: "anywhere" },
      }}
    >
      {facts.map(([label, value]) => (
        <Box key={label} sx={{ display: "contents" }}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </Box>
      ))}
    </Box>
  );
}

/** Text as it is stored: YAML, JSON or Markdown. */
export const Verbatim = ({ label, whole, children }: {
  label: string;
  /** Show it all, however long. */
  whole?: boolean;
  children: ReactNode;
}) => (
  <Box
    component="pre"
    tabIndex={0}
    aria-label={label}
    sx={{
      m: 0,
      py: 1.75,
      px: 2,
      maxHeight: whole ? "none" : 560,
      overflow: "auto",
      bgcolor: "var(--code)",
      borderRadius: "12px",
      fontFamily: MONO,
      fontSize: 13,
      lineHeight: "21px",
    }}
  >
    {children}
  </Box>
);

export interface Column {
  label: string;
  right?: boolean;
  /** Left out on a phone. */
  wide?: boolean;
}

export const wide = { "@media (max-width: 760px)": { display: "none" } };

export function DataTable({ label, columns, children }: {
  label: string;
  columns: Column[];
  children: ReactNode;
}) {
  return (
    <TableContainer component={Paper}>
      <Table aria-label={label}>
        <TableHead>
          <TableRow>
            {columns.map((column) => (
              <TableCell
                key={column.label}
                align={column.right ? "right" : "left"}
                sx={column.wide ? wide : {}}
              >
                {column.label}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>{children}</TableBody>
      </Table>
    </TableContainer>
  );
}

export function Search({ label, value, change }: {
  label: string;
  value: string;
  change: (value: string) => void;
}) {
  return (
    <Box
      component="label"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        height: 48,
        px: 2,
        borderRadius: 6,
        bgcolor: "var(--high)",
        color: "text.secondary",
        flex: "1 1 260px",
        "&:focus-within": { outline: "2px solid", outlineColor: "primary.main" },
      }}
    >
      <Icon path="M17 11a6 6 0 1 1-12 0 6 6 0 0 1 12 0zM20 20l-4.5-4.5" size={20} />
      <Box
        component="input"
        type="search"
        aria-label={label}
        placeholder={label}
        value={value}
        onChange={(event: ChangeEvent<HTMLInputElement>) => change(event.target.value)}
        sx={{
          border: 0,
          outline: 0,
          width: "100%",
          height: 44,
          bgcolor: "transparent",
          color: "text.primary",
          font: "inherit",
          "&::placeholder": { color: "text.secondary", opacity: 1 },
        }}
      />
    </Box>
  );
}

export function Choice({ label, value, options, change }: {
  label: string;
  value: string;
  options: Record<string, string>;
  change: (value: string) => void;
}) {
  return (
    <Box
      component="label"
      sx={{ display: "flex", flexDirection: "column", gap: 0.5, fontSize: 13, color: "text.secondary" }}
    >
      {label}
      <Box
        component="select"
        value={value in options ? value : ""}
        onChange={(event: ChangeEvent<HTMLSelectElement>) => change(event.target.value)}
        sx={{
          height: 44,
          minWidth: 150,
          px: 1.5,
          borderRadius: "12px",
          font: "inherit",
          fontSize: 16,
          bgcolor: "background.paper",
          color: "text.primary",
          border: "1px solid var(--line2)",
        }}
      >
        <option value="">All</option>
        {Object.entries(options).map(([key, text]) => (
          <option key={key} value={key}>
            {text}
          </option>
        ))}
      </Box>
    </Box>
  );
}

export const Controls = ({ children }: { children: ReactNode }) => (
  <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5, alignItems: "flex-end" }}>{children}</Box>
);

/** An outline icon on a 24 by 24 grid. */
export const Icon = ({ path, size = 22 }: { path: string; size?: number }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth={1.8}
    aria-hidden
    style={{ flex: "none" }}
  >
    <path d={path} />
  </svg>
);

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

