interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
  title: string;
  lines: string[];
  accent?: boolean;
}

const BOXES: Record<string, Box> = {
  web: { x: 20, y: 134, w: 190, h: 86, title: "Web app", lines: ["Next.js on Vercel", "client-rendered views"], accent: true },
  server: { x: 355, y: 30, w: 190, h: 86, title: "Sherlock server", lines: ["FastAPI: API, sign-in,", "live events, uploads"] },
  workers: { x: 355, y: 238, w: 190, h: 86, title: "Workers", lines: ["same process, one per queue:", "identity · infra · media"] },
  postgres: { x: 690, y: 134, w: 190, h: 86, title: "Postgres", lines: ["cases, findings, links", "durable job queue"] },
  sources: { x: 20, y: 238, w: 190, h: 86, title: "Public sources", lines: ["module plugins fetch", "public data only"] },
};

function Node({ box }: { box: Box }) {
  return (
    <g>
      <rect
        x={box.x}
        y={box.y}
        width={box.w}
        height={box.h}
        rx={8}
        className={box.accent ? "fill-accent/10 stroke-accent" : "fill-card stroke-border"}
        strokeWidth={1.5}
      />
      <text x={box.x + 14} y={box.y + 26} className="fill-foreground text-[14px] font-semibold">
        {box.title}
      </text>
      {box.lines.map((line, i) => (
        <text key={line} x={box.x + 14} y={box.y + 47 + i * 17} className="fill-muted-foreground text-[11.5px]">
          {line}
        </text>
      ))}
    </g>
  );
}

function Arrow({
  d,
  label,
  lx,
  ly,
  anchor = "middle",
  dashed = false,
}: {
  d: string;
  label: string;
  lx: number;
  ly: number;
  anchor?: "start" | "middle" | "end";
  dashed?: boolean;
}) {
  return (
    <g>
      <path
        d={d}
        fill="none"
        className="stroke-muted-foreground"
        strokeWidth={1.5}
        strokeDasharray={dashed ? "4 4" : undefined}
        markerEnd={dashed ? undefined : "url(#arrow)"}
      />
      <text x={lx} y={ly} textAnchor={anchor} className="fill-foreground font-mono text-[10.5px]">
        {label}
      </text>
    </g>
  );
}

/** Service diagram: how a scan flows through the system. Inline SVG, themed with tokens. */
export function ArchitectureDiagram() {
  return (
    <figure className="space-y-2">
      <div className="overflow-x-auto rounded-lg border border-border bg-surface p-3">
        <svg
          viewBox="0 0 900 350"
          role="img"
          aria-labelledby="arch-title arch-desc"
          className="h-auto w-full min-w-[680px] font-sans"
        >
          <title id="arch-title">Sherlock service architecture</title>
          <desc id="arch-desc">
            The web app talks to one Sherlock server for sign-in, reads, commands and live updates.
            The server stores everything in Postgres and kicks its built-in queue workers. Workers claim
            jobs from the Postgres queue, run module plugins against public sources and save the
            findings back to Postgres, which the server streams to the browser.
          </desc>
          <defs>
            <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M0 0 10 5 0 10z" className="fill-muted-foreground" />
            </marker>
          </defs>
          <Arrow d="M214 150 L351 86" label="1 · requests + live events" lx={150} ly={96} anchor="start" />
          <Arrow d="M549 86 L686 150" label="2 · reads + writes" lx={750} ly={96} anchor="middle" />
          <Arrow d="M450 120 V232" label="3 · kick the queues" lx={462} ly={182} anchor="start" />
          <Arrow d="M549 281 L686 206" label="4 · claim jobs, save findings" lx={575} ly={316} anchor="start" />
          <Arrow d="M351 281 H216" label="5 · fetch" lx={283} ly={271} />
          {Object.values(BOXES).map((box) => (
            <Node key={box.title} box={box} />
          ))}
        </svg>
      </div>
      <figcaption className="text-xs text-muted-foreground">
        One server runs the API and the workers; Postgres is the only other piece.
      </figcaption>
    </figure>
  );
}
