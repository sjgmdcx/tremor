import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import { useState } from "react";
import type { Finding, FindingList } from "./api";
import { ago, describeFinding, FINDINGS, manyClusters, plural } from "./format";
import {
  Choice,
  Cluster,
  Controls,
  DataTable,
  Empty,
  Page,
  Problem,
  RefreshButton,
  Search,
  Small,
  StoreWarning,
  wide,
} from "./parts";
import { experimentHref, findingHref, runHref } from "./routes";
import { useLoad } from "./useLoad";
import { useRuns } from "./useRuns";

/** Findings, and what was sent on about the runs behind them. */
export function FindingTabs({ here }: { here: "findings" | "events" }) {
  const tab = (page: string, text: string) => (
    <Box
      component="a"
      href={`#/${page}`}
      aria-current={here === page ? "page" : undefined}
      sx={{
        px: 2.25,
        py: 1.25,
        mb: "-1px",
        fontWeight: 500,
        textDecoration: "none",
        color: here === page ? "primary.main" : "text.secondary",
        borderBottom: "3px solid",
        borderColor: here === page ? "primary.main" : "transparent",
      }}
    >
      {text}
    </Box>
  );
  return (
    <Box
      component="nav"
      aria-label="Findings views"
      sx={{ display: "flex", gap: 0.5, borderBottom: "1px solid", borderColor: "divider" }}
    >
      {tab("findings", "Findings")}
      {tab("events", "SRE events")}
    </Box>
  );
}

export function Findings() {
  const loaded = useLoad<FindingList>("findings");
  const [text, setText] = useState("");
  const [kind, setKind] = useState("");
  const list = loaded.data;
  const all = list?.findings ?? [];
  const shown = all.filter(
    (finding) =>
      (!kind || finding.kind === kind) &&
      `${describeFinding(finding.kind).title} ${finding.experiment} ${finding.context ?? ""}`
        .toLowerCase()
        .includes(text.trim().toLowerCase()),
  );
  const experiments = new Set(all.map((finding) => finding.experiment)).size;
  return (
    <Page
      title="Findings"
      lead={list && `${plural(all.length, "finding")} in ${plural(experiments, "experiment")}, from the stored runs.`}
      actions={<RefreshButton loaded={loaded} />}
    >
      <FindingTabs here="findings" />
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {all.length > 0 && (
            <Controls>
              <Search label="Search findings" value={text} change={setText} />
              <Choice
                label="Kind"
                value={kind}
                options={Object.fromEntries(Object.entries(FINDINGS).map(([key, { title }]) => [key, title]))}
                change={setKind}
              />
            </Controls>
          )}
          {shown.length > 0 ? (
            <FindingTable findings={shown} />
          ) : all.length > 0 ? (
            <Empty title="No finding matches">Try another word or kind.</Empty>
          ) : (
            !list.error && (
              <Empty title="No findings">
                None of the stored runs was refuted, aborted or left the blast radius unrestored.
              </Empty>
            )
          )}
        </>
      )}
    </Page>
  );
}

function FindingTable({ findings }: { findings: Finding[] }) {
  const tellApart = manyClusters(useRuns().data?.runs ?? []);
  return (
    <DataTable
      label="Findings"
      columns={[
        { label: "Finding" },
        { label: "Experiment", wide: true },
        { label: "Cluster", wide: true },
        { label: "First seen", wide: true },
        { label: "Last seen" },
        { label: "Runs", right: true },
      ]}
    >
      {findings.map((finding) => {
        const { title, meaning } = describeFinding(finding.kind);
        return (
          <TableRow key={`${finding.id} ${finding.cluster}`} hover>
            <TableCell sx={{ minWidth: 180 }}>
              <Link href={findingHref(finding)} sx={{ fontWeight: 600 }}>
                {title}
              </Link>
              <Small>{meaning}</Small>
            </TableCell>
            <TableCell sx={wide}>
              <Link
                href={experimentHref({ name: finding.experiment, cluster: finding.cluster })}
                color="inherit"
              >
                {finding.experiment}
              </Link>
            </TableCell>
            <TableCell sx={wide}>
              <Cluster of={finding} tellApart={tellApart} />
            </TableCell>
            <TableCell sx={wide}>{ago(finding.firstSeen)}</TableCell>
            <TableCell>
              <Link href={runHref(finding.latestReport)}>{ago(finding.lastSeen)}</Link>
            </TableCell>
            <TableCell align="right">{finding.occurrences}</TableCell>
          </TableRow>
        );
      })}
    </DataTable>
  );
}
