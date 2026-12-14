import { createElement } from "react";

export const HOSTED_AVAILABILITY_MESSAGE =
  "Voice transcription and live market-price lookup are currently unavailable in the hosted service.";

export function HostedAvailabilityNotice() {
  return createElement("p", {
    role: "note",
    className: "rounded border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-950",
  }, HOSTED_AVAILABILITY_MESSAGE);
}
