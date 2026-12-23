import { createTheme } from "@mui/material/styles";

const SANS = "system-ui, -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', sans-serif";
export const MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";

/** Meaning, not decoration: each has a background and the text colour that reads on it. */
const LIGHT = {
  "--held-bg": "#c9efd3",
  "--held": "#0e4d2b",
  "--refuted-bg": "#fcdcd8",
  "--refuted": "#7c1712",
  "--neutral-bg": "#e2e4e9",
  "--neutral": "#383c43",
  "--fault-bg": "#ffdbc8",
  "--fault": "#6b2c06",
  "--restore-bg": "#d2e4ff",
  "--restore": "#0b3456",
  "--mark-ok": "#46698a",
  "--mark-fail": "#c43b30",
  "--mark-fault": "#c05a1a",
};

const DARK = {
  "--held-bg": "#1e4d31",
  "--held": "#b4f0c8",
  "--refuted-bg": "#5c1a15",
  "--refuted": "#ffb4ab",
  "--neutral-bg": "#3a3d43",
  "--neutral": "#d4d8e0",
  "--fault-bg": "#5a2a10",
  "--fault": "#ffc8a6",
  "--restore-bg": "#1b4b73",
  "--restore": "#d2e4ff",
  "--mark-ok": "#8fb4d8",
  "--mark-fail": "#ff7a6e",
  "--mark-fault": "#ff9a5c",
};

export const theme = createTheme({
  cssVariables: { colorSchemeSelector: "data-theme" },
  colorSchemes: {
    light: {
      palette: {
        primary: { main: "#24527a" },
        secondary: { main: "#535f70" },
        error: { main: "#a3221b" },
        background: { default: "#f8f9fc", paper: "#ffffff" },
        text: { primary: "#191c21", secondary: "#43474f" },
        divider: "#dfe2e8",
      },
    },
    dark: {
      palette: {
        primary: { main: "#a5c8ff" },
        secondary: { main: "#bbc7db" },
        error: { main: "#ffb4ab" },
        background: { default: "#111418", paper: "#191c20" },
        text: { primary: "#e2e2e9", secondary: "#c3c7cf" },
        divider: "#33363b",
      },
    },
  },
  shape: { borderRadius: 12 },
  typography: {
    fontFamily: SANS,
    h1: { fontSize: "1.9rem", lineHeight: 1.25, fontWeight: 500, letterSpacing: "-0.2px" },
    h2: { fontSize: "1.1rem", lineHeight: 1.4, fontWeight: 600 },
    button: { textTransform: "none", fontWeight: 600 },
  },
  components: {
    MuiCssBaseline: {
      styleOverrides: {
        ":root": LIGHT,
        '[data-theme="dark"]': DARK,
        body: { overflowWrap: "anywhere" },
      },
    },
    MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { borderRadius: 20 } } },
    MuiPaper: { defaultProps: { variant: "outlined" }, styleOverrides: { root: { backgroundImage: "none" } } },
    MuiTableCell: { styleOverrides: { head: { fontWeight: 500, whiteSpace: "nowrap" } } },
    MuiLink: { defaultProps: { underline: "hover" } },
  },
});
