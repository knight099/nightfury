export function Skeleton({ className = "" }: { className?: string }) {
  return <div className={`animate-pulse bg-[var(--tk-17)] rounded ${className}`} />;
}
