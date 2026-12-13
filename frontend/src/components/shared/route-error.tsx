"use client";

import { useEffect } from "react";

export function RouteError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => {
    console.error("[RouteError]", error);
  }, [error]);
  return (
    <div className="p-6 flex justify-center">
      <div role="alert" className="bg-[var(--tk-16)] border border-[var(--tk-14)] rounded-lg p-6 max-w-md w-full text-center">
        <h2 className="text-lg font-semibold text-[var(--tk-1)] mb-2">This page hit an error</h2>
        <p className="text-sm text-[var(--tk-13)] mb-5">The rest of the app still works. Try again, or go back.</p>
        <div className="flex gap-3 justify-center">
          <button onClick={reset} className="glass-btn px-4 py-2 rounded-md bg-[var(--tk-5)]/80 text-white text-sm hover:bg-[var(--tk-15)] transition-colors">
            Try again
          </button>
          <button onClick={() => history.back()} className="px-4 py-2 rounded-md bg-[var(--tk-6)] text-[var(--tk-13)] border border-[var(--tk-14)] text-sm hover:text-[var(--tk-1)] transition-colors">
            Go back
          </button>
        </div>
        {process.env.NODE_ENV !== "production" && (
          <pre className="mt-5 text-xs text-left text-[var(--tk-12)] overflow-auto max-h-40 whitespace-pre-wrap">{error.message}</pre>
        )}
      </div>
    </div>
  );
}
