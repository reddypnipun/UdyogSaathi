import { createElement } from "react";

export const HOSTED_AVAILABILITY_MESSAGE =
  "Voice transcription and live market-price lookup are currently unavailable in the hosted service.";

export function HostedAvailabilityNotice() {
  return createElement("p", {
    role: "note",
    className: "hosted-notice",
  }, HOSTED_AVAILABILITY_MESSAGE);
}
