import createCache from "@emotion/cache";
import { CacheProvider } from "@emotion/react";
import Box from "@mui/material/Box";
import CssBaseline from "@mui/material/CssBaseline";
import { ThemeProvider } from "@mui/material/styles";
import { useEffect, useMemo } from "react";
import { Approvals } from "./Approvals";
import { Events } from "./Events";
import { ExperimentPage } from "./ExperimentPage";
import { Experiments } from "./Experiments";
import { FindingPage } from "./FindingPage";
import { Findings } from "./Findings";
import icon from "./icon.svg";
import { Insights } from "./Insights";
import { Icon } from "./parts";
import { type Route, useRoute } from "./routes";
import { RunPage } from "./RunPage";
import { Runs } from "./Runs";
import { Settings } from "./Settings";
import { SignIn } from "./SignIn";
import { theme } from "./theme";
import { MeContext, useMe, useSession } from "./useMe";
import { RunsProvider } from "./useRuns";

/** The page's styles carry the nonce, or the security policy would drop them. */
export function App({ nonce }: { nonce: string }) {
  const cache = useMemo(() => createCache({ key: "tremor", nonce }), [nonce]);
  return (
    <CacheProvider value={cache}>
      <ThemeProvider theme={theme} defaultMode="system">
        <CssBaseline enableColorScheme />
        <Shell />
      </ThemeProvider>
    </CacheProvider>
  );
}

function Shell() {
  const session = useSession();
  if (session.state === "loading") return null;
  if (session.state === "signed-out") return <SignIn />;
  return (
    <MeContext value={session.me}>
      <RunsProvider>
        <Pages />
      </RunsProvider>
    </MeContext>
  );
}

function Pages() {
  const route = useRoute();
  const place = JSON.stringify(route.page === "runs" ? route.page : route);
  // A new page starts at the top.
  useEffect(() => {
    // Some browsers return a promise here, which React would take for a clean-up.
    void window.scrollTo(0, 0);
  }, [place]);
  return (
    <Box sx={{ display: "flex", flexDirection: { xs: "column-reverse", md: "row" }, minHeight: "100vh" }}>
      <Nav page={route.page} />
      <Current route={route} />
    </Box>
  );
}

function Current({ route }: { route: Route }) {
  const me = useMe();
  if (route.page === "runs") return <Runs filters={route.filters} />;
  if (route.page === "run") return <RunPage id={route.id} key={route.id} />;
  if (route.page === "experiment") return <ExperimentPage name={route.name} cluster={route.cluster} />;
  if (route.page === "findings") return <Findings />;
  if (route.page === "finding") return <FindingPage id={route.id} cluster={route.cluster} />;
  if (route.page === "events") return <Events />;
  if (route.page === "insights") return <Insights />;
  if (route.page === "approvals" && me.approvals) return <Approvals />;
  if (route.page === "settings") return <Settings />;
  return <Experiments />;
}

const LINKS = [
  {
    href: "#/experiments",
    label: "Experiments",
    pages: ["experiments", "experiment"],
    icon: "M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3",
  },
  {
    href: "#/runs",
    label: "Runs",
    pages: ["runs", "run"],
    icon: "M3 12h4l2-6 4 12 2-6h6",
  },
  {
    href: "#/findings",
    label: "Findings",
    pages: ["findings", "finding", "events"],
    icon: "M5 21V4M5 4h11l-2 4 2 4H5",
  },
  {
    href: "#/insights",
    label: "Insights",
    pages: ["insights"],
    icon: "M4 19V9M10 19V5M16 19v-7M22 19H2",
  },
  {
    href: "#/approvals",
    label: "Approvals",
    pages: ["approvals"],
    icon: "M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6zM8.5 12l2.5 2.5 4.5-5",
  },
  {
    href: "#/settings",
    label: "Settings",
    pages: ["settings"],
    icon: "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0zM19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z",
  },
];

function Nav({ page }: { page: Route["page"] }) {
  const me = useMe();
  const links = LINKS.filter((link) => me.approvals || link.label !== "Approvals");
  return (
    <Box
      component="nav"
      aria-label="Main"
      sx={{
        position: "sticky",
        top: { md: 0 },
        bottom: { xs: 0, md: "auto" },
        zIndex: 1,
        flex: "none",
        width: { md: 88 },
        height: { md: "100vh" },
        display: "flex",
        flexDirection: { md: "column" },
        justifyContent: { xs: "space-around", md: "flex-start" },
        gap: { md: 1.5 },
        py: { xs: 0.75, md: 2.5 },
        bgcolor: "var(--rail)",
      }}
    >
      <Box
        component="img"
        src={icon}
        alt="Tremor"
        sx={{ display: { xs: "none", md: "block" }, width: 40, mx: "auto", mb: 1.5 }}
      />
      {links.map((link) => {
        const here = link.pages.includes(page);
        return (
          <Box
            key={link.href}
            component="a"
            href={link.href}
            aria-current={here ? "page" : undefined}
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              gap: 0.5,
              px: { xs: 0, md: 1 },
              fontSize: 12,
              fontWeight: here ? 600 : 500,
              textDecoration: "none",
              color: here ? "var(--restore)" : "text.secondary",
              // Settings sits apart, at the foot of the rail.
              mt: link.label === "Settings" ? { md: "auto" } : 0,
            }}
          >
            <Box
              component="span"
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                width: { xs: 48, md: 56 },
                height: 32,
                borderRadius: "16px",
                ...(here && { bgcolor: "var(--restore-bg)", color: "var(--restore)" }),
              }}
            >
              <Icon path={link.icon} />
            </Box>
            {link.label}
          </Box>
        );
      })}
    </Box>
  );
}
