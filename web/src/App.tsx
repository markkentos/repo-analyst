import { lazy, Suspense, useState, useEffect, useCallback, useRef } from "react"
import type { ReactNode } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ArrowRight, ChevronDown, Clock3, History, LogOut, Trash2 } from "lucide-react"
import { get, mutate } from "./api"
import { useList } from "./hooks"
import {
  Announcement,
  Button,
  Guest,
  IconButton,
  Modal,
  Notice,
  Privacy,
  Sha,
  Spinner,
  useSession,
  useAnnounce,
} from "./ui"
import { sessionEnd, remember, usePlace } from "./navigation"
import type { Go, Place } from "./navigation"
import { generatorNames, short, stamp, scopeText } from "./types"
import { versionLabel } from "./versions"
import type { Session, S, Snapshot, Job } from "./types"
import { Start, ImportStatus } from "./Start"

const Workspace = lazy(() => import("./Workspace"))
// The session cookie is shared by tabs. Only publish invalidations, never guest content or tokens.
const removals =
  typeof BroadcastChannel === "function" ? new BroadcastChannel("repomind:deleted") : null
type Removal = {
  until: string
  kind: "conversation" | "snapshot" | "session"
  id?: string
}

function Brand({ go }: { go?: Go }) {
  const body = (
    <>
      <img src="/mark.svg" width={36} height={36} alt="" />
      RepoMind
    </>
  )
  return go ? (
    <button type="button" className="brand" aria-label="RepoMind, на главную" onClick={() => go()}>
      {body}
    </button>
  ) : (
    <span className="brand">{body}</span>
  )
}

function GuestMenu({ close, revoke }: { close: () => void; revoke: () => void }) {
  const session = useSession()
  const [confirm, setConfirm] = useState(false)
  const [error, setError] = useState<unknown>()
  const [busy, setBusy] = useState(false)
  async function remove() {
    setBusy(true)
    try {
      await mutate(session, "/session", "DELETE")
      removals?.postMessage({ until: session.expires_at, kind: "session" } satisfies Removal)
      revoke()
    } catch (error) {
      setError(error)
      setBusy(false)
    }
  }
  return (
    <Modal title="Гостевая сессия" close={close}>
      <p>
        Доступ до <strong>{stamp(session.expires_at)}</strong> по местному времени.
      </p>
      <div className="quota-list">
        {[
          ["imports", "Импорты"],
          ["runs", "Вопросы"],
          ["tests", "Запуски тестов"],
        ].map(([key = "", label]) => {
          const q = session.quotas[key]
          return (
            q && (
              <div key={key}>
                <span>{label}</span>
                <meter
                  min={0}
                  max={q.limit}
                  value={q.remaining}
                  aria-label={`Осталось · ${label}`}
                />
                <b>
                  {q.remaining} из {q.limit}
                </b>
              </div>
            )
          )
        })}
      </div>
      <h3>{generatorNames[session.capabilities.generator]}</h3>
      {session.capabilities.model && (
        <p>
          <code>{session.capabilities.model}</code>
        </p>
      )}
      <Privacy />
      {confirm ? (
        <div className="confirm">
          <strong>Удалить историю и завершить сессию?</strong>
          <p>Доступ к вопросам и импортам закроется сразу. Восстановить диалоги не получится.</p>
          <div className="row">
            <Button className="danger" disabled={busy} onClick={remove}>
              Удалить сессию
            </Button>
            <Button disabled={busy} onClick={() => setConfirm(false)}>
              Отмена
            </Button>
          </div>
        </div>
      ) : (
        <Button className="outline red" onClick={() => setConfirm(true)}>
          <LogOut size={16} />
          Завершить и удалить сессию
        </Button>
      )}
      <Notice error={error} />
    </Modal>
  )
}

function HistoryMenu({ place, close, go }: { place: Place; close: () => void; go: Go }) {
  const session = useSession()
  const [section, change] = useState<"dialog" | "versions" | "imports">("dialog")
  const dialogs = useList<S["ConversationInfo"]>("/conversations")
  const versions = useList<Snapshot>("/snapshots")
  const jobs = useList<Job>("/jobs", { kind: "import" })
  const [error, failed] = useState<unknown>()
  const [candidate, confirm] = useState<string>()
  const announce = useAnnounce()
  function open(next: Place) {
    close()
    go(next)
  }
  async function remove(id: string, kind: "conversation" | "snapshot") {
    try {
      await mutate(session, `/${kind}s/${id}`, "DELETE")
      removals?.postMessage({ until: session.expires_at, kind, id } satisfies Removal)
      announce(kind === "conversation" ? "Диалог удалён" : "Снимок удалён из сессии")
      confirm(undefined)
      if (kind === "conversation" && place.conversation === id) {
        open({ snapshot: place.snapshot })
        return
      }
      if (kind === "snapshot" && place.snapshot === id) {
        open({})
        return
      }
      await Promise.all([dialogs.refetch(), versions.refetch(), jobs.refetch()])
    } catch (error) {
      failed(error)
    }
  }
  function controls(id: string, kind: "conversation" | "snapshot") {
    const label = kind === "conversation" ? "Удалить диалог" : "Удалить снимок"
    return id === candidate ? (
      <div className="actions">
        <Button className="danger small" onClick={() => remove(id, kind)}>
          {label}
        </Button>
        <Button className="small" onClick={() => confirm(undefined)}>
          Отмена
        </Button>
      </div>
    ) : (
      <IconButton label={label} onClick={() => confirm(id)}>
        <Trash2 size={16} />
      </IconButton>
    )
  }
  const query = { dialog: dialogs, versions, imports: jobs }[section]
  return (
    <Modal title="История сессии" close={close} wide>
      <div className="switcher">
        {(["dialog", "versions", "imports"] as const).map((id, i) => (
          <Button
            key={id}
            aria-pressed={section === id}
            onClick={() => {
              confirm(undefined)
              change(id)
            }}
          >
            {["Диалоги", "Снимки", "Импорты"][i]}
          </Button>
        ))}
      </div>
      <Notice error={error} />
      {query.isLoading ? (
        <Spinner />
      ) : query.error ? (
        <Notice error={query.error} retry={query.refetch} />
      ) : query.data?.length === 0 ? (
        <p className="muted quiet">Здесь пока пусто.</p>
      ) : null}
      <ul className="record-list">
        {section === "dialog" &&
          dialogs.data?.map((d) => (
            <li key={d.conversation_id}>
              <button
                type="button"
                className="record"
                onClick={() => open({ snapshot: d.snapshot_id, conversation: d.conversation_id })}
              >
                <b>{d.title}</b>
                <small>
                  {d.repo} · {short(d.sha)} · {stamp(d.updated_at)}
                </small>
              </button>
              {controls(d.conversation_id, "conversation")}
            </li>
          ))}
        {section === "versions" &&
          versions.data?.map((s) => (
            <li key={s.snapshot_id}>
              <button
                type="button"
                className="record"
                onClick={() => open({ snapshot: s.snapshot_id })}
              >
                <b>
                  {s.repo} {s.tag}
                </b>
                <small>
                  {versionLabel(s, versions.data || [], false)} ·{" "}
                  {s.pinned ? "Подготовлен" : "Импортирован"}
                </small>
              </button>
              {s.imported ? controls(s.snapshot_id, "snapshot") : <Sha sha={s.sha} />}
            </li>
          ))}
        {section === "imports" &&
          jobs.data?.map((j) => (
            <li key={j.job_id}>
              <button
                type="button"
                className="record"
                onClick={() => open({ importJob: j.job_id })}
              >
                <b>{j.requested?.url.replace("https://github.com/", "")}</b>
                <small>
                  {j.requested?.ref || "Основная ветка"} · {scopeText(j.requested?.scope)} ·{" "}
                  {stamp(j.created_at)}
                </small>
              </button>
              <small>
                {
                  {
                    succeeded: "Готово",
                    failed: "Ошибка",
                    running: "В работе",
                    cancelled: "Отменено",
                    queued: "В очереди",
                  }[j.status]
                }
              </small>
            </li>
          ))}
      </ul>
    </Modal>
  )
}

function Site({ revoke }: { revoke: () => void }) {
  const session = useSession()
  const { place, go } = usePlace()
  const [panel, set] = useState<"session" | "history">()
  const [restriction, block] = useState<S["ProblemDetail"]>()
  const [reload, refresh] = useState(0)
  const [message, notify] = useState("")
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  const announce = useCallback((text: string) => {
    clearTimeout(timer.current)
    notify(text)
    timer.current = setTimeout(() => notify(""), 3200)
  }, [])
  useEffect(() => () => clearTimeout(timer.current), [])
  const cache = useQueryClient()
  useEffect(() => {
    function removed({ data }: MessageEvent<Removal>) {
      if (data?.until !== session.expires_at) return
      if (data.kind === "session") {
        window.dispatchEvent(new Event("repomind:expired"))
        return
      }
      set(undefined)
      cache.removeQueries({ predicate: (q) => q.queryKey[1] !== "/session" })
      if (data.kind === "snapshot" && data.id === place.snapshot) go({}, true)
      else if (data.kind === "conversation" && data.id === place.conversation)
        go({ snapshot: place.snapshot }, true)
      // The removed snapshot may also be the base of a comparison.
      else if (data.kind === "snapshot") refresh((i) => i + 1)
      announce("История изменена в другой вкладке")
    }
    removals?.addEventListener("message", removed)
    return () => removals?.removeEventListener("message", removed)
  }, [session.expires_at, cache, go, place, announce])
  useEffect(() => {
    function restricted(event: Event) {
      const detail = (event as CustomEvent<S["ProblemDetail"]>).detail
      if (!detail) return
      set(undefined)
      block(detail)
      cache.removeQueries({ predicate: (q) => q.queryKey[1] !== "/session" })
    }
    window.addEventListener("repomind:restricted", restricted)
    return () => window.removeEventListener("repomind:restricted", restricted)
  }, [cache])
  function navigate(next: Place = {}, replace = false) {
    block(undefined)
    go(next, replace)
  }
  const actions = (
    <>
      <IconButton className="history" label="История сессии" onClick={() => set("history")}>
        <History size={18} />
        <span>История</span>
      </IconButton>
      <Button
        className="guest"
        onClick={() => set("session")}
        aria-label={`Гостевая сессия до ${stamp(session.expires_at)}`}
      >
        <Clock3 size={16} />
        <span>До {stamp(session.expires_at)}</span>
        <ChevronDown size={14} />
      </Button>
    </>
  )
  const brand = <Brand go={navigate} />
  const header = (
    <header className="site-bar">
      <div className="wrap">
        {brand}
        <nav aria-label="Сессия">{actions}</nav>
      </div>
    </header>
  )
  function main(): ReactNode {
    if (restriction)
      return (
        <>
          {header}
          <main className="wrap">
            <Notice
              problem={restriction}
              retry={() => {
                block(undefined)
                refresh((i) => i + 1)
              }}
            />
            <Button onClick={() => navigate()}>К проектам</Button>
          </main>
        </>
      )
    if (place.snapshot)
      return (
        <Suspense
          fallback={
            <>
              {header}
              <Spinner label="Открываем проект…" />
            </>
          }
        >
          <Workspace
            key={`${place.snapshot}-${reload}`}
            go={navigate}
            place={place}
            id={place.snapshot}
            brand={brand}
            actions={actions}
          />
        </Suspense>
      )
    return (
      <>
        {header}
        {place.importJob ? (
          <ImportStatus go={navigate} id={place.importJob} />
        ) : (
          <Start go={navigate} draft={place.draft} />
        )}
      </>
    )
  }
  return (
    <Announcement.Provider value={announce}>
      {main()}
      {panel === "session" && <GuestMenu close={() => set(undefined)} revoke={revoke} />}
      {panel === "history" && (
        <HistoryMenu place={place} close={() => set(undefined)} go={navigate} />
      )}
      <div className={message ? "toast" : "sr"} role="status" aria-live="polite" aria-atomic="true">
        {message}
      </div>
    </Announcement.Provider>
  )
}

function SessionShell({ end }: { end: (reason: string) => void }) {
  const query = useQuery({
    queryKey: ["get", "/session"],
    queryFn: async () => {
      const session = await get<Session>("/session")
      const until = Date.parse(session.expires_at)
      const previous = sessionEnd()
      remember(until)
      if (previous && until !== previous) window.history.replaceState({}, "")
      return session
    },
  })
  const session = query.data
  useEffect(() => {
    function expired() {
      end("Доступ к гостевой сессии закрыт. Прежние диалоги больше недоступны.")
    }
    window.addEventListener("repomind:expired", expired)
    const timeout = session
      ? setTimeout(expired, Math.max(1, Date.parse(session.expires_at) - Date.now()))
      : undefined
    return () => {
      window.removeEventListener("repomind:expired", expired)
      clearTimeout(timeout)
    }
  }, [end, session])
  if (!session)
    return (
      <main className="welcome">
        <Brand />
        {query.error ? (
          <Notice error={query.error} retry={query.refetch} />
        ) : (
          <Spinner label="Открываем гостевую сессию…" />
        )}
      </main>
    )
  return (
    <Guest.Provider value={session}>
      <Site
        revoke={() =>
          end("Сессия завершена. Доступ к истории закрыт, данные поставлены в очередь на удаление.")
        }
      />
    </Guest.Provider>
  )
}
export function App() {
  const cache = useQueryClient()
  const [ended, setEnded] = useState(() =>
    sessionEnd() && sessionEnd() <= Date.now()
      ? "Прошло 24 часа. Доступ к прежним диалогам закрыт."
      : "",
  )
  const end = useCallback(
    (reason: string) => {
      setEnded(reason)
      remember(0)
      window.history.replaceState({}, "")
      cache.clear()
    },
    [cache],
  )
  if (ended)
    return (
      <main className="welcome">
        <Brand />
        <h1>Сессия завершена</h1>
        <p>{ended}</p>
        <Button
          className="primary"
          onClick={() => {
            remember(0)
            setEnded("")
          }}
        >
          Начать новую сессию
          <ArrowRight size={17} />
        </Button>
      </main>
    )
  return <SessionShell end={end} />
}
