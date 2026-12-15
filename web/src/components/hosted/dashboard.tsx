"use client";
import { useCallback, useEffect, useState } from "react";
import {
  Calculator,
  ClipboardCheck,
  Settings as SettingsIcon,
  LogOut,
  Sparkles,
  BookOpen,
  Users,
  TriangleAlert,
} from "lucide-react";
import { hostedClient as client } from "@/lib/hosted/runtime";
import { searchForTab, tabFromSearch, tabsFor, type Tab } from "@/lib/hosted/onboarding";
import type { ProviderCapabilities, Session } from "@/lib/hosted/types";
import { cn } from "@/lib/utils";
import { Activity } from "./activity";
import { Approvals } from "./approvals";
import { AuthScreen } from "./auth-screen";
import { Contacts } from "./contacts";
import { EnquiriesScreen } from "./enquiries-screen";
import { BrandLockup } from "./logo";
import { RatesScreen } from "./rates-screen";
import { SettingsScreen } from "./settings-screen";
import { HostedAvailabilityNotice } from "./availability";
import { errorText } from "./shared";

const NAV: Record<Tab, { label: string; mobileLabel: string; icon: typeof Sparkles }> = {
  activity: { label: "Agent desk", mobileLabel: "Agent", icon: Sparkles },
  rates: { label: "Rates", mobileLabel: "Rates", icon: BookOpen },
  enquiries: { label: "Enquiries", mobileLabel: "Costing", icon: Calculator },
  contacts: { label: "Contacts", mobileLabel: "Contacts", icon: Users },
  approvals: { label: "Approvals", mobileLabel: "Approvals", icon: ClipboardCheck },
  settings: { label: "Settings", mobileLabel: "Settings", icon: SettingsIcon },
};

export function HostedDashboard() {
  const [session, setSession] = useState<Session | null>(client.session);
  const [switching, setSwitching] = useState(client.switching);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState("");
  const [tab, setTab] = useState<Tab>("activity");
  const [providers, setProviders] = useState<ProviderCapabilities | null>(null);

  useEffect(
    () =>
      client.subscribe(() => {
        setSession(client.session);
        setSwitching(client.switching);
        setError("");
      }),
    []
  );
  useEffect(() => {
    client
      .restore()
      .catch((e) => setError(errorText(e)))
      .finally(() => setReady(true));
  }, []);

  const active = session?.memberships.find((m) => m.workspace_id === session.selected_workspace_id);
  const role = active?.role;
  const workspaceId = active?.workspace_id;
  useEffect(() => {
    setProviders(null);
    if (!workspaceId || switching) return;
    const epoch = client.epoch;
    void client.request<ProviderCapabilities>("GET", "/hosted/provider-capabilities", undefined, { workspace: true })
      .then((value) => { if (client.isCurrent(epoch)) setProviders(value); })
      .catch(() => {});
  }, [workspaceId, switching]);

  // URL is the navigation state: refresh, bookmark, deep link and Back/Forward all land on the same section.
  // The server stays the authority for session and selected workspace; only role-allowed sections are restored.
  useEffect(() => {
    if (!role) return;
    const urlFor = (next: Tab) => `${window.location.pathname}${searchForTab(next, window.location.search)}`;
    const normalize = (push: boolean) => {
      const next = tabFromSearch(window.location.search, role);
      setTab(next);
      const url = urlFor(next);
      if (url !== `${window.location.pathname}${window.location.search}`) {
        window.history[push ? "pushState" : "replaceState"](null, "", url);
      }
    };
    normalize(false);
    const onPop = () => {
      const next = tabFromSearch(window.location.search, role);
      setTab(next);
      const url = urlFor(next);
      if (url !== `${window.location.pathname}${window.location.search}`) window.history.replaceState(null, "", url);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [role, workspaceId]);

  const selectTab = useCallback((next: Tab) => {
    setTab(next);
    const url = `${window.location.pathname}${searchForTab(next, window.location.search)}`;
    if (url !== `${window.location.pathname}${window.location.search}`) window.history.pushState(null, "", url);
  }, []);

  const choose = async (id: string) => {
    setError("");
    try {
      await client.select(id);
      selectTab("activity");
    } catch (e) {
      setError(errorText(e));
    }
  };

  if (!ready) {
    return (
      <div className="hosted-auth flex min-h-screen items-center justify-center bg-[var(--h-paper)] p-6">
        <p role="status" className="h-help">
          Restoring session…
        </p>
      </div>
    );
  }

  if (!session) {
    return (
      <>
        <AuthScreen
          onLogin={() => {
            setError("");
            setSession(client.session);
          }}
        />
        {error && (
          <p role="alert" className="h-alert sr-only">
            {error}
          </p>
        )}
      </>
    );
  }

  const tabs = tabsFor(active?.role ?? "member");

  return (
    <div className="hosted-app">
      <aside className="hosted-sidebar hidden md:flex md:flex-col" aria-label="Workspace identity and navigation">
        <div className="px-5 pb-4 pt-6 text-[var(--h-paper)]">
          <BrandLockup />
        </div>
        <nav aria-label="Workspace sections" className="space-y-1 px-3">
          {tabs.map((section) => {
            const Icon = NAV[section].icon;
            return (
              <button
                key={section}
                type="button"
                className="h-nav-item"
                aria-current={tab === section ? "page" : undefined}
                onClick={() => selectTab(section)}
              >
                <Icon className="size-4.5" aria-hidden />
                {NAV[section].label}
              </button>
            );
          })}
        </nav>

        <div className="mt-auto space-y-3 px-5 pb-6 pt-8">
          {active?.kind === "trial" && (
            <p className="rounded-xl border border-[rgba(197,138,50,0.45)] bg-[rgba(197,138,50,0.14)] p-3 text-xs leading-relaxed text-[var(--h-paper)]">
              <span className="mb-1 flex items-center gap-1.5 font-bold">
                <Sparkles className="size-3.5" aria-hidden /> Trial workspace
              </span>
              Fictional data. No actual outbound actions are available.
            </p>
          )}
          <div className="border-t border-white/10 pt-3 text-xs text-[rgba(247,244,236,0.7)]">
            <p className="truncate font-semibold text-[var(--h-paper)]">{session.user.username}</p>
            <p className="mt-0.5 capitalize">{active?.role ?? ""} account</p>
          </div>
          <button
            type="button"
            className="h-btn w-full border border-white/25 bg-transparent text-[var(--h-paper)] hover:bg-white/10"
            onClick={() => client.logout().catch((e) => setError(errorText(e)))}
          >
            <LogOut className="size-4" aria-hidden /> Log out
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="hosted-topbar px-4 py-3 sm:px-6 lg:px-8">
          <div className="mx-auto flex w-full max-w-6xl flex-wrap items-center gap-3">
            <div className="md:hidden">
              <BrandLockup compact />
            </div>
            <div className="min-w-0 flex-1 sm:max-w-sm">
              <label htmlFor="workspace-select" className="h-label !mb-1">
                Workspace
              </label>
              <select
                id="workspace-select"
                className="h-select"
                value={session.selected_workspace_id ?? ""}
                onChange={(e) => void choose(e.target.value)}
              >
                <option value="" disabled>
                  Choose a workspace
                </option>
                {session.memberships
                  .filter((m) => m.state === "active")
                  .map((m) => (
                    <option key={m.workspace_id} value={m.workspace_id}>
                      {m.unit_name} ({m.kind}, {m.role})
                    </option>
                  ))}
              </select>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {active?.kind === "trial" && (
                <span className="h-badge h-badge-brass">
                  <Sparkles aria-hidden /> Trial · fictional data
                </span>
              )}
              {active && (
                <span className="h-badge h-badge-info">
                  {active.unit_name} · {active.kind} · {active.role}
                </span>
              )}
              <span className="h-help hidden lg:inline">
                {active
                  ? `Verification: ${active.verification === "not_applicable" ? "not applicable" : `${active.verification} (mock check only)`}`
                  : "Select an active workspace to continue."}
              </span>
              <button
                type="button"
                className="h-btn h-btn-outline h-btn-sm md:hidden"
                onClick={() => client.logout().catch((e) => setError(errorText(e)))}
              >
                <LogOut className="size-4" aria-hidden /> Log out
              </button>
            </div>
          </div>
        </header>

        <main className="mx-auto w-full max-w-6xl flex-1 p-4 pb-28 sm:p-6 sm:pb-8 lg:p-8" aria-label={NAV[tab].label}>
          <div className="space-y-4">
            {providers && !providers.voice_transcription && !providers.market_benchmark && <HostedAvailabilityNotice />}
            {error && (
              <p role="alert" className="h-alert flex flex-wrap items-center gap-2">
                <TriangleAlert className="size-4 shrink-0" aria-hidden />
                <span>
                  {error}{" "}
                  <button
                    type="button"
                    className="h-link"
                    onClick={() => client.restore().catch((e) => setError(errorText(e)))}
                  >
                    Refresh session
                  </button>
                </span>
              </p>
            )}
            {switching && (
              <p role="status" className="h-help">
                Switching workspace…
              </p>
            )}
            {!active && !switching && (
              <div className="h-card border-dashed p-6 text-sm text-[var(--h-ink-soft)]">
                Select an active workspace above to continue.
              </div>
            )}
            {active && !switching && (
              <div key={`${active.workspace_id}:${client.epoch}`} className="h-rise">
                {tab === "activity" && <Activity userId={session.user.user_id} workspaceId={active.workspace_id} voiceEnabled={providers?.voice_transcription === true} canImport={active.role === "owner"} isOwner={active.role === "owner"} />}
                {tab === "rates" && <RatesScreen marketEnabled={providers?.market_benchmark === true} isOwner={active.role === "owner"} />}
                {tab === "enquiries" && <EnquiriesScreen isOwner={active.role === "owner"} />}
                {tab === "contacts" && active.role === "owner" && <Contacts trial={active.kind === "trial"} />}
                {tab === "approvals" && active.role === "owner" && (
                  <Approvals member={active} onContacts={() => selectTab("contacts")} />
                )}
                {tab === "settings" && active.role === "owner" && <SettingsScreen />}
              </div>
            )}
            <p className={cn("h-help md:sr-only", active?.kind !== "trial" && "md:sr-only")}>
              {active?.kind === "trial" ? "Trial workspace: fictional data, no outbound actions." : ""}
            </p>
          </div>
        </main>

        {!active && (
          <nav aria-label="Workspace sections" className="hosted-mobile-nav md:hidden">
            {tabs.map((section) => {
              const Icon = NAV[section].icon;
              return (
                <button
                  key={section}
                  type="button"
                  className="h-mobile-nav-item"
                  aria-current={tab === section ? "page" : undefined}
                  onClick={() => selectTab(section)}
                >
                  <Icon className="size-5" aria-hidden />
                  {NAV[section].mobileLabel}
                </button>
              );
            })}
          </nav>
        )}
        {active && (
          <nav aria-label="Workspace sections" className="hosted-mobile-nav md:hidden">
            {tabs.map((section) => {
              const Icon = NAV[section].icon;
              return (
                <button
                  key={section}
                  type="button"
                  className="h-mobile-nav-item"
                  aria-current={tab === section ? "page" : undefined}
                  onClick={() => selectTab(section)}
                >
                  <Icon className="size-5" aria-hidden />
                  {NAV[section].mobileLabel}
                </button>
              );
            })}
          </nav>
        )}
      </div>
    </div>
  );
}
