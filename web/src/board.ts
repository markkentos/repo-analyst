import { createContext, useContext } from "react"
import type { Go } from "./navigation"
import type { Detail, Example, Snapshot, Definition, Run, S, SourceLink, Mode, Tab } from "./types"

export type Question = {
  mode: Mode
  question: string
  selected?: Pick<Definition, "id" | "label">
  base?: string
}
export type GraphFocus = { node?: string; label?: string; run?: string; modules?: boolean }

export type Board = {
  snapshot: Detail
  example?: Example
  versions: Snapshot[]
  overview?: S["Overview"]
  runs: Run[]
  tab: Tab
  go: Go
  open: (ref: SourceLink) => void
  browse: () => void
  ask: (prompt?: Question) => void
  graph: (focus: GraphFocus) => void
  compare: (run?: string) => void
  tests: (reportId?: string) => void
  canTest: boolean
}
export const Project = createContext<Board | null>(null)
export function useProject() {
  const data = useContext(Project)
  if (!data) throw new Error("Missing snapshot")
  return data
}
