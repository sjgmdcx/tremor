import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { Fragment } from "react";
import type { Check, Lane, Phase, Story } from "./api";
import { seconds } from "./format";

const TONES: Record<Phase["name"], string> = {
  Before: "neutral",
  Fault: "fault",
  Restore: "restore",
  After: "neutral",
};
const HEIGHT = 84;
const PASSED = 14;

/** Ticks a person can read: every 5, 10, 20, 60 or more seconds. */
function ticks(total: number): number[] {
  const step = [5, 10, 20, 30, 60, 120, 300, 600].find((s) => total / s <= 9) ?? 1200;
  return Array.from({ length: Math.floor(total / step) + 1 }, (_, i) => i * step);
}

/**
 * How tall a check's mark is, as a share of the lane. A measured value is drawn against its
 * limit, which is half way up. Any other check only passed or failed.
 */
function height(check: Check, value: number | null | undefined, limit: number | null): number {
  if (limit === null) return check.ok ? PASSED : 100;
  // It failed with no value to draw, such as when nothing answered.
  if (value === null || value === undefined) return check.ok ? PASSED : 100;
  return Math.min(100, Math.max(7, (value / (limit * 2)) * 100));
}

/** One lane per probe, one mark per check. A red mark is a failed check. */
export function Seismograph({ story, checks }: { story: Story; checks: Check[] }) {
  const { lanes, phases, totalSeconds: total, stopped } = story;
  if (!lanes.length || total <= 0) {
    return <Typography color="textSecondary">This run made no probe checks.</Typography>;
  }
  const at = (seconds: number) => `${(100 * Math.min(Math.max(seconds, 0), total)) / total}%`;
  const gap = <Box sx={{ display: { xs: "none", sm: "block" } }} />;
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "150px minmax(0, 1fr)" },
        gap: "6px 16px",
        alignItems: "end",
      }}
    >
      {gap}
      <Box sx={{ position: "relative", height: 34, borderRadius: "8px", overflow: "hidden", bgcolor: "var(--rail)" }}>
        {phases.map(({ name, label, start, end }) => (
          <Box
            key={name}
            title={`${label}: ${start.toFixed(1)}s to ${end.toFixed(1)}s`}
            style={{ left: at(start), width: at(end - start) }}
            sx={{
              position: "absolute",
              insetBlock: 0,
              overflow: "hidden",
              whiteSpace: "nowrap",
              fontSize: 12,
              fontWeight: 600,
              lineHeight: "34px",
              bgcolor: `var(--${TONES[name]}-bg)`,
              color: `var(--${TONES[name]})`,
              textIndent: 10,
              containerType: "inline-size",
            }}
          >
            <Box component="span" sx={{ "@container (max-width: 56px)": { display: "none" } }}>
              {label}
            </Box>
          </Box>
        ))}
      </Box>
      {lanes.map((lane) => (
        <Fragment key={lane.name}>
          <LaneRow lane={lane} checks={checks.filter((c) => c.name === lane.name)} at={at} stopped={stopped} />
        </Fragment>
      ))}
      {gap}
      <Box aria-hidden sx={{ position: "relative", height: stopped ? 40 : 20, fontSize: 12, color: "text.secondary" }}>
        {ticks(total).map((tick) => (
          <Box
            key={tick}
            component="span"
            style={{ left: at(tick) }}
            sx={{ position: "absolute", whiteSpace: "nowrap", transform: `translateX(${tick === 0 ? 0 : tick > total * 0.97 ? -100 : -50}%)` }}
          >
            {tick}s
          </Box>
        ))}
        {stopped && (
          <Box
            component="span"
            style={{ left: at(stopped.seconds) }}
            sx={{
              position: "absolute",
              top: 19,
              px: 1,
              borderRadius: "6px",
              bgcolor: "var(--danger)",
              color: "#fff",
              fontWeight: 600,
              whiteSpace: "nowrap",
              transform: `translateX(${stopped.seconds < total * 0.1 ? 0 : stopped.seconds > total * 0.9 ? -100 : -50}%)`,
            }}
          >
            {`${stopped.text} ${seconds(stopped.seconds)}`}
          </Box>
        )}
      </Box>
    </Box>
  );
}

function LaneRow({ lane, checks, at, stopped }: {
  lane: Lane;
  checks: Check[];
  at: (seconds: number) => string;
  stopped: Story["stopped"];
}) {
  const failed = checks.filter((check) => !check.ok).length;
  const label = `${lane.name}: ${checks.length} checks, ${failed} failed`;
  return (
    <>
      <Box sx={{ mt: { xs: 1.5, sm: 0 } }}>
        <Typography sx={{ fontSize: 14, fontWeight: 600, overflowWrap: "anywhere" }}>{lane.name}</Typography>
        <Typography component="div" sx={{ fontSize: 12 }} color="textSecondary">
          {lane.expects}
          <br />
          {checks.length} checks, {failed} failed
        </Typography>
      </Box>
      <Box
        sx={{
          position: "relative",
          height: HEIGHT,
          borderBottom: "1.5px solid var(--line3)",
          background:
            "repeating-linear-gradient(90deg, transparent 0 calc(10% - 1px), var(--grid) calc(10% - 1px) 10%)",
        }}
      >
        {lane.limit !== null && (
          <>
            <Box sx={{ position: "absolute", insetInline: 0, bottom: "50%", borderTop: "1.5px dashed var(--mark-fail)" }} />
            <Box
              component="span"
              sx={{
                position: "absolute",
                right: 4,
                bottom: "calc(50% + 3px)",
                px: 0.5,
                fontSize: 12,
                bgcolor: "background.paper",
                color: "var(--refuted)",
              }}
            >
              limit {lane.limit}
            </Box>
          </>
        )}
        <Box
          component="svg"
          role="img"
          aria-label={label}
          sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", overflow: "visible" }}
        >
          {checks.map((check, index) => (
            <line
              key={index}
              x1={at(check.elapsedSeconds)}
              x2={at(check.elapsedSeconds)}
              y1="100%"
              y2={`${100 - height(check, lane.values[index], lane.limit)}%`}
              stroke={check.ok ? "var(--mark-ok)" : "var(--mark-fail)"}
              strokeWidth={check.ok ? 4 : 7}
            >
              <title>{`${check.elapsedSeconds.toFixed(1)}s: ${check.detail}`}</title>
            </line>
          ))}
        </Box>
        {stopped && (
          <Box
            style={{ left: at(stopped.seconds) }}
            sx={{ position: "absolute", top: 0, bottom: -1, borderLeft: "2px solid var(--mark-fail)" }}
          />
        )}
      </Box>
    </>
  );
}
