"use client";
// The frame around every page: the sign-in gate (when auth is on), the sidebar on a laptop, a top bar with a menu
// on a phone, the demo-account banner, and the assistant button. Sign-in pages get no frame.
import { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { FlaskConical, Loader2, Menu, X } from "lucide-react";
import { AssistantDock } from "@/components/assistant-dock";
import { Brand, ModePill, NavLinks, Sidebar, UserBox, usePendingCount } from "@/components/sidebar";
import { SimulateBox } from "@/components/simulate-box";
import { useAuth, useWorkspace } from "@/lib/auth";
import { CapabilitiesProvider } from "@/lib/capabilities";

export const AUTH_PATHS = ["/login", "/register", "/forgot-password", "/reset-password"];

export function AppShell({ children }: { children: React.ReactNode }) {
  const path = usePathname();
  const router = useRouter();
  const { enabled, ready, session } = useAuth();
  const authPage = AUTH_PATHS.includes(path);
  const signedOut = enabled && ready && !session;

  useEffect(() => {
    if (signedOut && !authPage) router.replace(`/login${path !== "/" ? `?next=${encodeURIComponent(path)}` : ""}`);
  }, [signedOut, authPage, path, router]);

  if (authPage) return <>{children}</>;
  if (enabled && (!ready || !session))
    return (
      <div className="grid min-h-screen w-full place-items-center text-muted-foreground">
        <Loader2 className="size-6 animate-spin" />
      </div>
    );

  return (
    <CapabilitiesProvider>
      <Framed>{children}</Framed>
    </CapabilitiesProvider>
  );
}

function Framed({ children }: { children: React.ReactNode }) {
  const pending = usePendingCount();
  // The menu is open for one page only: navigating closes it.
  const path = usePathname();
  const [menuAt, setMenuAt] = useState<string | null>(null);
  const menu = menuAt === path;
  const setMenu = (open: boolean) => setMenuAt(open ? path : null);

  return (
    <div className="flex min-h-screen w-full">
      <Sidebar pending={pending} />
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex items-center justify-between bg-sidebar px-4 py-3 lg:hidden">
          <Brand />
          <button type="button" aria-label="Open menu" onClick={() => setMenu(true)} className="relative rounded-lg p-2 text-white hover:bg-white/10">
            <Menu className="size-6" />
            {!!pending && <span className="absolute right-1 top-1 size-2.5 rounded-full bg-brand" />}
          </button>
        </header>
        {menu && (
          <div className="fixed inset-0 z-50 lg:hidden">
            <div className="absolute inset-0 bg-slate-950/40" onClick={() => setMenu(false)} />
            <div className="absolute inset-y-0 left-0 flex w-72 flex-col gap-4 overflow-y-auto bg-sidebar py-4">
              <div className="flex items-center justify-between px-4">
                <Brand />
                <button type="button" aria-label="Close menu" onClick={() => setMenu(false)} className="rounded p-1.5 text-white hover:bg-white/10">
                  <X className="size-5" />
                </button>
              </div>
              <div className="px-3">
                <ModePill />
              </div>
              <NavLinks pending={pending} onNavigate={() => setMenu(false)} />
              <div className="mt-auto px-3">
                <UserBox />
              </div>
            </div>
          </div>
        )}
        <TrialBanner />
        <main className="mx-auto w-full max-w-[1500px] flex-1 px-4 py-5 sm:px-6 lg:px-8 lg:py-7">{children}</main>
      </div>
      <AssistantDock />
      <SimulateBox />
    </div>
  );
}

function TrialBanner() {
  const { isTrial } = useWorkspace();
  if (!isTrial) return null;
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-amber-200 bg-amber-50 px-4 py-2 text-sm text-amber-950 sm:px-6 lg:px-8">
      <FlaskConical className="size-4 shrink-0" />
      <span className="flex-1">
        <strong>Demo account.</strong> The suppliers and buyers here are made up, and nothing is sent to a real business.
      </span>
      <Link href="/register" className="font-semibold underline">
        Create your own account
      </Link>
    </div>
  );
}
