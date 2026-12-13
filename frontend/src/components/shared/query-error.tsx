"use client";

export function QueryError({ error, onRetry, what = "this" }: { error: unknown; onRetry?: () => void; what?: string }) {
  const message = error instanceof Error ? error.message : "Unknown error";
  return (
    <div role="alert" className="bg-[var(--tk-16)] border border-[var(--tk-18)]/40 rounded-lg p-4 text-sm flex items-center justify-between gap-4">
      <span className="text-[var(--tk-1)]">
        Couldn&apos;t load {what}. <span className="text-[var(--tk-13)]">{message}</span>
      </span>
      {onRetry && (
        <button
          onClick={onRetry}
          className="px-3 py-1.5 rounded-md bg-[var(--tk-6)] text-[var(--tk-13)] border border-[var(--tk-14)] hover:text-[var(--tk-1)] transition-colors"
        >
          Retry
        </button>
      )}
    </div>
  );
}
