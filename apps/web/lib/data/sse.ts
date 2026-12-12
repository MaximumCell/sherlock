/**
 * A small Server-Sent Events client over `fetch`, so the session token travels in the
 * `Authorization` header (EventSource cannot set headers and would put it in the URL).
 *
 * `SseParser` turns a byte/text stream into event payloads; `connectSse` keeps one stream open,
 * reconnecting with backoff (1 s up to 30 s) until the returned function aborts it.
 */

/** Incremental parser: feed text chunks (any boundaries), get the `data` of each complete event. */
export class SseParser {
  private buffer = "";
  private data: string[] = [];

  feed(chunk: string): string[] {
    this.buffer += chunk;
    const out: string[] = [];
    let at: number;
    // lines end with \n, \r\n or a lone \r; hold back a trailing \r (it may be half of \r\n)
    while ((at = this.nextBreak()) !== -1) {
      const line = this.buffer.slice(0, at);
      this.buffer = this.buffer.slice(this.buffer[at] === "\r" && this.buffer[at + 1] === "\n" ? at + 2 : at + 1);
      const event = this.line(line);
      if (event !== null) out.push(event);
    }
    return out;
  }

  private nextBreak(): number {
    for (let i = 0; i < this.buffer.length; i++) {
      const c = this.buffer[i];
      if (c === "\n") return i;
      if (c === "\r") return i + 1 < this.buffer.length ? i : -1;
    }
    return -1;
  }

  private line(line: string): string | null {
    if (line === "") {
      if (this.data.length === 0) return null;
      const payload = this.data.join("\n");
      this.data = [];
      return payload;
    }
    if (line.startsWith(":")) return null; // comment / keep-alive ping
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    if (field !== "data") return null; // event / id / retry are not used by this server
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    this.data.push(value);
    return null;
  }
}

export const SSE_BACKOFF_MIN_MS = 1000;
export const SSE_BACKOFF_MAX_MS = 30_000;

export interface SseOptions {
  url: string;
  /** Current session token, read again on every (re)connect. */
  getToken: () => Promise<string | null> | string | null;
  onMessage: (data: string) => void;
  /** The stream is open. `reconnect` is true for every open after the first. */
  onOpen?: (reconnect: boolean) => void;
  /** The server answered 401: the caller should renew the session before the retry. */
  onUnauthorized?: () => Promise<void> | void;
  /** The server answered a final error (403/404): the stream is not retried. */
  onFatal?: (status: number) => void;
  fetchImpl?: typeof fetch;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
}

const abortableSleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done);
  });

/** Opens the stream and keeps it open. Returns the function that stops it for good. */
export function connectSse(options: SseOptions): () => void {
  const controller = new AbortController();
  const { signal } = controller;
  const doFetch = options.fetchImpl ?? fetch;
  const sleep = options.sleep ?? abortableSleep;

  async function run() {
    let delay = SSE_BACKOFF_MIN_MS;
    let opened = false;
    while (!signal.aborted) {
      try {
        const token = await options.getToken();
        const headers: Record<string, string> = { Accept: "text/event-stream" };
        if (token) headers.Authorization = `Bearer ${token}`;
        const res = await doFetch(options.url, { headers, cache: "no-store", signal });
        if (signal.aborted) return;
        if (res.status === 401) {
          await options.onUnauthorized?.();
        } else if (res.status === 403 || res.status === 404) {
          options.onFatal?.(res.status);
          return;
        } else if (res.ok && res.body) {
          options.onOpen?.(opened);
          opened = true;
          delay = SSE_BACKOFF_MIN_MS;
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          const parser = new SseParser();
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            for (const data of parser.feed(decoder.decode(value, { stream: true }))) {
              if (!signal.aborted) options.onMessage(data);
            }
          }
        }
      } catch {
        if (signal.aborted) return;
      }
      if (signal.aborted) return;
      await sleep(delay, signal);
      delay = Math.min(delay * 2, SSE_BACKOFF_MAX_MS);
    }
  }

  void run();
  return () => controller.abort();
}
