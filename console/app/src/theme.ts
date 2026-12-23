import { createTheme } from "@mui/material/styles";

const SANS = "'Roboto Flex', Roboto, system-ui, -apple-system, 'Segoe UI', sans-serif";
export const MONO = "'Roboto Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";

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
  "--here-bg": "#fbe07e",
  "--here": "#2b2500",
  "--mark-ok": "#6b8fb0",
  "--mark-fail": "#c43b30",
  "--mark-fault": "#e07a3a",
  "--mark-restore": "#24527a",
  "--rail": "#f1f3f8",
  "--high": "#ebeef4",
  "--code": "#fbfcfe",
  "--grid": "#eef0f4",
  "--line2": "#c4c9d2",
  "--line3": "#8a9099",
  "--danger": "#a3221b",
};

const DARK = {
  "--held-bg": "#1e4d31",
  "--held": "#b4f0c8",
  "--refuted-bg": "#5c1a15",
  "--refuted": "#ffb4ab",
  "--neutral-bg": "#3a3d43",
  "--neutral": "#c3c7cf",
  "--fault-bg": "#5a2a10",
  "--fault": "#ffc8a6",
  "--restore-bg": "#1b4b73",
  "--restore": "#d2e4ff",
  "--here-bg": "#57490a",
  "--here": "#ffe68a",
  "--mark-ok": "#8fb4d8",
  "--mark-fail": "#e5584c",
  "--mark-fault": "#ff9a5c",
  "--mark-restore": "#a5c8ff",
  "--rail": "#1d2024",
  "--high": "#272a2f",
  "--code": "#15181c",
  "--grid": "#272a2f",
  "--line2": "#44474e",
  "--line3": "#8c9199",
  "--danger": "#b3261e",
};

export const theme = createTheme({
  cssVariables: { colorSchemeSelector: "data-theme" },
  colorSchemes: {
    light: {
      palette: {
        primary: { main: "#2b303a" },
        secondary: { main: "#535f70" },
        error: { main: "#a3221b" },
        background: { default: "#f8f9fc", paper: "#ffffff" },
        text: { primary: "#191c21", secondary: "#43474f" },
        divider: "#e1e4ea",
      },
    },
    dark: {
      palette: {
        primary: { main: "#f4cf55" },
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
    h1: { fontSize: 32, lineHeight: "40px", fontWeight: 500, letterSpacing: "-0.2px" },
    h2: { fontSize: 18, lineHeight: "26px", fontWeight: 600 },
    h3: { fontSize: 14, lineHeight: "20px", fontWeight: 600 },
    body2: { fontSize: 13, lineHeight: "19px" },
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
    MuiButton: {
      defaultProps: { disableElevation: true },
      styleOverrides: {
        root: { borderRadius: 22, minHeight: 44, padding: "0 22px", fontSize: 14 },
        sizeSmall: { minHeight: 40, padding: "0 18px" },
      },
    },
    MuiPaper: {
      defaultProps: { variant: "outlined" },
      styleOverrides: { root: { backgroundImage: "none", borderRadius: 20 } },
    },
    MuiTableContainer: { styleOverrides: { root: { borderRadius: 16 } } },
    MuiTableCell: {
      styleOverrides: {
        root: {
          padding: "14px 12px",
          fontSize: 14,
          overflowWrap: "break-word",
          borderColor: "var(--mui-palette-divider)",
          "&:first-of-type": { paddingLeft: 24 },
          "&:last-of-type": { paddingRight: 24 },
        },
        head: { fontWeight: 500, whiteSpace: "nowrap", color: "var(--mui-palette-text-secondary)" },
      },
    },
    MuiTableRow: { styleOverrides: { root: { "&:last-child td": { borderBottom: 0 } } } },
    // Links are near-black on light pages, so the underline is what marks them.
    MuiLink: { defaultProps: { underline: "always" } },
    MuiAlert: { styleOverrides: { root: { borderRadius: 16 } } },
  },
});
