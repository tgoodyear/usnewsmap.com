import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import type { Prepared } from "./skewInput";
import type { SkewModel } from "./skewModel";

const build = vi.hoisted(() => ({ buildSkew: vi.fn() }));
vi.mock("./skewModel", () => build);

import { useSkewModel } from "./useSkew";

const prepared = (name: string) => ({ version: "v", search: name, input: { name } }) as unknown as Prepared;
const model = (name: string) => ({ name }) as unknown as SkewModel;

/** Runs the fit that the hook scheduled on the main thread. */
const flush = () => act(() => vi.runAllTimersAsync());

describe("useSkewModel", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    build.buildSkew.mockReset();
    build.buildSkew.mockImplementation((input: { name: string }) => model(input.name));
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  describe("without a worker (tests, old browsers)", () => {
    it("is idle with nothing to fit", () => {
      const { result } = renderHook(() => useSkewModel(null));
      expect(result.current.state).toEqual({ status: "idle" });
      expect(result.current.last).toBeNull();
      expect(build.buildSkew).not.toHaveBeenCalled();
    });

    it("computes, then is ready with the fit for exactly the inputs given", async () => {
      const a = prepared("a");
      const { result } = renderHook(() => useSkewModel(a));
      expect(result.current.state).toEqual({ status: "computing" });
      await flush();
      expect(result.current.state).toEqual({ status: "ready", model: model("a"), prepared: a });
      expect(result.current.last).toBe(result.current.state);
    });

    it("keeps the last fit while the next one runs, and drops back to idle without inputs", async () => {
      const a = prepared("a");
      const { result, rerender } = renderHook(({ p }) => useSkewModel(p), {
        initialProps: { p: a as Prepared | null },
      });
      await flush();
      const first = result.current.last;
      rerender({ p: prepared("b") });
      expect(result.current.state).toEqual({ status: "computing" });
      expect(result.current.last).toBe(first);
      await flush();
      expect(result.current.last!.model).toEqual(model("b"));
      rerender({ p: null });
      expect(result.current.state).toEqual({ status: "idle" });
      expect(result.current.last!.model).toEqual(model("b"));
    });

    it("lets only the latest inputs decide when they change before the fit runs", async () => {
      const { result, rerender } = renderHook(({ p }) => useSkewModel(p), { initialProps: { p: prepared("a") } });
      rerender({ p: prepared("b") });
      await flush();
      expect(build.buildSkew).toHaveBeenCalledTimes(1);
      expect(build.buildSkew.mock.calls[0]![0]).toEqual({ name: "b" });
      expect(result.current.state).toMatchObject({ status: "ready", model: model("b") });
    });

    it("reports an error when the fit throws, and recovers on the next inputs", async () => {
      build.buildSkew.mockImplementationOnce(() => {
        throw new Error("bad input");
      });
      const { result, rerender } = renderHook(({ p }) => useSkewModel(p), { initialProps: { p: prepared("a") } });
      await flush();
      expect(result.current.state).toEqual({ status: "error" });
      expect(result.current.last).toBeNull();
      rerender({ p: prepared("b") });
      await flush();
      expect(result.current.state.status).toBe("ready");
    });
  });

  describe("with a worker", () => {
    class FakeWorker {
      static all: FakeWorker[] = [];
      static throwOnCreate = false;
      listeners = new Map<string, Set<(e: never) => void>>();
      posted: { id: number; input: unknown }[] = [];
      terminated = false;
      constructor() {
        if (FakeWorker.throwOnCreate) throw new Error("no worker here");
        FakeWorker.all.push(this);
      }
      addEventListener(type: string, fn: (e: never) => void) {
        this.listeners.set(type, (this.listeners.get(type) ?? new Set()).add(fn));
      }
      removeEventListener(type: string, fn: (e: never) => void) {
        this.listeners.get(type)?.delete(fn);
      }
      postMessage(m: { id: number; input: unknown }) {
        this.posted.push(m);
      }
      terminate() {
        this.terminated = true;
      }
      emit(type: string, e: unknown) {
        for (const fn of [...(this.listeners.get(type) ?? [])]) fn(e as never);
      }
      reply(data: unknown) {
        this.emit("message", { data });
      }
    }

    beforeEach(() => {
      FakeWorker.all = [];
      FakeWorker.throwOnCreate = false;
      vi.stubGlobal("Worker", FakeWorker);
    });

    it("sends the inputs to the worker and takes its fit for the matching request", async () => {
      const a = prepared("a");
      const { result } = renderHook(() => useSkewModel(a));
      const w = FakeWorker.all[0]!;
      expect(w.posted).toHaveLength(1);
      expect(w.posted[0]!.input).toEqual({ name: "a" });
      expect(result.current.state).toEqual({ status: "computing" });
      act(() => w.reply({ id: w.posted[0]!.id + 100, model: model("stale") }));
      expect(result.current.state).toEqual({ status: "computing" });
      act(() => w.reply({ id: w.posted[0]!.id, model: model("a") }));
      expect(result.current.state).toEqual({ status: "ready", model: model("a"), prepared: a });
      expect(build.buildSkew).not.toHaveBeenCalled();
    });

    it("reports an error when the worker answers without a model", () => {
      const a = prepared("a");
      const { result } = renderHook(() => useSkewModel(a));
      const w = FakeWorker.all[0]!;
      act(() => w.reply({ id: w.posted[0]!.id, error: "boom" }));
      expect(result.current.state).toEqual({ status: "error" });
    });

    it("reuses one worker for later fits and ends it when the component goes", () => {
      const { rerender, unmount } = renderHook(({ p }) => useSkewModel(p), { initialProps: { p: prepared("a") } });
      rerender({ p: prepared("b") });
      expect(FakeWorker.all).toHaveLength(1);
      const w = FakeWorker.all[0]!;
      expect(w.posted.map((m) => (m.input as { name: string }).name)).toEqual(["a", "b"]);
      expect(w.posted[1]!.id).toBeGreaterThan(w.posted[0]!.id);
      unmount();
      expect(w.terminated).toBe(true);
    });

    it("drops a worker that fails to load and fits on the main thread, now and later", async () => {
      const { result, rerender } = renderHook(({ p }) => useSkewModel(p), { initialProps: { p: prepared("a") } });
      const w = FakeWorker.all[0]!;
      const event = { preventDefault: vi.fn() };
      act(() => w.emit("error", event));
      expect(event.preventDefault).toHaveBeenCalled();
      expect(w.terminated).toBe(true);
      await flush();
      expect(result.current.state).toMatchObject({ status: "ready", model: model("a") });

      rerender({ p: prepared("b") });
      // A new worker is tried for the next fit.
      expect(FakeWorker.all).toHaveLength(2);
    });

    it("fits on the main thread when a worker cannot be created", async () => {
      FakeWorker.throwOnCreate = true;
      const a = prepared("a");
      const { result } = renderHook(() => useSkewModel(a));
      await flush();
      expect(result.current.state).toMatchObject({ status: "ready", model: model("a") });
    });
  });
});
