import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useState } from "react";
import {
  downloadUrl,
  type Report,
  type Run,
  type RunDetail,
  runPath,
  type Snapshot,
  type Story,
  type StoryEvent,
} from "./api";
import { decided, seconds, when } from "./format";
import {
  Cards,
  Chip,
  Chips,
  Code,
  Facts,
  OutcomeChip,
  Page,
  Problem,
  Section,
  Small,
  Symptoms,
  Verbatim,
} from "./parts";
import { experimentHref } from "./routes";
import { Seismograph } from "./Seismograph";
import { MONO } from "./theme";
import { useLoad, useText } from "./useLoad";
import { useRuns } from "./useRuns";

export function RunPage({ id }: { id: string }) {
  const loaded = useLoad<RunDetail>(`runs/${runPath(id)}`);
  const skipped = useRuns().data?.skipped.find((record) => record.id === id);
  const [open, setOpen] = useState(false);
  if (skipped) return <Unknown id={id} reason={skipped.reason} />;
  const run = loaded.data;
  if (!run) {
    return (
      <Page title="Run" crumbs={[{ text: "Runs", href: "#/runs" }, { text: id }]}>
        <Problem loaded={loaded} />
      </Page>
    );
  }
  const { summary, story } = run;
  return (
    <Page
      crumbs={[
        { text: "Runs", href: "#/runs" },
        {
          text: summary.experiment,
          href: experimentHref({ name: summary.experiment, cluster: summary.cluster }),
        },
        { text: when(summary.startedAt) },
      ]}
      chips={<Verdict run={summary} />}
      title={story.headline}
      lead={
        <>
          Hypothesis: {run.report.experiment.hypothesis}
          <Small>{origin(summary)}</Small>
        </>
      }
      actions={
        <>
          <Button
            variant="outlined"
            href={downloadUrl(id, "report.pdf")}
            download
            sx={{ bgcolor: "var(--here-bg)", color: "var(--here)", borderColor: "primary.main" }}
          >
            Download PDF
          </Button>
          <Button variant="outlined" onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? "Hide report.md" : "Show report.md"}
          </Button>
          <Button variant="outlined" href={downloadUrl(id, "report.json")} download>
            report.json
          </Button>
        </>
      }
    >
      <Problem loaded={loaded} />
      <Detail run={run} open={open} />
    </Page>
  );
}

function origin(run: Run): string {
  return `${[
    `${run.engine} engine`,
    `context ${run.context ?? "not recorded"}`,
    run.startedBy && `started by ${run.startedBy}`,
    run.expect === "aborted" && "expected to abort",
  ]
    .filter(Boolean)
    .join(", ")}.`;
}

const Verdict = ({ run }: { run: Run }) => (
  <Chips>
    <OutcomeChip outcome={run.outcome} big />
    {(decided(run) || run.outcome === "inconclusive") && <Chip big>{run.status}</Chip>}
    {run.restoreOk !== null && (
      <Chip big tone={run.restoreOk ? "held" : "refuted"}>
        {run.restoreOk ? "Restored" : "Not restored"}
      </Chip>
    )}
  </Chips>
);

function Detail({ run: { summary, story, report, sha256 }, open }: { run: RunDetail; open: boolean }) {
  const steps = report.restore?.manualActions ?? [];
  return (
    <>
      {!summary.enforced && (
        <Box
          component="section"
          aria-label="Observe mode"
          sx={{ p: "18px 24px", borderRadius: "16px", bgcolor: "var(--restore-bg)", color: "var(--restore)" }}
        >
          <Typography variant="h2">Observe mode: Tremor did not inject this fault</Typography>
          <Typography sx={{ fontSize: 15, mt: 0.5 }}>
            Another tool did, and Tremor checked the probes. It did not enforce the blast radius and could not
            abort the fault.
          </Typography>
        </Box>
      )}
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
      {story.recover && (
        <Alert severity="error">
          <AlertTitle>Fault not closed</AlertTitle>
          {story.recover}
        </Alert>
      )}
      {summary.symptoms.length > 0 && (
        <Section title="Observed symptoms" surface="quiet">
          <Symptoms names={summary.symptoms} />
          <Small>What the probes saw, from a fixed list. Not a diagnosis.</Small>
        </Section>
      )}
      <Section title="Seismograph" note={key(story)}>
        <Seismograph story={story} checks={report.probeResults ?? []} />
      </Section>
      <Cards>
        <Section title="Blast radius" surface="quiet">
          <Code>
            namespace {summary.namespace}
            <br />
            selector {summary.selector}
          </Code>
          <Small>
            {summary.enforced ? `${upper(story.limit)}. ` : "None enforced. "}
            Limits come from the experiment file and cannot be changed here.
          </Small>
        </Section>
        <Section title="Targets" surface="quiet">
          <Box sx={{ lineHeight: "22px" }}>
            {(report.injection?.targets ?? []).map((target) => (
              <div key={target}>
                <Code>{target}</Code>
              </div>
            ))}
            {!report.injection?.targets.length && "No fault injected"}
          </Box>
          {story.touched && <Small>{story.touched}</Small>}
          <Small>
            Before: <Seen seen={report.before} />
            <br />
            After: <Seen seen={report.after} />
          </Small>
        </Section>
        <Section title="Restore" surface="quiet">
          <Typography sx={{ fontSize: 28, lineHeight: "32px", fontWeight: 500 }}>
            {seconds(summary.restoreSeconds)}
          </Typography>
          <Small>
            {report.restore?.detail && `${report.restore.detail}. `}
            {summary.restoreLimit && `Limit ${summary.restoreLimit}s.`}
          </Small>
        </Section>
      </Cards>
      {open && <Markdown id={summary.id} />}
      <Section title="What happened">
        <Events events={story.events} />
      </Section>
      <Cards min={340}>
        <Section title="Fault and approval">
          <Facts
            facts={[
              ["Fault", `${summary.faultType}, ${seconds(report.experiment.duration)} planned`],
              ...only("Effect", summary.effect),
              ...only("Schedule", story.schedule),
              ["Approved by", approval(summary.approvedBy, report)],
              ["Started by", summary.startedBy ?? "not recorded"],
              ["Approved file hash", <Code key="hash">{report.fileHash ?? "not recorded"}</Code>],
            ]}
          />
        </Section>
        {story.deliveries.length > 0 && <Sent deliveries={story.deliveries} />}
        <Section title="Where this came from">
          <Facts
            facts={[
              ["Run", report.runId ?? "not recorded"],
              ["Cluster context", summary.context ?? "not recorded"],
              ["Cluster UID", report.clusterUid ?? "not recorded"],
              ["Engine", summary.engine],
              ...only("Lifecycle", report.lifecycleState),
              ["Tremor version", report.tremorVersion],
              ["SHA-256 of report.json", <Code key="sha">{sha256}</Code>],
            ]}
          />
        </Section>
      </Cards>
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

const upper = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

const only = (label: string, value: string | null | undefined): [string, string][] =>
  value ? [[label, value]] : [];

const key = (story: Story) =>
  story.lanes.some((lane) => lane.limit !== null)
    ? "Each mark is one check. Height shows the value against its limit, or tall if it failed."
    : "Each mark is one check. A short one passed and a tall one failed.";

function Sent({ deliveries }: { deliveries: Story["deliveries"] }) {
  return (
    <Section title="Sent to">
      {deliveries.map(({ to, what, delivered, text }) => (
        <Box key={`${to} ${what}`} sx={{ fontSize: 14 }}>
          <Chip tone={delivered ? "held" : "refuted"}>{delivered ? "Delivered" : "Failed"}</Chip> {to}
          <Small>{delivered ? what : `${what}. ${text}`}</Small>
        </Box>
      ))}
    </Section>
  );
}

function Markdown({ id }: { id: string }) {
  const loaded = useText(`runs/${runPath(id)}/report.md`);
  const text = loaded.data;
  return (
    <Section title="report.md">
      <Problem loaded={loaded} />
      {text !== null && (
        <>
          <Verbatim label="report.md">{text}</Verbatim>
          <Chips>
            <Button size="small" variant="outlined" onClick={() => void navigator.clipboard?.writeText(text)}>
              Copy
            </Button>
            <Button size="small" variant="outlined" href={downloadUrl(id, "report.md")} download>
              Download
            </Button>
          </Chips>
        </>
      )}
    </Section>
  );
}

/** A record from a Tremor this console does not know. It is shown as it is, not guessed at. */
function Unknown({ id, reason }: { id: string; reason: string }) {
  const loaded = useText(`runs/${runPath(id)}/report.json`);
  return (
    <Page
      crumbs={[{ text: "Runs", href: "#/runs" }, { text: id }]}
      chips={
        <Chips>
          <Chip big>Unknown format</Chip>
        </Chips>
      }
      title="This record cannot be read"
      lead={`${reason}. Rather than guess, the console shows the record as it is stored.`}
      actions={
        <Button variant="outlined" href={downloadUrl(id, "report.json")} download>
          Download report.json
        </Button>
      }
    >
      <Problem loaded={loaded} />
      {loaded.data !== null && (
        <Section title="Raw record">
          <Small>Nothing in it is hidden. It can hold probe addresses and error text.</Small>
          <Verbatim label="Raw record">{pretty(loaded.data)}</Verbatim>
        </Section>
      )}
    </Page>
  );
}

function pretty(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

function Seen({ seen }: { seen: Snapshot | null | undefined }) {
  if (!seen) return "not recorded";
  const nodes = Boolean(seen.nodes?.length);
  const names = (nodes ? seen.nodes : seen.pods) ?? [];
  const ready = (nodes ? seen.readyNodes : seen.ready) ?? [];
  const away = seen.cordonedNodes?.length ? `, ${seen.cordonedNodes.join(", ")} cordoned` : "";
  return `${names.join(", ") || "none"} (${ready.length} ready${away})`;
}

const DOTS: Record<StoryEvent["kind"], string> = {
  check: "var(--line3)",
  restore: "var(--mark-restore)",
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
