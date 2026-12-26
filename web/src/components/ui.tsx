import { useEffect, useRef, type ReactNode } from "react";
import { NEEDS_HELP, NEEDS_LABEL, NEEDS_TONE, splitRef } from "../format";
import type { Needs } from "../types";

export function StatusBadge({ needs }: { needs: Needs }) {
  return (
    <span className={`badge tone-${NEEDS_TONE[needs]}`} title={NEEDS_HELP[needs]}>
      <i className="dot" aria-hidden />
      {NEEDS_LABEL[needs]}
    </span>
  );
}

const FORGE_LABEL: Record<string, string> = { github: "GitHub", forgejo: "Forgejo" };

export function forgeLabel(id: string): string {
  return FORGE_LABEL[id] ?? id.charAt(0).toUpperCase() + id.slice(1);
}

export function ForgePill({ id }: { id: string }) {
  return <span className={`forge forge-${id === "github" ? "github" : "gitea"}`}>{forgeLabel(id)}</span>;
}

/** "forgejo:demo/llama.cpp" as forge pill + path, linked when we know the address. */
export function RefLink({ refName, href, showForge = true }: { refName: string; href?: string | null; showForge?: boolean }) {
  const { forge, full } = splitRef(refName);
  const body = (
    <>
      {showForge && forge && <ForgePill id={forge} />}
      <span className="mono">{full}</span>
    </>
  );
  return href ? (
    <a className="ref" href={href} target="_blank" rel="noreferrer">
      {body}
    </a>
  ) : (
    <span className="ref">{body}</span>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <span className="spinner" role="status">
      <i aria-hidden />
      {label && <span>{label}</span>}
    </span>
  );
}

/** Esc closes, focus moves in on open and back on close. */
export function useOverlay(open: boolean, onClose: () => void) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const before = document.activeElement as HTMLElement | null;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    ref.current?.focus();
    return () => {
      document.removeEventListener("keydown", onKey);
      before?.focus?.();
    };
  }, [open, onClose]);
  return ref;
}

export function Section({ title, children, aside }: { title: string; children: ReactNode; aside?: ReactNode }) {
  return (
    <section className="section">
      <header>
        <h3>{title}</h3>
        {aside}
      </header>
      {children}
    </section>
  );
}
