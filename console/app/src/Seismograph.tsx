import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { Fragment } from "react";
import type { Check, Phase } from "./api";

const TONES: Record<Phase["name"], string> = {
  Before: "neutral",
  Fault: "fault",
  Restore: "restore",
  After: "neutral",
};
const LANE = 64;

/** One lane per probe, one mark per check. A tall red mark is a failed check. */
export function Seismograph({ probes, checks, phases, total }: {
  probes: { name: string }[];
  checks: Check[];
  phases: Phase[];
  total: number;
}) {
  if (!probes.length || total <= 0) {
    return <Typography color="textSecondary">This run made no probe checks.</Typography>;
  }
  const at = (seconds: number) => `${(100 * Math.min(Math.max(seconds, 0), total)) / total}%`;
  return (
    <>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "150px minmax(0, 1fr)" },
          columnGap: 2,
          rowGap: 0.75,
          alignItems: "end",
        }}
      >
        <Box sx={{ display: { xs: "none", sm: "block" } }} />
        <Box sx={{ position: "relative", height: 30, borderRadius: 1, overflow: "hidden" }}>
          {phases.map(({ name, start, end }) => (
            <Box
              key={name}
              title={`${name}: ${start.toFixed(1)}s to ${end.toFixed(1)}s`}
              style={{ left: at(start), width: at(end - start) }}
              sx={{
                position: "absolute",
                insetBlock: 0,
                overflow: "hidden",
                whiteSpace: "nowrap",
                fontSize: 12,
                fontWeight: 600,
                lineHeight: "30px",
                bgcolor: `var(--${TONES[name]}-bg)`,
                color: `var(--${TONES[name]})`,
                textIndent: 8,
                containerType: "inline-size",
              }}
            >
              <Box
                component="span"
                sx={{ "@container (max-width: 52px)": { display: "none" } }}
              >
                {name}
              </Box>
            </Box>
          ))}
        </Box>
        {probes.map(({ name }) => {
          const own = checks.filter((check) => check.name === name);
          const failed = own.filter((check) => !check.ok).length;
          return (
            <Fragment key={name}>
              <Box sx={{ mt: { xs: 1.5, sm: 0 } }}>
                <Typography sx={{ fontSize: 14, fontWeight: 600 }}>{name}</Typography>
                <Typography variant="caption" color="textSecondary">
                  {own.length} checks, {failed} failed
                </Typography>
              </Box>
              <Box
                component="svg"
                role="img"
                aria-label={`${name}: ${own.length} checks, ${failed} failed`}
                sx={{
                  display: "block",
                  width: "100%",
                  height: LANE,
                  overflow: "visible",
                  borderBottom: "1.5px solid",
                  borderColor: "text.secondary",
                }}
              >
                {own.map((check, index) => (
                  <line
                    key={index}
                    x1={at(check.elapsedSeconds)}
                    x2={at(check.elapsedSeconds)}
                    y1={LANE}
                    y2={check.ok ? LANE - 14 : 6}
                    stroke={check.ok ? "var(--mark-ok)" : "var(--mark-fail)"}
                    strokeWidth={check.ok ? 3 : 5}
                  >
                    <title>{`${check.elapsedSeconds.toFixed(1)}s: ${check.detail}`}</title>
                  </line>
                ))}
              </Box>
            </Fragment>
          );
        })}
        <Box sx={{ display: { xs: "none", sm: "block" } }} />
        <Box sx={{ display: "flex", justifyContent: "space-between" }} aria-hidden>
          {[0, 0.25, 0.5, 0.75, 1].map((share) => (
            <Typography key={share} variant="caption" color="textSecondary">
              {Math.round(total * share)}s
            </Typography>
          ))}
        </Box>
      </Box>
      <Typography variant="body2" color="textSecondary" sx={{ mt: 1.5 }}>
        A short mark is a check that passed. A tall one failed.
      </Typography>
    </>
  );
}
