"use client";
import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { ApiError, api } from "@/lib/api";
import { dateTimeOf } from "@/lib/format";
import type { Enquiry, Party } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

// GET /enquiries (T3.3): every stored enquiry, newest first, each opening its costing page.
// An API without the route (404/405) hides the list instead of showing an error.
export function EnquiryList({ buyers }: { buyers: Record<string, Party> }) {
  const list = usePoll(async () => {
    try {
      return await api.get<Enquiry[]>("/enquiries");
    } catch (e) {
      if (e instanceof ApiError && (e.status === 404 || e.status === 405)) return null;
      throw e;
    }
  }, 5000);

  if (list.data === null) return null;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-xl">Enquiries so far</CardTitle>
      </CardHeader>
      <CardContent>
        {list.loading && <Loading label="Loading enquiries" />}
        {list.error && <ErrorNote message={list.error} />}
        {list.data && list.data.length === 0 && <Empty>No enquiries yet.</Empty>}
        {list.data && list.data.length > 0 && (
          <ul className="divide-y">
            {list.data.map((e) => (
              <li key={e.id}>
                <Link
                  href={`/enquiries/${encodeURIComponent(e.id)}`}
                  className="flex items-center gap-3 px-1 py-3 hover:bg-muted/50"
                >
                  <div className="min-w-0 flex-1">
                    <div className="font-semibold">
                      {(e.buyer_id && (buyers[e.buyer_id]?.name ?? e.buyer_id)) || "Buyer not known yet"}
                      <span className="font-normal text-muted-foreground">
                        {" "}
                        · {e.qty} {e.product}
                        {e.place ? `, ${e.place}` : ""}
                      </span>
                    </div>
                    <div className="text-sm text-muted-foreground">
                      {e.buyer_price ? `Buyer asks Rs ${e.buyer_price} a piece · ` : ""}
                      {e.freight_payer === "buyer" ? "Buyer pays freight" : "We pay freight"} · {dateTimeOf(e.created_at)} ·{" "}
                      {e.id}
                    </div>
                  </div>
                  <span className="flex items-center text-sm font-medium">
                    Open costing <ChevronRight className="size-4" />
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
