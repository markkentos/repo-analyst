import { Component, useEffect, useRef, useState, createContext, useContext, useId } from "react"
import type { ReactNode, ButtonHTMLAttributes } from "react"
import {
  AlertCircle,
  Check,
  Copy,
  ExternalLink,
  GitCommitHorizontal,
  LoaderCircle,
  RefreshCw,
  X,
} from "lucide-react"
import { asProblem, mutate } from "./api"
import { short, locationLabel } from "./types"
import type { Session, S, SourceLink } from "./types"

export const Announcement = createContext<(text: string) => void>(() => {})
export class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  override render() {
    return this.state.failed ? (
      <div className="pad">
        <Notice retry={() => window.location.reload()}>
          Не удалось открыть этот раздел. Проверьте подключение и перезагрузите страницу.
          Отправленные вопросы сохраняются в истории сессии.
        </Notice>
      </div>
    ) : (
      this.props.children
    )
  }
}
export const useAnnounce = () => useContext(Announcement)
export const Guest = createContext<Session | null>(null)
export function useSession() {
  const guest = useContext(Guest)
  if (!guest) throw new Error("Missing session")
  return guest
}
export function Button({
  className = "",
  children,
  type = "button",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button type={type} className={`button ${className}`} {...props}>
      {children}
    </button>
  )
}
export function IconButton({
  label,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { label: string }) {
  return (
    <Button
      aria-label={label}
      title={label}
      {...props}
      className={`icon ${props.className || ""}`}
    />
  )
}
export function CopyButton({
  text,
  label = "Скопировать",
  children,
  className = "",
}: {
  text: string
  label?: string
  children?: ReactNode
  className?: string
}) {
  const [copied, mark] = useState(false)
  const announce = useAnnounce()
  useEffect(() => {
    if (copied) {
      const timer = setTimeout(() => mark(false), 1800)
      return () => clearTimeout(timer)
    }
  }, [copied])
  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      mark(true)
      announce("Скопировано в буфер обмена")
    } catch {
      announce("Браузер заблокировал копирование. Выделите текст вручную.")
    }
  }
  return (
    <Button
      onClick={copy}
      className={`${children ? "" : "icon"} ${className}`}
      title={label}
      aria-label={label}
    >
      {children}
      {copied ? <Check size={15} /> : <Copy size={15} />}
    </Button>
  )
}
export function Sha({ sha }: { sha: string }) {
  return (
    <CopyButton text={sha} label={`Скопировать полный SHA ${sha}`} className="sha">
      <GitCommitHorizontal size={16} />
      <code>{short(sha)}</code>
    </CopyButton>
  )
}
export function External({
  href,
  children,
  className = "",
}: {
  href: string
  children: ReactNode
  className?: string
}) {
  if (!href.startsWith("https://github.com/")) return <span>{children}</span>
  return (
    <a className={`external ${className}`} rel="noreferrer noopener" href={href} target="_blank">
      {children}
      <ExternalLink size={14} aria-hidden="true" />
      <span className="sr"> в новой вкладке</span>
    </a>
  )
}
export function EvidenceLink({
  source,
  open,
  version,
  children,
}: {
  source: SourceLink
  open: (loc: SourceLink) => void
  version?: boolean
  children?: ReactNode
}) {
  return (
    <button
      type="button"
      className="citation"
      title={`${source.sha} · ${locationLabel(source)}`}
      onClick={() => open(source)}
    >
      {version && <b>{short(source.sha)}</b>}
      {children || <bdi>{locationLabel(source)}</bdi>}
    </button>
  )
}
export function Spinner({ label = "Загружаем данные…" }: { label?: string }) {
  return (
    <div role="status" className="spinner">
      <LoaderCircle className="spin" size={18} />
      {label}
    </div>
  )
}
export function Notice({
  error,
  problem,
  retry,
  children,
}: {
  error?: unknown
  problem?: S["ProblemDetail"] | null
  retry?: () => void
  children?: ReactNode
}) {
  if (!error && !problem && !children) return null
  const p = problem || (error ? asProblem(error) : null)
  return (
    <div role="alert" className="notice">
      <AlertCircle size={17} />
      <div>
        {p && (
          <>
            <strong>{p.message}</strong>
            {p.code === "REPOSITORY_UNAVAILABLE" && (
              <p>Проверьте адрес и убедитесь, что проект публичный.</p>
            )}
            {p.code === "REF_NOT_FOUND" && (
              <p>Проверьте название ветки или тега. Можно вставить SHA целиком.</p>
            )}
            {p.code === "SCOPE_NOT_FOUND" && (
              <p>Укажите путь к существующему каталогу от корня проекта.</p>
            )}
            {p.code === "IMPORT_LIMIT_EXCEEDED" && (
              <p>
                Выберите отдельный каталог.{" "}
                {p.details?.limit ? `Предел — ${String(p.details.limit)}.` : ""}
              </p>
            )}
            {p.code === "NO_INDEXABLE_FILES" && (
              <p>
                Подходят Python, Markdown, RST, TXT, JSON, YAML, TypeScript, JavaScript и Go.{" "}
                {p.details?.counts && typeof p.details.counts === "object"
                  ? Object.entries(p.details.counts)
                      .map(([k, v]) => `${k} × ${String(v)}`)
                      .join(", ")
                  : null}
              </p>
            )}
            {p.code === "QUOTA_EXHAUSTED" && (
              <p>История доступна до конца сессии. Проверьте остаток в меню гостя.</p>
            )}
            {p.code === "PROVIDER_UNAVAILABLE" && (
              <p>Поиск в коде доступен. Повторите вопрос позже.</p>
            )}
            {p.retry_after ? <p>Повторите через {p.retry_after} с.</p> : null}
            {p.request_id && (
              <small>
                Код обращения <code>{p.request_id}</code>
              </small>
            )}
          </>
        )}
        {children}
        {retry && (
          <Button onClick={retry} className="outline small">
            <RefreshCw size={14} />
            Повторить
          </Button>
        )}
      </div>
    </div>
  )
}
export function Modal({
  title,
  close,
  children,
  wide = false,
}: {
  title: string
  close: () => void
  children: ReactNode
  wide?: boolean
}) {
  const el = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const dialog = el.current
    if (!dialog) return
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog
      className={wide ? "wide" : ""}
      ref={el}
      aria-labelledby={id}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onClick={(e) => {
        if (e.target === el.current) close()
      }}
    >
      <div className="dialog-inner">
        <header>
          <h2 id={id}>{title}</h2>
          <IconButton label="Закрыть" onClick={close}>
            <X size={20} />
          </IconButton>
        </header>
        <div className="dialog-body">{children}</div>
      </div>
    </dialog>
  )
}

export function Cancel({ path, onDone }: { path: string; onDone: () => void }) {
  const session = useSession()
  const [error, setError] = useState<unknown>()
  const [busy, setBusy] = useState(false)
  async function cancel() {
    setBusy(true)
    try {
      await mutate(session, path + "/cancel", "POST")
      onDone()
    } catch (error) {
      setError(error)
      onDone()
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <Button className="outline small" disabled={busy} onClick={cancel}>
        Остановить
      </Button>
      <Notice error={error} />
    </>
  )
}

export function Privacy({ compact = false }: { compact?: boolean }) {
  const { capabilities: c } = useSession()
  return (
    <div className="privacy">
      <p>
        {c.generator === "remote"
          ? "Внешняя модель получает вопрос, контекст диалога и нужные фрагменты кода."
          : c.generator === "local"
            ? "Локальная модель получает вопрос, контекст и фрагменты кода."
            : "Текст и код остаются на сервере RepoMind. Внешняя генерация отключена."}{" "}
        {compact ? "" : "Поисковый индекс строится локально. "}Сессия на 24 часа. Удаление через
        меню гостя.
      </p>
      {!compact && (
        <p>
          Очистка после 24 часов без активности, проверка каждые 15 минут. Общие фрагменты хранятся
          до удаления последней ссылки.
        </p>
      )}
    </div>
  )
}
