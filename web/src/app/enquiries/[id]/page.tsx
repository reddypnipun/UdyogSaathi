import { Suspense } from "react";
import { CostingView } from "@/components/enquiries/costing-view";
import { Loading } from "@/components/state";

// cacheComponents is on: the id is request data, so read it inside <Suspense> and stream the costing in.
// The sidebar in the root layout reads usePathname() outside Suspense, which a per-request route may not do
// while prerendering; allowing this route to block keeps that fix out of the shared layout.
export const instant = false;

export default function EnquiryCostingPage(props: PageProps<"/enquiries/[id]">) {
  return (
    <Suspense fallback={<Loading label="Loading the costing" />}>
      <Costing params={props.params} />
    </Suspense>
  );
}

async function Costing({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return <CostingView id={decodeURIComponent(id)} />;
}
