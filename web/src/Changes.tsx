import { useState } from "react"
import { ArrowRight, ArrowUpRight, GitCompareArrows, ListChecks, Plus } from "lucide-react"
import { useProject } from "./board"
import { useList } from "./hooks"
import { Button, Notice, Spinner, Sha, EvidenceLink } from "./ui"
import { short, scopeText, roles } from "./types"
import type { S, Run, Snapshot } from "./types"
import "./changes.css"

const names: Record<string, string> = {
  added: "Добавлен",
  deleted: "Удалён",
  modified: "Изменён",
  moved: "Возможный перенос",
  renamed: "Возможное переименование",
  unverified: "Не проверено",
}
const fields: Record<string, string> = {
  parameters: "параметры",
  raises: "исключения",
  signature: "сигнатура",
  decorators: "декораторы",
}
const notes: Record<string, string> = {
  NO_COMMON_SCOPE: "Области не пересекаются. Импортируйте один и тот же каталог в обеих версиях.",
  SCOPE_DIFFERENCE:
    "Области различаются. Сравнение ограничено общей частью деревьев. Пути вне неё не считаются удалёнными.",
  TREE_INCOMPLETE: "Одно из деревьев получено частично. Удаление не подтверждено.",
  FILES_SKIPPED: "Часть файлов не удалось разобрать. Проверьте отчёты об импорте.",
  UNVERIFIED_PATHS: "У части путей есть исключения. Отсутствие содержимого не доказывает удаление.",
  RENAME_SCAN_LIMIT: "Слишком много кандидатов для сопоставления по сходству.",
  DIFF_TRUNCATED: "Длинные различия сокращены. Откройте обе версии для проверки.",
}
type Change = S["ChangeInfo"]

function SymbolDiff({ item }: { item: S["SymbolChange"] }) {
  const { open, ask } = useProject()
  const target = item.target
  return (
    <section className="symbol-change">
      <div className="row">
        <b>{item.name}</b>
        <span className="tag">{names[item.status]}</span>
        {item.potentially_breaking && <span className="tag warning">Риск несовместимости</span>}
      </div>
      {item.ambiguous && (
        <p>Несколько определений. Соответствие между версиями требует проверки.</p>
      )}
      {item.changed_fields.length > 0 && (
        <small>Изменения · {item.changed_fields.map((k) => fields[k] || k).join(", ")}</small>
      )}
      {([item.base, item.target] as const).map((definition, index) =>
        definition ? (
          <div key={index} className="symbol-version">
            <EvidenceLink open={open} source={definition} version />
            {definition.signature && <code>{definition.signature}</code>}
            {definition.decorators.length > 0 && (
              <code>{definition.decorators.map((d) => "@" + d).join(" ")}</code>
            )}
          </div>
        ) : null,
      )}
      {item.tests.length > 0 && (
        <details>
          <summary>Связанные тесты · {item.tests.length}</summary>
          <div className="citations">
            {item.tests.map((test, index) => (
              <EvidenceLink key={index} source={test.site} version open={open} />
            ))}
          </div>
        </details>
      )}
      {target && (
        <Button
          className="small"
          onClick={() =>
            ask({
              mode: "plan",
              selected: target,
              question: `Как адаптировать код к изменениям в ${target.label}? Включи вызывающие места и проверки.`,
            })
          }
        >
          План для символа
          <ArrowUpRight size={14} />
        </Button>
      )}
    </section>
  )
}

function Patch({ change }: { change: Change }) {
  const { open } = useProject()
  return (
    <div className="patch" tabIndex={0} role="region" aria-label={`Различия ${change.path}`}>
      {change.lines.map((line, i) => {
        const removed = line.type === "delete"
        const added = line.type === "add"
        const loc = added ? change.target : change.base
        const n = added ? line.target_line : line.base_line
        const description = removed ? "Удалено" : added ? "Добавлено" : "Контекст"
        return (
          <div key={i}>
            {change.lines[i - 1]?.block !== line.block && (
              <div className="block-info">
                @@ {line.base_line || "·"} → {line.target_line || "·"} @@
              </div>
            )}
            <button
              type="button"
              className={`diff-row ${line.type}`}
              aria-label={`${description}, ${loc ? short(loc.sha) : ""} строка ${n} · ${line.text}`}
              title={`${description} · ${loc ? short(loc.sha) : ""} · ${n}`}
              onClick={() => {
                if (loc && n) open({ ...loc, start_line: n, end_line: n })
              }}
            >
              <span>{line.base_line}</span>
              <span>{line.target_line}</span>
              <span>{removed ? "−" : added ? "+" : " "}</span>
              <code>{line.text || " "}</code>
            </button>
          </div>
        )
      })}
    </div>
  )
}

function FileChange({ change: item }: { change: Change }) {
  const { open } = useProject()
  const [unfold, toggle] = useState(false)
  return (
    <details className="changed" onToggle={(e) => toggle(e.currentTarget.open)}>
      <summary>
        <code>
          {item.old_path && item.old_path !== item.path ? item.old_path + " → " : ""}
          {item.path}
        </code>
        <span className={`tag ${item.status === "unverified" || item.hypothesis ? "warning" : ""}`}>
          {names[item.status]}
        </span>
      </summary>
      {unfold && (
        <div className="change-body">
          {item.hypothesis && (
            <p>
              Сопоставление предположительное.{" "}
              {item.similarity !== null ? `Сходство ${Math.round(item.similarity * 100)} %.` : ""}{" "}
              {item.possible_targets.join(", ")}
            </p>
          )}
          <div className="citations">
            {item.base && <EvidenceLink source={item.base} version open={open} />}
            {item.target && <EvidenceLink source={item.target} version open={open} />}
          </div>
          {item.symbols.length > 0 && (
            <details className="symbol-diffs">
              <summary>Изменённые символы · {item.symbols.length}</summary>
              {item.symbols.map((s, i) => (
                <SymbolDiff key={i} item={s} />
              ))}
            </details>
          )}
          {item.truncated && (
            <p className="muted">
              {item.status === "unverified"
                ? "Сопоставление недоступно."
                : "Фрагмент сокращён. Перейдите к исходникам по ссылкам выше."}
            </p>
          )}
          {item.lines.length > 0 && <Patch change={item} />}
        </div>
      )}
    </details>
  )
}

const order = [
  "compatibility",
  "implementation",
  "test",
  "documentation",
  "example",
  "configuration",
]
function Result({ run, comparison }: { run: Run; comparison: S["Comparison"] }) {
  const { ask } = useProject()
  const changes = useList<Change>(`/runs/${run.run_id}/changes`)
  const [filter, search] = useState("")
  const filtered = changes.data?.filter((item) =>
    [item.path, item.old_path, ...item.symbols.map((s) => s.name)]
      .join(" ")
      .toLowerCase()
      .includes(filter.toLowerCase()),
  )
  const target = changes.data
    ?.filter((item) => ["implementation", "compatibility"].includes(item.category))
    .flatMap((c) => c.symbols)
    .find((s) => s.target)?.target
  return (
    <section className="diff-result">
      <div className="direction">
        <div>
          <small>Исходная</small>
          <Sha sha={comparison.base.sha} />
          <small>{scopeText(comparison.base.scope)}</small>
        </div>
        <ArrowRight size={19} />
        <div>
          <small>Целевая</small>
          <Sha sha={comparison.target.sha} />
          <small>{scopeText(comparison.target.scope)}</small>
        </div>
      </div>
      <p>
        Общая область ·{" "}
        <b>
          {comparison.common_scope === null
            ? "Нет пересечения"
            : scopeText(comparison.common_scope)}
        </b>
      </p>
      {comparison.scope_absence_verified && (
        <p>Отсутствие каталога в целевой версии подтверждено по полному дереву.</p>
      )}
      {comparison.limitations.length > 0 && (
        <div className="limits">
          {comparison.limitations.map((item) => (
            <p key={item}>{notes[item] || item}</p>
          ))}
        </div>
      )}
      {comparison.identical || (!comparison.total && !comparison.incomplete) ? (
        <p className="quiet">Версии в выбранной области совпадают.</p>
      ) : null}
      {changes.isLoading ? (
        <Spinner label="Загружаем различия…" />
      ) : changes.error ? (
        <Notice error={changes.error} retry={changes.refetch} />
      ) : null}
      {comparison.total > 0 && changes.data && (
        <>
          <div className="row spread">
            <h3>Файлы · {comparison.total}</h3>
            <Button
              className="small tinted"
              onClick={() =>
                ask({
                  mode: "plan",
                  selected: target || undefined,
                  question: `Составь план адаптации к изменениям ${target?.label || changes.data[0]?.path || "проекта"} в целевой версии. Укажи места вызовов, риски и тесты.`,
                })
              }
            >
              <ListChecks size={16} />
              План адаптации
            </Button>
          </div>
          <input
            type="search"
            value={filter}
            placeholder="Путь или имя символа"
            aria-label="Фильтр изменений"
            onChange={(e) => search(e.target.value)}
          />
          {!filtered?.length && <p>Совпадений нет. Измените фильтр.</p>}
          {order.map((category) => {
            const entries = filtered?.filter((item) => item.category === category)
            return entries?.length ? (
              <div className="file-group" key={category}>
                <h4>
                  {category === "compatibility"
                    ? "Возможные нарушения совместимости"
                    : roles[category]}{" "}
                  · {entries.length}
                </h4>
                {entries.map((item) => (
                  <FileChange key={item.path} change={item} />
                ))}
              </div>
            ) : null
          })}
        </>
      )}
    </section>
  )
}

function versionName(item: Snapshot) {
  return `${item.tag || ""} ${short(item.sha)} · ${scopeText(item.scope)}`.trim()
}
export default function Changes({ runId }: { runId?: string }) {
  const { snapshot, versions, runs, example, ask, go } = useProject()
  const comparisons = runs.filter((r) => r.answer?.comparison).reverse()
  const run = comparisons.find((r) => r.run_id === runId) || comparisons[0]
  const [base, set] = useState(
    example?.base_snapshot_id ||
      versions.find((v) => v.snapshot_id !== snapshot.snapshot_id)?.snapshot_id,
  )
  const before = versions.find((v) => v.snapshot_id === base)
  return (
    <div className="changes pad">
      <h2>Сравнение версий</h2>
      <div className="diff-controls">
        <label>
          Исходная версия
          <select value={base || ""} onChange={(e) => set(e.target.value)}>
            {!base && <option value="">Выберите версию</option>}
            {versions.map((v) => (
              <option key={v.snapshot_id} value={v.snapshot_id}>
                {versionName(v)}
              </option>
            ))}
          </select>
        </label>
        <div>
          <small>Целевая версия</small>
          <p>{versionName(snapshot)}</p>
        </div>
      </div>
      <div className="actions">
        {base && (
          <Button
            className="primary small"
            onClick={() =>
              ask({
                mode: "compare",
                base,
                question: `Что изменилось между версиями ${before?.tag || short(before?.sha || "")} и ${snapshot.tag || short(snapshot.sha)}?`,
              })
            }
          >
            <GitCompareArrows size={16} />
            Задать вопрос о сравнении
          </Button>
        )}
        <Button
          className="small"
          onClick={() =>
            go({
              draft: { url: "https://github.com/" + snapshot.repo, scope: snapshot.scope || null },
            })
          }
        >
          <Plus size={15} />
          Импортировать версию
        </Button>
      </div>
      {!run && (
        <p className="muted quiet">
          Выберите исходную версию и отправьте вопрос о сравнении. Различия между двумя снимками
          появятся здесь.
        </p>
      )}
      {run?.answer?.comparison && (
        <Result key={run.run_id} run={run} comparison={run.answer.comparison} />
      )}
    </div>
  )
}
