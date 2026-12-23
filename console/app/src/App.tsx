import createCache from "@emotion/cache";
import { CacheProvider } from "@emotion/react";
import Box from "@mui/material/Box";
import CssBaseline from "@mui/material/CssBaseline";
import { ThemeProvider } from "@mui/material/styles";
import SvgIcon from "@mui/material/SvgIcon";
import { useEffect, useMemo } from "react";
import type { Me } from "./api";
import { Approvals } from "./Approvals";
import { Findings } from "./Findings";
import icon from "./icon.svg";
import { NO_FILTERS, type Route, useRoute } from "./routes";
import { RunPage } from "./RunPage";
import { Runs } from "./Runs";
import { Settings } from "./Settings";
import { SignIn } from "./SignIn";
import { theme } from "./theme";
import { useMe } from "./useMe";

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
  const session = useMe();
  if (session.state === "loading") return null;
  if (session.state === "signed-out") return <SignIn />;
  return <Pages me={session.me} />;
}

function Pages({ me }: { me: Me }) {
  const route = useRoute();
  const place = route.page === "run" ? route.id : route.page;
  // A new page starts at the top.
  useEffect(() => {
    // Some browsers return a promise here, which React would take for a clean-up.
    void window.scrollTo(0, 0);
  }, [place]);
  return (
    <Box sx={{ display: "flex", flexDirection: { xs: "column-reverse", md: "row" }, minHeight: "100vh" }}>
      <Nav page={route.page} me={me} />
      <Current route={route} me={me} />
    </Box>
  );
}

function Current({ route, me }: { route: Route; me: Me }) {
  if (route.page === "run") return <RunPage id={route.id} key={route.id} />;
  if (route.page === "findings") return <Findings />;
  if (route.page === "settings") return <Settings me={me} />;
  if (route.page === "approvals" && me.approvals) return <Approvals me={me} />;
  return <Runs filters={route.page === "runs" ? route.filters : NO_FILTERS} />;
}

const LINKS = [
  {
    href: "#/runs",
    label: "Runs",
    pages: ["runs", "run"],
    icon: "M4 6h2v2H4zm4 0h12v2H8zM4 11h2v2H4zm4 0h12v2H8zM4 16h2v2H4zm4 0h12v2H8z",
  },
  {
    href: "#/findings",
    label: "Findings",
    pages: ["findings"],
    icon: "M12 3 1.5 21h21zm0 4.2L19 19H5zM11 11h2v4h-2zm0 5h2v2h-2z",
  },
  {
    href: "#/approvals",
    label: "Approvals",
    pages: ["approvals"],
    icon: "M12 1 3 5v6c0 5.550 3.840 10.740 9 12 5.160-1.260 9-6.450 9-12V5zm-2 16-4-4 1.410-1.410L10 14.170l6.590-6.590L18 9z",
  },
  {
    href: "#/settings",
    label: "Settings",
    pages: ["settings"],
    icon: "M19.4 13a7.6 7.6 0 0 0 0-2l2.1-1.6-2-3.5-2.5 1a7.3 7.3 0 0 0-1.7-1L15 3.3h-4l-.4 2.6a7.3 7.3 0 0 0-1.7 1l-2.5-1-2 3.5L6.6 11a7.6 7.6 0 0 0 0 2l-2.1 1.6 2 3.5 2.5-1a7.3 7.3 0 0 0 1.7 1l.4 2.6h4l.4-2.6a7.3 7.3 0 0 0 1.7-1l2.5 1 2-3.5zM13 15.500a3.500 3.500 0 1 1 0-7 3.500 3.500 0 0 1 0 7z",
  },
];

function Nav({ page, me }: { page: Route["page"]; me: Me }) {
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
        bgcolor: "background.paper",
        borderColor: "divider",
        borderStyle: "solid",
        borderWidth: { xs: "1px 0 0", md: "0 1px 0 0" },
      }}
    >
      <Box
        component="img"
        src={icon}
        alt="Tremor"
        sx={{ display: { xs: "none", md: "block" }, width: 36, mx: "auto", mb: 1.5 }}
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
              px: 1,
              fontSize: 12,
              fontWeight: here ? 600 : 500,
              textDecoration: "none",
              color: here ? "text.primary" : "text.secondary",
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
                width: 56,
                height: 32,
                borderRadius: 4,
                ...(here && { bgcolor: "var(--restore-bg)", color: "var(--restore)" }),
              }}
            >
              <SvgIcon fontSize="small">
                <path d={link.icon} fillRule="evenodd" />
              </SvgIcon>
            </Box>
            {link.label}
          </Box>
        );
      })}
    </Box>
  );
}
