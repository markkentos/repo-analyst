import { useEffect, useRef, useState } from "react"
import type { RefObject } from "react"
import {
  ArrowUp,
  ArrowUpRight,
  Box,
  GitCompareArrows,
  LoaderCircle,
  MessageSquarePlus,
  Pencil,
  RefreshCw,
  Search,
  X,
} from "lucide-react"
import { useProject } from "./board"
import type { Question } from "./board"
import { useDebounce, useRead, type useProgress, useSubmit } from "./hooks"
import { snapshotPath } from "./api"
import {
  Button,
  IconButton,
  Notice,
  Spinner,
  Modal,
  Privacy,
  useSession,
  Cancel,
  EvidenceLink,
} from "./ui"
import {
  scopeText,
  short,
  modes,
  kinds,
  generatorNames,
  elapsed,
  stageNames,
  locationLabel,
} from "./types"
import type { S, Definition, Run, Mode } from "./types"
import { AnswerCard } from "./Answer"

type Props = {
  current?: Run
  initial?: string
  progress: ReturnType<typeof useProgress>
  conversation?: string
  input: RefObject<HTMLTextAreaElement | null>
  prompt?: Question
  onStarted: (result: S["RunCreated"]) => void
  loading: boolean
  error: unknown
  retry: () => void
}

export function SymbolPicker({
  choose,
  close,
}: {
  choose: (item: Definition) => void
  close: () => void
}) {
  const { snapshot } = useProject()
  const [query, search] = useState("")
  const [kind, pick] = useState("")
  const term = useDebounce(query)
  const list = useRead<S["Page_Definition_"]>(
    term.trim() ? snapshotPath(snapshot.snapshot_id, "/symbols") : undefined,
    { q: term.trim(), kind: kind || undefined, limit: 100 },
  )
  return (
    <Modal title="Выберите символ" close={close} wide>
      <div className="symbol-filter">
        <div className="input-icon">
          <Search size={16} />
          <input
            autoFocus
            aria-label="Имя символа"
            type="search"
            placeholder="Например, dispatch_request"
            value={query}
            maxLength={1024}
            onChange={(e) => search(e.target.value)}
          />
        </div>
        <select aria-label="Вид символа" value={kind} onChange={(e) => pick(e.target.value)}>
          <option value="">Все виды</option>
          {["module", "class", "function", "method"].map((k) => (
            <option key={k} value={k}>
              {kinds[k]}
            </option>
          ))}
        </select>
      </div>
      <small>Область поиска · {scopeText(snapshot.scope)}</small>
      {list.isLoading && <Spinner />}
      <Notice error={list.error} retry={list.refetch} />
      {term.trim() && list.data?.items.length === 0 ? (
        <p className="muted quiet">Совпадений нет. Измените запрос или вид символа.</p>
      ) : null}
      <ul className="record-list">
        {list.data?.items.map((s) => (
          <li key={s.id}>
            <button className="record" type="button" onClick={() => choose(s)}>
              <b>{s.label}</b>
              <small>
                {kinds[s.kind] || s.kind} · {locationLabel(s)}
              </small>
            </button>
          </li>
        ))}
      </ul>
      {list.data?.next_cursor && <small>Показаны первые 100 совпадений. Уточните имя.</small>}
    </Modal>
  )
}

function PromptList({ initial }: { initial?: string }) {
  const { ask, snapshot, example, browse } = useProject()
  const prompts: Question[] = [
    ...(!initial && example ? [{ mode: "auto" as const, question: example.question }] : []),
    { mode: "ask", question: "Из каких модулей состоит проект?" },
    { mode: "trace", question: "Какие точки входа есть у проекта?" },
    ...(example?.base_snapshot_id
      ? [
          {
            mode: "compare" as const,
            base: example.base_snapshot_id,
            question: "Что изменилось с предыдущей версии?",
          },
        ]
      : []),
  ]
  return (
    <div className="prompts">
      <img width={44} height={44} src="/mark.svg" alt="" />
      <h3>{initial ? "Вопрос готов к отправке" : "Что хотите узнать о проекте?"}</h3>
      <p>
        {initial
          ? "Отправьте пример или измените текст внизу."
          : "Спросите о функции, связях или плане изменений."}{" "}
        Ответы опираются на код версии <code>{short(snapshot.sha)}</code>.
      </p>
      <div className="ideas">
        {prompts.slice(0, 3).map((p) => (
          <button type="button" key={p.question} onClick={() => ask(p)}>
            {p.question}
            <ArrowUpRight size={16} />
          </button>
        ))}
      </div>
      <Button className="small" onClick={browse}>
        <Search size={15} />
        Искать по файлам и символам
      </Button>
    </div>
  )
}

function Processing({
  run,
  progress,
  edit,
}: {
  run: Run
  progress: Props["progress"]
  edit: () => void
}) {
  const c = progress.counters
  return (
    <div className="processing">
      <div role="status" className="row">
        <LoaderCircle size={16} className="spin" />
        <b>{progress.interrupted ? "Связь прервана. Восстанавливаем ответ…" : progress.label}</b>
      </div>
      {typeof c?.name === "string" && (
        <small>
          {stageNames[c.name] || c.name} · <code>{c.name}</code>
          {typeof c.duration_ms === "number" && ` · ${elapsed(c.duration_ms)}`}
          {typeof c.evidence_count === "number" && ` · источников ${c.evidence_count}`}
        </small>
      )}
      <div className="actions">
        <Cancel path={`/runs/${run.run_id}`} onDone={progress.retry} />
        {progress.interrupted && (
          <>
            <Button className="outline small" onClick={progress.retry}>
              Переподключиться
            </Button>
            <Button className="small" onClick={edit}>
              В редактор
            </Button>
          </>
        )}
      </div>
      {!progress.interrupted && <Notice error={progress.error} retry={progress.retry} />}
    </div>
  )
}

function Found({ question, materials }: { question: string; materials?: unknown }) {
  const { snapshot, open } = useProject()
  const search = useRead<S["Matches"]>(
    !Array.isArray(materials) ? snapshotPath(snapshot.snapshot_id, "/search") : undefined,
    { q: question, limit: 6 },
  )
  const items = Array.isArray(materials) ? (materials as S["SearchHit"][]) : search.data?.items
  return (
    <section className="found">
      <h3>Найденные материалы</h3>
      <small>Без генерации · {scopeText(snapshot.scope)}</small>
      {search.isLoading && <Spinner />}
      <Notice error={search.error} retry={search.refetch} />
      {items?.length === 0 && <p>Совпадений нет. Измените запрос.</p>}
      {items?.map((hit) => (
        <p key={hit.id}>
          {hit.symbol} <EvidenceLink open={open} source={hit} />
        </p>
      ))}
    </section>
  )
}

export function Chat({
  initial,
  progress,
  current,
  conversation,
  input,
  prompt,
  onStarted,
  loading,
  error,
  retry,
}: Props) {
  const { snapshot, go, runs, example, versions, ask } = useProject()
  const session = useSession()
  const request = useSubmit<S["RunCreated"]>(session, "/runs")
  const [draft, setDraft] = useState<Question>({ question: initial || "", mode: "auto" })
  const [picker, showPicker] = useState(false)
  const [notice, showNotice] = useState(false)
  const scroll = useRef<HTMLDivElement>(null)
  const [submitted, setSubmitted] = useState(false)
  const editing = useRef<Question | undefined>(undefined)
  const baseId =
    draft.base ||
    example?.base_snapshot_id ||
    versions.find((v) => v.snapshot_id !== snapshot.snapshot_id)?.snapshot_id
  const comparing = draft.mode === "compare"
  const left = session.quotas.runs?.remaining
  const last = runs.at(-1)
  const busy = !!current || loading || request.busy
  const unavailable = session.capabilities.generator === "disabled"
  const [fallback, setFallback] = useState("")
  const cannotSubmit =
    busy ||
    !draft.question.trim() ||
    draft.question.length > 4000 ||
    (!unavailable && (left === 0 || (comparing && !baseId)))
  useEffect(() => {
    if (prompt && editing.current !== prompt) {
      editing.current = prompt
      setDraft(prompt)
      input.current?.focus()
    }
  }, [prompt, input])
  useEffect(() => {
    if (!last) return
    if (submitted || !scroll.current?.scrollTop) {
      requestAnimationFrame(() => {
        const panel = scroll.current
        const message = panel?.querySelector<HTMLElement>(".exchange:last-child")
        if (panel && message)
          panel.scrollTop +=
            message.getBoundingClientRect().top - panel.getBoundingClientRect().top - 18
      })
    }
    if (last.status === "completed" || last.status === "failed" || last.status === "cancelled")
      setSubmitted(false)
  }, [last?.run_id, last?.status, submitted, last])
  async function send(question: Question, chosen?: string) {
    if (unavailable) {
      setFallback(question.question.trim())
      return
    }
    if (busy || left === 0 || !question.question.trim()) return
    const body: S["RunBody"] = {
      snapshot_id: snapshot.snapshot_id,
      question: question.question.trim(),
      mode: question.mode,
      conversation_id: conversation,
      selected_node_id: chosen || question.selected?.id,
      base_snapshot_id: question.mode === "compare" ? question.base || baseId : undefined,
    }
    const created = await request.send(body)
    if (created) {
      setSubmitted(true)
      setDraft({ mode: "auto", question: "" })
      onStarted(created)
      if (conversation) input.current?.focus({ preventScroll: true })
    }
  }
  function change(patch: Partial<Question>) {
    setDraft((old) => ({ ...old, ...patch }))
    request.reset()
  }
  function original(run: Run): Question {
    const id = run.selected_node_id
    const found = runs.flatMap((r) => r.answer?.choices || []).find((x) => x.id === id)
    const label =
      found?.label ||
      run.answer?.graph?.nodes.find((x) => x.id === id)?.label ||
      "Ранее выбранный символ"
    return {
      question: run.question,
      mode: run.mode,
      selected: id ? { id, label } : undefined,
      base: run.base_snapshot_id || undefined,
    }
  }
  return (
    <section className="panel chat" aria-labelledby="questions">
      <div className="chat-top">
        <h2 id="questions">Вопрос</h2>
        <small title="Остаток вопросов в текущей сессии">
          {left} из {session.limits.runs}
        </small>
        <Button
          className="small"
          disabled={!conversation}
          title="Начать новый диалог в этом снимке"
          onClick={() => go({ snapshot: snapshot.snapshot_id })}
        >
          <MessageSquarePlus size={16} />
          Новый диалог
        </Button>
      </div>
      <div className="thread" ref={scroll} role="region" aria-label="Диалог" tabIndex={0}>
        {loading ? (
          <Spinner />
        ) : error ? (
          <Notice error={error} retry={retry} />
        ) : !runs.length && !fallback ? (
          <PromptList initial={initial} />
        ) : null}
        {runs.map((run) => (
          <article key={run.run_id} className="exchange">
            <div className="bubble">{run.question}</div>
            {run.answer ? (
              <AnswerCard
                run={run}
                answer={run.answer}
                disabled={busy || left === 0 || run !== last}
                choose={(id) => send(original(run), id)}
              />
            ) : run.status === "cancelled" || run.status === "failed" ? (
              <div className="problem">
                <h3>{run.status === "cancelled" ? "Ответ остановлен" : "Ответ прерван"}</h3>
                <Notice problem={run.error} />
                {Array.isArray(run.error?.details?.materials) && (
                  <Found question={run.question} materials={run.error.details.materials} />
                )}
                <div className="actions">
                  <Button
                    disabled={busy || left === 0}
                    className="small outline"
                    onClick={() => send(original(run))}
                  >
                    <RefreshCw size={14} />
                    Повторить
                  </Button>
                  <Button className="small" onClick={() => ask(original(run))}>
                    <Pencil size={14} />
                    Изменить вопрос
                  </Button>
                </div>
              </div>
            ) : (
              <Processing run={run} progress={progress} edit={() => ask(original(run))} />
            )}
          </article>
        ))}
        {fallback && (
          <>
            <Notice>Сервис генерации отключён. Поиск по коду доступен.</Notice>
            <Found question={fallback} />
          </>
        )}
      </div>
      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault()
          if (!cannotSubmit) void send(draft)
        }}
      >
        <Notice error={request.error} />
        {comparing && (
          <div className="compare-select">
            <label>
              Исходная версия
              <select
                aria-label="Исходная версия"
                value={baseId || ""}
                onChange={(e) => change({ base: e.target.value })}
              >
                {!baseId && <option value="">Выберите снимок</option>}
                {versions.map((v) => (
                  <option key={v.snapshot_id} value={v.snapshot_id}>
                    {v.tag || ""} {short(v.sha)} · {scopeText(v.scope)}
                  </option>
                ))}
              </select>
            </label>
            <GitCompareArrows size={16} />
            <div>
              Целевая<code>{short(snapshot.sha)}</code>
            </div>
            {!baseId && (
              <Button
                className="small"
                onClick={() => go({ draft: { url: "https://github.com/" + snapshot.repo } })}
              >
                Импортировать версию
              </Button>
            )}
          </div>
        )}
        {draft.selected && (
          <div className="selected-symbol">
            <Box size={14} />
            <code className="ellipsis">{draft.selected.label}</code>
            <IconButton
              label="Убрать выбранный символ"
              onClick={() => change({ selected: undefined })}
            >
              <X size={15} />
            </IconButton>
          </div>
        )}
        {unavailable ? (
          <p className="muted">Генерация отключена. Доступны поиск по коду и диаграммы.</p>
        ) : (
          left === 0 && (
            <p className="muted">Лимит вопросов исчерпан. История и материалы остаются доступны.</p>
          )
        )}
        <div className="editor">
          <textarea
            aria-label="Текст вопроса"
            ref={input}
            value={draft.question}
            rows={3}
            maxLength={4000}
            placeholder={
              draft.mode === "impact"
                ? "Выберите символ и опишите изменение…"
                : conversation
                  ? "Уточните ответ или задайте новый вопрос…"
                  : "Спросите о коде…"
            }
            onChange={(e) => change({ question: e.target.value })}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                if (!cannotSubmit) void send(draft)
              }
            }}
          />
          <div className="editor-bar">
            <select
              aria-label="Режим"
              title="Режим ответа"
              value={draft.mode}
              onChange={(e) => change({ mode: e.target.value as Mode })}
            >
              {Object.entries(modes).map(([m, label]) => (
                <option key={m} value={m}>
                  {label}
                </option>
              ))}
            </select>
            {!comparing && (
              <Button
                className="small"
                onClick={() => showPicker(true)}
                aria-label="Выбрать символ"
              >
                <Box size={15} />
                <span>Символ</span>
              </Button>
            )}
            {draft.question.length > 3400 && <small>{draft.question.length}/4000</small>}
            <IconButton
              label={unavailable ? "Найти материалы" : "Отправить вопрос"}
              disabled={cannotSubmit}
              className="primary submit"
              type="submit"
            >
              {request.busy ? (
                <LoaderCircle className="spin" size={18} />
              ) : unavailable ? (
                <Search size={18} />
              ) : (
                <ArrowUp size={21} />
              )}
            </IconButton>
          </div>
        </div>
        <div className="privacy-toggle">
          <button type="button" onClick={() => showNotice(true)}>
            {generatorNames[session.capabilities.generator]} · Данные
          </button>
          <span>Shift + Enter для переноса</span>
        </div>
        {session.capabilities.external_generation && <Privacy compact />}
      </form>
      {picker && (
        <SymbolPicker
          close={() => showPicker(false)}
          choose={(item) => {
            change({ selected: item })
            showPicker(false)
            input.current?.focus()
          }}
        />
      )}
      {notice && (
        <Modal close={() => showNotice(false)} title="Обработка вопросов">
          <Privacy />
        </Modal>
      )}
    </section>
  )
}
