import { useState } from "react"
import {
  ArrowRight,
  CircleDot,
  FileText,
  GitFork,
  ListFilter,
  Network,
  ScanSearch,
} from "lucide-react"
import { useProject } from "./board"
import { Button, EvidenceLink, External, Modal } from "./ui"
import { number, roles, scopeText } from "./types"
import type { Detail } from "./types"

const reason: Record<string, string> = {
  SENSITIVE_PATH: "Ключи или локальная конфигурация",
  IGNORED_DIRECTORY: "Служебный каталог",
  NON_REGULAR: "Ссылка или специальный файл",
  GENERATED: "Сгенерированный файл",
  UNSUPPORTED_TYPE: "Формат без поддержки",
  TOO_LARGE: "Превышен размер файла",
  BINARY: "Двоичный файл",
  LFS_POINTER: "Указатель Git LFS",
  DECODE_FAILED: "Ошибка кодировки",
  READ_FAILED: "Ошибка чтения",
  PARSE_ERROR: "Ошибка разбора",
  PARSE_LIMIT: "Превышен лимит разбора",
  EMPTY: "Пустой файл",
  POSSIBLE_SECRET: "Возможный секрет",
  OUTSIDE_SCOPE: "Вне выбранной области",
}
const limits: Record<string, string> = {
  TREE_INCOMPLETE: "Доступна только часть дерева GitHub.",
  FILES_SKIPPED: "Часть файлов не удалось прочитать или разобрать.",
  TEXT_FALLBACK: "Для части кода доступен только текст.",
  VECTOR_UNAVAILABLE: "Векторный поиск недоступен.",
}
const errors = new Set(["TOO_LARGE", "DECODE_FAILED", "READ_FAILED", "PARSE_ERROR", "PARSE_LIMIT"])
function CoverageReport({ snapshot, close }: { snapshot: Detail; close: () => void }) {
  const c = snapshot.coverage
  const [query, filter] = useState("")
  const [category, choose] = useState(c.errors ? "errors" : c.excluded ? "excluded" : "outside")
  const [count, display] = useState(60)
  const rows = c.skips.filter(
    (x) =>
      (x.code === "OUTSIDE_SCOPE" ? "outside" : errors.has(x.code) ? "errors" : "excluded") ===
        category &&
      [x.path, reason[x.code], x.code].join(" ").toLowerCase().includes(query.trim().toLowerCase()),
  )
  return (
    <Modal title="Отчёт о пропусках" close={close} wide>
      <p>
        {scopeText(snapshot.scope)} ·{" "}
        {c.tree_complete ? "Дерево получено полностью" : "Дерево получено частично"}
      </p>
      <dl className="stats">
        {Object.entries({
          Объектов: c.entries,
          Принято: c.admitted,
          Разобрано: c.parsed,
          "Только текст": c.text_only,
        }).map(([label, n]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{number(n)}</dd>
          </div>
        ))}
      </dl>
      <div className="stack">
        <div className="switcher">
          {[
            ["errors", "Ошибки", c.errors],
            ["excluded", "Исключены", c.excluded],
            ["outside", "Вне области", c.outside],
          ].map(([k, label, n]) => (
            <Button
              key={k}
              aria-pressed={category === k}
              onClick={() => {
                choose(String(k))
                display(60)
              }}
            >
              {label} · {n}
            </Button>
          ))}
        </div>
        <div className="input-icon">
          <ListFilter size={16} />
          <input
            type="search"
            aria-label="Фильтр пропусков"
            placeholder="Путь или причина"
            value={query}
            onChange={(e) => {
              filter(e.target.value)
              display(60)
            }}
          />
        </div>
        {rows.length === 0 ? (
          <p className="muted">Нет файлов для выбранного фильтра.</p>
        ) : (
          <ul className="skip-list">
            {rows.slice(0, count).map((row) => (
              <li key={row.path + row.code}>
                <code>{row.path}</code>
                <span>
                  {reason[row.code] || row.code} <small>{row.code}</small>
                </span>
              </li>
            ))}
          </ul>
        )}
        {count < rows.length && (
          <Button className="outline" onClick={() => display(count + 100)}>
            Показать ещё · {rows.length - count}
          </Button>
        )}
      </div>
    </Modal>
  )
}

const entryTypes: Record<string, string> = {
  cli: "Команда",
  executable: "Запуск модуля",
  public_api: "Публичный API",
  callable: "Функция",
}
export function Overview() {
  const { snapshot: s, overview: data, open, graph, browse, example } = useProject()
  const [report, show] = useState(false)
  const c = s.coverage
  if (!data) return null
  return (
    <div className="overview pad">
      <section className="overview-top">
        <div className="row spread">
          <h2>{s.repo}</h2>
          <span className={`tag ${s.status === "partial" ? "warning" : ""}`}>
            {s.status === "partial" ? "Частичный охват" : "Снимок готов"}
          </span>
        </div>
        {data.purpose ? (
          <>
            <p lang="en" className="doc">
              {data.purpose.text}
            </p>
            <div className="row">
              <EvidenceLink open={open} source={data.purpose} />
              {example && <External href={example.license_url}>{example.license}</External>}
            </div>
          </>
        ) : (
          <p className="muted">В выбранной области нет описания проекта.</p>
        )}
      </section>
      <section className="coverage-block">
        <div className="row spread">
          <h3>Охват анализа</h3>
          <Button className="small" onClick={() => show(true)}>
            <FileText size={15} />
            Отчёт о пропусках · {c.skips.length}
          </Button>
        </div>
        <dl className="stats">
          {Object.entries({
            Файлов: c.admitted,
            Разобрано: c.parsed,
            "Символов и файлов": s.nodes,
            Связей: s.edges,
          }).map(([label, n]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{number(n)}</dd>
            </div>
          ))}
        </dl>
        <details>
          <summary>Форматы и ограничения</summary>
          <p>
            {Object.entries(data.roles)
              .map(([k, v]) => `${roles[k] || k} · ${number(v)}`)
              .join(" / ")}
          </p>
          <p>
            {Object.entries(data.languages)
              .map(([k, v]) => `${k} · ${number(v)}`)
              .join(" / ")}
          </p>
          <p>
            Только текст — {c.text_only}. Вне области — {c.outside}. Ошибки — {c.errors}. Без точной
            цели — {number(s.unresolved)} обращений. Поведение при выполнении может отличаться.
          </p>
          {s.warnings.map((x) => (
            <p key={x}>{limits[x] || x}</p>
          ))}
          <p>
            Поиск · {s.channels.join(", ")}. Индекс <code>{s.index_version}</code>.
          </p>
        </details>
      </section>
      <section>
        <div className="row spread">
          <h3>Основные модули</h3>
          <Button className="small" onClick={() => graph({ modules: true })}>
            <Network size={16} />
            Карта модулей
            <ArrowRight size={14} />
          </Button>
        </div>
        {data.modules.length ? (
          <ul className="modules">
            {data.modules.map((m) => (
              <li key={m.id}>
                <button type="button" className="module-btn" onClick={() => open(m)} title={m.path}>
                  <span>
                    <CircleDot size={13} />
                    <code>{m.label}</code>
                  </span>
                  <small>{m.doc || m.path}</small>
                </button>
                <button
                  type="button"
                  className="links-count"
                  onClick={() => graph({ node: m.id, label: m.label })}
                  aria-label={`Показать связи модуля ${m.label}`}
                >
                  <GitFork size={14} />
                  {m.connections}
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted">В этой области нет разобранных модулей Python.</p>
        )}
      </section>
      <section>
        <h3>Точки входа</h3>
        {data.entry_points.length ? (
          <ul className="points">
            {data.entry_points.map((p, i) => (
              <li key={i}>
                <small>{entryTypes[p.entry_kind] || roles[p.entry_kind] || p.entry_kind}</small>
                <EvidenceLink source={p} open={open}>
                  {p.label}
                </EvidenceLink>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted">Точки входа не найдены.</p>
        )}
      </section>
      {data.route.length > 0 && (
        <section>
          <h3>Пример пути вызовов</h3>
          <ol className="route">
            {data.route.map((edge) => (
              <li key={edge.id}>
                <EvidenceLink source={edge.site} open={open}>
                  {edge.expression}
                </EvidenceLink>
                {edge.resolution === "candidate" && (
                  <span className="tag warning">Возможная связь</span>
                )}
              </li>
            ))}
          </ol>
        </section>
      )}
      <Button className="outline" onClick={browse}>
        <ScanSearch size={16} />
        Искать в коде
      </Button>
      {report && <CoverageReport snapshot={s} close={() => show(false)} />}
    </div>
  )
}
