import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import { useColorScheme } from "@mui/material/styles";
import Typography from "@mui/material/Typography";
import { signOut } from "./api";
import { Page, Section, Small } from "./parts";
import { useMe } from "./useMe";
import { useRuns } from "./useRuns";

const THEMES = [
  ["system", "Match my device", "Follows the light or dark setting of your system."],
  ["light", "Light", "Always use the light theme."],
  ["dark", "Dark", "Always use the dark theme. PDF reports stay light, as printed pages do."],
] as const;

export function Settings() {
  const me = useMe();
  const { mode, setMode } = useColorScheme();
  const { data } = useRuns();
  return (
    <Page title="Settings">
      <Section title="Appearance">
        <Box role="radiogroup" aria-label="Theme" sx={{ display: "grid", gap: 1 }}>
          {THEMES.map(([value, label, about]) => (
            <Box
              key={value}
              component="label"
              sx={{
                display: "flex",
                gap: 1.5,
                p: "12px 14px",
                borderRadius: "14px",
                border: "1px solid",
                borderColor: "divider",
                cursor: "pointer",
                "&:has(input:checked)": { bgcolor: "var(--restore-bg)", borderColor: "primary.main" },
              }}
            >
              <Box
                component="input"
                type="radio"
                name="theme"
                aria-label={label}
                checked={(mode ?? "system") === value}
                onChange={() => setMode(value)}
                sx={{ width: 20, height: 20, m: 0, flex: "none", accentColor: "var(--mui-palette-primary-main)" }}
              />
              <span>
                <strong>{label}</strong>
                <Small>{about}</Small>
              </span>
            </Box>
          ))}
        </Box>
        <Small>Kept in this browser.</Small>
      </Section>
      {me.signIn && (
        <Section title="Account">
          <Typography>Signed in as {me.user}</Typography>
          <Small>
            {me.approver ? `You approve experiments as ${me.approver}.` : "You can read reports, not approve."}
          </Small>
          <Box>
            <Button variant="outlined" onClick={() => void signOut()}>
              Sign out
            </Button>
          </Box>
        </Section>
      )}
      <Section title="Reports">
        {data && (
          <Typography>
            Read from the {data.source.kind} {data.source.location}.
          </Typography>
        )}
        <Small>
          Clusters, sinks, approvers and schedules are set in the tool config and the experiment files, not
          here.
        </Small>
      </Section>
      <Section title="About">
        {data && <Typography>Tremor {data.version}</Typography>}
        <Link href="./assets/licenses.md">Licences of the code in this page</Link>
        <Link href="./assets/font-licences.txt">Licences of its fonts</Link>
      </Section>
    </Page>
  );
}
