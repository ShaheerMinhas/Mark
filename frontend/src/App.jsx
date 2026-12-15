import { useEffect, useRef, useState } from "react";
import { useAuth } from "./context/AuthContext.jsx";
import LandingPage from "./components/LandingPage.jsx";
import AuthScreen from "./components/AuthScreen.jsx";
import Layout from "./components/Layout.jsx";
import Dashboard from "./components/Dashboard.jsx";
import SearchView from "./components/SearchView.jsx";
import OrganizationView from "./components/OrganizationView.jsx";
import PeopleView from "./components/PeopleView.jsx";
import CrmView from "./components/CrmView.jsx";
import PlatformView from "./components/PlatformView.jsx";
import ApiKeysView from "./components/ApiKeysView.jsx";
import DocsSite from "./components/DocsSite.jsx";
import AdminApp from "./components/AdminApp.jsx";

function isDocsPath() {
  const path = window.location.pathname;
  return path === "/docs" || path.startsWith("/docs/");
}

function guestFromLocation() {
  if (window.location.hash === "#register") return "auth-register";
  if (window.location.hash === "#login") return "auth-login";
  return "landing";
}

export default function App() {
  const docs = isDocsPath();
  const { user, loading } = useAuth();
  const [view, setView] = useState(() => (window.location.hash === "#api-keys" ? "keys" : "dashboard"));
  const [searchPrefill, setSearchPrefill] = useState(null);
  const [guestScreen, setGuestScreen] = useState(guestFromLocation);
  const [searchMounted, setSearchMounted] = useState(false);
  const [dashboardKey, setDashboardKey] = useState(0);
  const prevView = useRef(view);

  useEffect(() => {
    if (view === "search") setSearchMounted(true);
    if (view === "dashboard" && prevView.current === "search") {
      setDashboardKey((k) => k + 1);
    }
    prevView.current = view;
  }, [view]);

  useEffect(() => {
    function onHash() {
      const next = guestFromLocation();
      if (next !== "landing") setGuestScreen(next);
      if (window.location.hash === "#api-keys") setView("keys");
    }
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  function openAuth(screen) {
    const hash = screen === "auth-register" ? "#register" : "#login";
    if (window.location.hash !== hash) window.history.pushState(null, "", hash);
    setGuestScreen(screen);
  }

  if (docs) return <DocsSite />;

  if (window.location.pathname === "/admin" || window.location.pathname.startsWith("/admin/")) {
    return <AdminApp />;
  }

  if (loading) {
    return (
      <div className="screen">
        <div className="empty" style={{ margin: "4rem auto", maxWidth: 320 }}>
          Loading…
        </div>
      </div>
    );
  }

  if (!user) {
    if (guestScreen === "landing") {
      return (
        <LandingPage
          onSignIn={() => openAuth("auth-login")}
          onGetStarted={() => openAuth("auth-register")}
        />
      );
    }
    return (
      <AuthScreen
        initialTab={guestScreen === "auth-register" ? "register" : "login"}
        onBack={() => {
          if (window.location.hash) window.history.pushState(null, "", window.location.pathname);
          setGuestScreen("landing");
        }}
      />
    );
  }

  const openSearch = (searchId) => {
    setSearchPrefill({ searchId });
    setView("search");
  };

  return (
    <Layout view={view} setView={setView}>
      {view === "dashboard" && (
        <Dashboard
          key={dashboardKey}
          onOpenSearch={openSearch}
          onNewSearch={() => {
            setSearchPrefill({ fresh: true });
            setView("search");
          }}
        />
      )}
      {searchMounted && (
        <div hidden={view !== "search"}>
          <SearchView
            prefill={searchPrefill}
            onClearPrefill={() => setSearchPrefill(null)}
            visible={view === "search"}
          />
        </div>
      )}
      {view === "people" && <PeopleView />}
      {view === "crm" && <CrmView />}
      {view === "org" && <OrganizationView />}
      {view === "keys" && <ApiKeysView />}
      {view === "platform" && <PlatformView />}
    </Layout>
  );
}
