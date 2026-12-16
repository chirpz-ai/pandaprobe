import { cn } from "@/lib/utils/cn";

// Text beside the bar gives the exact value, including zero or missing data.
export function ValueBar({
  value,
  max = 1,
  min = 0,
  color = "bg-brand-blue",
  track = "bg-divider",
}: {
  value: number | null;
  max?: number;
  min?: number;
  color?: string;
  track?: string;
}) {
  const position = (n: number) =>
    max > min ? (100 * (n - min)) / (max - min) : 0;
  const start = position(Math.min(0, value ?? 0));
  const end = position(Math.max(0, value ?? 0));
  return (
    <span
      aria-hidden="true"
      className={cn(
        "relative block h-1.5 overflow-hidden rounded-control",
        track,
      )}
    >
      {value != null && (
        <span
          className={cn("absolute inset-y-0", color)}
          style={{ left: start + "%", width: end - start + "%" }}
        />
      )}
      {min < 0 && (
        <span
          className="absolute inset-y-0 w-px bg-text-dim"
          style={{ left: position(0) + "%" }}
        />
      )}
    </span>
  );
}
