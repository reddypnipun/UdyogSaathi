"use client";
// The frame of the sign-in pages: what UdyogSaathi does on the left (on a laptop), the form on the right.
import Link from "next/link";
import { BookOpen, Calculator, Factory, ShieldCheck } from "lucide-react";
import { AUTH_ENABLED } from "@/lib/auth";

const POINTS = [
  { icon: BookOpen, title: "Supplier rates in one place", text: "Voice notes and WhatsApp rates filed and compared by landed cost." },
  { icon: Calculator, title: "Costing and profit before you quote", text: "Every rupee worked out by tested code, not guessed by AI." },
  { icon: ShieldCheck, title: "You approve every message", text: "Nothing goes to a supplier or buyer without your yes." },
];

export function AuthFrame({ title, subtitle, children }: { title: string; subtitle?: string; children: React.ReactNode }) {
  return (
    <div className="grid min-h-screen w-full lg:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
      <div className="relative hidden flex-col justify-between overflow-hidden bg-sidebar p-10 text-white lg:flex">
        <div
          aria-hidden
          className="pointer-events-none absolute inset-0 opacity-[0.07]"
          style={{ backgroundImage: "repeating-linear-gradient(135deg, #fff 0 2px, transparent 2px 22px)" }}
        />
        <Link href="/" className="relative flex items-center gap-3">
          <span className="grid size-11 place-items-center rounded-xl bg-brand text-brand-foreground">
            <Factory className="size-6" />
          </span>
          <span>
            <span className="block text-2xl font-bold tracking-tight">UdyogSaathi</span>
            <span className="block text-sm text-sidebar-muted">Aapke karkhane ka deal desk</span>
          </span>
        </Link>
        <div className="relative max-w-md">
          <h2 className="text-3xl font-bold leading-tight">Quote faster. Know your profit before you say a price.</h2>
          <ul className="mt-8 flex flex-col gap-5">
            {POINTS.map(({ icon: Icon, title: t, text }) => (
              <li key={t} className="flex gap-3">
                <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-white/10 text-brand">
                  <Icon className="size-5" />
                </span>
                <span>
                  <span className="block font-semibold">{t}</span>
                  <span className="block text-sm text-sidebar-muted">{text}</span>
                </span>
              </li>
            ))}
          </ul>
        </div>
        <p className="relative text-xs text-sidebar-muted">Built for small steel fabrication units in India.</p>
      </div>
      <div className="flex flex-col items-center justify-center px-5 py-10">
        <div className="w-full max-w-sm">
          <Link href="/" className="mb-8 flex items-center gap-2 lg:hidden">
            <span className="grid size-9 place-items-center rounded-lg bg-brand text-brand-foreground">
              <Factory className="size-5" />
            </span>
            <span className="text-xl font-bold">UdyogSaathi</span>
          </Link>
          <h1 className="text-2xl font-bold tracking-tight">{title}</h1>
          {subtitle && <p className="mt-1 text-muted-foreground">{subtitle}</p>}
          <div className="mt-6">
            {AUTH_ENABLED ? (
              children
            ) : (
              <p className="rounded-lg border bg-muted px-4 py-3 text-sm">
                Sign-in is not set up on this copy of the app, so it opens without a login.{" "}
                <Link href="/" className="font-semibold underline">
                  Open the dashboard
                </Link>
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export const inputClass =
  "w-full rounded-lg border bg-card px-3 py-2.5 text-base shadow-xs outline-none transition focus:border-ring focus:ring-3 focus:ring-ring/20";

export function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: React.ReactNode }) {
  return (
    <label className="flex flex-col gap-1.5">
      <span className="flex items-center justify-between text-sm font-medium">
        {label}
        {hint}
      </span>
      {children}
    </label>
  );
}

export function FormError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <p role="alert" className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-sm text-red-900">
      {message}
    </p>
  );
}

export function FormOk({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <p role="status" className="rounded-lg border border-emerald-300 bg-emerald-50 px-3 py-2 text-sm text-emerald-900">
      {message}
    </p>
  );
}
