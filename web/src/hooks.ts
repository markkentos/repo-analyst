import { useEffect, useRef, useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ApiError, all, get, mutate, readEvents } from "./api"
import { running, stageNames } from "./types"
import type { Run, Job, Session } from "./types"

type Params = Parameters<typeof get>[1]

export function useRead<T>(path: string | undefined, params?: Params) {
  return useQuery({
    queryKey: ["get", path, params],
    queryFn: ({ signal }) => get<T>(path || "", params, signal),
    enabled: !!path,
  })
}

export function useList<T>(path: string | undefined, params?: Params) {
  return useQuery({
    queryKey: ["list", path, params],
    queryFn: ({ signal }) => all<T>(path || "", params, signal),
    enabled: !!path,
  })
}

// Keep one key across an ambiguous failure. A different payload starts a different operation.
export function useSubmit<T>(session: Session, path: string) {
  const attempt = useRef<{ fingerprint: string; key: string } | null>(null)
  const client = useQueryClient()
  const pending = useRef(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)

  async function send(body: unknown) {
    if (pending.current) return
    pending.current = true
    const fingerprint = JSON.stringify(body)
    if (attempt.current?.fingerprint !== fingerprint)
      attempt.current = { fingerprint, key: crypto.randomUUID() }
    setError(null)
    setBusy(true)
    try {
      const data = await mutate<T>(session, path, "POST", body, attempt.current.key)
      attempt.current = null
      void client.invalidateQueries({ queryKey: ["get", "/session"] })
      return data
    } catch (error) {
      if (error instanceof ApiError && error.status < 500) attempt.current = null
      setError(error)
    } finally {
      pending.current = false
      setBusy(false)
    }
  }
  return { send, busy, error, reset: () => setError(null) }
}

export function useDebounce(value: string, ms = 280) {
  const [delayed, setDelayed] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setDelayed(value), ms)
    return () => clearTimeout(timer)
  }, [value, ms])
  return delayed
}

type LiveState = {
  path: string
  stage?: string
  counters: Record<string, unknown>
  interrupted?: boolean
  object?: Run | Job
  error?: unknown
}
export function useProgress(path: string | undefined) {
  const [version, setVersion] = useState(0)
  const [current, set] = useState<LiveState>()
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: ReturnType<typeof setTimeout>
    let cursor = 0
    let polling = false
    let failures = 0
    let state: LiveState = { path, counters: {} }
    function update(patch: Partial<LiveState>) {
      if (signal.aborted) return
      state = { ...state, ...patch }
      set(state)
    }
    function retryAfter(ms: number) {
      if (!signal.aborted) timer = setTimeout(refresh, ms)
    }
    async function refresh() {
      if (!path || signal.aborted) return
      try {
        const object = await get<Run | Job>(path, undefined, signal)
        if (signal.aborted) return
        update({
          object,
          stage: object.stage,
          counters: "counters" in object ? object.counters : state.counters,
          interrupted: false,
          error: undefined,
        })
        if (!running(object.status)) return
        if (polling) {
          retryAfter(1500)
          return
        }
        await readEvents(path, cursor, signal, (item) => {
          cursor = item.id
          failures = 0
          const stage = String(
            (item.type === "tool_started" ? item.data.name : undefined) ||
              item.data.stage ||
              state.stage,
          )
          update({ stage, counters: { ...state.counters, ...item.data }, interrupted: false })
        })
        if (signal.aborted) return
        const next = await get<Run | Job>(path, undefined, signal)
        update({
          object: next,
          stage: next.stage,
          counters: "counters" in next ? next.counters : state.counters,
        })
        if (running(next.status)) {
          update({ interrupted: true })
          retryAfter(800)
        }
      } catch (error) {
        if (signal.aborted) return
        if (error instanceof ApiError && error.status === 410) {
          polling = true
          retryAfter(0)
          return
        }
        const temporary = !(error instanceof ApiError) || error.detail.retryable
        update({ error, interrupted: temporary })
        if (temporary) {
          failures++
          if (failures >= 3) polling = true
          retryAfter(
            error instanceof ApiError && error.detail.retry_after
              ? error.detail.retry_after * 1000
              : Math.min(8000, 600 * 2 ** failures),
          )
        }
      }
    }
    void refresh()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [path, version])
  const state = current?.path === path ? current : undefined
  return {
    ...state,
    label: stageNames[state?.stage || ""] || "Выполняем операцию",
    retry: () => setVersion((v) => v + 1),
  }
}
