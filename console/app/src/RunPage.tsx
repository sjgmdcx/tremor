import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import type { ReactNode } from "react";
import { downloadUrl, type Report, type RunDetail, runPath, type Snapshot, type StoryEvent } from "./api";
import { seconds, when } from "./format";
import { OutcomeChip, Page, Problem, Section } from "./parts";
import { runsHref } from "./routes";
import { Seismograph } from "./Seismograph";
import { MONO } from "./theme";
import { useLoad } from "./useLoad";

export function RunPage({ id }: { id: string }) {
  const loaded = useLoad<RunDetail>(`runs/${runPath(id)}`);
  const run = loaded.data;
  return (
    <Page title={run?.story.headline ?? "Run"} lead={run?.report.experiment.hypothesis}>
      <Problem loaded={loaded} />
      {run ? <Detail run={run} /> : <Link href={runsHref()}>All runs</Link>}
    </Page>
  );
}

function Detail({ run: { summary, story, report, sha256 } }: { run: RunDetail }) {
  const steps = report.restore?.manualActions ?? [];
  return (
    <>
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5, alignItems: "center" }}>
        <OutcomeChip outcome={summary.outcome} />
        <Typography color="textSecondary">
          <Link href={runsHref({ text: summary.experiment })}>{summary.experiment}</Link>
          {", "}
          <time dateTime={summary.startedAt}>{when(summary.startedAt)}</time>
        </Typography>
        <Box sx={{ display: "flex", gap: 1, ml: { md: "auto" } }}>
          <Button variant="contained" href={downloadUrl(summary.id, "report.pdf")} download>
            PDF report
          </Button>
          <Button variant="outlined" href={downloadUrl(summary.id, "report.json")} download>
            JSON
          </Button>
          <Button variant="outlined" href={downloadUrl(summary.id, "report.md")} download>
            Markdown
          </Button>
        </Box>
      </Box>
      {steps.length > 0 && (
        <Alert severity="error">
          <AlertTitle>Manual restore needed</AlertTitle>
          Tremor could not undo the fault. Run these by hand:
          {steps.map((step) => (
            <Box key={step} component="code" sx={{ display: "block", fontFamily: MONO, mt: 0.5 }}>
              {step}
            </Box>
          ))}
        </Alert>
      )}
      <Section title="Probe checks over time">
        <Seismograph
          probes={report.experiment.steadyState?.probes ?? []}
          checks={report.probeResults ?? []}
          phases={story.phases}
          total={story.totalSeconds}
        />
      </Section>
      <Box
        sx={{
          display: "grid",
          gap: 2.5,
          gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "minmax(0, 1.4fr) minmax(0, 1fr)" },
          alignItems: "start",
        }}
      >
        <Section title="What happened">
          <Events events={story.events} />
        </Section>
        <Section title="Blast radius and approval">
          <Facts
            facts={[
              ["Namespace", summary.namespace],
              ["Selector", <Code key="selector">{report.experiment.blastRadius.labelSelector}</Code>],
              ["Limit", limit(report)],
              ["Fault", `${summary.faultType}, ${seconds(report.experiment.duration)} planned`],
              ["Pods or nodes before", <Seen key="before" seen={report.before} />],
              ["After", <Seen key="after" seen={report.after} />],
              ["Approved by", approval(summary.approvedBy, report)],
              ["Started by", summary.startedBy ?? "not recorded"],
              ["Cluster context", summary.context ?? "not recorded"],
              ["Cluster UID", report.clusterUid ?? "not recorded"],
              ["Engine", summary.engine],
            ]}
          />
        </Section>
      </Box>
      <Section title="Where this came from">
        <Facts
          facts={[
            ["Run", report.runId ?? "not recorded"],
            ["Approved file hash", <Code key="hash">{report.fileHash ?? "not recorded"}</Code>],
            ["Tremor version", report.tremorVersion],
            ["SHA-256 of report.json", <Code key="sha">{sha256}</Code>],
          ]}
        />
      </Section>
    </>
  );
}

function approval(name: string | null, report: Report): string {
  if (!name) return "not recorded";
  const signed = report.approvalSignatures ?? [];
  if (signed.length === 0) return `${name} (a name only, not authenticated)`;
  return signed
    .map((s) => `${s.approver} (${s.method === "ssh" ? "signed with SSH key" : "signed in to the console, key"} ${s.keyFingerprint})`)
    .join("; ");
}

function limit(report: Report): string {
  if (report.blastRadiusEnforced === false) {
    return "None enforced. Another tool injected the fault and Tremor observed.";
  }
  const nodes = report.experiment.nodes?.names;
  return nodes ? `nodes ${nodes.join(", ")}` : `at most ${report.experiment.blastRadius.maxPods ?? 1} pod(s)`;
}

function Seen({ seen }: { seen: Snapshot | null | undefined }) {
  if (!seen) return "not recorded";
  const names = seen.nodes?.length ? seen.nodes : (seen.pods ?? []);
  const ready = seen.nodes?.length ? seen.readyNodes : seen.ready;
  return `${names.join(", ") || "none"} (${ready?.length ?? 0} ready)`;
}

const Code = ({ children }: { children: ReactNode }) => (
  <Box component="code" sx={{ fontFamily: MONO, fontSize: 13 }}>
    {children}
  </Box>
);

function Facts({ facts }: { facts: [string, ReactNode][] }) {
  return (
    <Box
      component="dl"
      sx={{
        m: 0,
        display: "grid",
        gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "160px minmax(0, 1fr)" },
        columnGap: 2,
        rowGap: { xs: 0, sm: 1 },
        fontSize: 14,
        "& dt": { color: "text.secondary" },
        "& dd": { m: 0, mb: { xs: 1.25, sm: 0 } },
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

const DOTS: Record<StoryEvent["kind"], string> = {
  check: "var(--mark-ok)",
  restore: "var(--mark-ok)",
  fault: "var(--mark-fault)",
  failure: "var(--mark-fail)",
  abort: "var(--mark-fail)",
};

function Events({ events }: { events: StoryEvent[] }) {
  return (
    <Box component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
      {events.map((event, index) => (
        <Box
          component="li"
          key={index}
          sx={{
            display: "grid",
            gridTemplateColumns: "56px 10px minmax(0, 1fr)",
            gap: 1.5,
            alignItems: "baseline",
            py: 0.75,
            fontSize: 14,
          }}
        >
          <Box component="span" sx={{ textAlign: "right", color: "text.secondary" }}>
            {event.seconds.toFixed(1)}s
          </Box>
          <Box
            component="span"
            aria-hidden
            sx={{ width: 10, height: 10, borderRadius: "50%", bgcolor: DOTS[event.kind] }}
          />
          <Box component="span" sx={{ fontWeight: event.kind === "check" ? 400 : 600 }}>
            {event.text}
          </Box>
        </Box>
      ))}
    </Box>
  );
}
