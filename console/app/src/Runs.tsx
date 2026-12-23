import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import Paper from "@mui/material/Paper";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import { useState } from "react";
import type { Run, RunList } from "./api";
import { byExperiment, matches, OUTCOMES, seconds, when } from "./format";
import { Empty, OutcomeChip, Page, Problem, RefreshButton, StoreWarning, Strip } from "./parts";
import { type Filters, replaceHash, runHref, runsHref } from "./routes";
import { useLoad } from "./useLoad";

const PAGE = 50;

export function Runs({ filters }: { filters: Filters }) {
  const loaded = useLoad<RunList>("runs");
  const list = loaded.data;
  const change = (changes: Partial<Filters>) => replaceHash(runsHref({ ...filters, ...changes }));
  const shown = (list?.runs ?? []).filter(
    (run) =>
      matches(run, filters.text) && (!filters.outcome || run.outcome === filters.outcome),
  );
  return (
    <Page
      title="Runs"
      lead="Every stored run, newest first. This console only reads reports. It cannot start or stop a run."
      actions={<RefreshButton loaded={loaded} />}
    >
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {list.runs.length === 0 ? (
            !list.error && (
              <Empty title="No runs yet">
                A run appears here once its report is stored in {list.source.location}.
              </Empty>
            )
          ) : (
            <>
              <Controls filters={filters} change={change} />
              {shown.length === 0 ? (
                <Empty title="No run matches">
                  <Link href={runsHref({ view: filters.view })}>Clear the filters</Link>
                </Empty>
              ) : filters.view === "experiments" ? (
                <Experiments runs={shown} />
              ) : (
                <RunTable runs={shown} key={`${filters.text} ${filters.outcome}`} />
              )}
            </>
          )}
          {list.notShown > 0 && (
            <Alert severity="info">
              {list.notShown} older runs are in the store but not listed here.
            </Alert>
          )}
          {list.skipped.length > 0 && <Skipped skipped={list.skipped} />}
        </>
      )}
    </Page>
  );
}

function Controls({ filters, change }: {
  filters: Filters;
  change: (changes: Partial<Filters>) => void;
}) {
  return (
    <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5, alignItems: "center" }}>
      <TextField
        size="small"
        type="search"
        label="Search runs"
        value={filters.text}
        onChange={(event) => change({ text: event.target.value })}
        sx={{ flex: "1 1 240px", maxWidth: 360 }}
      />
      <TextField
        size="small"
        select
        label="Outcome"
        value={filters.outcome in OUTCOMES ? filters.outcome : ""}
        onChange={(event) => change({ outcome: event.target.value })}
        sx={{ width: 200 }}
        slotProps={{ select: { displayEmpty: true }, inputLabel: { shrink: true } }}
      >
        <MenuItem value="">Any</MenuItem>
        {Object.entries(OUTCOMES).map(([value, label]) => (
          <MenuItem key={value} value={value}>
            {label}
          </MenuItem>
        ))}
      </TextField>
      <ToggleButtonGroup
        size="small"
        exclusive
        aria-label="View"
        value={filters.view}
        onChange={(_, view: Filters["view"] | null) => view && change({ view })}
        sx={{ ml: { md: "auto" } }}
      >
        <ToggleButton value="runs">All runs</ToggleButton>
        <ToggleButton value="experiments">By experiment</ToggleButton>
      </ToggleButtonGroup>
    </Box>
  );
}

function RunTable({ runs }: { runs: Run[] }) {
  const [limit, setLimit] = useState(PAGE);
  return (
    <>
      <TableContainer component={Paper}>
        <Table>
          <TableHead>
            <TableRow>
              <TableCell>Experiment</TableCell>
              <TableCell>Outcome</TableCell>
              <TableCell>Started</TableCell>
              <TableCell>Fault</TableCell>
              <TableCell>Namespace</TableCell>
              <TableCell>Cluster</TableCell>
              <TableCell>Restored</TableCell>
              <TableCell>Approved by</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {runs.slice(0, limit).map((run) => (
              <TableRow key={run.id} hover>
                <TableCell>
                  <Link href={runHref(run.id)} sx={{ fontWeight: 600 }}>
                    {run.experiment}
                  </Link>
                </TableCell>
                <TableCell>
                  <OutcomeChip outcome={run.outcome} />
                </TableCell>
                <TableCell sx={{ whiteSpace: "nowrap" }}>
                  <time dateTime={run.startedAt}>{when(run.startedAt)}</time>
                </TableCell>
                <TableCell sx={{ whiteSpace: "nowrap" }}>{run.faultType}</TableCell>
                <TableCell>{run.namespace}</TableCell>
                <TableCell>{run.context ?? "-"}</TableCell>
                <TableCell sx={run.restoreOk === false ? { color: "error.main", fontWeight: 600 } : {}}>
                  {run.restoreOk === null
                    ? "-"
                    : run.restoreOk
                      ? seconds(run.restoreSeconds)
                      : "Not restored"}
                </TableCell>
                <TableCell>{run.approvedBy ?? "-"}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
      {runs.length > limit && (
        <Button onClick={() => setLimit(limit + PAGE)} sx={{ alignSelf: "center" }}>
          Show more ({runs.length - limit} left)
        </Button>
      )}
    </>
  );
}

function Experiments({ runs }: { runs: Run[] }) {
  return (
    <TableContainer component={Paper}>
      <Table>
        <TableHead>
          <TableRow>
            <TableCell>Experiment</TableCell>
            <TableCell>Latest outcome</TableCell>
            <TableCell>Last ten runs, oldest first</TableCell>
            <TableCell>Latest run</TableCell>
            <TableCell align="right">Runs</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {byExperiment(runs).map(({ name, latest, count, recent }) => (
            <TableRow key={name} hover>
              <TableCell>
                <Link href={runsHref({ text: name })} sx={{ fontWeight: 600 }}>
                  {name}
                </Link>
              </TableCell>
              <TableCell>
                <OutcomeChip outcome={latest.outcome} />
              </TableCell>
              <TableCell>
                <Strip runs={recent} />
              </TableCell>
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <Link href={runHref(latest.id)}>{when(latest.startedAt)}</Link>
              </TableCell>
              <TableCell align="right">{count}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

function Skipped({ skipped }: { skipped: RunList["skipped"] }) {
  return (
    <Alert severity="warning">
      {skipped.length === 1 ? "One report" : `${skipped.length} reports`} could not be read:
      <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
        {skipped.slice(0, 10).map(({ id, reason }) => (
          <li key={id}>
            {id}: {reason}
          </li>
        ))}
        {skipped.length > 10 && <li>and {skipped.length - 10} more</li>}
      </Box>
    </Alert>
  );
}
