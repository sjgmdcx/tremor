import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Paper from "@mui/material/Paper";
import Typography from "@mui/material/Typography";
import { useEffect } from "react";
import { LOGIN } from "./api";
import icon from "./icon.svg";
import { rememberPage } from "./useMe";

export function SignIn() {
  useEffect(() => {
    document.title = "Sign in - Tremor console";
  }, []);
  return (
    <Box component="main" sx={{ display: "grid", placeItems: "center", minHeight: "100vh", p: 2 }}>
      <Paper sx={{ p: { xs: 3, sm: 5 }, maxWidth: 440, textAlign: "center" }}>
        <Box component="img" src={icon} alt="" sx={{ width: 56, mb: 2 }} />
        <Typography variant="h1">Tremor console</Typography>
        <Typography color="textSecondary" sx={{ mt: 1, mb: 3 }}>
          Sign in with your organisation's account to read chaos experiment reports.
        </Typography>
        <Button variant="contained" href={LOGIN} onClick={rememberPage}>
          Sign in
        </Button>
      </Paper>
    </Box>
  );
}
