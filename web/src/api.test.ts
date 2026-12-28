import { describe, expect, it, vi, afterEach } from "vitest"
import { parseEvent, readEvents, validRepo, url, all, get } from "./api"

describe("public repositories", () => {
  it("accepts only a repository identifier", () => {
    for (const value of ["https://github.com/a/b", "https://github.com/a-b/hi.git/"])
      expect(validRepo(value)).toBe(true)
    for (const value of [
      "https://github.com/a/b/tree/main",
      "http://github.com/x/y",
      "https://github.com:443/x/y",
      "https://token@github.com/x/y",
      "https://github.com/a/b#foo",
      "https://github.com/a/..",
      "https://github.com/a/.git",
    ])
      expect(validRepo(value)).toBe(false)
  })
  it("encodes source coordinates without adding query arguments", () => {
    expect(url("/source", { path: "a&limit=2#1", start_line: 1, cursor: null })).toBe(
      "/api/v1/source?path=a%26limit%3D2%231&start_line=1",
    )
  })
})

afterEach(() => vi.unstubAllGlobals())
describe("access changes", () => {
  it.each([
    ["/snapshots/s/source", 409, "INDEX_INTEGRITY_ERROR", null, true],
    ["/snapshots/s", 404, "NOT_FOUND", null, true],
    ["/runs/r/export", 404, "NOT_FOUND", null, true],
    ["/conversations/c/runs", 503, "GITHUB_UNAVAILABLE", { access: "unverified" }, true],
    ["/snapshots/s/history", 503, "GITHUB_UNAVAILABLE", null, false],
    ["/snapshots/s/source", 422, "INVALID_LINE_RANGE", null, false],
    ["/test-runs", 403, "PROFILE_NOT_ALLOWED", null, false],
    ["/examples", 503, "GITHUB_UNAVAILABLE", { access: "unverified" }, false],
  ] as const)(
    "processes %s / %i without exposing cached data",
    async (path, status, code, details, clear) => {
      const dispatchEvent = vi.fn()
      vi.stubGlobal("window", { dispatchEvent })
      vi.stubGlobal("fetch", () =>
        Promise.resolve(
          Response.json(
            {
              error: { code, details, message: "Failed", retryable: false, request_id: "r" },
            },
            { status },
          ),
        ),
      )
      await expect(get(path)).rejects.toMatchObject({ status, detail: { code } })
      expect(dispatchEvent).toHaveBeenCalledTimes(clear ? 1 : 0)
      if (clear)
        expect(dispatchEvent.mock.calls[0]?.[0]).toMatchObject({
          type: "repomind:restricted",
          detail: { code },
        })
    },
  )
})

describe("event playback", () => {
  it("ignores heartbeats and duplicates and detects holes", () => {
    expect(parseEvent(": keep-alive", 1)).toBeNull()
    expect(parseEvent("id: 4\nevent: state\ndata: {}", 4)).toBeNull()
    expect(() => parseEvent("id: 6\nevent: state\ndata: {}", 4)).toThrow()
  })
  it("reconnects after the cursor and decodes UTF-8 across separate reads", async () => {
    const source =
      'id: 1\nevent: state\ndata: {}\n\nid: 2\r\nevent: progress\r\ndata: {"text":"Код"}\r\n\r\nid: 3\nevent: result\ndata: {}\n\n'
    const bytes = new TextEncoder().encode(source)
    const stream = new ReadableStream({
      start(c) {
        for (const b of bytes) c.enqueue(Uint8Array.of(b))
        c.close()
      },
    })
    const fetch = vi
      .fn()
      .mockResolvedValue(new Response(stream, { headers: { "Content-Type": "text/event-stream" } }))
    vi.stubGlobal("fetch", fetch)
    const emit = vi.fn()
    await readEvents("/jobs/123", 1, new AbortController().signal, emit)
    expect(fetch.mock.calls[0]?.[1].headers["Last-Event-ID"]).toBe("1")
    expect(emit.mock.calls.map((x) => x[0])).toEqual([
      { id: 2, type: "progress", data: { text: "Код" } },
      { id: 3, type: "result", data: {} },
    ])
  })
  it("follows all pages and preserves the original filter", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ items: [1], next_cursor: "next" }))
      .mockResolvedValueOnce(Response.json({ items: [2], next_cursor: null }))
    vi.stubGlobal("fetch", fetch)
    expect(await all("/files", { prefix: "src" })).toEqual([1, 2])
    expect(fetch.mock.calls[1]?.[0]).toBe("/api/v1/files?prefix=src&limit=100&cursor=next")
  })
})
