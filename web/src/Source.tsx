import { useEffect, useMemo, useState } from "react"
import { useQueries } from "@tanstack/react-query"
import {
  ArrowLeft,
  ArrowUp,
  ArrowDown,
  Box,
  FileCode2,
  Folder,
  FolderOpen,
  GitFork,
  History,
  Search,
  SearchCode,
  FileText,
  Rows3,
} from "lucide-react"
import { get, snapshotPath } from "./api"
import { useProject } from "./board"
import { useRead, useList, useDebounce } from "./hooks"
import {
  Button,
  IconButton,
  Notice,
  External,
  Spinner,
  Modal,
  Sha,
  CopyButton,
  EvidenceLink,
} from "./ui"
import { locationLabel, short, stamp, lines, kinds, roles, scopeText } from "./types"
import type { SourceLink, S, Definition, Snapshot } from "./types"
import { Reader } from "./Reader"
import "./source.css"

type FileItem = S["FileInfo"]
type Tree = { files: FileItem[]; children: Map<string, Tree> }
function fileTree(items: FileItem[]) {
  const root: Tree = { files: [], children: new Map() }
  for (const file of items) {
    let node = root
    for (const dir of file.path.split("/").slice(0, -1)) {
      const child: Tree = node.children.get(dir) || { files: [], children: new Map() }
      node.children.set(dir, child)
      node = child
    }
    node.files.push(file)
  }
  return root
}

function FolderRow({
  name,
  child,
  choose,
  level,
}: {
  name: string
  child: Tree
  choose: (item: FileItem) => void
  level: number
}) {
  const [opened, toggle] = useState(false)
  const Icon = opened ? FolderOpen : Folder
  return (
    <li>
      <button
        className="tree-line"
        type="button"
        onClick={() => toggle(!opened)}
        aria-expanded={opened}
      >
        <Icon size={16} />
        {name}
      </button>
      {opened && <TreeList node={child} choose={choose} level={level + 1} />}
    </li>
  )
}
function TreeList({
  node,
  choose,
  level = 0,
}: {
  node: Tree
  choose: (item: FileItem) => void
  level?: number
}) {
  return (
    <ul className={level > 0 && level < 8 ? "tree-items nested" : "tree-items"}>
      {Array.from(node.children, ([name, child]) => (
        <FolderRow key={name} name={name} child={child} choose={choose} level={level} />
      ))}
      {node.files.map((file) => (
        <li key={file.id}>
          <button
            className="tree-line"
            type="button"
            title={file.path}
            onClick={() => choose(file)}
          >
            {file.language === "python" ? <FileCode2 size={16} /> : <FileText size={16} />}
            <span>{file.path.split("/").at(-1)}</span>
            <small>
              {file.reason ? "Только текст · " + file.reason : roles[file.role] || file.role} ·{" "}
              {file.line_count}
            </small>
          </button>
        </li>
      ))}
    </ul>
  )
}

function SymbolResult({ item }: { item: Definition }) {
  const { open, graph, ask } = useProject()
  return (
    <li>
      <button className="record" type="button" onClick={() => open(item)}>
        <b>{item.label}</b>
        <small>
          {kinds[item.kind] || item.kind} · {locationLabel(item)}
        </small>
      </button>
      <div className="actions">
        <IconButton
          label={`Связи ${item.label}`}
          onClick={() => graph({ node: item.id, label: item.label })}
        >
          <GitFork size={16} />
        </IconButton>
        <IconButton
          label={`Влияние изменений ${item.label}`}
          onClick={() =>
            ask({
              mode: "impact",
              question: `Что затронет изменение ${item.label}?`,
              selected: item,
            })
          }
        >
          <Box size={16} />
        </IconButton>
      </div>
    </li>
  )
}

function Browse({ visible, choose }: { visible: boolean; choose: (item: FileItem) => void }) {
  const { snapshot } = useProject()
  const [q, set] = useState("")
  const [mode, pick] = useState<"file" | "symbol" | "search">("file")
  const [limit, more] = useState(40)
  const term = useDebounce(q.trim())
  const path = snapshotPath(snapshot.snapshot_id)
  const files = useList<FileItem>(mode === "file" ? path + "/files" : undefined)
  const symbols = useRead<S["Page_Definition_"]>(
    term && mode === "symbol" ? path + "/symbols" : undefined,
    { q: term, limit: 100 },
  )
  const matches = useRead<S["Matches"]>(term && mode === "search" ? path + "/search" : undefined, {
    q: term,
    limit: 100,
  })
  const tree = useMemo(() => fileTree(files.data || []), [files.data])
  const filtered = files.data?.filter((f) => f.path.toLowerCase().includes(term.toLowerCase()))
  const query = { file: files, symbol: symbols, search: matches }[mode]
  const count =
    mode === "file"
      ? filtered?.length
      : mode === "symbol"
        ? symbols.data?.items.length
        : matches.data?.items.length
  const { open } = useProject()
  return (
    <div className="browse pad" hidden={!visible}>
      <div className="switcher">
        <Button aria-pressed={mode === "file"} onClick={() => pick("file")}>
          Файлы
        </Button>
        <Button aria-pressed={mode === "symbol"} onClick={() => pick("symbol")}>
          Символы
        </Button>
        <Button aria-pressed={mode === "search"} onClick={() => pick("search")}>
          Поиск по коду
        </Button>
      </div>
      <div className="input-icon">
        <Search size={16} />
        <input
          aria-label="Поиск по проекту"
          type="search"
          value={q}
          maxLength={1024}
          spellCheck="false"
          onChange={(e) => {
            set(e.target.value)
            more(40)
          }}
          placeholder={
            mode === "file"
              ? "Имя файла или путь"
              : mode === "symbol"
                ? "Имя функции, класса или модуля"
                : "Запрос или фрагмент кода"
          }
        />
      </div>
      <small>
        Область поиска · {scopeText(snapshot.scope)} · {short(snapshot.sha)}
      </small>
      {query.isLoading && <Spinner label="Ищем в проекте…" />}
      <Notice error={query.error} retry={query.refetch} />
      {term && count === 0 && (
        <p role="status" className="muted quiet">
          Совпадений нет. Измените запрос или выберите другую область анализа.
        </p>
      )}
      {mode === "file" &&
        files.data &&
        (!term ? (
          <TreeList node={tree} choose={choose} />
        ) : (
          <>
            <ul className="record-list">
              {filtered?.slice(0, limit).map((f) => (
                <li key={f.id}>
                  <button className="record" type="button" onClick={() => choose(f)}>
                    <b>{f.path}</b>
                    <small>
                      {f.language} · {roles[f.role] || f.role} · строк {f.line_count}
                    </small>
                  </button>
                </li>
              ))}
            </ul>
            {(count || 0) > limit && (
              <Button className="outline small" onClick={() => more(limit + 50)}>
                Показать ещё
              </Button>
            )}
          </>
        ))}
      {mode !== "file" && !term && (
        <div className="search-help">
          <SearchCode size={32} />
          <p>
            {mode === "symbol"
              ? "Введите часть имени для поиска определения."
              : "Опишите задачу или укажите точное имя из кода."}
          </p>
        </div>
      )}
      {mode === "symbol" && (
        <ul className="record-list">
          {symbols.data?.items.map((s) => (
            <SymbolResult key={s.id} item={s} />
          ))}
        </ul>
      )}
      {mode === "search" && matches.data && (
        <>
          {matches.data.warnings.length > 0 && (
            <p className="muted">Поиск ограничен · {matches.data.warnings.join(", ")}</p>
          )}
          <ul className="record-list">
            {matches.data.items.map((s) => (
              <li key={s.id}>
                <button type="button" className="record" onClick={() => open(s)}>
                  <b>{s.symbol || s.path}</b>
                  <small>
                    {locationLabel(s)} · {roles[s.role] || s.role}
                  </small>
                  <pre className="preview">
                    {s.preview}
                    {s.clipped ? "…" : ""}
                  </pre>
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
      {(symbols.data?.next_cursor || matches.data?.next_cursor) && (
        <p className="muted">Показаны первые 100 совпадений. Уточните запрос.</p>
      )}
    </div>
  )
}

function Log({ source, close }: { source: SourceLink; close: () => void }) {
  const { snapshot } = useProject()
  const [cursor, page] = useState<string>()
  const [since, from] = useState("")
  const commits = useRead<S["Commits"]>(snapshotPath(source.snapshot_id, "/history"), {
    path: source.path,
    since: since ? new Date(since).toISOString() : undefined,
    cursor,
  })
  return (
    <Modal title="История файла" close={close} wide>
      <p>
        {source.path} · до {short(source.sha)}
      </p>
      <p>
        Показаны коммиты для выбранного пути. По одному сообщению нельзя установить первое появление
        кода или мотив автора.
      </p>
      <label className="since">
        Начиная с даты (UTC)
        <input
          type="date"
          value={since}
          onChange={(e) => {
            from(e.target.value)
            page(undefined)
          }}
        />
      </label>
      {commits.isLoading && <Spinner />}
      <Notice error={commits.error} retry={commits.refetch} />
      {commits.data && (
        <>
          <small>
            Просмотрено {commits.data.depth} ·{" "}
            {commits.data.truncated ? "История ограничена" : "Конец выдачи"}
          </small>
          <ul className="record-list">
            {commits.data.items.map((item) => (
              <li key={item.sha}>
                <span>
                  <External href={`https://github.com/${snapshot.repo}/commit/${item.sha}`}>
                    {short(item.sha)} · {stamp(item.date)}
                  </External>
                  <p>{item.message}</p>
                </span>
              </li>
            ))}
          </ul>
          <div className="actions">
            {cursor && <Button onClick={() => page(undefined)}>В начало</Button>}
            {commits.data.next_cursor && (
              <Button
                className="outline"
                onClick={() => page(commits.data?.next_cursor || undefined)}
              >
                Следующая страница
              </Button>
            )}
          </div>
        </>
      )}
    </Modal>
  )
}

function Surroundings({
  source,
  base,
  first,
  last,
  anchor,
}: {
  source: SourceLink
  base: S["Source"]
  first: number
  last: number
  anchor: number
}) {
  const path = snapshotPath(source.snapshot_id, "/source")
  const ranges = []
  for (let n = first; n <= last; n += 120)
    ranges.push({ path: source.path, start_line: n, end_line: Math.min(last, n + 119) })
  const result = useQueries({
    queries: ranges.map((params) => ({
      queryKey: ["get", path, params],
      queryFn: ({ signal }: { signal: AbortSignal }) => get<S["Source"]>(path, params, signal),
      staleTime: 30000,
    })),
  })
  const failed = result.find((r) => r.error)
  if (failed) return <Notice error={failed.error} retry={failed.refetch} />
  if (result.some((r) => !r.data)) return <Spinner label="Читаем строки…" />
  const text = result.map((r) => r.data?.text).join("\n")
  return (
    <Reader
      first={first}
      text={text}
      start={source.start_line}
      end={source.end_line}
      language={base.language}
      anchor={anchor}
      name={`${source.path} · строки ${first}–${last}, выделено ${lines(source)}`}
    />
  )
}

function Fragment({
  source,
  back,
  hasOrigin,
  files,
}: {
  source: SourceLink
  back: () => void
  hasOrigin: boolean
  files: () => void
}) {
  const { snapshot } = useProject()
  const [history, show] = useState(false)
  const [side, reveal] = useState(false)
  const [customRange, expand] = useState<{ first: number; last: number; anchor: number }>()
  const [jump, select] = useState("")
  const endpoint = snapshotPath(source.snapshot_id)
  const main = useRead<S["Source"]>(endpoint + "/source", {
    path: source.path,
    start_line: source.start_line,
    end_line: source.end_line,
  })
  const symbols = useList<Definition>(side ? endpoint + "/symbols" : undefined, {
    path: source.path,
  })
  const file = main.data
  const range = customRange || {
    first: Math.max(1, source.start_line - 10),
    last: Math.min(file?.line_count || source.end_line, source.end_line + 10),
    anchor: source.start_line,
  }
  const base = source.snapshot_id !== snapshot.snapshot_id
  function move(line: number) {
    if (file && line > 0 && line <= file.line_count) {
      expand({
        first: Math.max(1, line - 15),
        last: Math.min(file.line_count, line + 78),
        anchor: line,
      })
      select("")
    }
  }
  return (
    <div className="source-view">
      <div className="source-toolbar">
        <Button className="small" onClick={back}>
          <ArrowLeft size={15} />
          {hasOrigin ? "Вернуться к ссылке" : "К файлам"}
        </Button>
        <div className="actions">
          {hasOrigin && (
            <IconButton label="К дереву файлов" onClick={files}>
              <Folder size={16} />
            </IconButton>
          )}
          <IconButton label="Определения в файле" onClick={() => reveal(true)}>
            <Box size={16} />
          </IconButton>
          <IconButton label="История файла" onClick={() => show(true)}>
            <History size={16} />
          </IconButton>
          {file && <CopyButton text={file.text} label="Скопировать выделенный фрагмент" />}
        </div>
      </div>
      <div className="file-location">
        <div className="row">
          <code>{locationLabel(source)}</code>
        </div>
        <div className="row">
          <small>{base ? "Исходная версия" : "Текущая версия"}</small>
          <Sha sha={source.sha} />
          {file && <External href={file.url}>На GitHub</External>}
        </div>
      </div>
      <Notice error={main.error} retry={main.refetch} />
      {main.isLoading && <Spinner />}
      {file && (
        <>
          <div className="source-controls">
            <Button
              className="small"
              disabled={range.first <= 1}
              onClick={() =>
                expand({
                  ...range,
                  first: Math.max(1, range.first - 60),
                  last: Math.min(range.last, range.first + 419),
                  anchor: Math.max(1, range.first - 60),
                })
              }
            >
              <ArrowUp size={13} />
              Выше
            </Button>
            <Button
              className="small"
              disabled={range.last >= file.line_count}
              onClick={() =>
                expand({
                  ...range,
                  last: Math.min(file.line_count, range.last + 60),
                  first: Math.max(range.first, range.last - 419),
                  anchor: range.last,
                })
              }
            >
              <ArrowDown size={13} />
              Ниже
            </Button>
            <Button
              className="small"
              onClick={() =>
                expand({
                  first: Math.max(1, source.start_line - 24),
                  last: Math.min(file.line_count, source.end_line + 24),
                  anchor: source.start_line,
                })
              }
            >
              <Rows3 size={15} />
              Контекст
            </Button>
            <form
              onSubmit={(e) => {
                e.preventDefault()
                move(Number(jump))
              }}
            >
              <input
                type="number"
                aria-label="Номер строки"
                min={1}
                max={file.line_count}
                placeholder="№"
                value={jump}
                onChange={(e) => select(e.target.value)}
              />
              <Button className="small" type="submit">
                К строке
              </Button>
            </form>
          </div>
          <Surroundings source={source} base={file} {...range} />
          <div className="reader-info">
            <span>
              {file.language} · {roles[file.role] || file.role}
            </span>
            <span>
              Строки {range.first}–{range.last} из {file.line_count}
            </span>
          </div>
        </>
      )}
      {history && <Log source={source} close={() => show(false)} />}
      {side && (
        <Modal title="Определения в файле" close={() => reveal(false)} wide>
          {symbols.isLoading ? (
            <Spinner />
          ) : symbols.error ? (
            <Notice error={symbols.error} retry={symbols.refetch} />
          ) : null}
          {symbols.data?.length === 0 && <p>Для этого файла нет определений.</p>}
          <ul className="record-list" onClick={() => reveal(false)}>
            {symbols.data?.map((item) =>
              base ? (
                <li key={item.id}>
                  <EvidenceLink source={item} version open={(ref) => move(ref.start_line)}>
                    {item.label}
                  </EvidenceLink>
                </li>
              ) : (
                <SymbolResult key={item.id} item={item} />
              ),
            )}
          </ul>
        </Modal>
      )}
    </div>
  )
}

function initial(file: FileItem, snapshot: Snapshot): SourceLink {
  return {
    snapshot_id: snapshot.snapshot_id,
    sha: snapshot.sha,
    path: file.path,
    start_line: 1,
    end_line: Math.min(80, file.line_count),
    url: "",
  }
}

export default function Source({
  source,
  back,
  hasOrigin,
}: {
  source?: SourceLink
  back: () => void
  hasOrigin: boolean
}) {
  const { snapshot, open, browse } = useProject()
  const [loaded, set] = useState(!source)
  useEffect(() => {
    if (!source) set(true)
  }, [source])
  return (
    <>
      {loaded && <Browse visible={!source} choose={(file) => open(initial(file, snapshot))} />}
      {source && (
        <Fragment
          key={source.snapshot_id + ":" + locationLabel(source)}
          source={source}
          back={back}
          hasOrigin={hasOrigin}
          files={browse}
        />
      )}
    </>
  )
}
