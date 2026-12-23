import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import type { Run } from "./api";
import { ago, byExperiment, type ExperimentRow, manyClusters, needAttention, shortHash } from "./format";
import {
  Chip,
  Chips,
  Cluster,
  Code,
  DataTable,
  Empty,
  Icon,
  OutcomeChip,
  Page,
  Problem,
  Search,
  Small,
  StoreWarning,
  Strip,
  StripKey,
} from "./parts";
import { experimentHref, runHref } from "./routes";
import { useRuns } from "./useRuns";

export function Experiments() {
  const loaded = useRuns();
  const [text, setText] = useState("");
  const list = loaded.data;
  const rows = byExperiment(list?.runs ?? []);
  const shown = rows.filter((row) => row.name.toLowerCase().includes(text.trim().toLowerCase()));
  const [first] = needAttention(rows);
  return (
    <Page
      title="Experiments"
      actions={
        <Box sx={{ width: { xs: "100%", sm: 320 }, display: "flex" }}>
          <Search label="Search experiments" value={text} change={setText} />
        </Box>
      }
    >
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {first && <Attention run={first} />}
          {rows.length === 0 ? (
            !list.error && (
              <Empty title="No experiments yet">
                An experiment appears here once its first report is stored in {list.source.location}.
              </Empty>
            )
          ) : shown.length === 0 ? (
            <Empty title="No experiment matches that search">Try part of its name.</Empty>
          ) : (
            <>
              <ExperimentTable rows={shown} tellApart={manyClusters(list.runs)} />
              <StripKey />
            </>
          )}
        </>
      )}
    </Page>
  );
}

/** The experiment to look at first. */
function Attention({ run }: { run: Run }) {
  return (
    <Box
      component="section"
      aria-label="Needs attention"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: "16px 20px",
        p: "18px 24px",
        borderRadius: "16px",
        bgcolor: "var(--refuted-bg)",
        color: "var(--refuted)",
      }}
    >
      <Icon path="M2 13h4l2-8 4 16 3-12 2 4h5" size={36} />
      <Box sx={{ flex: "1 1 380px", minWidth: 0 }}>
        <Typography variant="h2">{run.experiment} was refuted in its last run</Typography>
        <Typography sx={{ fontSize: 15, lineHeight: "22px", mt: 0.5 }}>
          {run.headline && `${run.headline}. `}
          {ago(run.startedAt)}.
        </Typography>
      </Box>
      <Button
        variant="contained"
        href={runHref(run.id)}
        sx={{ bgcolor: "var(--danger)", color: "#fff", "&:hover": { bgcolor: "var(--danger)" } }}
      >
        View run
      </Button>
    </Box>
  );
}

export function ExperimentChips({ run }: { run: Run }) {
  return (
    <Chips>
      {run.fileHash ? (
        <span title={`${run.approvedBy ? `Approved by ${run.approvedBy}. ` : ""}File hash ${run.fileHash}`}>
          <Chip>
            {run.approvedBy ? "Approved" : "File"} {shortHash(run.fileHash)}
          </Chip>
        </span>
      ) : (
        <Chip tone="line">No approval recorded</Chip>
      )}
      {run.expect === "aborted" && <Chip tone="line">Expected to abort</Chip>}
      {run.schedule && (
        <span title={run.schedule}>
          <Chip tone="restore">Scheduled</Chip>
        </span>
      )}
    </Chips>
  );
}

function ExperimentTable({ rows, tellApart }: { rows: ExperimentRow[]; tellApart: boolean }) {
  return (
    <DataTable
      label="All experiments"
      columns={[
        { label: "Experiment" },
        { label: "Fault" },
        { label: "Blast radius" },
        { label: "Last 10 runs" },
        { label: "Latest" },
        ...(tellApart ? [{ label: "Cluster" }] : []),
      ]}
    >
      {rows.map(({ key, name, cluster, latest, recent }) => (
        <TableRow key={key} hover>
          <TableCell sx={{ maxWidth: 380, minWidth: 220 }}>
            <Link
              href={experimentHref({ name, cluster })}
              underline="none"
              sx={{ fontSize: 15, fontWeight: 600 }}
            >
              {name}
            </Link>
            <Box sx={{ mt: 0.5, mb: 1 }}>
              <Small>{latest.hypothesis}</Small>
            </Box>
            <ExperimentChips run={latest} />
          </TableCell>
          <TableCell sx={{ minWidth: 130, maxWidth: 220 }}>
            {latest.faultType}
            {latest.effect && <Small>{latest.effect}</Small>}
          </TableCell>
          <TableCell sx={{ minWidth: 130 }}>
            <Code>
              {latest.namespace}
              <br />
              {latest.selector}
            </Code>
            <Small>{latest.limit}</Small>
          </TableCell>
          <TableCell>
            <Strip runs={recent} />
          </TableCell>
          <TableCell>
            <OutcomeChip outcome={latest.outcome} />
            <Box sx={{ mt: 0.75, whiteSpace: "nowrap" }}>
              <Small>
                <Link href={runHref(latest.id)} color="inherit">
                  {ago(latest.startedAt)}
                </Link>
              </Small>
            </Box>
          </TableCell>
          {tellApart && (
            <TableCell>
              <Cluster of={latest} tellApart />
            </TableCell>
          )}
        </TableRow>
      ))}
    </DataTable>
  );
}
