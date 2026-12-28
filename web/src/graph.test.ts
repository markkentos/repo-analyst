import { describe, expect, it } from "vitest"
import { arrange, caption, filterGraph, fromAnswer, graphJson } from "./graph"
import type { DiagramData } from "./graph"
import type { Answer, S } from "./types"

const ref = {
  snapshot_id: "s1",
  sha: "a".repeat(40),
  path: "a.py",
  start_line: 10,
  end_line: 11,
  url: "https://github.com/x/y/blob/sample/a.py",
}
const nodes = ["x", "y", "z"].map((id) => ({
  id,
  label: id,
  kind: "method",
  role: "implementation",
  definition: ref,
}))
const edge = {
  id: "e1",
  source: "x",
  target: "y",
  site: ref,
  expression: "y()",
  type: "calls",
  method: "same_class",
  resolution: "resolved" as const,
  guards: [],
}
const input: DiagramData = {
  nodes,
  edges: [
    edge,
    {
      ...edge,
      id: "e2",
      resolution: "candidate",
      type: "references",
      count: 2,
      members: [ref, ref],
    },
    { ...edge, id: "e3", target: "x" },
    { ...edge, id: "e4", source: "y", target: "x" },
  ],
  unresolved: [],
  truncated: false,
  sha: ref.sha,
}

describe("diagram integrity", () => {
  it("keeps the polarity of negative branches and distant guard links", () => {
    const guards = [{ kind: "else", text: "ready", line: 1 }]
    const link = { ...edge, evidence_ids: ["x", "guard", "other"], guards }
    expect(caption(link)).toBe("if not (ready)")
    const data = fromAnswer({
      claims: [],
      follow_up: null,
      generation: "extractive",
      limitations: [],
      status: "answered",
      graph: {
        snapshot_id: "s1",
        sha: ref.sha,
        truncated: false,
        nodes: nodes.map((n) => ({ ...n, evidence_ids: ["x"] })),
        edges: [link],
        unresolved: [],
      },
      evidence: [
        { ...ref, id: "x", side: "target" },
        { ...ref, id: "guard", side: "target", start_line: 1, end_line: 1 },
        { ...ref, id: "other", side: "base", snapshot_id: "s2" },
      ],
    })
    if (!data) throw new Error("Missing diagram")
    const exported = graphJson(data, "x/y")
    expect(exported.edges[0]?.guardSites?.map((s) => s.start_line)).toEqual([1])
    expect(JSON.stringify(exported)).not.toContain("snapshot_id")
  })

  it("lays out parallel, cyclic and self links without dropping labels", () => {
    const result = arrange(input)
    expect(result.nodes).toHaveLength(3)
    expect(result.edges).toHaveLength(4)
    for (const e of result.edges) {
      expect(Number.isFinite(e.x + e.y)).toBe(true)
      expect(e.points.length).toBeGreaterThan(1)
      expect(e.points.every((p) => Number.isFinite(p.x + p.y))).toBe(true)
    }
    const second = result.edges[1]
    expect(second && caption(second)).toContain("Возможно")
  })
  it("filters isolated nodes, preserves a center and exports only revision-specific fields", () => {
    const filtered = filterGraph({ ...input, center: "z" }, "references")
    expect(filtered.nodes).toHaveLength(3)
    const result = graphJson(filtered, "x/y")
    expect(result.edges[0]?.members).toHaveLength(2)
    expect(result.edges).toHaveLength(1)
    expect(result.sha).toBe(ref.sha)
    expect(JSON.stringify(result)).not.toContain("snapshot_id")
  })
  it("does not render a cross-snapshot edge or unknown evidence", () => {
    const graph: S["Diagram"] = {
      snapshot_id: "s1",
      sha: ref.sha,
      truncated: false,
      nodes: nodes.map((n) => ({ ...n, evidence_ids: [n.id] })),
      edges: [{ ...edge, evidence_ids: ["x"] }],
      unresolved: [],
    }
    const answer: Answer = {
      claims: [],
      follow_up: null,
      generation: "extractive",
      limitations: [],
      status: "answered",
      graph,
      evidence: [
        { ...ref, id: "x", side: "target" },
        { ...ref, id: "y", snapshot_id: "s2", side: "base" },
      ],
    }
    const data = fromAnswer(answer)
    expect(data?.nodes).toHaveLength(1)
    expect(data?.edges).toHaveLength(0)
    expect(data?.truncated).toBe(true)
  })
})
