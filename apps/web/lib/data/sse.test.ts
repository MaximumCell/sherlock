import { describe, expect, it, vi } from "vitest";
import { connectSse, SseParser } from "./sse";

describe("SseParser", () => {
  it("returns the data of each complete event", () => {
    const p = new SseParser();
    expect(p.feed('data: {"a":1}\n\ndata: two\n\n')).toEqual(['{"a":1}', "two"]);
  });

  it("reassembles events split at any boundary", () => {
    const text = 'data: {"table":"jobs"}\n\ndata: second\n\n';
    for (let cut = 1; cut < text.length; cut++) {
      const p = new SseParser();
      expect([...p.feed(text.slice(0, cut)), ...p.feed(text.slice(cut))]).toEqual(['{"table":"jobs"}', "second"]);
    }
  });

  it("ignores comments and other fields, joins multi-line data, accepts CRLF", () => {
    const p = new SseParser();
    expect(p.feed(": ping\n\n")).toEqual([]);
    expect(p.feed("event: x\r\nid: 4\r\ndata: a\r\ndata: b\r\n\r\n")).toEqual(["a\nb"]);
    expect(p.feed(":c\ndata:no-space\n\n")).toEqual(["no-space"]);
  });

  it("waits for the blank line before emitting", () => {
    const p = new SseParser();
    expect(p.feed("data: partial\n")).toEqual([]);
    expect(p.feed("\n")).toEqual(["partial"]);
  });
});

function streamOf(...chunks: string[]) {
  const enc = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(controller) {
      chunks.forEach((c) => controller.enqueue(enc.encode(c)));
      controller.close();
    },
  });
}

const tick = () => new Promise((r) => setTimeout(r, 0));

describe("connectSse", () => {
  it("sends the bearer header, parses chunks and reconnects after the stream ends", async () => {
    const calls: Array<{ url: string; headers: Record<string, string> }> = [];
    const fetchImpl = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(url), headers: init?.headers as Record<string, string> });
      return new Response(
        calls.length === 1 ? streamOf(": ping\n\nda", 'ta: {"n":1}\n\n') : streamOf("data: 2\n\n"),
        { status: 200 },
      );
    });
    const messages: string[] = [];
    const opens: boolean[] = [];
    const sleeps: number[] = [];
    let stop = () => {};
    const sleep = async (ms: number) => {
      sleeps.push(ms);
      if (sleeps.length === 2) stop();
    };
    stop = connectSse({
      url: "http://api/events?scope=list",
      getToken: () => "tok",
      onMessage: (d) => messages.push(d),
      onOpen: (r) => opens.push(r),
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep,
    });
    await vi.waitFor(() => expect(sleeps.length).toBe(2));
    expect(messages).toEqual(['{"n":1}', "2"]);
    expect(opens).toEqual([false, true]);
    expect(calls[0]?.headers.Authorization).toBe("Bearer tok");
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it("backs off from 1 s up to 30 s while the server is down", async () => {
    const sleeps: number[] = [];
    let stop = () => {};
    stop = connectSse({
      url: "http://api/events",
      getToken: () => null,
      onMessage: () => {},
      fetchImpl: (async () => {
        throw new TypeError("offline");
      }) as unknown as typeof fetch,
      sleep: async (ms) => {
        sleeps.push(ms);
        if (sleeps.length === 8) stop();
      },
    });
    await vi.waitFor(() => expect(sleeps.length).toBe(8));
    expect(sleeps).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
  });

  it("stops for good when aborted, even mid-stream", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => (release = r));
    const fetchImpl = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const body = new ReadableStream<Uint8Array>({
        async start(controller) {
          controller.enqueue(new TextEncoder().encode("data: 1\n\n"));
          await gate;
          init?.signal?.throwIfAborted();
          controller.close();
        },
      });
      return new Response(body, { status: 200 });
    });
    const messages: string[] = [];
    const stop = connectSse({
      url: "http://api/events",
      getToken: () => "t",
      onMessage: (d) => messages.push(d),
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: async () => {},
    });
    await vi.waitFor(() => expect(messages).toEqual(["1"]));
    stop();
    release();
    await tick();
    await tick();
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("does not retry a 404, and renews the session after a 401", async () => {
    const onFatal = vi.fn();
    const missing = vi.fn(async () => new Response("no", { status: 404 }));
    connectSse({
      url: "http://api/events?case_id=x",
      getToken: () => "t",
      onMessage: () => {},
      onFatal,
      fetchImpl: missing as unknown as typeof fetch,
      sleep: async () => {},
    });
    await vi.waitFor(() => expect(onFatal).toHaveBeenCalledWith(404));
    expect(missing).toHaveBeenCalledTimes(1);

    const onUnauthorized = vi.fn();
    let stop = () => {};
    let n = 0;
    stop = connectSse({
      url: "http://api/events",
      getToken: () => "t",
      onMessage: () => {},
      onUnauthorized,
      fetchImpl: (async () => new Response("", { status: 401 })) as unknown as typeof fetch,
      sleep: async () => {
        if (++n === 2) stop();
      },
    });
    await vi.waitFor(() => expect(n).toBe(2));
    expect(onUnauthorized).toHaveBeenCalledTimes(2);
  });
});
