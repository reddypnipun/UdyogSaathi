"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Activity, BookOpen, Calculator, Inbox, Settings } from "lucide-react";
import { USE_MOCKS } from "@/lib/api";
import { cn } from "@/lib/utils";

const NAV = [
  { href: "/activity", label: "Agent activity", icon: Activity },
  { href: "/approvals", label: "Approvals", icon: Inbox },
  { href: "/rates", label: "Rate book", icon: BookOpen },
  { href: "/enquiries", label: "Enquiries", icon: Calculator },
  { href: "/settings", label: "Settings", icon: Settings },
];

export function Sidebar() {
  const path = usePathname();
  return (
    <aside className="w-60 shrink-0 border-r bg-card flex flex-col">
      <div className="px-5 py-5 border-b">
        <div className="text-lg font-bold">UdyogSaathi</div>
        <div className="text-sm text-muted-foreground">Shree Ganesh Fabricators</div>
      </div>
      <nav className="flex flex-col gap-1 p-3">
        {NAV.map(({ href, label, icon: Icon }) => {
          const active = path === href || path.startsWith(href + "/");
          return (
            <Link
              key={href}
              href={href}
              className={cn(
                "flex items-center gap-3 rounded-md px-3 py-2.5 text-base",
                active ? "bg-primary text-primary-foreground" : "hover:bg-accent"
              )}
            >
              <Icon className="size-5" />
              {label}
            </Link>
          );
        })}
      </nav>
      {USE_MOCKS && (
        <div className="mt-auto m-3 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
          Mock data (NEXT_PUBLIC_USE_MOCKS=1)
        </div>
      )}
    </aside>
  );
}
