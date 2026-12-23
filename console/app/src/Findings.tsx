import Link from "@mui/material/Link";
import Paper from "@mui/material/Paper";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import type { FindingList } from "./api";
import { describeFinding, when } from "./format";
import { Empty, Page, Problem, RefreshButton, StoreWarning } from "./parts";
import { runHref } from "./routes";
import { useLoad } from "./useLoad";

export function Findings() {
  const loaded = useLoad<FindingList>("findings");
  const list = loaded.data;
  return (
    <Page
      title="Findings"
      lead="Weaknesses the stored runs show, one line for each experiment, cluster and kind."
      actions={<RefreshButton loaded={loaded} />}
    >
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {list.findings.length > 0 ? (
            <FindingTable findings={list.findings} />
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

function FindingTable({ findings }: { findings: FindingList["findings"] }) {
  return (
    <TableContainer component={Paper}>
      <Table>
        <TableHead>
          <TableRow>
            <TableCell>Finding</TableCell>
            <TableCell>Experiment</TableCell>
            <TableCell>Cluster</TableCell>
            <TableCell align="right">Runs</TableCell>
            <TableCell>First seen</TableCell>
            <TableCell>Latest run</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {findings.map((finding) => {
            const { title, meaning } = describeFinding(finding.kind);
            return (
              <TableRow key={finding.id} hover>
                <TableCell sx={{ minWidth: 240 }}>
                  <Typography component="span" sx={{ fontSize: 14, fontWeight: 600 }}>
                    {title}
                  </Typography>
                  <Typography variant="body2" color="textSecondary">
                    {meaning}
                  </Typography>
                </TableCell>
                <TableCell>{finding.experiment}</TableCell>
                <TableCell>{finding.context ?? "-"}</TableCell>
                <TableCell align="right">{finding.occurrences}</TableCell>
                <TableCell sx={{ whiteSpace: "nowrap" }}>{when(finding.firstSeen)}</TableCell>
                <TableCell sx={{ whiteSpace: "nowrap" }}>
                  <Link href={runHref(finding.latestReport)}>{when(finding.lastSeen)}</Link>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </TableContainer>
  );
}
