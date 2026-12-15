// The hosted brand mark: a small ledger page crossed by a blueprint registration mark.
export function BrandMark({ className = "size-9" }: { className?: string }) {
  return (
    <svg viewBox="0 0 40 40" className={className} fill="none" aria-hidden="true">
      <rect x="3" y="3" width="34" height="34" rx="9" stroke="currentColor" strokeWidth="1.5" opacity="0.5" />
      <path d="M11 12.5h18M11 19.5h18M11 26.5h11" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" />
      <path d="M27.5 23.5v10M22.5 28.5h10" stroke="#C58A32" strokeWidth="2" strokeLinecap="round" />
      <circle cx="27.5" cy="28.5" r="2.1" fill="#C58A32" />
    </svg>
  );
}

export function BrandLockup({ compact = false }: { compact?: boolean }) {
  return (
    <div className="flex items-center gap-2.5">
      <BrandMark className={compact ? "size-8" : "size-10"} />
      <div className="min-w-0">
        <div className={compact ? "text-[1.02rem] font-bold leading-tight tracking-[-0.02em]" : "text-[1.14rem] font-bold leading-tight tracking-[-0.02em]"}>
          UdyogSaathi
        </div>
        {!compact && <div className="h-mono mt-0.5 text-[0.62rem] uppercase tracking-[0.16em] opacity-65">Owner&apos;s deal desk</div>}
      </div>
    </div>
  );
}
