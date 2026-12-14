import type { Audit, Membership, Review } from "./types";

export function hostedActions(member: Membership, review: Review | null, audit: Audit[] = []) {
  const owner = member.role === "owner" && member.state === "active";
  const business = owner && member.kind === "business";
  return {
    manageContacts: owner,
    attestPermission: business,
    reject: owner && review?.status === "pending",
    approve: business && review?.status === "pending" && review.can_approve && !!review.review_revision,
    requestLink: business && review?.status === "approved",
    reportSent: business && review?.status === "approved" && audit.some(event => event.event === "manual_link_issued"),
  };
}
