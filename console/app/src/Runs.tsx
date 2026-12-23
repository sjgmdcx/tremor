import Alert from "@mui/material/Alert";
import Link from "@mui/material/Link";
import { matches, OUTCOMES, plural } from "./format";
import { Choice, Controls, Empty, Page, Problem, RefreshButton, Search, StoreWarning } from "./parts";
import { type Filters, replaceHash, runsHref } from "./routes";
import { RunTable } from "./RunTable";
import { useRuns } from "./useRuns";

export function Runs({ filters }: { filters: Filters }) {
  const loaded = useRuns();
  const list = loaded.data;
  const runs = list?.runs ?? [];
  const filtered = Boolean(filters.text || filters.outcome);
  const change = (changes: Partial<Filters>) => replaceHash(runsHref({ ...filters, ...changes }));
  const shown = runs.filter(
    (run) =>
      matches(run, filters.text) && (!filters.outcome || run.outcome === filters.outcome),
  );
  // A record that cannot be read has nothing to filter by.
  const skipped = filtered ? [] : (list?.skipped ?? []);
  const experiments = new Set(runs.map((run) => run.experiment)).size;
  return (
    <Page
      title="Runs"
      lead={list && `${plural(runs.length, "run")} across ${plural(experiments, "experiment")}.`}
      actions={<RefreshButton loaded={loaded} />}
    >
      <Problem loaded={loaded} />
      {list && (
        <>
          <StoreWarning error={list.error} />
          {runs.length + list.skipped.length === 0 ? (
            !list.error && (
              <Empty title="No runs yet">
                A run appears here once its report is stored in {list.source.location}.
              </Empty>
            )
          ) : (
            <>
              <Controls>
                <Search label="Search runs" value={filters.text} change={(text) => change({ text })} />
                <Choice
                  label="Result"
                  value={filters.outcome}
                  options={OUTCOMES}
                  change={(outcome) => change({ outcome })}
                />
              </Controls>
              {shown.length + skipped.length === 0 ? (
                <Empty title="No run matches">
                  <Link href={runsHref()}>Clear the filters</Link>
                </Empty>
              ) : (
                <RunTable
                  runs={shown}
                  skipped={skipped}
                  label="All runs"
                  key={`${filters.text} ${filters.outcome}`}
                />
              )}
            </>
          )}
          {list.notShown > 0 && (
            <Alert severity="info">
              {list.notShown} older runs are in the store but not listed here.
            </Alert>
          )}
        </>
      )}
    </Page>
  );
}
