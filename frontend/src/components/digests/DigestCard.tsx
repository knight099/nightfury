"use client";

import Link from "next/link";
import type { Digest } from "@/types";

export function DigestCard({ digest }: { digest: Digest }) {
  const date = new Date(digest.created_at).toLocaleString();
  return (
    <Link
      href={`/digests/${digest.id}`}
      className="block rounded-lg border border-[var(--tk-14)] bg-[var(--tk-16)] p-4 hover:border-[var(--tk-5)] transition-colors"
    >
      <div className="flex items-start justify-between">
        <div>
          <h3 className="text-base font-semibold text-[var(--tk-1)]">
            {digest.payload.headline}
          </h3>
          <p className="mt-1 text-sm text-[var(--tk-13)]">
            {digest.payload.period} · {digest.event_count} event
            {digest.event_count === 1 ? "" : "s"}
          </p>
        </div>
        <span className="text-xs text-[var(--tk-12)]">{date}</span>
      </div>
      {digest.payload.degraded && (
        <p className="mt-2 text-xs text-[var(--tk-19)]">Limited summary</p>
      )}
      {digest.payload.narrative && (
        <p className="mt-3 text-sm text-[var(--tk-13)] line-clamp-2">
          {digest.payload.narrative}
        </p>
      )}
    </Link>
  );
}
