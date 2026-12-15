"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  BookOpen,
  Calculator,
  Factory,
  Inbox,
  LayoutDashboard,
  LogOut,
  MessageSquarePlus,
  Settings,
  type LucideIcon,
} from "lucide-react";
import { USE_MOCKS, api } from "@/lib/api";
import { isManualMode, modeView } from "@/lib/assisted";
import { useAuth, useWorkspace } from "@/lib/auth";
import { useCapabilities } from "@/lib/capabilities";
import type { ApprovalRequest } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";
import { cn } from "@/lib/utils";

type NavItem = { href: string; label: string; hint: string; icon: LucideIcon; badge?: "approvals" };

// Business results first; the agent's own workings are one group down, still one click away.
const BUSINESS: NavItem[] = [
  { href: "/", label: "Overview", hint: "Aaj ka kaam", icon: LayoutDashboard },
  { href: "/approvals", label: "Approvals", hint: "Manzoori", icon: Inbox, badge: "approvals" },
  { href: "/enquiries", label: "Enquiries & costing", hint: "Poochh aur laagat", icon: Calculator },
  { href: "/rates", label: "Supplier rates", hint: "Rate book", icon: BookOpen },
];
const AGENT: NavItem[] = [{ href: "/activity", label: "Agent activity", hint: "What the agent did", icon: Activity }];
// Assisted WhatsApp only: import a WhatsApp message, or instruct the agent.
const ASSISTED: NavItem = { href: "/assisted", label: "Import & instruct", hint: "WhatsApp messages", icon: MessageSquarePlus };
const SETUP: NavItem[] = [{ href: "/settings", label: "Settings", hint: "Margins", icon: Settings }];

const TONE = {
  ok: "bg-emerald-400",
  info: "bg-sky-400",
  warn: "bg-amber-400",
  bad: "bg-red-400",
};

export function isActive(path: string, href: string) {
  return href === "/" ? path === "/" : path === href || path.startsWith(href + "/");
}

/** Pending approvals, for the badge (every 10 s). Shared by the sidebar and the mobile bar. */
export function usePendingCount(): number | null {
  const poll = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"), 10_000);
  return poll.data ? poll.data.length : null;
}

export function NavLinks({ onNavigate, pending }: { onNavigate?: () => void; pending: number | null }) {
  const path = usePathname();
  const { caps } = useCapabilities();
  const agent = isManualMode(caps) || caps?.assisted_import ? [...AGENT, ASSISTED] : AGENT;
  const groups: [string, NavItem[]][] = [
    ["Business", BUSINESS],
    ["Agent", agent],
    ["Setup", SETUP],
  ];
  return (
    <nav className="flex flex-col gap-5 px-3">
      {groups.map(([title, items]) => (
        <div key={title} className="flex flex-col gap-0.5">
          <div className="px-3 pb-1 text-[0.7rem] font-semibold uppercase tracking-wider text-sidebar-muted">{title}</div>
          {items.map(({ href, label, hint, icon: Icon, badge }) => {
            const active = isActive(path, href);
            const count = badge === "approvals" ? pending : null;
            return (
              <Link
                key={href}
                href={href}
                onClick={onNavigate}
                aria-current={active ? "page" : undefined}
                className={cn(
                  "group relative flex items-center gap-3 rounded-lg px-3 py-2.5 transition-colors",
                  active ? "bg-sidebar-active text-white" : "text-sidebar-foreground/85 hover:bg-white/5 hover:text-white"
                )}
              >
                {active && <span className="absolute left-0 top-2 bottom-2 w-1 rounded-r bg-brand" />}
                <Icon className={cn("size-5 shrink-0", active ? "text-brand" : "text-sidebar-muted group-hover:text-white")} />
                <span className="min-w-0 flex-1">
                  <span className="block leading-tight font-medium">{label}</span>
                  <span className="block text-xs text-sidebar-muted">{hint}</span>
                </span>
                {!!count && (
                  <span className="rounded-full bg-brand px-2 py-0.5 text-xs font-bold text-brand-foreground" aria-label={`${count} waiting`}>
                    {count}
                  </span>
                )}
              </Link>
            );
          })}
        </div>
      ))}
    </nav>
  );
}

export function ModePill() {
  const { caps, loading } = useCapabilities();
  if (loading && !caps) return null;
  const mode = modeView(caps);
  return (
    <div role="status" title={`${mode.label}: ${mode.detail}`} className="flex items-center gap-2 rounded-lg bg-white/5 px-3 py-2 text-xs text-sidebar-foreground">
      <span className={cn("size-2 shrink-0 rounded-full", TONE[mode.tone])} />
      <span className="truncate">{mode.label}</span>
    </div>
  );
}

export function Brand() {
  return (
    <Link href="/" className="flex items-center gap-2.5">
      <span className="grid size-9 place-items-center rounded-lg bg-brand text-brand-foreground">
        <Factory className="size-5" />
      </span>
      <span className="leading-tight">
        <span className="block text-lg font-bold tracking-tight text-white">UdyogSaathi</span>
        <span className="block text-xs text-sidebar-muted">Deal desk for fabricators</span>
      </span>
    </Link>
  );
}

export function UserBox() {
  const { enabled, signOut } = useAuth();
  const ws = useWorkspace();
  return (
    <div className="flex items-center gap-3 rounded-lg bg-white/5 px-3 py-2.5">
      <span className="grid size-8 shrink-0 place-items-center rounded-full bg-sidebar-active text-sm font-bold text-white">
        {ws.businessName.slice(0, 1).toUpperCase()}
      </span>
      <div className="min-w-0 flex-1 leading-tight">
        <div className="truncate text-sm font-medium text-white">{ws.businessName}</div>
        <div className="truncate text-xs text-sidebar-muted">{ws.isTrial ? "Demo account" : ws.email ?? "Owner"}</div>
      </div>
      {enabled && (
        <button type="button" onClick={() => void signOut()} title="Log out" aria-label="Log out" className="rounded p-1.5 text-sidebar-muted hover:bg-white/10 hover:text-white">
          <LogOut className="size-4" />
        </button>
      )}
    </div>
  );
}

export function Sidebar({ pending }: { pending: number | null }) {
  return (
    <aside className="sticky top-0 hidden h-screen w-64 shrink-0 flex-col gap-5 bg-sidebar py-5 lg:flex">
      <div className="px-5">
        <Brand />
      </div>
      <div className="px-3">
        <ModePill />
      </div>
      <div className="flex-1 overflow-y-auto">
        <NavLinks pending={pending} />
      </div>
      <div className="flex flex-col gap-2 px-3">
        {USE_MOCKS && <div className="rounded-lg bg-amber-400/15 px-3 py-2 text-xs text-amber-200">Sample data (mock mode)</div>}
        <UserBox />
      </div>
    </aside>
  );
}
