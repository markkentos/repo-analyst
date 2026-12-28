import { useEffect, useState } from "react"
import type { S } from "./types"

export type Place = {
  snapshot?: string
  conversation?: string
  example?: boolean
  importJob?: string
  draft?: S["ImportBody"]
}

const mark = "repomind-until"
export function sessionEnd() {
  try {
    return Number(window.sessionStorage.getItem(mark)) || 0
  } catch {
    return 0
  }
}
export function remember(until: number) {
  try {
    if (until) window.sessionStorage.setItem(mark, String(until))
    else window.sessionStorage.removeItem(mark)
  } catch {
    /* The server still enforces the expiration without client storage. */
  }
}

function read(): Place {
  const state = window.history.state?.repomind
  if (!state || state.until !== sessionEnd()) return {}
  for (const key of [state.snapshot, state.conversation, state.importJob]) {
    if (key !== undefined && (typeof key !== "string" || !/^[a-zA-Z0-9_-]{1,128}$/.test(key)))
      return {}
  }
  return state as Place
}

export function usePlace() {
  const [place, setPlace] = useState(read)
  useEffect(() => {
    function back() {
      setPlace(read())
    }
    window.addEventListener("popstate", back)
    return () => window.removeEventListener("popstate", back)
  }, [])
  function go(next: Place = {}, replace = false) {
    // Only opaque object IDs are saved in history. Drafts never enter page URLs or browser storage.
    const { snapshot, conversation, example, importJob } = next
    const state = { repomind: { snapshot, conversation, example, importJob, until: sessionEnd() } }
    if (replace) window.history.replaceState(state, "")
    else window.history.pushState(state, "")
    setPlace(next)
    window.scrollTo(0, 0)
  }
  return { place, go }
}
export type Go = ReturnType<typeof usePlace>["go"]
