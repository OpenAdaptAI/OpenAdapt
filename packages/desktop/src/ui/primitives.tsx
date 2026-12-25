// Small presentational primitives built on the design tokens.
import type {
  ButtonHTMLAttributes,
  HTMLAttributes,
  ReactNode,
} from "react";
import type { StepState } from "../lib/types";
import { useT } from "../i18n/context";

export function Eyebrow({ children }: { children: ReactNode }) {
  return <p className="eyebrow">{children}</p>;
}

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "primary" | "ghost" | "danger";
  size?: "md" | "sm";
  block?: boolean;
};
export function Button({
  variant = "ghost",
  size = "md",
  block = false,
  className = "",
  ...rest
}: ButtonProps) {
  const cls = [
    "btn",
    `btn-${variant}`,
    size === "sm" ? "btn-sm" : "",
    block ? "btn-block" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");
  return <button className={cls} {...rest} />;
}

export function Card({
  children,
  className = "",
  ...rest
}: HTMLAttributes<HTMLDivElement>) {
  return (
    <div className={`card ${className}`} {...rest}>
      {children}
    </div>
  );
}

export function CardHead({
  eyebrow,
  title,
  sub,
}: {
  eyebrow?: string;
  title: string;
  sub?: string;
}) {
  return (
    <div className="card-head">
      {eyebrow && <Eyebrow>{eyebrow}</Eyebrow>}
      <h3>{title}</h3>
      {sub && <span className="page-sub">{sub}</span>}
    </div>
  );
}

const PILL_MAP: Record<StepState, { cls: string; labelKey: string }> = {
  pending: { cls: "pill-neutral", labelKey: "ui.primitives.state.pending" },
  running: { cls: "pill-run", labelKey: "ui.primitives.state.running" },
  verified: { cls: "pill-ok", labelKey: "ui.primitives.state.verified" },
  halted: { cls: "pill-warn", labelKey: "ui.primitives.state.halted" },
  attention: { cls: "pill-warn", labelKey: "ui.primitives.state.attention" },
  failed: { cls: "pill-crit", labelKey: "ui.primitives.state.failed" },
};

export function StatePill({ state }: { state: StepState }) {
  const { t } = useT();
  const p = PILL_MAP[state];
  return (
    <span className={`pill ${p.cls}`}>
      <span className="dot" />
      {t(p.labelKey)}
    </span>
  );
}

export function Pill({
  tone = "neutral",
  children,
}: {
  tone?: "neutral" | "ok" | "run" | "warn" | "crit";
  children: ReactNode;
}) {
  return <span className={`pill pill-${tone}`}>{children}</span>;
}

export function StatusDot({
  tone,
}: {
  tone: "ok" | "run" | "warn" | "off";
}) {
  return <span className={`status-dot ${tone}`} />;
}

export function EmptyState({
  title,
  body,
  action,
}: {
  title: string;
  body: string;
  action?: ReactNode;
}) {
  return (
    <div className="empty">
      <h3>{title}</h3>
      <p>{body}</p>
      {action}
    </div>
  );
}

export function Field({
  label,
  hint,
  htmlFor,
  hintId,
  children,
}: {
  label: string;
  hint?: string;
  htmlFor?: string;
  hintId?: string;
  children: ReactNode;
}) {
  return (
    <div className="field">
      <label htmlFor={htmlFor}>{label}</label>
      {children}
      {hint && (
        <span className="hint" id={hintId}>
          {hint}
        </span>
      )}
    </div>
  );
}

export function SegControl<T extends string>({
  options,
  value,
  onChange,
}: {
  options: { value: T; label: string }[];
  value: T;
  onChange: (v: T) => void;
}) {
  return (
    <div className="seg" role="group">
      {options.map((o) => (
        <button
          type="button"
          key={o.value}
          className={o.value === value ? "active" : ""}
          aria-pressed={o.value === value}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

export function Callout({
  tone = "info",
  title,
  children,
}: {
  tone?: "info" | "warn" | "crit";
  title?: string;
  children: ReactNode;
}) {
  const cls = tone === "info" ? "callout" : `callout ${tone}`;
  return (
    <div className={cls}>
      <div>
        {title && <span className="callout-title">{title}</span>}
        {children}
      </div>
    </div>
  );
}
