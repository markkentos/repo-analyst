import { useEffect, useMemo, useState } from "react"
import {
  Background,
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
} from "@xyflow/react"
import type { Node, NodeProps, Edge, EdgeProps } from "@xyflow/react"
import {
  ArrowRight,
  ChevronsUpDown,
  Expand,
  GitFork,
  ListOrdered,
  Maximize2,
  Minimize2,
  Minus,
  Plus,
  RotateCcw,
} from "lucide-react"
import "@xyflow/react/dist/style.css"
import "./diagram.css"
import { download, snapshotPath } from "./api"
import { useProject } from "./board"
import type { GraphFocus } from "./board"
import { Button, IconButton, Notice, Spinner, EvidenceLink, Modal, useAnnounce } from "./ui"
import { useRead } from "./hooks"
import { short, locationLabel, kinds, relations } from "./types"
import type { S } from "./types"
import {
  arrange,
  asDiagram,
  filterGraph,
  fromAnswer,
  graphJson,
  graphPng,
  guardLabel,
} from "./graph"
import type { DiagramData, NodeBox, EdgeLine, Geometry } from "./graph"

type BoxNode = Node<{ box: NodeBox; expand: (item: NodeBox) => void }, "box">
type PathEdge = Edge<{ edge: EdgeLine; members: (item: EdgeLine) => void }, "wire">

function Label({ data: { box, expand } }: NodeProps<BoxNode>) {
  const { open } = useProject()
  const pieces = box.label.split(".")
  return (
    <div
      className={`node-card ${box.central ? "centered" : ""}`}
      style={{ width: box.width, height: box.height }}
    >
      <Handle type="target" position={Position.Top} />
      <button
        className="node-name nopan nodrag"
        id={`definition-${box.id}`}
        type="button"
        onClick={(event) => {
          event.currentTarget.focus({ preventScroll: true })
          open(box.definition)
        }}
        aria-label={`Определение ${box.label}`}
        title={box.label + " · " + locationLabel(box.definition)}
      >
        <code className="ellipsis">{pieces.at(-1)}</code>
        <small className="ellipsis">
          {kinds[box.kind] || box.kind} · {pieces.slice(0, -1).join(".") || box.definition.path}
        </small>
      </button>
      <IconButton
        className="nodrag nopan"
        label={`Раскрыть соседей ${box.label}`}
        onClick={() => expand(box)}
      >
        <ChevronsUpDown size={17} />
      </IconButton>
      <Handle type="source" position={Position.Bottom} />
    </div>
  )
}
function Wire({ data, id, markerEnd }: EdgeProps<PathEdge>) {
  const { open } = useProject()
  if (!data) return null
  const edge = data.edge
  const possible = edge.resolution === "candidate"
  const path = edge.points.map(({ x, y }, i) => `${i ? "L" : "M"}${x},${y}`).join(" ")
  const group = (edge.count || 0) > 1
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        markerEnd={markerEnd}
        style={{
          stroke: possible ? "#a55a04" : "#227465",
          strokeWidth: 1.75,
          strokeDasharray: possible ? "6 5" : undefined,
        }}
      />
      <EdgeLabelRenderer>
        <button
          type="button"
          id={`site-${edge.id}`}
          className={`edge-label nodrag nopan ${possible ? "possible" : ""}`}
          style={{ transform: `translate(-50%, -50%) translate(${edge.x}px,${edge.y}px)` }}
          aria-label={`${edge.caption} · ${edge.expression} · ${locationLabel(edge.site)}`}
          title={`${edge.expression} · ${locationLabel(edge.site)}`}
          onClick={(event) => {
            event.currentTarget.focus({ preventScroll: true })
            if (group) data.members(edge)
            else open(edge.site)
          }}
        >
          {edge.caption}
        </button>
      </EdgeLabelRenderer>
    </>
  )
}

const nodeTypes = { box: Label }
const edgeTypes = { wire: Wire }
type FlowProps = {
  layout: Geometry
  expand: (node: NodeBox) => void
  members: (item: EdgeLine) => void
}
function Flow({ layout, expand, members }: FlowProps) {
  const { open, tab } = useProject()
  const api = useReactFlow<BoxNode, PathEdge>()
  const nodes = useMemo<BoxNode[]>(
    () =>
      layout.nodes.map((box) => ({
        id: box.id,
        type: "box",
        data: { box, expand },
        position: { x: box.x, y: box.y },
        width: box.width,
        height: box.height,
      })),
    [layout, expand],
  )
  const edges = useMemo<PathEdge[]>(
    () =>
      layout.edges.map((edge) => ({
        id: edge.id,
        type: "wire",
        source: edge.source,
        target: edge.target,
        data: { edge, members },
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: edge.resolution === "candidate" ? "#a55a04" : "#227465",
          width: 15,
          height: 15,
        },
      })),
    [layout, members],
  )
  useEffect(() => {
    if (tab === "graph") {
      const frame = requestAnimationFrame(
        () => void api.fitView({ padding: 0.09, maxZoom: 1.15, minZoom: 0.55 }),
      )
      return () => cancelAnimationFrame(frame)
    }
  }, [layout, api, tab])
  return (
    <div className="chart">
      <ReactFlow<BoxNode, PathEdge>
        nodes={nodes}
        edges={edges}
        fitView
        fitViewOptions={{ padding: 0.09, maxZoom: 1.15, minZoom: 0.55 }}
        nodesDraggable={false}
        nodesConnectable={false}
        nodesFocusable={false}
        edgesFocusable={false}
        elementsSelectable={false}
        deleteKeyCode={null}
        minZoom={0.12}
        maxZoom={2.2}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onEdgeClick={(_, e) => {
          if (e.data) {
            const edge = e.data.edge
            if ((edge.count || 0) > 1) members(edge)
            else open(edge.site)
          }
        }}
      >
        <Background color="#cddecf" gap={18} size={1.35} />
      </ReactFlow>
      <div className="zoom">
        <IconButton label="Приблизить" onClick={() => void api.zoomIn()}>
          <Plus size={16} />
        </IconButton>
        <IconButton label="Отдалить" onClick={() => void api.zoomOut()}>
          <Minus size={16} />
        </IconButton>
        <IconButton
          label="Показать всю схему"
          onClick={() => void api.fitView({ padding: 0.15, maxZoom: 1.15 })}
        >
          <Expand size={16} />
        </IconButton>
      </div>
    </div>
  )
}

function Steps({ layout, expand, members }: FlowProps) {
  const { open } = useProject()
  const boxes = new Map(layout.nodes.map((n) => [n.id, n]))
  function link(id: string) {
    const box = boxes.get(id)
    return box ? (
      <button
        className="step-symbol"
        type="button"
        onClick={() => open(box.definition)}
        title={locationLabel(box.definition)}
      >
        {box.label}
      </button>
    ) : null
  }
  return (
    <div className="diagram-steps">
      <ol>
        {layout.edges.map((e) => (
          <li key={e.id}>
            <div className="row">
              {link(e.source)}
              <ArrowRight size={14} />
              {link(e.target)}
            </div>
            <div className="row">
              <span className={`tag ${e.resolution === "candidate" ? "warning" : ""}`}>
                {e.caption}
              </span>
              <EvidenceLink open={open} source={e.site} />
              {(e.count || 0) > 1 && (
                <Button className="small" onClick={() => members(e)}>
                  Все места
                </Button>
              )}
            </div>
            <small>
              <code>{e.expression}</code> · {e.method}
            </small>
            {e.guards.map((g, i) => (
              <p key={i}>
                <small>Условие · строка {g.line}</small> <code>{guardLabel(g)}</code>
              </p>
            ))}
            {e.guardSites?.map((site) => (
              <EvidenceLink key={site.url} open={open} source={site} />
            ))}
          </li>
        ))}
      </ol>
      <h3>Определения</h3>
      <ul className="record-list">
        {layout.nodes.map((box) => (
          <li key={box.id}>
            <button className="record" type="button" onClick={() => open(box.definition)}>
              <b>{box.label}</b>
              <small>{locationLabel(box.definition)}</small>
            </button>
            <IconButton label={`Раскрыть соседей ${box.label}`} onClick={() => expand(box)}>
              <GitFork size={16} />
            </IconButton>
          </li>
        ))}
      </ul>
    </div>
  )
}

const reasons: Record<string, string> = {
  ambiguous: "Несколько кандидатов",
  external_or_missing: "Внешняя или отсутствующая цель",
  unknown_receiver: "Неизвестен объект",
  dynamic_callable: "Динамический вызов",
  dynamic_dispatch: "Динамическая диспетчеризация",
  dynamic_lookup: "Поиск при выполнении",
  factory_or_expression: "Фабрика или выражение",
  undeclared: "Имя не разрешено",
  parameter: "Параметр",
  local: "Локальное имя",
  unknown_base: "Неизвестен базовый класс",
  dynamic_super: "Динамический super",
}

function Panel({ origin }: { origin: GraphFocus }) {
  const { snapshot, overview, runs, open, tab } = useProject()
  const announce = useAnnounce()
  const [focus, set] = useState(origin)
  const [group, show] = useState<EdgeLine>()
  const [list, switchView] = useState(false)
  const [type, filter] = useState("")
  const [direction, choose] = useState("both")
  const [depth, change] = useState(1)
  const [expanded, unfold] = useState(false)
  const [large, resize] = useState(false)
  useEffect(() => {
    function close(e: KeyboardEvent) {
      if (e.key === "Escape" && !group) resize(false)
    }
    window.addEventListener("keydown", close)
    return () => window.removeEventListener("keydown", close)
  }, [group])
  useEffect(() => {
    if (tab !== "graph") resize(false)
  }, [tab])
  const run = focus.modules
    ? undefined
    : runs.find((r) => r.run_id === focus.run) || runs.findLast((r) => r.answer?.graph)
  const related = useRead<S["Graph"]>(
    focus.node ? snapshotPath(snapshot.snapshot_id, "/graph") : undefined,
    { node_id: focus.node, direction, depth, types: type || undefined },
  )
  const data = useMemo<DiagramData | undefined>(() => {
    if (focus.node) return related.data ? asDiagram(related.data) : undefined
    const base = fromAnswer(run?.answer)
    if (base) return filterGraph(base, type)
    if (overview) return filterGraph(asDiagram(overview.graph), type)
  }, [focus.node, run, overview, type, related.data])
  const layout = useMemo(() => (data ? arrange(data) : undefined), [data])
  const title = focus.node
    ? focus.label || "Соседи"
    : run?.effective_mode === "impact"
      ? "Влияние изменений"
      : run
        ? "Связи из ответа"
        : "Карта модулей"
  function reset() {
    set(origin)
    change(1)
    choose("both")
    filter("")
  }
  function expand(node: NodeBox) {
    set({ node: node.id, label: node.label })
    unfold(false)
  }
  async function save(format: "json" | "png") {
    if (!data || !layout) return
    try {
      if (format === "json") {
        const bytes = JSON.stringify(graphJson(data, snapshot.repo), null, 2)
        download(
          new Blob([bytes], { type: "application/json" }),
          `repomind-${short(data.sha)}.json`,
        )
      } else await graphPng(layout, snapshot.repo, data)
    } catch {
      announce("Не удалось сохранить диаграмму. Повторите попытку.")
    }
  }
  return (
    <section className={large ? "diagram large" : "diagram"}>
      <div className="diagram-top">
        <div className="row spread">
          <h3 className="ellipsis" title={title}>
            {title}
          </h3>
          <div className="switcher">
            <Button aria-pressed={!list} onClick={() => switchView(false)}>
              <GitFork size={14} />
              Схема
            </Button>
            <Button aria-pressed={list} onClick={() => switchView(true)}>
              <ListOrdered size={15} />
              Шаги
            </Button>
            <IconButton
              label={large ? "Свернуть диаграмму" : "Развернуть диаграмму"}
              onClick={() => resize(!large)}
            >
              {large ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            </IconButton>
          </div>
        </div>
        <div className="graph-filters">
          <select aria-label="Вид связи" value={type} onChange={(e) => filter(e.target.value)}>
            <option value="">Все связи</option>
            {Object.entries(relations).map(([v, label]) => (
              <option key={v} value={v}>
                {label}
              </option>
            ))}
          </select>
          {focus.node && (
            <>
              <select
                aria-label="Направление"
                value={direction}
                onChange={(e) => choose(e.target.value)}
              >
                <option value="both">Все направления</option>
                <option value="out">Исходящие</option>
                <option value="in">Входящие</option>
              </select>
              <select
                aria-label="Глубина"
                value={depth}
                onChange={(e) => change(Number(e.target.value))}
              >
                {[1, 2, 3].map((d) => (
                  <option key={d} value={d}>
                    Глубина {d}
                  </option>
                ))}
              </select>
            </>
          )}
          <IconButton label="Вернуться к исходному центру" onClick={reset}>
            <RotateCcw size={16} />
          </IconButton>
        </div>
        {data && (
          <small>
            Узлов {data.nodes.length} · связей {data.edges.length} · {short(data.sha)}
            {data.truncated ? " · схема сокращена" : ""}
          </small>
        )}
      </div>
      {related.error ? (
        <Notice error={related.error} retry={related.refetch} />
      ) : !data || !layout ? (
        <Spinner label="Строим схему…" />
      ) : !layout.nodes.length ? (
        <p className="pad muted">
          Для выбранного фильтра нет связей. Выберите другой вид связи или откройте символ в коде.
        </p>
      ) : (
        <>
          {list ? (
            <Steps layout={layout} expand={expand} members={show} />
          ) : (
            <ReactFlowProvider key={String(large)}>
              <Flow layout={layout} expand={expand} members={show} />
            </ReactFlowProvider>
          )}
          <div className="graph-footer">
            <div className="row spread">
              <Button
                className="small"
                disabled={!data.unresolved.length}
                aria-expanded={expanded}
                onClick={() => unfold(!expanded)}
              >
                Без точной цели · {data.unresolved.length}
              </Button>
              <div className="actions">
                <Button
                  className="small outline"
                  onClick={() => save("png")}
                  aria-label="Скачать диаграмму PNG"
                >
                  PNG
                </Button>
                <Button
                  className="small outline"
                  onClick={() => save("json")}
                  aria-label="Скачать диаграмму JSON"
                >
                  JSON
                </Button>
              </div>
            </div>
            {expanded && (
              <ul className="unresolved">
                {data.unresolved.map((u, i) => (
                  <li key={i}>
                    <code>{u.expression}</code> · {reasons[u.reason] || u.reason}{" "}
                    <EvidenceLink open={open} source={u.site} />
                  </li>
                ))}
              </ul>
            )}
            {!list && (
              <p>
                Узел открывает определение, связь — место в коде. Пунктир означает возможную связь.
              </p>
            )}
          </div>
        </>
      )}
      {group && (
        <Modal title={`Места связи · ${group.count}`} close={() => show(undefined)}>
          <ul className="record-list">
            {group.members?.map((site, i) => (
              <li key={i}>
                <EvidenceLink
                  source={site}
                  open={(ref) => {
                    show(undefined)
                    open(ref)
                  }}
                />
              </li>
            ))}
          </ul>
        </Modal>
      )}
    </section>
  )
}

export default function Diagram({ focus }: { focus: GraphFocus }) {
  return <Panel key={JSON.stringify(focus)} origin={focus} />
}
