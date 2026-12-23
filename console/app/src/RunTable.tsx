import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import { useState } from "react";
import type { Run, RunList } from "./api";
import { ago, manyClusters, plural, seconds, when } from "./format";
import { Chip, Cluster, DataTable, OutcomeChip, Small, Symptoms } from "./parts";
import { experimentHref, runHref } from "./routes";
import { useRuns } from "./useRuns";

const PAGE = 50;

/** Runs, newest first, below any stored record that could not be read. */
export function RunTable({ runs, skipped = [], label }: {
  runs: Run[];
  skipped?: RunList["skipped"];
  label: string;
}) {
  const [limit, setLimit] = useState(PAGE);
  const tellApart = manyClusters(useRuns().data?.runs ?? []);
  return (
    <>
      <DataTable
        label={label}
        columns={["Started", "Experiment", "Result", "Status", "Fault", "Restore", "Symptoms", "Cluster", "By"].map(
          (name) => ({ label: name }),
        )}
      >
        {skipped.map(({ id, reason }) => (
          <TableRow key={id} hover>
            <TableCell>-</TableCell>
            <TableCell>
              <Link href={runHref(id)} sx={{ fontWeight: 600 }}>
                {id.split("/")[0]}
              </Link>
            </TableCell>
            <TableCell colSpan={7}>
              <Chip>Unknown format</Chip>{" "}
              <Box component="span" sx={{ fontSize: 13, color: "text.secondary" }}>
                {reason}. Open it to see the raw record.
              </Box>
            </TableCell>
          </TableRow>
        ))}
        {runs.slice(0, limit).map((run) => (
          <TableRow key={run.id} hover>
            <TableCell sx={{ whiteSpace: "nowrap" }}>
              <Link href={runHref(run.id)} underline="none" sx={{ fontWeight: 600 }}>
                <time dateTime={run.startedAt}>{when(run.startedAt)}</time>
              </Link>
              <Small>{ago(run.startedAt)}</Small>
            </TableCell>
            <TableCell sx={{ minWidth: 150 }}>
              <Link href={experimentHref({ name: run.experiment, cluster: run.cluster })} color="inherit">
                {run.experiment}
              </Link>
              {!run.enforced && (
                <Box sx={{ mt: 0.5 }}>
                  <Chip tone="line">Observe mode</Chip>
                </Box>
              )}
            </TableCell>
            <TableCell>
              <OutcomeChip outcome={run.outcome} />
            </TableCell>
            <TableCell sx={{ whiteSpace: "nowrap" }}>{run.status}</TableCell>
            <TableCell sx={{ minWidth: 130, maxWidth: 200 }}>
              {run.faultType}
              <Small>{run.effect ?? plural(run.targets, "target")}</Small>
            </TableCell>
            <TableCell sx={run.restoreOk === false ? { color: "error.main", fontWeight: 600 } : {}}>
              {run.restoreOk === false ? "Not restored" : seconds(run.restoreSeconds)}
            </TableCell>
            <TableCell>
              <Symptoms names={run.symptoms} />
            </TableCell>
            <TableCell>
              <Cluster of={run} tellApart={tellApart} />
            </TableCell>
            <TableCell>{run.approvedBy ?? run.startedBy ?? "-"}</TableCell>
          </TableRow>
        ))}
      </DataTable>
      {runs.length > limit && (
        <Button onClick={() => setLimit(limit + PAGE)} sx={{ alignSelf: "center" }}>
          Show more ({runs.length - limit} left)
        </Button>
      )}
    </>
  );
}
