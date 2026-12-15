"use client";

import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/utils/cn";

export function CopyValue({
  value,
  label,
  showLabel = false,
}: {
  value: string;
  label: string;
  showLabel?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }
  return (
    <button
      type="button"
      onClick={copy}
      onBlur={() => {
        setCopied(false);
        setFailed(false);
      }}
      aria-label={copied ? `${label}: copied` : label}
      title={
        failed
          ? "Copy failed. Select the text to copy it."
          : copied
            ? "Copied"
            : label
      }
      className={cn(
        "flex h-7 shrink-0 items-center justify-center rounded-control text-text-muted hover:bg-surface-hi/60 hover:text-text transition-colors focus-visible:outline focus-visible:outline-primary",
        showLabel ? "gap-1.5 px-2 text-caption" : "w-7",
        copied && "text-success",
      )}
    >
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
      {showLabel && (copied ? "Copied" : label)}
    </button>
  );
}
