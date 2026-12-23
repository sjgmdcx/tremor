import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { type Run, type RunDetail, runPath, type Story } from "./api";
import { ExperimentChips } from "./Experiments";
import { byExperiment, plural } from "./format";
import { Cluster, Columns, Empty, Page, Problem, Section, Small, Strip, StoreWarning, Verbatim } from "./parts";
import { RunTable } from "./RunTable";
import { useLoad } from "./useLoad";
import { useRuns } from "./useRuns";

export function ExperimentPage({ name, cluster }: { name: string; cluster: string | null }) {
  const loaded = useRuns();
  const rows = byExperiment(loaded.data?.runs ?? []).filter((row) => row.name === name);
  const row = rows.find((candidate) => candidate.cluster === cluster) ?? rows[0];
  return (
    <Page
      crumbs={[{ text: "Experiments", href: "#/experiments" }, { text: name }]}
      title={name}
      lead={row?.latest.hypothesis}
    >
      <Problem loaded={loaded} />
      {loaded.data && <StoreWarning error={loaded.data.error} />}
      {row ? (
        <>
          <Box sx={{ mt: -1.5 }}>
            <ExperimentChips run={row.latest} />
          </Box>
          <LastRan latest={row.latest} recent={row.recent} count={row.runs.length} />
          <Box component="section" sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
            <Typography variant="h2">Run history</Typography>
            <RunTable runs={row.runs} label="Run history" />
          </Box>
        </>
      ) : (
        loaded.data && (
          <Empty title="No stored run of this experiment">
            It may be older than the runs this console lists.
          </Empty>
        )
      )}
    </Page>
  );
}

function LastRan({ latest, recent, count }: { latest: Run; recent: Run[]; count: number }) {
  const loaded = useLoad<RunDetail>(`runs/${runPath(latest.id)}`);
  const story = loaded.data?.story;
  return (
    <Columns>
      <Box component="section" sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}>
        <Typography variant="h2">Experiment, as it last ran</Typography>
        <Problem loaded={loaded} />
        {story && <Yaml text={story.experiment} />}
        <Small>
          Shaded lines set the blast radius. This is from the latest report. The file in git is the source
          of truth: edit it there, not here.
        </Small>
      </Box>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        {story && <Plan plan={story.plan} />}
        <Section title="Last 10 runs" surface="quiet">
          <Strip runs={recent} />
          <Small>{plural(count, "run")} stored.</Small>
          <Cluster of={latest} tellApart />
        </Section>
      </Box>
    </Columns>
  );
}

const Plan = ({ plan }: { plan: Story["plan"] }) => (
  <Section title="What this experiment does" surface="fault">
    <Typography sx={{ fontSize: 15, fontWeight: 600 }}>{plan.head}</Typography>
    {plan.lines.map((line) => (
      <Typography key={line} sx={{ fontSize: 14 }}>
        {line}
      </Typography>
    ))}
  </Section>
);

/** The lines of the blastRadius block are shaded: they are the ones to read twice. */
function Yaml({ text }: { text: string }) {
  let inside = false;
  return (
    <Verbatim label="Experiment as it last ran" whole>
      {text.trimEnd().split("\n").map((line, index) => {
        if (/^\S/.test(line)) inside = line.startsWith("blastRadius:");
        return (
          <Box
            key={index}
            component="span"
            sx={{ display: "block", mx: -2, px: 2, ...(inside && { bgcolor: "var(--fault-bg)" }) }}
          >
            {line}
          </Box>
        );
      })}
    </Verbatim>
  );
}
