import { lazy, Suspense, useState, useRef, useEffect, useLayoutEffect } from "react"
import type { ReactNode, KeyboardEvent } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import {
  BookOpen,
  ChevronDown,
  Code2,
  Folder,
  GitCompare,
  GitFork,
  MessagesSquare,
  PanelsTopLeft,
  Play,
  Plus,
  FolderGit2,
} from "lucide-react"
import type { Go, Place } from "./navigation"
import { useList, useRead, useProgress } from "./hooks"
import { get, snapshotPath } from "./api"
import { Boundary, Spinner, Notice, Button, Sha, Modal, useAnnounce, useSession } from "./ui"
import { running, scopeText, short, statuses } from "./types"
import type { Detail, Example, Snapshot, Tab, SourceLink, S, Run } from "./types"
import { Project } from "./board"
import type { Board, GraphFocus, Question } from "./board"
import { Overview } from "./Overview"
import { Chat } from "./Chat"
import "./workspace.css"

const Code = lazy(() => import("./Source"))
const Diagram = lazy(() => import("./Diagram"))
const Changes = lazy(() => import("./Changes"))
const Checks = lazy(() => import("./Checks"))

type Props = { go: Go; place: Place; id: string; brand: ReactNode; actions: ReactNode }

export default function Workspace(props: Props) {
  const path = snapshotPath(props.id)
  // The server may have last verified this public repository before the tab opened.
  // When the time is up, require a fresh grant even after a long background suspension.
  const detail = useQuery({
    queryKey: ["get", path],
    queryFn: ({ signal }) => get<Detail>(path, undefined, signal),
    refetchInterval: ({ state }) =>
      state.data && !state.error
        ? Math.max(1000, (state.data.access_ttl_seconds ?? 900) * 1000)
        : false,
    refetchOnWindowFocus: ({ state }) =>
      Date.now() >= state.dataUpdatedAt + (state.data?.access_ttl_seconds ?? 900) * 1000,
  })
  const { brand, actions, go } = props
  const examples = useList<Example>("/examples")
  const versions = useList<Snapshot>("/snapshots")
  const example = examples.data?.find((s) => s.snapshot_id === props.id)
  if (!detail.data || detail.error || examples.isPending || versions.isPending)
    return (
      <>
        <header className="site-bar">
          <div className="wrap">
            {brand}
            <nav aria-label="Сессия">{actions}</nav>
          </div>
        </header>
        <main className="wrap quiet">
          {detail.error ? (
            <>
              <Notice error={detail.error} retry={detail.refetch} />
              <Button onClick={() => go()}>Вернуться к проектам</Button>
            </>
          ) : (
            <Spinner label="Проверяем доступ к снимку…" />
          )}
        </main>
      </>
    )
  return (
    <Desk
      {...props}
      key={props.place.conversation || "new"}
      snapshot={detail.data}
      versions={versions.data?.filter((s) => s.repo === detail.data.repo) || [detail.data]}
      example={example}
    />
  )
}

const tabs = [
  { id: "overview", icon: BookOpen, label: "Обзор" },
  { id: "source", icon: Code2, label: "Код" },
  { id: "graph", icon: GitFork, label: "Диаграмма" },
  { id: "changes", icon: GitCompare, label: "Изменения" },
] as const
const pending: Run[] = []

function Desk({
  brand,
  actions,
  go,
  place,
  id,
  snapshot,
  versions,
  example,
}: Props & { snapshot: Detail; versions: Snapshot[]; example?: Example }) {
  const [dialog, show] = useState<"versions" | "checks">()
  const [pane, view] = useState<"question" | "materials">("question")
  const [tab, activate] = useState<Tab>("overview")
  const [visited, visit] = useState<Set<Tab>>(() => new Set(["overview"]))
  const [source, select] = useState<SourceLink>()
  const [focus, setFocus] = useState<GraphFocus>({})
  const [changes, setChanges] = useState<string>()
  const [report, setReport] = useState<string>()
  const [prompt, compose] = useState<Question>()
  const [handoff, setHandoff] = useState<{
    tab: Tab
    pane: typeof pane
    origin: HTMLElement | null
  }>()
  const session = useSession()
  const announce = useAnnounce()
  const holder = useRef<HTMLDivElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const overview = useRead<S["Overview"]>(snapshotPath(id, "/overview"))
  const profiles = useList<S["ProfileInfo"]>(
    session.capabilities.test_runner && snapshot.pinned
      ? snapshotPath(id, "/test-profiles")
      : undefined,
  )
  const canTest = Boolean(profiles.data?.length)
  const conversation = place.conversation
  const path = conversation ? `/conversations/${conversation}/runs` : undefined
  const list = useList<Run>(path)
  const runs = list.data || pending
  const current = runs.find((run) => running(run.status))
  const progress = useProgress(current && `/runs/${current.run_id}`)
  const client = useQueryClient()
  const result = progress.object
  useEffect(() => {
    if (
      !result ||
      !("run_id" in result) ||
      running(result.status) ||
      result.run_id !== current?.run_id
    )
      return
    client.setQueryData<Run[]>(["list", path, undefined], (previous) =>
      previous?.map((row) => (row.run_id === result.run_id ? result : row)),
    )
    announce(
      result.answer
        ? statuses[result.answer.status]
        : result.status === "cancelled"
          ? "Ответ остановлен"
          : "Ответ прерван",
    )
  }, [path, current?.run_id, result, announce, client])

  useEffect(() => {
    document.title = `${snapshot.repo} · ${short(snapshot.sha)} · RepoMind`
  }, [snapshot])

  function showTab(next: Tab) {
    activate(next)
    visit((prev) => (prev.has(next) ? prev : new Set([...prev, next])))
    view("materials")
  }
  function browse() {
    setHandoff(undefined)
    select(undefined)
    showTab("source")
  }
  function open(ref: SourceLink) {
    const origin = document.activeElement instanceof HTMLElement ? document.activeElement : null
    if (tab !== "source" || origin?.closest(".chat")) {
      setHandoff({ tab, pane: origin?.closest(".chat") ? "question" : "materials", origin })
    }
    select({ ...ref, end_line: Math.min(ref.end_line, ref.start_line + 119) })
    showTab("source")
  }
  useLayoutEffect(() => {
    if (source && tab === "source") {
      const section = holder.current?.querySelector<HTMLElement>("#panel-source")
      section?.focus({ preventScroll: true })
    }
  }, [source, tab])
  function back() {
    if (!handoff) {
      browse()
      return
    }
    activate(handoff.tab)
    view(handoff.pane)
    const trigger = handoff.origin
    setHandoff(undefined)
    // Fit and resize can replace a React Flow label when the diagram becomes visible again.
    const restore = (remaining: number) => {
      if (!trigger) return
      const current = trigger.isConnected
        ? trigger
        : trigger.id
          ? document.getElementById(trigger.id)
          : null
      if (current) current.focus({ preventScroll: true })
      if (
        remaining &&
        trigger.id &&
        handoff.tab === "graph" &&
        (!current || document.activeElement === current)
      ) {
        requestAnimationFrame(() => restore(remaining - 1))
      }
    }
    requestAnimationFrame(() => restore(3))
  }
  function ask(value?: Question) {
    if (value) compose({ ...value })
    view("question")
    requestAnimationFrame(() => composer.current?.focus())
  }
  function submit(created: S["RunCreated"]) {
    compose(undefined)
    view("question")
    if (conversation) void list.refetch()
    else go({ snapshot: id, conversation: created.conversation_id }, true)
  }
  function graph(next: GraphFocus) {
    setFocus({ ...next })
    showTab("graph")
  }
  function compare(run?: string) {
    setChanges(run)
    showTab("changes")
  }
  function tests(test?: string) {
    setReport(test)
    show("checks")
  }
  function keys(e: KeyboardEvent, id: Tab) {
    const i = tabs.findIndex((t) => t.id === id)
    const index = { ArrowLeft: (i + 3) % 4, ArrowRight: (i + 1) % 4, Home: 0, End: 3 }[e.key]
    const next = index === undefined ? undefined : tabs[index]
    if (next) {
      e.preventDefault()
      showTab(next.id)
      document.getElementById("tab-" + next.id)?.focus()
    }
  }
  const board: Board = {
    snapshot,
    overview: overview.data,
    versions,
    example,
    runs,
    tab,
    go,
    open,
    browse,
    ask,
    graph,
    compare,
    tests,
    canTest,
  }
  function material(key: Tab) {
    switch (key) {
      case "overview":
        return overview.error ? (
          <Notice error={overview.error} retry={overview.refetch} />
        ) : overview.data ? (
          <Overview />
        ) : (
          <Spinner />
        )
      case "source":
        return <Code source={source} back={back} hasOrigin={!!handoff} />
      case "graph":
        return <Diagram focus={focus} />
      case "changes":
        return <Changes runId={changes} />
    }
  }
  return (
    <Project.Provider value={board}>
      <div className="workspace" data-pane={pane} ref={holder}>
        <header className="workspace-top">
          {brand}
          <div className="repo">
            <Button
              className="project-select"
              onClick={() => show("versions")}
              title="Снимки и смена версии"
              aria-label="Сменить версию"
            >
              <FolderGit2 size={18} />
              <span className="ellipsis">{snapshot.repo}</span>
              {snapshot.tag && <span className="version">{snapshot.tag}</span>}
              <ChevronDown size={16} />
            </Button>
            <Sha sha={snapshot.sha} />
            <span className="scope" title={scopeText(snapshot.scope)}>
              <Folder size={15} />
              <span className="ellipsis">{scopeText(snapshot.scope)}</span>
            </span>
          </div>
          <nav aria-label="Сессия">
            {canTest && (
              <Button
                className="test-trigger outline"
                onClick={() => tests()}
                aria-label="Запустить тесты"
              >
                <Play size={14} />
                <span>Запустить тесты</span>
              </Button>
            )}
            {actions}
          </nav>
        </header>
        <nav className="mobile-panels" aria-label="Панели">
          <Button aria-pressed={pane === "question"} onClick={() => view("question")}>
            <MessagesSquare size={16} />
            Вопрос
          </Button>
          <Button aria-pressed={pane === "materials"} onClick={() => view("materials")}>
            <PanelsTopLeft size={16} />
            Материалы
          </Button>
        </nav>
        <main className="split">
          <Chat
            current={current}
            initial={place.example ? example?.question : undefined}
            progress={progress}
            conversation={conversation}
            input={composer}
            prompt={prompt}
            onStarted={submit}
            loading={list.isLoading}
            error={list.error}
            retry={list.refetch}
          />
          <section className="materials panel" aria-label="Материалы проекта">
            <div className="tab-list" role="tablist" aria-label="Материалы">
              {tabs.map(({ label, id, icon: Icon }) => (
                <button
                  type="button"
                  key={id}
                  role="tab"
                  id={"tab-" + id}
                  aria-selected={tab === id}
                  aria-controls={"panel-" + id}
                  tabIndex={tab === id ? 0 : -1}
                  onClick={() => showTab(id)}
                  onKeyDown={(e) => keys(e, id)}
                >
                  <Icon size={16} />
                  {label}
                </button>
              ))}
            </div>
            {tabs.map(({ id }) => (
              <div
                role="tabpanel"
                key={id}
                id={"panel-" + id}
                aria-labelledby={"tab-" + id}
                tabIndex={0}
                hidden={tab !== id}
                className={`material ${id}-pane`}
              >
                {visited.has(id) && (
                  <Boundary>
                    <Suspense fallback={<Spinner />}>{material(id)}</Suspense>
                  </Boundary>
                )}
              </div>
            ))}
          </section>
        </main>
      </div>
      {dialog === "versions" && (
        <Modal close={() => show(undefined)} title="Снимки проекта">
          <p>
            У каждой версии свой диалог. Предыдущие вопросы сохраняются в истории до окончания
            сессии.
          </p>
          <ul className="record-list">
            {versions.map((v) => (
              <li key={v.snapshot_id}>
                <button
                  type="button"
                  className="record"
                  onClick={() => {
                    show(undefined)
                    go({ snapshot: v.snapshot_id })
                  }}
                >
                  <b>
                    {v.repo} {v.tag} {v.snapshot_id === id ? "· Открыт" : ""}
                  </b>
                  <small>
                    {short(v.sha)} · {scopeText(v.scope)}
                  </small>
                </button>
                {v.snapshot_id !== id && (
                  <Button
                    className="outline small"
                    onClick={() => {
                      show(undefined)
                      ask({
                        mode: "compare",
                        base: v.snapshot_id,
                        question: "Что изменилось между этими версиями?",
                      })
                    }}
                  >
                    <GitCompare size={15} />
                    Сравнить
                  </Button>
                )}
              </li>
            ))}
          </ul>
          <Button
            className="tinted"
            onClick={() =>
              go({
                draft: {
                  url: "https://github.com/" + snapshot.repo,
                  scope: snapshot.scope || null,
                },
              })
            }
          >
            <Plus size={16} />
            Импортировать версию
          </Button>
        </Modal>
      )}
      {dialog === "checks" && (
        <Suspense fallback={<Spinner />}>
          <Checks profiles={profiles.data || []} close={() => show(undefined)} reportId={report} />
        </Suspense>
      )}
    </Project.Provider>
  )
}
