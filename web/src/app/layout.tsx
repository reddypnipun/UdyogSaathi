import type { Metadata, Viewport } from "next";
import { AppShell } from "@/components/app-shell";
import { AuthProvider } from "@/lib/auth";
import "./globals.css";

export const metadata: Metadata = {
  title: "UdyogSaathi: deal desk for fabricators",
  description: "Supplier rates, costing, quotes and approvals for small fabrication units, with an AI assistant.",
};

export const viewport: Viewport = { width: "device-width", initialScale: 1, themeColor: "#1c2740" };

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full">
        <AuthProvider>
          <AppShell>{children}</AppShell>
        </AuthProvider>
      </body>
    </html>
  );
}
