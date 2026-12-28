import dagre from "@dagrejs/dagre"
import { download } from "./api"
import { kinds, relations, short } from "./types"
import type { Answer, S, SourceLink } from "./types"

type Point = { x: number; y: number }
type Vertex = { id: string; kind: string; label: string; role: string; definition: SourceLink }
type Connection = {
  id: string
  source: string
  target: string
  site: SourceLink
  type: string
  resolution: "candidate" | "resolved"
  method: string
  expression: string
  guards: S["Guard"][]
  guardSites?: SourceLink[]
  members?: SourceLink[] | null
  count?: number | null
}
type Dynamic = {
  source: string
  expression: string
  type: string
  reason: string
  site: SourceLink
}
export type DiagramData = {
  sha: string
  nodes: Vertex[]
  edges: Connection[]
  unresolved: Dynamic[]
  truncated: boolean
  center?: string | null
}
export type NodeBox = Vertex & Point & { width: number; height: number; central: boolean }
export type EdgeLine = Connection & Point & { points: Point[]; caption: string; width: number }
export type Geometry = { nodes: NodeBox[]; edges: EdgeLine[]; width: number; height: number }

export function asDiagram(input: S["Graph"]): DiagramData {
  return { ...input, nodes: input.nodes.map((n) => ({ ...n, definition: n })) }
}

export function fromAnswer(answer?: Answer | null): DiagramData | undefined {
  const graph = answer?.graph
  if (!graph || !answer) return
  const refs = new Map(answer.evidence.map((e) => [e.id, e]))
  const lookup = (item: { evidence_ids: string[] }) => {
    const ref = refs.get(item.evidence_ids[0] || "")
    if (ref?.snapshot_id === graph.snapshot_id && ref.sha === graph.sha) return ref
  }
  const nodes = graph.nodes.flatMap((item) => {
    const definition = lookup(item)
    return definition ? [{ ...item, definition }] : []
  })
  const ids = new Set(nodes.map((n) => n.id))
  const edges = graph.edges.flatMap((item) => {
    const site = lookup(item)
    if (!site || !ids.has(item.source) || !ids.has(item.target)) return []
    const guardSites = item.evidence_ids.slice(1).flatMap((key) => {
      const location = lookup({ evidence_ids: [key] })
      return location?.path === site.path ? [location] : []
    })
    return [{ ...item, site, guardSites }]
  })
  const unresolved = graph.unresolved.flatMap((item) => {
    const site = lookup(item)
    return site && ids.has(item.source) ? [{ ...item, site }] : []
  })
  return {
    nodes,
    edges,
    unresolved,
    sha: graph.sha,
    truncated:
      graph.truncated || nodes.length !== graph.nodes.length || edges.length !== graph.edges.length,
  }
}
export function filterGraph(data: DiagramData, type: string): DiagramData {
  if (!type) return data
  const edges = data.edges.filter((e) => e.type === type)
  const unresolved = data.unresolved.filter((e) => e.type === type)
  const ids = new Set([
    data.center,
    ...edges.flatMap((e) => [e.source, e.target]),
    ...unresolved.map((e) => e.source),
  ])
  return { ...data, nodes: data.nodes.filter((n) => ids.has(n.id)), edges, unresolved }
}

export function guardLabel(guard: S["Guard"]) {
  if (guard.kind === "else") return `if not (${guard.text})`
  if (guard.kind === "for") return `for … in ${guard.text}`
  return `${guard.kind} ${guard.text}`.trim()
}

export function caption(e: Connection) {
  const suffix = (e.count || 0) > 1 ? ` ×${e.count}` : ""
  const guard = e.guards.at(-1)
  const title =
    e.type === "calls" && guard && !suffix
      ? guardLabel(guard).length <= 24
        ? guardLabel(guard)
        : `Условие · L${guard.line}`
      : relations[e.type] || e.type
  return (e.resolution === "candidate" ? "Возможно · " : "") + title + suffix
}

export function arrange(data: DiagramData): Geometry {
  if (!data.nodes.length) return { width: 0, height: 0, nodes: [], edges: [] }
  const g = new dagre.graphlib.Graph({ multigraph: true })
  g.setGraph({
    rankdir: "TB",
    ranksep: 42,
    nodesep: 24,
    edgesep: 32,
    marginx: 18,
    marginy: 18,
    ranker: "tight-tree",
  })
  for (const n of data.nodes) g.setNode(n.id, { width: 250, height: 72 })
  for (const e of data.edges)
    g.setEdge(
      e.source,
      e.target,
      { width: caption(e).length * 7.7 + 22, height: 26, labelpos: "c" },
      e.id,
    )
  dagre.layout(g)
  const nodes = data.nodes.map((n) => {
    const box = g.node(n.id) as Point & { width: number; height: number }
    return {
      ...n,
      x: box.x - box.width / 2,
      y: box.y - box.height / 2,
      width: box.width,
      height: box.height,
      central: n.id === data.center,
    }
  })
  const edges = data.edges.map((e) => {
    const line = g.edge(e.source, e.target, e.id) as Point & { points: Point[]; width: number }
    return {
      ...e,
      x: line.x,
      y: line.y,
      points: line.points,
      width: line.width,
      caption: caption(e),
    }
  })
  const size = g.graph() as { width: number; height: number }
  return { nodes, edges, width: size.width, height: size.height }
}

export function graphJson(data: DiagramData, repo: string) {
  const clean = (ref: SourceLink) => ({
    sha: ref.sha,
    path: ref.path,
    start_line: ref.start_line,
    end_line: ref.end_line,
    url: ref.url,
  })
  return {
    format: "repomind.graph.v1",
    repo,
    sha: data.sha,
    truncated: data.truncated,
    nodes: data.nodes.map(({ id, kind, label, role, definition }) => ({
      id,
      kind,
      label,
      role,
      definition: clean(definition),
    })),
    edges: data.edges.map(
      ({
        id,
        source,
        target,
        site,
        type,
        resolution,
        method,
        expression,
        guards,
        guardSites,
        members,
        count,
      }) => ({
        id,
        source,
        target,
        site: clean(site),
        type,
        resolution,
        method,
        expression,
        guards,
        guardSites: guardSites?.map(clean),
        members: members?.map(clean),
        count,
      }),
    ),
    unresolved: data.unresolved.map(({ source, expression, type, reason, site }) => ({
      source,
      expression,
      type,
      reason,
      site: clean(site),
    })),
  }
}

export function graphPng(geometry: Geometry, repo: string, data: DiagramData) {
  const canvas = document.createElement("canvas")
  const width = Math.max(700, Math.ceil(geometry.width) + 60)
  const height = Math.ceil(geometry.height) + 126
  const scale = Math.min(2, 8192 / width, 8192 / height, Math.sqrt(16_000_000 / (width * height)))
  canvas.width = Math.ceil(width * scale)
  canvas.height = Math.ceil(height * scale)
  const ctx = canvas.getContext("2d")
  if (!ctx) throw new Error("Missing Canvas2D")
  ctx.scale(scale, scale)
  ctx.fillStyle = "#f6f8f6"
  ctx.fillRect(0, 0, width, height)
  ctx.fillStyle = "#0a5344"
  ctx.font = '650 20px "Onest Variable", sans-serif'
  ctx.fillText("RepoMind · " + repo, 24, 31, width - 48)
  ctx.font = '13px "JetBrains Mono Variable",monospace'
  ctx.fillText(data.sha, 24, 56)
  ctx.font = '13px "Onest Variable",sans-serif'
  ctx.fillText(
    `Узлов ${data.nodes.length} · связей ${data.edges.length} · без точной цели ${data.unresolved.length}${data.truncated ? " · схема сокращена" : ""}`,
    24,
    height - 18,
  )
  ctx.translate((width - geometry.width) / 2, 74)
  for (const edge of geometry.edges) {
    const color = edge.resolution === "candidate" ? "#a55a04" : "#227465"
    ctx.strokeStyle = color
    ctx.lineWidth = 2
    ctx.setLineDash(edge.resolution === "candidate" ? [6, 5] : [])
    ctx.beginPath()
    edge.points.forEach(({ x, y }, i) => {
      if (!i) ctx.moveTo(x, y)
      else ctx.lineTo(x, y)
    })
    ctx.stroke()
    ctx.setLineDash([])
    const end = edge.points.at(-1),
      prev = edge.points.at(-2)
    if (end && prev) {
      ctx.save()
      ctx.translate(end.x, end.y)
      ctx.rotate(Math.atan2(end.y - prev.y, end.x - prev.x))
      ctx.fillStyle = color
      ctx.beginPath()
      ctx.moveTo(0, 0)
      ctx.lineTo(-11, 5)
      ctx.lineTo(-11, -5)
      ctx.closePath()
      ctx.fill()
      ctx.restore()
    }
  }
  for (const e of geometry.edges) {
    ctx.fillStyle = "#fff"
    ctx.beginPath()
    ctx.roundRect(e.x - e.width / 2, e.y - 12, e.width, 24, 6)
    ctx.fill()
    ctx.fillStyle = e.resolution === "candidate" ? "#864509" : "#085c4c"
    ctx.font = '550 12px "Onest Variable",sans-serif'
    ctx.textAlign = "center"
    ctx.fillText(e.caption, e.x, e.y + 4)
  }
  ctx.textAlign = "left"
  for (const box of geometry.nodes) {
    ctx.fillStyle = box.central ? "#dcf8e9" : "white"
    ctx.strokeStyle = box.central ? "#075846" : "#8fb3a7"
    ctx.lineWidth = 1.5
    ctx.beginPath()
    ctx.roundRect(box.x, box.y, box.width, box.height, 11)
    ctx.fill()
    ctx.stroke()
    ctx.fillStyle = "#173a31"
    ctx.font = '650 13px "JetBrains Mono Variable",monospace'
    ctx.fillText(box.label, box.x + 12, box.y + 27, box.width - 24)
    ctx.font = '13px "Onest Variable",sans-serif'
    ctx.fillStyle = "#42675c"
    ctx.fillText(
      `${kinds[box.kind] || box.kind} · ${box.definition.path}:${box.definition.start_line}`,
      box.x + 12,
      box.y + 51,
      box.width - 24,
    )
  }
  return new Promise<void>((resolve, reject) =>
    canvas.toBlob((blob) => {
      if (!blob) {
        reject(new Error("Cannot encode PNG"))
        return
      }
      download(blob, `repomind-${short(data.sha)}.png`)
      resolve()
    }, "image/png"),
  )
}
