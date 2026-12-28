import { useEffect, useRef, useState } from "react"
import {
  ArrowRight,
  ArrowUpRight,
  ArrowLeft,
  CheckCircle2,
  FlaskConical,
  Folder,
  GitBranch,
  GitCommitHorizontal,
  Github,
  ShieldCheck,
  Terminal,
  Globe2,
  LoaderCircle,
} from "lucide-react"
import type { FormEvent } from "react"
import { asProblem, validRepo } from "./api"
import { useList, useSubmit, useProgress } from "./hooks"
import {
  Button,
  Notice,
  Privacy,
  Sha,
  Spinner,
  Cancel,
  useSession,
  useAnnounce,
  External,
} from "./ui"
import { number, scopeText, short, generatorNames, running } from "./types"
import type { Example, S, Job } from "./types"
import type { Go } from "./navigation"

function ExampleCard({ item, go }: { item: Example; go: Go }) {
  const Icon =
    ({ Flask: FlaskConical, Requests: Globe2, Click: Terminal } as const)[
      item.name as "Flask" | "Requests" | "Click"
    ] || GitBranch
  return (
    <button
      type="button"
      className={`example ${item.name.toLowerCase()}`}
      onClick={() => go({ snapshot: item.snapshot_id, example: true })}
    >
      <span className="card-heading">
        <span className="project-icon">
          <Icon size={22} strokeWidth={1.9} />
        </span>
        <b>{item.name}</b>
        <span className="version">{item.tag}</span>
        <ArrowUpRight className="open" size={21} />
      </span>
      <span className="question">{item.question}</span>
      <span className="metadata">
        <GitCommitHorizontal size={16} />
        {short(item.sha)}
        <span>·</span>
        {item.repo}
      </span>
    </button>
  )
}

function ImportForm({
  go,
  initial,
  previous,
}: {
  go: Go
  initial?: S["ImportBody"]
  previous?: S["ProblemDetail"] | null
}) {
  const session = useSession()
  const [url, setUrl] = useState(initial?.url || "")
  const [ref, setRef] = useState(initial?.ref || "")
  const [scope, setScope] = useState(initial?.scope || "")
  const [invalid, mark] = useState(false)
  const [showLast, show] = useState(true)
  const input = useRef<HTMLInputElement>(null)
  const request = useSubmit<S["JobCreated"]>(session, "/imports")
  const problem = request.error ? asProblem(request.error) : showLast ? previous : null
  const limits = session.limits
  const available = session.quotas.imports?.remaining
  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!validRepo(url)) {
      mark(true)
      input.current?.focus()
      return
    }
    const body: S["ImportBody"] = {
      url: url.trim(),
      ref: ref.trim() || null,
      scope: scope.trim() || null,
    }
    const result = await request.send(body)
    if (result) go({ importJob: result.job_id })
  }
  function edit() {
    mark(false)
    show(false)
    request.reset()
  }
  return (
    <section className="import-card" aria-labelledby="import-title">
      <div className="section-title">
        <h2 id="import-title">Открыть свой репозиторий</h2>
        <small>
          Осталось импортов{" "}
          <b>
            {available} из {limits.imports}
          </b>
        </small>
      </div>
      <form className="import" onSubmit={submit} noValidate>
        <label>
          URL на GitHub
          <div className="input-icon">
            <Github size={17} />
            <input
              ref={input}
              value={url}
              type="url"
              required
              spellCheck="false"
              autoComplete="url"
              maxLength={280}
              placeholder="https://github.com/owner/repo"
              aria-invalid={invalid || problem?.field === "url"}
              aria-describedby={invalid ? "url-help" : undefined}
              onChange={(e) => {
                setUrl(e.target.value)
                edit()
              }}
            />
          </div>
        </label>
        <label>
          Версия
          <div className="input-icon">
            <GitBranch size={16} />
            <input
              spellCheck="false"
              value={ref}
              maxLength={255}
              aria-invalid={problem?.field === "ref"}
              onChange={(e) => {
                setRef(e.target.value)
                edit()
              }}
              placeholder="Основная ветка"
              title="Ветка, тег или полный SHA"
            />
          </div>
        </label>
        <label>
          Область анализа
          <div className="input-icon">
            <Folder size={17} />
            <input
              value={scope}
              spellCheck="false"
              maxLength={1024}
              aria-invalid={problem?.field === "scope"}
              onChange={(e) => {
                setScope(e.target.value)
                edit()
              }}
              placeholder="Весь репозиторий"
              title="Один каталог от корня проекта, включая вложенные папки"
            />
          </div>
        </label>
        <Button type="submit" className="primary" disabled={request.busy || available === 0}>
          {request.busy ? <LoaderCircle className="spin" size={17} /> : null}
          {previous?.retryable ? "Повторить импорт" : "Импортировать"}
          <ArrowRight size={17} />
        </Button>
      </form>
      {invalid && (
        <Notice>
          <span id="url-help">
            Введите корневой URL вида https://github.com/owner/repo. Ветку, тег или SHA укажите
            отдельно.
          </span>
        </Notice>
      )}
      <Notice problem={problem} />
      {problem?.code === "AMBIGUOUS_REF" && (
        <div className="row">
          {["refs/heads/", "refs/tags/"].map((kind) => (
            <Button
              className="outline small"
              key={kind}
              onClick={() => {
                setRef(kind + ref)
                edit()
              }}
            >
              {kind + ref}
            </Button>
          ))}
        </div>
      )}
      {available === 0 && (
        <p className="muted">
          Лимит импорта исчерпан. Примеры, готовые снимки и история остаются доступны.
        </p>
      )}
      <div className="form-info">
        <ShieldCheck size={18} />
        <div>
          <p>
            Только публичные проекты. Структурный разбор Python, остальные поддерживаемые форматы
            доступны как текст. Фильтр может пропустить секреты.
          </p>
          <Privacy compact />
          <details>
            <summary>Форматы, ограничения и хранение</summary>
            <p>
              Укажите ветку, тег или SHA. Чтобы разобрать часть проекта, введите путь к каталогу,
              например <code>src/flask</code>. Пустые поля означают основную ветку и весь проект.
            </p>
            <p>
              Python и файлы .pyi разбираются по структуре. Доступен текст Markdown, RST, TXT, JSON,
              YAML, TypeScript, JavaScript, Go и поддерживаемых конфигураций.
            </p>
            <p>
              До {number(limits.max_files)} файлов по {number(limits.file_bytes / 1024)} КиБ,{" "}
              {number(limits.corpus_tokens)} токенов. Архив до {limits.archive_bytes / 1048576} МиБ,
              содержимое до {limits.expanded_bytes / 1048576} МиБ.
            </p>
            <Privacy />
          </details>
        </div>
      </div>
    </section>
  )
}

export function Start({ go, draft }: { go: Go; draft?: S["ImportBody"] }) {
  const examples = useList<Example>("/examples")
  const session = useSession()
  const [licenses, toggle] = useState(false)
  useEffect(() => {
    document.title = "RepoMind · Исследование кода"
  }, [])
  return (
    <main className="wrap landing">
      <section className="hero">
        <div>
          <div className="kicker">
            <span className="dot" /> {generatorNames[session.capabilities.generator]}
          </div>
          <h1>
            Как устроен <em>этот код?</em>
          </h1>
          <p>
            Задайте вопрос о Python-проекте. Проследите цепочку вызовов и проверьте ответ по строкам
            исходника.
          </p>
        </div>
        <img src="/project.svg" width={396} height={206} alt="" />
      </section>
      {draft && <ImportForm go={go} initial={draft} />}
      <section className="samples" aria-labelledby="examples">
        <div className="section-title">
          <h2 id="examples">Готовые примеры</h2>
          <small>Вопрос можно изменить перед отправкой</small>
        </div>
        {examples.isPending ? (
          <Spinner label="Проверяем готовые снимки…" />
        ) : examples.error ? (
          <Notice error={examples.error} retry={examples.refetch} />
        ) : examples.data.length ? (
          <div className="cards">
            {examples.data.map((ex) => (
              <ExampleCard key={ex.snapshot_id} item={ex} go={go} />
            ))}
          </div>
        ) : (
          <p className="muted">Примеры ещё не подготовлены. Можно импортировать свой проект.</p>
        )}
      </section>
      {!draft && <ImportForm go={go} />}
      <footer>
        <span>RepoMind · Только чтение</span>
        {examples.data?.length ? (
          <button type="button" onClick={() => toggle(!licenses)} aria-expanded={licenses}>
            Лицензии примеров
          </button>
        ) : null}
      </footer>
      {licenses && (
        <div className="row licenses">
          {examples.data?.map((ex) => (
            <External key={ex.repo} href={ex.license_url}>
              {ex.name} · {ex.license}
            </External>
          ))}
        </div>
      )}
    </main>
  )
}

export function ImportStatus({ go, id }: { go: Go; id: string }) {
  const path = `/jobs/${id}`
  const state = useProgress(path)
  const job = state.object as Job | undefined
  const c = state.counters
  const ready = job?.status === "succeeded"
  const announce = useAnnounce()
  useEffect(() => {
    if (ready) announce("Импорт завершён. Откройте готовый снимок.")
  }, [ready, announce])
  const active = !job || running(job.status)
  return (
    <main className="wrap import-page">
      <Button className="back" onClick={() => go()}>
        <ArrowLeft size={16} />К проектам
      </Button>
      <section className="import-card">
        <div className="section-title">
          <h1>
            {ready ? (
              <CheckCircle2 size={26} />
            ) : active && !state.error ? (
              <LoaderCircle size={25} className="spin" />
            ) : null}
            {ready
              ? "Импорт завершён"
              : active
                ? "Импорт репозитория"
                : job?.status === "cancelled"
                  ? "Импорт остановлен"
                  : "Импорт не завершён"}
          </h1>
          {ready && job?.snapshot_id && (
            <Button
              className="primary"
              onClick={() => go({ snapshot: job.snapshot_id || undefined })}
            >
              Открыть снимок
              <ArrowRight size={17} />
            </Button>
          )}
        </div>
        {job?.requested && (
          <div className="row version-row">
            <b>{job.requested.url.replace("https://github.com/", "")}</b>
            <GitBranch size={16} />
            {job.requested.ref || "Основная ветка"} <Folder size={15} />
            {scopeText(job.requested.scope)}
            {typeof c?.sha === "string" && <Sha sha={c.sha} />}
          </div>
        )}
        {active && (
          <div role="status" className="row status-line">
            <span>{state.label}</span>
            {job && <Cancel path={path} onDone={state.retry} />}
          </div>
        )}
        {c && (
          <dl className="stats">
            {Object.entries({
              entries: "Объектов",
              admitted: "Принято файлов",
              parsed: "Разобрано",
              skipped: "Пропущено",
              chunks: "Фрагментов",
              vectors: "Векторов",
            }).map(([k, label]) =>
              typeof c[k] === "number" ? (
                <div key={k}>
                  <dt>{label}</dt>
                  <dd>{number(c[k])}</dd>
                </div>
              ) : null,
            )}
          </dl>
        )}
        {active && typeof c?.done === "number" && typeof c?.total === "number" && (
          <progress value={c.done} max={c.total} aria-label="Обработано фрагментов" />
        )}
        {state.interrupted && (
          <p role="status">Связь прервана. Восстанавливаем состояние импорта…</p>
        )}
        <Notice error={state.error} retry={state.retry} />
        {ready && (
          <p className="muted">
            Отчёт о пропусках доступен в обзоре. Открытый снимок закреплён за этим SHA.
          </p>
        )}
      </section>
      {!active && !ready && job?.requested && (
        <ImportForm go={go} initial={job.requested} previous={job.error} />
      )}
    </main>
  )
}
