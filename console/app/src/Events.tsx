import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import TableCell from "@mui/material/TableCell";
import TableRow from "@mui/material/TableRow";
import { FindingTabs } from "./Findings";
import { when } from "./format";
import { Chip, DataTable, Empty, OutcomeChip, Page, Problem, RefreshButton, Small, StoreWarning } from "./parts";
import { experimentHref, runHref } from "./routes";
import { useRuns } from "./useRuns";

/** The newest runs that were sent anywhere. */
const LISTED = 100;

export function Events() {
  const loaded = useRuns();
  const list = loaded.data;
  const sent = (list?.runs ?? []).filter((run) => run.deliveries.length > 0);
  const tools = [...new Set(sent.flatMap((run) => run.deliveries.map((d) => d.to)))].sort();
  return (
    <Page
      title="SRE events"
      lead="Which runs reached which tool. Events carry the result and its symptoms, never the full report."
      actions={<RefreshButton loaded={loaded} />}
    >
      <FindingTabs here="events" />
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {sent.length === 0 ? (
            !list.error && (
              <Empty title="Nothing sent yet">
                No stored run was sent to a tool. Tools are set under sinks in the tool config.
              </Empty>
            )
          ) : (
            <DataTable label="Delivery for each run" columns={["Run", "Result", ...tools].map((label) => ({ label }))}>
              {sent.slice(0, LISTED).map((run) => (
                <TableRow key={run.id} hover>
                  <TableCell>
                    <Link href={runHref(run.id)} sx={{ fontWeight: 600 }}>
                      {when(run.startedAt)}
                    </Link>
                    <Small>
                      <Link
                        href={experimentHref({ name: run.experiment, cluster: run.cluster })}
                        color="inherit"
                      >
                        {run.experiment}
                      </Link>
                    </Small>
                  </TableCell>
                  <TableCell>
                    <OutcomeChip outcome={run.outcome} />
                  </TableCell>
                  {tools.map((tool) => (
                    <TableCell key={tool}>
                      <Deliveries deliveries={run.deliveries.filter((d) => d.to === tool)} />
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </DataTable>
          )}
        </>
      )}
    </Page>
  );
}

function Deliveries({ deliveries }: { deliveries: { what: string; delivered: boolean; text: string }[] }) {
  if (!deliveries.length) return <Small>Not sent</Small>;
  return deliveries.map(({ what, delivered, text }) => (
    <Box key={what} sx={{ "& + &": { mt: 1 } }}>
      <Chip tone={delivered ? "held" : "refuted"}>{delivered ? "Delivered" : "Failed"}</Chip>
      <Small>{delivered ? what : `${what}. ${text}`}</Small>
    </Box>
  ));
}
