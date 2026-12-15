// Pure display/search helpers for the hosted Contacts screen. Phone syntax is still checked by the API
// (shared.phone on the server); this only catches genuinely empty/overlong fields and a region without a number.
import type { Contact } from "./types";

export type ContactType = Contact["type"];
export type ContactFilter = ContactType | "all";

export const CONTACT_TYPE_OPTIONS: ReadonlyArray<{
  value: ContactType;
  label: string;
  plural: string;
  description: string;
}> = [
  { value: "buyer", label: "Buyer", plural: "Buyers", description: "Customers who ask for quotes or place orders." },
  { value: "supplier", label: "Supplier", plural: "Suppliers", description: "Material or fabrication rate sources." },
  { value: "transporter", label: "Transporter", plural: "Transporters", description: "Freight and delivery contacts." },
];

export function contactTypeLabel(type: string): string {
  return CONTACT_TYPE_OPTIONS.find((option) => option.value === type)?.label ?? type;
}

export function contactTypePlural(type: ContactType): string {
  return CONTACT_TYPE_OPTIONS.find((option) => option.value === type)?.plural ?? type;
}

/** Search runs only over the contacts already loaded from the API; the screen says so when more pages exist. */
export function filterContacts(
  items: readonly Contact[],
  query: string,
  type: ContactFilter = "all"
): Contact[] {
  const needle = query.trim().toLowerCase();
  return items.filter((item) => {
    if (type !== "all" && item.type !== type) return false;
    if (!needle) return true;
    return [item.name, item.city ?? "", item.phone ?? "", contactTypeLabel(item.type)]
      .some((value) => value.toLowerCase().includes(needle));
  });
}

export function phoneRegionProblem(phone: string, region: string): string | null {
  const number = phone.trim();
  const area = region.trim();
  if (area && !number) return "Enter a phone number before giving a region.";
  if (area && !/^[A-Za-z]{2}$/.test(area)) return "Use a two-letter region code, for example IN.";
  return null;
}

export function contactFormProblem(input: { name: string; phone: string; region: string; city: string }): string | null {
  const name = input.name.trim();
  if (!name) return "Enter a contact name.";
  if (name.length > 120) return "Use 120 characters or fewer for the contact name.";
  if (input.city.trim().length > 120) return "Use 120 characters or fewer for the city.";
  return phoneRegionProblem(input.phone, input.region);
}
