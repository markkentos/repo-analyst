import type { Page, S, Session } from "./types"

const prefix = "/api/v1"
type Params = Record<string, string | number | undefined | null>

export function url(path: string, params?: Params) {
  const values = new URLSearchParams()
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null) values.set(k, String(v))
  }
  return prefix + path + (values.size ? "?" + values.toString() : "")
}

export class ApiError extends Error {
  constructor(
    public readonly detail: S["ProblemDetail"],
    public readonly status = 0,
  ) {
    super(detail.message)
  }
}

export function asProblem(error: unknown): S["ProblemDetail"] {
  if (error instanceof ApiError) return error.detail
  return {
    code: "DISCONNECTED",
    message: "Связь с сервером прервана. Проверьте подключение и повторите попытку.",
    retryable: true,
    request_id: "",
  }
}

async function verified(path: string, init?: RequestInit) {
  const response = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
    ...init,
  })
  if (response.ok) return response
  const body: S["ErrorEnvelope"] | null = await response.json().catch(() => null)
  if (response.status === 401) window.dispatchEvent(new Event("repomind:expired"))
  const reason = body?.error
  const protectedObject =
    /^\/api\/v1\/(?:snapshots\/|conversations\/|jobs\/|(?:runs|test-runs)(?:\/|$))/.test(path)
  if (
    reason &&
    (reason.code === "INDEX_INTEGRITY_ERROR" ||
      (protectedObject && reason.details?.access === "unverified") ||
      (protectedObject &&
        ["NOT_FOUND", "REPOSITORY_UNAVAILABLE", "SNAPSHOT_REVOKED"].includes(reason.code)))
  ) {
    const detail =
      reason.code === "NOT_FOUND"
        ? { ...reason, message: "Материалы больше недоступны этой сессии." }
        : reason
    window.dispatchEvent(new CustomEvent("repomind:restricted", { detail }))
  }
  throw new ApiError(
    body?.error || {
      code: "HTTP_ERROR",
      message: "Сервис временно недоступен. Повторите попытку позже.",
      request_id: response.headers.get("X-Request-ID") || "",
      retryable: response.status >= 500,
    },
    response.status,
  )
}

export async function get<T>(path: string, params?: Params, signal?: AbortSignal): Promise<T> {
  const response = await verified(url(path, params), { signal })
  return response.json()
}

export async function all<T>(path: string, params?: Params, signal?: AbortSignal) {
  const items: T[] = []
  let cursor: string | null = null
  do {
    const page: Page<T> = await get<Page<T>>(path, { ...params, limit: 100, cursor }, signal)
    items.push(...page.items)
    cursor = page.next_cursor
  } while (cursor)
  return items
}

export async function mutate<T>(
  session: Session,
  path: string,
  method: "POST" | "PUT" | "DELETE",
  body?: unknown,
  key?: string,
): Promise<T> {
  const response = await verified(url(path), {
    method,
    headers: {
      "X-CSRF-Token": session.csrf_token,
      ...(key ? { "Idempotency-Key": key } : {}),
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(60000),
  })
  return response.json()
}

export function download(blob: Blob, filename: string) {
  const anchor = document.createElement("a")
  anchor.href = URL.createObjectURL(blob)
  anchor.download = filename
  anchor.click()
  window.setTimeout(() => URL.revokeObjectURL(anchor.href), 1500)
}

export async function exportAnswer(runId: string, format: "md" | "json") {
  const response = await verified(url(`/runs/${runId}/export`, { format }))
  download(await response.blob(), `repomind-${runId.slice(0, 8)}.${format}`)
}

export type JournalItem = { id: number; type: string; data: Record<string, unknown> }

export function parseEvent(frame: string, after: number): JournalItem | null {
  const lines = frame.split(/\r?\n/)
  const field = (key: string) =>
    lines
      .filter((line) => line.startsWith(key + ":"))
      .map((line) => line.slice(key.length + 1).trimStart())
      .join("\n")
  const id = Number(field("id"))
  if (!Number.isSafeInteger(id) || id <= after || !field("data")) return null
  if (id !== after + 1) throw new Error("Missing journal entry")
  return { id, type: field("event"), data: JSON.parse(field("data")) }
}

// Each connection replays the server journal. Only commit the cursor after decoding a whole event.
export async function readEvents(
  path: string,
  after: number,
  signal: AbortSignal,
  emit: (item: JournalItem) => void,
) {
  const response = await verified(url(path + "/events"), {
    signal,
    headers: { Accept: "text/event-stream", ...(after ? { "Last-Event-ID": String(after) } : {}) },
  })
  if (!response.body || !response.headers.get("content-type")?.startsWith("text/event-stream"))
    throw new Error("Expected event stream")
  const stream = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ""
  try {
    while (!signal.aborted) {
      const { value, done } = await stream.read()
      if (done) break
      buffer += value
      const frames = buffer.split(/\r?\n\r?\n/)
      buffer = frames.pop() || ""
      for (const frame of frames) {
        const item = parseEvent(frame, after)
        if (item) {
          emit(item)
          after = item.id
          if (["failed", "cancelled", "result"].includes(item.type)) return
        }
      }
    }
  } finally {
    await stream.cancel().catch(() => undefined)
  }
}

export function snapshotPath(id: string, suffix = "") {
  return `/snapshots/${encodeURIComponent(id)}${suffix}`
}

export function validRepo(value: string) {
  const match =
    /^https:\/\/github\.com\/[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\/([a-z0-9._-]{1,104})\/?$/i.exec(
      value.trim(),
    )
  const name = match?.[1]?.replace(/\.git$/, "")
  return !!name && name !== "." && name !== ".." && name.length <= 100
}
