"use client";

import { useEffect } from "react";

export function RouteError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  useEffect(() => {
    console.error("[RouteError]", error);
  }, [error]);
  return (
    <div className="p-6 flex justify-center">
      <div role="alert" className="bg-[#111111] border border-[#2A2A2A] rounded-lg p-6 max-w-md w-full text-center">
        <h2 className="text-lg font-semibold text-[#F5F5F5] mb-2">This page hit an error</h2>
        <p className="text-sm text-[#A3A3A3] mb-5">The rest of the app still works. Try again, or go back.</p>
        <div className="flex gap-3 justify-center">
          <button onClick={reset} className="px-4 py-2 rounded-md bg-[#1E90FF] text-white text-sm hover:bg-[#3BA0FF] transition-colors">
            Try again
          </button>
          <button onClick={() => history.back()} className="px-4 py-2 rounded-md bg-[#1A1A1A] text-[#A3A3A3] border border-[#2A2A2A] text-sm hover:text-[#F5F5F5] transition-colors">
            Go back
          </button>
        </div>
        {process.env.NODE_ENV !== "production" && (
          <pre className="mt-5 text-xs text-left text-[#666666] overflow-auto max-h-40 whitespace-pre-wrap">{error.message}</pre>
        )}
      </div>
    </div>
  );
}
