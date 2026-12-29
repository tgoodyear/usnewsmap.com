/**
 * Charts for blog posts, drawn with HTML and the site's own colors so they
 * follow light and dark mode. Each is one series: the caption names it, every
 * bar carries its value as text, and nothing depends on color alone.
 */
import { Fragment, type CSSProperties, type ReactNode } from "react";

export type Datum = { label: string; value: number; note?: string };

type ChartProps = {
  title: string;
  data: Datum[];
  /** How a value is written on its bar. Defaults to a grouped whole number. */
  format?: "count" | "millions" | "percent" | "dollars";
  /** Decimals on a percent value. Defaults to 2. */
  digits?: number;
  /** Pages with the numbers behind the chart, opened in a new tab. */
  sources?: { label: string; href: string }[];
  /** Where the numbers come from. */
  children?: ReactNode;
};

function write(value: number, format: ChartProps["format"], digits = 2): string {
  if (format === "millions") return `${(value / 1e6).toFixed(value < 1e7 ? 2 : 1)}M`;
  if (format === "percent") return `${value.toFixed(digits)}%`;
  if (format === "dollars" && value >= 1e6) return `$${(value / 1e6).toFixed(1)} million`;
  if (format === "dollars") return `$${value.toLocaleString("en-US")}`;
  return value.toLocaleString("en-US");
}

function Source({ sources, children }: Pick<ChartProps, "sources" | "children">) {
  if (!children && !sources?.length) return null;
  return (
    <div className="blog-chart__source">
      {children}
      {sources && sources.length > 0 && (
        <p>
          Source:{" "}
          {sources.map((s, i) => (
            <Fragment key={s.href}>
              {i > 0 && ", "}
              <a href={s.href} target="_blank" rel="noreferrer">
                {s.label}
              </a>
            </Fragment>
          ))}
        </p>
      )}
    </div>
  );
}

/** Upright bars for values in time order. */
export function Columns({ title, data, format, digits, sources, children }: ChartProps) {
  const max = Math.max(...data.map((d) => d.value));
  return (
    <figure className="blog-chart">
      <figcaption className="blog-chart__title">{title}</figcaption>
      <ol className="blog-columns" style={{ gridTemplateColumns: `repeat(${data.length}, minmax(0, 1fr))` }}>
        {data.map((d) => (
          <li key={d.label} title={d.note}>
            <span className="blog-columns__plot">
              <span className="blog-columns__value">{write(d.value, format, digits)}</span>
              <span
                className="blog-columns__bar"
                style={{ "--share": Math.max(d.value / max, 0.005) } as CSSProperties}
                aria-hidden="true"
              />
            </span>
            <span className="blog-columns__label">{d.label}</span>
          </li>
        ))}
      </ol>
      <Source sources={sources}>{children}</Source>
    </figure>
  );
}

/** Level bars for named things compared with each other. */
export function Bars({ title, data, format, digits, sources, children }: ChartProps) {
  const max = Math.max(...data.map((d) => d.value));
  return (
    <figure className="blog-chart">
      <figcaption className="blog-chart__title">{title}</figcaption>
      <ul className="blog-bars">
        {data.map((d) => (
          <li key={d.label}>
            <span className="blog-bars__label">
              {d.label}
              {d.note && <small> {d.note}</small>}
            </span>
            <span className="blog-bars__track" aria-hidden="true">
              <span className="blog-bars__bar" style={{ width: `${Math.max((d.value / max) * 100, 0.5)}%` }} />
            </span>
            <span className="blog-bars__value">{write(d.value, format, digits)}</span>
          </li>
        ))}
      </ul>
      <Source sources={sources}>{children}</Source>
    </figure>
  );
}

/** A row of headline numbers. */
export function Figures({ items }: { items: { value: string; label: string }[] }) {
  return (
    <dl className="blog-figures">
      {items.map((item) => (
        <div key={item.label}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}
