import Link from "@mui/material/Link";
import type { ReactNode } from "react";
import type { Finding, FindingList, Run } from "./api";
import { ago, byExperiment, describeFinding, plural, seconds, when } from "./format";
import { Cards, Cluster, Code, Empty, Facts, OutcomeChip, Page, Problem, Section, Small, Strip, Symptoms } from "./parts";
import { experimentHref, findingHref, runHref } from "./routes";
import { useLoad } from "./useLoad";
import { useRuns } from "./useRuns";

const LISTED = 5;

export function FindingPage({ id, cluster }: { id: string; cluster: string | null }) {
  const loaded = useLoad<FindingList>("findings");
  const runs = useRuns().data?.runs ?? [];
  const all = loaded.data?.findings ?? [];
  const finding = all.find((f) => f.id === id && f.cluster === cluster) ?? all.find((f) => f.id === id);
  const about = finding && describeFinding(finding.kind);
  return (
    <Page
      crumbs={[{ text: "Findings", href: "#/findings" }, { text: finding?.experiment ?? id }]}
      title={finding ? `${about?.title}: ${finding.experiment}` : "Finding"}
      lead={about?.meaning}
    >
      <Problem loaded={loaded} />
      {finding ? (
        <Evidence
          finding={finding}
          others={all.filter(
            (f) => f !== finding && f.experiment === finding.experiment && f.cluster === finding.cluster,
          )}
          runs={runs}
        />
      ) : (
        loaded.data && (
          <Empty title="No such finding">
            The stored runs no longer show it. <Link href="#/findings">All findings</Link>
          </Empty>
        )
      )}
    </Page>
  );
}

function median(values: number[]): number | null {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.floor(sorted.length / 2)] ?? null;
}

function Evidence({ finding, others, runs }: { finding: Finding; others: Finding[]; runs: Run[] }) {
  const row = byExperiment(runs).find(
    (r) => r.name === finding.experiment && r.cluster === finding.cluster,
  );
  const real = row?.runs.filter((run) => !run.dryRun) ?? [];
  const latest = runs.find((run) => run.id === finding.latestReport);
  const restores = real.flatMap((run) => (run.restoreOk && run.restoreSeconds !== null ? [run.restoreSeconds] : []));
  return (
    <Cards min={340}>
      <Section title="Evidence" note="From the stored reports" surface="evidence">
        <Facts
          facts={[
            [
              "Seen in",
              `${plural(finding.occurrences, "run")}, first ${ago(finding.firstSeen)}, last ${ago(finding.lastSeen)}`,
            ],
            [
              "Latest run",
              <Link key="latest" href={runHref(finding.latestReport)}>
                {when(finding.lastSeen)}
              </Link>,
            ],
            ...(latest
              ? ([
                  ["Result", <OutcomeChip key="result" outcome={latest.outcome} />],
                  ["What it found", latest.headline ?? "not recorded"],
                  ["Failing probes", latest.failedProbes.length ? <Code key="p">{latest.failedProbes.join(", ")}</Code> : "None"],
                  ["Symptoms", <Symptoms key="s" names={latest.symptoms} />],
                  [
                    "Restore time",
                    `${latest.restoreOk === false ? "Not restored" : seconds(latest.restoreSeconds)}, ${seconds(median(restores))} median${latest.restoreLimit ? `, limit ${latest.restoreLimit}s` : ""}`,
                  ],
                  ["Fault", [latest.faultType, latest.effect].filter(Boolean).join(", ")],
                  ["Blast radius", `${latest.namespace}, ${latest.selector}, ${latest.limit}`],
                ] satisfies [string, ReactNode][])
              : []),
            ["Cluster", <Cluster key="cluster" of={finding} tellApart />],
          ]}
        />
      </Section>
      <Section title="The experiment" surface="quiet">
        <Link href={experimentHref({ name: finding.experiment, cluster: finding.cluster })}>
          {finding.experiment}
        </Link>
        <Strip runs={row?.recent ?? []} />
        {real.slice(0, LISTED).map((run) => (
          <Small key={run.id}>
            <OutcomeChip outcome={run.outcome} />{" "}
            <Link href={runHref(run.id)}>{when(run.startedAt)}</Link>
          </Small>
        ))}
        {others.length > 0 && (
          <Small>
            Also found:{" "}
            {others.map((other, index) => (
              <span key={other.id}>
                {index > 0 && ", "}
                <Link href={findingHref(other)}>{describeFinding(other.kind).title}</Link>
              </span>
            ))}
          </Small>
        )}
      </Section>
    </Cards>
  );
}
