import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Paper from "@mui/material/Paper";
import Typography from "@mui/material/Typography";
import { LOGIN } from "./api";
import icon from "./icon.svg";
import { rememberPage } from "./useMe";

export function SignIn() {
  return (
    <Box component="main" sx={{ display: "grid", placeItems: "center", minHeight: "100vh", p: 2 }}>
      <Paper sx={{ p: 5, maxWidth: 420, textAlign: "center" }}>
        <Box component="img" src={icon} alt="" sx={{ width: 48, mb: 2 }} />
        <Typography variant="h1">Tremor console</Typography>
        <Typography color="textSecondary" sx={{ mt: 1, mb: 3 }}>
          Sign in with your organisation's account to read chaos experiment reports.
        </Typography>
        <Button variant="contained" size="large" href={LOGIN} onClick={rememberPage}>
          Sign in
        </Button>
      </Paper>
    </Box>
  );
}
