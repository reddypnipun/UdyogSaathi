"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Factory,
  Loader2,
  MapPin,
  Phone,
  Plus,
  RefreshCw,
  Save,
  Search,
  ShieldCheck,
  ShoppingBag,
  Truck,
  UserRound,
} from "lucide-react";
import { ApiError } from "@/lib/api-error";
import {
  CONTACT_TYPE_OPTIONS,
  contactFormProblem,
  contactTypeLabel,
  filterContacts,
  phoneRegionProblem,
  type ContactFilter,
  type ContactType,
} from "@/lib/hosted/contacts";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Contact, OwnerContact, Permission } from "@/lib/hosted/types";
import { cn } from "@/lib/utils";
import { errorText, scoped } from "./shared";

const TYPE_ICON: Record<ContactType, typeof ShoppingBag> = {
  buyer: ShoppingBag,
  supplier: Factory,
  transporter: Truck,
};

export function Contacts({ trial }: { trial: boolean }) {
  const [items, setItems] = useState<Contact[]>([]);
  const [selected, setSelected] = useState<Contact | null>(null);
  const [more, setMore] = useState(false);
  const [query, setQuery] = useState("");
  const [typeFilter, setTypeFilter] = useState<ContactFilter>("all");
  const [owner, setOwner] = useState<OwnerContact | null>(null);
  const [ownerPhone, setOwnerPhone] = useState("");
  const [ownerRegion, setOwnerRegion] = useState("");
  const [name, setName] = useState("");
  const [type, setType] = useState<Contact["type"]>("buyer");
  const [phone, setPhone] = useState("");
  const [region, setRegion] = useState("");
  const [city, setCity] = useState("");
  const [attested, setAttested] = useState<Record<string, boolean>>({});
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const refresh = useCallback(async () => {
    const epoch = client.epoch;
    const [contacts, ownerContact] = await Promise.all([
      scoped<Contact[]>("GET", "/contacts?limit=100&offset=0"),
      scoped<OwnerContact>("GET", "/contacts/owner"),
    ]);
    if (client.isCurrent(epoch)) {
      setItems(contacts);
      setMore(contacts.length === 100);
      setOwner(ownerContact);
      setOwnerPhone(ownerContact.phone ?? "");
    }
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => {
      void refresh()
        .catch((e) => setNote(errorText(e)))
        .finally(() => setLoading(false));
    }, 0);
    return () => clearTimeout(timer);
  }, [refresh]);

  const loadMore = async () => {
    try {
      const epoch = client.epoch;
      const offset = items.length;
      const page = await scoped<Contact[]>("GET", `/contacts?limit=100&offset=${offset}`);
      if (client.isCurrent(epoch)) {
        setItems((current) => [...current, ...page]);
        setMore(page.length === 100 && offset + page.length <= 10000);
      }
    } catch (e) {
      setNote(errorText(e));
    }
  };

  const read = async (id: string) => {
    setNote("");
    try {
      const contact = await scoped<Contact>("GET", `/contacts/${encodeURIComponent(id)}`);
      setSelected(contact);
      setName(contact.name);
      setPhone(contact.phone ?? "");
      setCity(contact.city ?? "");
      setRegion("");
    } catch (e) {
      setNote(errorText(e));
      setSelected(null);
    }
  };

  const startNew = () => {
    setSelected(null);
    setName("");
    setPhone("");
    setCity("");
    setRegion("");
    setType("buyer");
    setNote("");
  };

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    const localProblem = contactFormProblem({ name, phone, region, city });
    if (localProblem) {
      setNote(localProblem);
      return;
    }
    setBusy(true);
    setNote("");
    try {
      const body = selected
        ? {
            expected_revision: selected.revision,
            name,
            phone: phone || null,
            city: city || null,
            ...(region ? { region } : {}),
          }
        : { name, type, phone: phone || null, city: city || null, ...(region ? { region } : {}) };
      const contact = await scoped<Contact>(
        selected ? "PATCH" : "POST",
        selected ? `/contacts/${encodeURIComponent(selected.id)}` : "/contacts",
        body
      );
      setSelected(contact);
      setAttested((s) => ({ ...s, [contact.id]: false }));
      await refresh();
      setNote("Contact saved. Phone format does not verify identity or consent.");
    } catch (err) {
      const problem = errorText(err);
      if (err instanceof ApiError && (err.status === 409 || err.status === 404) && selected) {
        await read(selected.id);
      }
      setNote(`${problem} The latest contact was loaded; review it before saving again.`);
    } finally {
      setBusy(false);
    }
  };

  const permission = async (contact: Contact, attest: boolean) => {
    setBusy(true);
    setNote("");
    try {
      const result = await scoped<Permission>("PUT", `/contacts/${encodeURIComponent(contact.id)}/permission`, {
        attest,
        expected_revision: contact.revision,
      });
      setAttested((s) => ({ ...s, [contact.id]: result.owner_attested }));
      setNote(
        result.owner_attested
          ? "You attested recipient permission. This is your statement, not independent consent verification."
          : `Permission withdrawn. ${result.invalidated_authorizations} pending authorization(s) invalidated.`
      );
    } catch (err) {
      const problem = errorText(err);
      if (err instanceof ApiError && err.status === 409) await read(contact.id);
      setNote(`${problem} Review the current revision.`);
    } finally {
      setBusy(false);
    }
  };

  const saveOwner = async (e: React.FormEvent) => {
    e.preventDefault();
    const localProblem = phoneRegionProblem(ownerPhone, ownerRegion);
    if (localProblem) {
      setNote(localProblem);
      return;
    }
    setBusy(true);
    setNote("");
    try {
      const value = await scoped<OwnerContact>("PATCH", "/contacts/owner", {
        phone: ownerPhone || null,
        ...(ownerRegion ? { region: ownerRegion } : {}),
      });
      setOwner(value);
      setNote("Workspace owner business contact saved. Phone ownership was not verified.");
    } catch (err) {
      setNote(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const counts = useMemo(() => {
    const result: Record<ContactFilter, number> = {
      all: items.length,
      buyer: 0,
      supplier: 0,
      transporter: 0,
    };
    for (const item of items) result[item.type] += 1;
    return result;
  }, [items]);

  const visible = useMemo(() => filterContacts(items, query, typeFilter), [items, query, typeFilter]);

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="space-y-1.5">
          <p className="h-kicker">Address book · owner only</p>
          <h1 className="h-title">Contacts</h1>
          <p className="h-subtitle">
            Buyers, suppliers and transporters in this workspace. Numbers are format checked only: recipient identity
            and consent are not independently verified.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="h-btn h-btn-outline"
            onClick={() => {
              setLoading(true);
              void refresh()
                .catch((e) => setNote(errorText(e)))
                .finally(() => setLoading(false));
            }}
            disabled={loading}
          >
            <RefreshCw className={cn("size-4", loading && "animate-spin")} aria-hidden /> Refresh
          </button>
          <button type="button" className="h-btn h-btn-primary" onClick={startNew}>
            <Plus className="size-4" aria-hidden /> New contact
          </button>
        </div>
      </header>

      {note && (
        <p role="status" className="h-info-note flex items-start gap-2">
          <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>{note}</span>
        </p>
      )}

      <div className="grid gap-5 lg:grid-cols-[minmax(0,0.95fr)_minmax(0,1.25fr)] xl:grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)]">
        <section className="h-card flex min-w-0 flex-col gap-4 p-4 sm:p-5" aria-labelledby="contact-list-title">
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 id="contact-list-title" className="text-lg font-bold text-[var(--h-navy)]">
                Saved contacts
              </h2>
              <span className="h-help h-tabular">
                {items.length} loaded{more ? ", more available" : ""}
              </span>
            </div>
            <div className="relative">
              <label htmlFor="contact-search" className="sr-only">
                Search loaded contacts
              </label>
              <Search
                className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-[var(--h-ink-soft)]"
                aria-hidden
              />
              <input
                id="contact-search"
                type="search"
                className="h-input has-icon"
                placeholder="Search name, city, phone or category…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <div className="flex flex-wrap gap-2" role="group" aria-label="Filter contacts by category">
              <button
                type="button"
                className="h-chip-filter"
                aria-pressed={typeFilter === "all"}
                onClick={() => setTypeFilter("all")}
              >
                All <span className="h-tabular opacity-70">{counts.all}</span>
              </button>
              {CONTACT_TYPE_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  className="h-chip-filter"
                  aria-pressed={typeFilter === option.value}
                  onClick={() => setTypeFilter(option.value)}
                >
                  {option.plural} <span className="h-tabular opacity-70">{counts[option.value]}</span>
                </button>
              ))}
            </div>
            <p className="h-help">
              Search and filters run over the contacts loaded so far; refresh or load more to include later pages.
            </p>
          </div>

          <hr className="h-rule" />

          {loading && items.length === 0 ? (
            <p role="status" className="h-help flex items-center gap-2">
              <Loader2 className="size-4 animate-spin" aria-hidden /> Loading contacts…
            </p>
          ) : items.length === 0 ? (
            <div className="h-card-quiet p-4 text-sm text-[var(--h-ink-soft)]">
              <p className="font-semibold text-[var(--h-navy)]">No contacts yet.</p>
              <p className="mt-1">Add a buyer, supplier or transporter to start your workspace address book.</p>
            </div>
          ) : visible.length === 0 ? (
            <div className="h-card-quiet p-4 text-sm text-[var(--h-ink-soft)]">
              No loaded contacts match this search and category.
            </div>
          ) : (
            <ul className="space-y-2">
              {visible.map((item) => {
                const TypeIcon = TYPE_ICON[item.type] ?? UserRound;
                return (
                  <li key={item.id}>
                    <button
                      type="button"
                      className={cn(
                        "h-card-quiet block w-full p-3 text-left transition-colors hover:bg-[var(--h-paper-muted)]",
                        selected?.id === item.id && "border-[var(--h-steel)] bg-[var(--h-steel-soft)]"
                      )}
                      aria-pressed={selected?.id === item.id}
                      onClick={() => void read(item.id)}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-bold text-[var(--h-navy)]">{item.name}</div>
                          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[var(--h-ink-soft)]">
                            {item.city && (
                              <span className="inline-flex items-center gap-1">
                                <MapPin className="size-3.5" aria-hidden /> {item.city}
                              </span>
                            )}
                            {item.phone && (
                              <span className="h-tabular inline-flex items-center gap-1">
                                <Phone className="size-3" aria-hidden /> {item.phone}
                              </span>
                            )}
                          </div>
                        </div>
                        <span className="h-badge h-badge-neutral shrink-0">
                          <TypeIcon aria-hidden /> {contactTypeLabel(item.type)}
                        </span>
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-2">
                        {item.fictional_trial && <span className="h-badge h-badge-brass">Fictional trial</span>}
                        <span className="h-help">Identity not verified</span>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          {more && (
            <button type="button" className="h-btn h-btn-outline h-btn-sm self-start" onClick={() => void loadMore()}>
              Load more contacts
            </button>
          )}
        </section>

        <div className="min-w-0 space-y-5">
          <section className="h-card space-y-4 p-4 sm:p-5" aria-labelledby="contact-form-title">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <p className="h-kicker">{selected ? "Edit contact" : "Add to address book"}</p>
                <h2 id="contact-form-title" className="mt-0.5 text-lg font-bold text-[var(--h-navy)]">
                  {selected ? selected.name : "New contact"}
                </h2>
              </div>
              {selected && (
                <span className="h-badge h-badge-neutral">
                  {(() => {
                    const Icon = TYPE_ICON[selected.type] ?? UserRound;
                    return <Icon aria-hidden />;
                  })()}
                  {contactTypeLabel(selected.type)}
                </span>
              )}
            </div>

            <form onSubmit={save} noValidate className="space-y-3.5">
              <div>
                <label htmlFor="contact-name" className="h-label">
                  Name
                </label>
                <input
                  id="contact-name"
                  className="h-input"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  required
                  maxLength={120}
                />
              </div>

              {!selected && (
                <div>
                  <label htmlFor="contact-type" className="h-label">
                    Category
                  </label>
                  <select
                    id="contact-type"
                    className="h-select"
                    value={type}
                    onChange={(e) => setType(e.target.value as Contact["type"])}
                  >
                    {CONTACT_TYPE_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label} — {option.description}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              {selected && (
                <p className="h-help">
                  Category is fixed when a contact is created; create a new contact for a different role.
                </p>
              )}

              <div className="grid gap-3 sm:grid-cols-[minmax(0,1.5fr)_minmax(0,0.5fr)]">
                <div>
                  <label htmlFor="contact-phone" className="h-label">
                    Phone <span className="font-normal text-[var(--h-ink-soft)]">(optional)</span>
                  </label>
                  <input
                    id="contact-phone"
                    className="h-input"
                    type="tel"
                    value={phone}
                    onChange={(e) => setPhone(e.target.value)}
                    autoComplete="off"
                  />
                </div>
                <div>
                  <label htmlFor="contact-region" className="h-label">
                    ISO region <span className="font-normal text-[var(--h-ink-soft)]">(if national number)</span>
                  </label>
                  <input
                    id="contact-region"
                    className="h-input"
                    value={region}
                    onChange={(e) => setRegion(e.target.value.toUpperCase())}
                    maxLength={2}
                    placeholder="IN"
                    autoComplete="off"
                  />
                </div>
              </div>
              <p className="h-help">
                Enter an international number, or a national number with a two-letter ISO region. Format checking never
                verifies who owns the number.
              </p>
              <div>
                <label htmlFor="contact-city" className="h-label">
                  City <span className="font-normal text-[var(--h-ink-soft)]">(optional)</span>
                </label>
                <input
                  id="contact-city"
                  className="h-input"
                  value={city}
                  onChange={(e) => setCity(e.target.value)}
                  autoComplete="address-level2"
                />
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <button type="submit" className="h-btn h-btn-primary" disabled={busy} aria-busy={busy}>
                  {busy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <Save className="size-4" aria-hidden />}
                  {busy ? "Saving…" : "Save contact"}
                </button>
                {selected && (
                  <button type="button" className="h-btn h-btn-ghost" onClick={startNew} disabled={busy}>
                    Cancel editing
                  </button>
                )}
              </div>
              {selected && (
                <p className="h-mono break-all text-[0.65rem] text-[var(--h-ink-soft)]">
                  Revision {selected.revision}
                </p>
              )}
            </form>
          </section>

          {selected && !trial && (
            <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="contact-permission-title">
              <div>
                <p className="h-kicker">WhatsApp recipient permission</p>
                <h3 id="contact-permission-title" className="mt-0.5 text-base font-bold text-[var(--h-navy)]">
                  Permission for {selected.name}
                </h3>
              </div>
              <p className="h-help">
                The owner must attest that this recipient agreed to WhatsApp contact. The app cannot verify it. Editing
                this contact withdraws any earlier permission.
              </p>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="h-btn h-btn-primary"
                  disabled={busy || !selected.phone}
                  onClick={() => void permission(selected, true)}
                >
                  <ShieldCheck className="size-4" aria-hidden /> Attest permission
                </button>
                <button
                  type="button"
                  className="h-btn h-btn-outline"
                  disabled={busy}
                  onClick={() => void permission(selected, false)}
                >
                  Withdraw permission
                </button>
              </div>
              {!selected.phone && (
                <p className="h-help">Add and save a phone number before attesting permission.</p>
              )}
              {attested[selected.id] && (
                <p role="status" className="h-badge h-badge-good">
                  <ShieldCheck aria-hidden /> Owner attestation recorded
                </p>
              )}
              <p className="h-help">Phone format is not permission; an attestation is your statement, not verification.</p>
            </section>
          )}

          <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="owner-contact-title">
            <div>
              <p className="h-kicker">Workspace owner business contact</p>
              <h3 id="owner-contact-title" className="mt-0.5 text-base font-bold text-[var(--h-navy)]">
                Where the agent notifies you
              </h3>
            </div>
            {trial ? (
              <p className="h-notice">Trial workspaces cannot set an outbound owner number.</p>
            ) : (
              <form onSubmit={saveOwner} noValidate className="grid gap-3 sm:grid-cols-[minmax(0,1.5fr)_minmax(0,0.5fr)] sm:items-end">
                <div className="min-w-0">
                  <label htmlFor="owner-phone" className="h-label">
                    Phone
                  </label>
                  <input
                    id="owner-phone"
                    className="h-input"
                    type="tel"
                    value={ownerPhone}
                    onChange={(e) => setOwnerPhone(e.target.value)}
                    autoComplete="tel"
                  />
                </div>
                <div className="min-w-0">
                  <label htmlFor="owner-region" className="h-label">
                    ISO region
                  </label>
                  <input
                    id="owner-region"
                    className="h-input"
                    value={ownerRegion}
                    onChange={(e) => setOwnerRegion(e.target.value.toUpperCase())}
                    maxLength={2}
                    placeholder="IN"
                    autoComplete="off"
                  />
                </div>
                <button type="submit" className="h-btn h-btn-primary sm:col-span-2 sm:justify-self-start" disabled={busy}>
                  Save owner contact
                </button>
              </form>
            )}
            {owner && (
              <p className="h-help">
                Current owner contact: <span className="h-tabular font-semibold">{owner.phone ?? "none"}</span>. Identity
                and consent are unverified.
              </p>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
