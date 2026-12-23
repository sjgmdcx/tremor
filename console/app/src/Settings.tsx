import Button from "@mui/material/Button";
import FormControlLabel from "@mui/material/FormControlLabel";
import Link from "@mui/material/Link";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import { useColorScheme } from "@mui/material/styles";
import Typography from "@mui/material/Typography";
import { type Me, type RunList, signOut } from "./api";
import { Page, Section } from "./parts";
import { useLoad } from "./useLoad";

export function Settings({ me }: { me: Me }) {
  const { mode, setMode } = useColorScheme();
  const { data } = useLoad<RunList>("runs");
  return (
    <Page title="Settings">
      <Section title="Theme">
        <RadioGroup
          aria-label="Theme"
          value={mode ?? "system"}
          onChange={(event) => setMode(event.target.value as "system" | "light" | "dark")}
        >
          <FormControlLabel value="system" control={<Radio />} label="Same as this device" />
          <FormControlLabel value="light" control={<Radio />} label="Light" />
          <FormControlLabel value="dark" control={<Radio />} label="Dark" />
        </RadioGroup>
        <Typography variant="body2" color="textSecondary">
          Kept in this browser. PDF reports are always light, for print.
        </Typography>
      </Section>
      {me.signIn && (
        <Section title="Account">
          <Typography sx={{ mb: 1.5 }}>
            Signed in as {me.user}
            {me.approver ? `, who approves as ${me.approver}` : ", who can read reports"}
          </Typography>
          <Button variant="outlined" onClick={() => void signOut()}>
            Sign out
          </Button>
        </Section>
      )}
      <Section title="About">
        {data && (
          <Typography>
            Tremor {data.version}, reading reports from the {data.source.kind} {data.source.location}
          </Typography>
        )}
        <Link href="./assets/licenses.md">Licences of the code in this page</Link>
      </Section>
    </Page>
  );
}
