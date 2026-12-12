"use client";

export function QueryError({ error, onRetry, what = "this" }: { error: unknown; onRetry?: () => void; what?: string }) {
  const message = error instanceof Error ? error.message : "Unknown error";
  return (
    <div role="alert" className="bg-[#111111] border border-[#EF4444]/40 rounded-lg p-4 text-sm flex items-center justify-between gap-4">
      <span className="text-[#F5F5F5]">
        Couldn&apos;t load {what}. <span className="text-[#A3A3A3]">{message}</span>
      </span>
      {onRetry && (
        <button
          onClick={onRetry}
          className="px-3 py-1.5 rounded-md bg-[#1A1A1A] text-[#A3A3A3] border border-[#2A2A2A] hover:text-[#F5F5F5] transition-colors"
        >
          Retry
        </button>
      )}
    </div>
  );
}
