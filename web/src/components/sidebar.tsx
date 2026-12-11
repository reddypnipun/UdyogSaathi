"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Activity, BookOpen, Calculator, Inbox, MessageSquarePlus, Settings } from "lucide-react";
import { USE_MOCKS } from "@/lib/api";
import { isManualMode, modeView } from "@/lib/assisted";
import { useCapabilities } from "@/lib/capabilities";
import { cn } from "@/lib/utils";

const NAV = [
  { href: "/activity", label: "Agent activity", icon: Activity },
  { href: "/approvals", label: "Approvals", icon: Inbox },
  { href: "/rates", label: "Rate book", icon: BookOpen },
  { href: "/enquiries", label: "Enquiries", icon: Calculator },
  { href: "/settings", label: "Settings", icon: Settings },
];
// Assisted WhatsApp only: import a WhatsApp message, or instruct the agent.
const ASSISTED = { href: "/assisted", label: "Import & instruct", icon: MessageSquarePlus };

const TONE = {
  ok: "border-emerald-300 bg-emerald-50 text-emerald-900",
  info: "border-sky-300 bg-sky-50 text-sky-900",
  warn: "border-amber-300 bg-amber-50 text-amber-900",
  bad: "border-red-300 bg-red-50 text-red-900",
};

export function Sidebar() {
  const path = usePathname();
  const { caps, loading } = useCapabilities();
  const mode = modeView(caps);
  const nav = isManualMode(caps) || caps?.assisted_import ? [NAV[0], ASSISTED, ...NAV.slice(1)] : NAV;
  return (
    // Icons only below 1536 px wide (2xl), so Agent activity keeps three wide columns on a 1280 or 1366 px projector.
    <aside className="w-16 2xl:w-60 shrink-0 border-r bg-card flex flex-col">
      <div className="px-3 2xl:px-5 py-5 border-b">
        <div className="text-lg font-bold hidden 2xl:block">UdyogSaathi</div>
        <div className="text-lg font-bold 2xl:hidden text-center" title="UdyogSaathi">US</div>
        <div className="text-sm text-muted-foreground hidden 2xl:block">Shree Ganesh Fabricators</div>
      </div>
      {!(loading && !caps) && (
        <div
          role="status"
          title={`${mode.label}: ${mode.detail}`}
          className={cn("m-2 2xl:mx-3 rounded-md border px-2 2xl:px-3 py-1.5 text-xs font-medium text-center 2xl:text-left", TONE[mode.tone])}
        >
          <span className="2xl:hidden">{mode.label.split(" ")[0]}</span>
          <span className="hidden 2xl:inline">{mode.label}</span>
        </div>
      )}
      <nav className="flex flex-col gap-1 p-2 2xl:p-3">
        {nav.map(({ href, label, icon: Icon }) => {
          const active = path === href || path.startsWith(href + "/");
          return (
            <Link
              key={href}
              href={href}
              title={label}
              className={cn(
                "flex items-center justify-center 2xl:justify-start gap-3 rounded-md px-3 py-2.5 text-base",
                active ? "bg-primary text-primary-foreground" : "hover:bg-accent"
              )}
            >
              <Icon className="size-5 shrink-0" />
              <span className="hidden 2xl:inline">{label}</span>
            </Link>
          );
        })}
      </nav>
      {USE_MOCKS && (
        <div
          className="mt-auto m-2 2xl:m-3 rounded-md border border-amber-300 bg-amber-50 px-2 2xl:px-3 py-2 text-xs text-amber-900"
          title="Mock data (NEXT_PUBLIC_USE_MOCKS=1)"
        >
          <span className="2xl:hidden">Mock</span>
          <span className="hidden 2xl:inline">Mock data (NEXT_PUBLIC_USE_MOCKS=1)</span>
        </div>
      )}
    </aside>
  );
}
