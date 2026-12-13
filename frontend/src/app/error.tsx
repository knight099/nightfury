"use client";
import { useEffect } from "react";

export default function GlobalError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => {
    console.error("[GlobalError]", error);
  }, [error]);

  return (
    <div className="min-h-screen flex items-center justify-center bg-[var(--tk-11)] text-[var(--tk-1)] p-6">
      <div className="bg-[var(--tk-16)] border border-[var(--tk-14)] rounded-lg p-8 max-w-md w-full text-center">
        <h1 className="text-xl font-semibold mb-2">Something went wrong</h1>
        <p className="text-sm text-[var(--tk-13)] mb-6">An unexpected error occurred. Try again, or reload the page.</p>
        <div className="flex gap-3 justify-center">
          <button onClick={reset} className="px-4 py-2 rounded bg-[var(--tk-5)] text-white text-sm font-medium hover:opacity-90">Try again</button>
          <button onClick={() => window.location.reload()} className="px-4 py-2 rounded border border-[var(--tk-14)] text-sm hover:bg-[var(--tk-17)]">Reload</button>
        </div>
        {process.env.NODE_ENV !== "production" && (
          <pre className="mt-6 text-xs text-left text-[var(--tk-12)] overflow-auto max-h-40 whitespace-pre-wrap">{error.message}</pre>
        )}
      </div>
    </div>
  );
}
