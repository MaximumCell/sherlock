import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { DataSourceProvider } from "@/components/providers/data-provider";
import { createFixtureDataSource } from "@/lib/data/fixtures";
import type { DataSource } from "@/lib/data/types";
import { keys } from "./cache";
import { useCaseRealtime } from "./hooks";

describe("useCaseRealtime", () => {
  it("refetches the case's queries when the stream resyncs after a reconnect", () => {
    const base = createFixtureDataSource({ latencyMs: 0, tickMs: 0 });
    let resync: (() => void) | undefined;
    const ds: DataSource = {
      ...base,
      subscribeCase: (_id, _onEvent, onResync) => {
        resync = onResync;
        return () => undefined;
      },
    };
    const client = new QueryClient();
    const spy = vi.spyOn(client, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <DataSourceProvider ds={ds}>{children}</DataSourceProvider>
      </QueryClientProvider>
    );
    renderHook(() => useCaseRealtime("c1"), { wrapper });
    expect(resync).toBeTypeOf("function");
    expect(spy).not.toHaveBeenCalled();
    resync?.();
    const invalidated = spy.mock.calls.map((c) => c[0]?.queryKey);
    for (const key of [
      keys.case(ds.mode, "c1"),
      keys.findings(ds.mode, "c1"),
      keys.correlations(ds.mode, "c1"),
      keys.jobs(ds.mode, "c1"),
      keys.entities(ds.mode, "c1"),
    ]) {
      expect(invalidated).toContainEqual(key);
    }
  });
});
