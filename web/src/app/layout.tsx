import type { Metadata } from "next";
import { Sidebar } from "@/components/sidebar";
import { SimulateBox } from "@/components/simulate-box";
import { CapabilitiesProvider } from "@/lib/capabilities";
import { HOSTED } from "@/lib/hosted/config";
import { HostedDashboard } from "@/components/hosted/dashboard";
import "./globals.css";

export const metadata: Metadata = {
  title: "UdyogSaathi: owner dashboard",
  description: "AI deal desk for small factories",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full flex">
        {HOSTED ? <HostedDashboard /> : <CapabilitiesProvider>
          <Sidebar />
          <main className="flex-1 min-w-0 p-6">{children}</main>
          <SimulateBox />
        </CapabilitiesProvider>}
      </body>
    </html>
  );
}
