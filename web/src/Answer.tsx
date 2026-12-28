import { useState } from "react"
import {
  Check,
  CheckCircle2,
  CircleHelp,
  Download,
  GitCompareArrows,
  GitFork,
  ListChecks,
  ThumbsDown,
  ThumbsUp,
} from "lucide-react"
import { exportAnswer, mutate } from "./api"
import { useProject } from "./board"
import { Button, CopyButton, EvidenceLink, External, Notice, useSession } from "./ui"
import {
  elapsed,
  locationLabel,
  modes,
  number,
  short,
  stamp,
  statuses,
  testStatuses,
} from "./types"
import type { Answer, S, Run } from "./types"

const groupNames: Record<string, string> = {
  direct: "Прямые обращения",
  transitive: "Косвенные зависимости",
  tests: "Тесты",
  uncertain: "Возможные связи",
}

function Rating({ run, answer }: { run: Run; answer: Answer }) {
  const session = useSession()
  const [values, set] = useState<Partial<S["FeedbackBody"]>>(run.feedback || {})
  const [open, show] = useState(false)
  const [saved, confirm] = useState(!!run.feedback)
  const [error, setError] = useState<unknown>()
  const [busy, sending] = useState(false)
  function change(patch: Partial<S["FeedbackBody"]>) {
    set((old) => ({ ...old, ...patch }))
    show(true)
    confirm(false)
  }
  async function send() {
    if (!values.rating) return
    sending(true)
    try {
      const data = await mutate<S["FeedbackBody"]>(session, `/runs/${run.run_id}/feedback`, "PUT", {
        ...values,
        comment: values.comment?.trim() || null,
        evidence_id: values.reason === "wrong_source" ? values.evidence_id || null : null,
      })
      set(data)
      show(false)
      confirm(true)
      setError(undefined)
    } catch (error) {
      setError(error)
    } finally {
      sending(false)
    }
  }
  return (
    <div className="rating">
      <div className="actions">
        {(["up", "down"] as const).map((v) => {
          const Icon = v === "up" ? ThumbsUp : ThumbsDown
          return (
            <Button
              key={v}
              className="small"
              aria-pressed={values.rating === v}
              onClick={() => change({ rating: v })}
            >
              <Icon size={14} />
              {v === "up" ? "Полезно" : "Не помогло"}
            </Button>
          )
        })}
        {saved && (
          <small role="status" className="row">
            <Check size={14} />
            Отзыв сохранён
          </small>
        )}
      </div>
      {open && (
        <form
          className="feedback stack"
          onSubmit={(e) => {
            e.preventDefault()
            void send()
          }}
        >
          <label>
            Что можно улучшить?
            <select
              value={values.reason || ""}
              onChange={(e) =>
                change({ reason: (e.target.value || null) as S["FeedbackBody"]["reason"] })
              }
            >
              <option value="">Без уточнения</option>
              {answer.evidence.length > 0 && <option value="wrong_source">Ошибочная ссылка</option>}
              <option value="incorrect_claim">Неверный вывод</option>
              <option value="incomplete">Неполный ответ</option>
              <option value="other">Другое</option>
            </select>
          </label>
          {values.reason === "wrong_source" && answer.evidence.length > 0 && (
            <label>
              Ссылка
              <select
                value={values.evidence_id || ""}
                onChange={(e) => change({ evidence_id: e.target.value })}
              >
                <option value="">Выберите источник</option>
                {answer.evidence.map((item) => (
                  <option key={item.id} value={item.id}>
                    {short(item.sha)} · {locationLabel(item)}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label>
            Комментарий
            <textarea
              rows={3}
              maxLength={1000}
              value={values.comment || ""}
              onChange={(e) => change({ comment: e.target.value })}
            />
          </label>
          <Notice error={error} />
          <div className="actions">
            <Button type="submit" className="primary small" disabled={busy}>
              Отправить отзыв
            </Button>
            <Button className="small" onClick={() => show(false)}>
              Свернуть
            </Button>
          </div>
        </form>
      )}
    </div>
  )
}

function ImpactRoutes({ answer }: { answer: Answer }) {
  const { open } = useProject()
  if (!answer.impact) return null
  return (
    <details>
      <summary>Пути зависимостей · тестов {answer.impact.test_count}</summary>
      {Object.entries(answer.impact.groups).map(([key, paths]) =>
        paths.length ? (
          <div key={key}>
            <h4>{groupNames[key] || key}</h4>
            {paths.map((path) => (
              <div key={path.node} className="impact-path">
                <code>{path.route}</code>
                <div className="citations">
                  {path.edges.map((id) => {
                    const edge = answer.graph?.edges.find((item) => item.id === id)
                    const ref = answer.evidence.find((e) => e.id === edge?.evidence_ids[0])
                    return ref ? (
                      <EvidenceLink key={id} open={open} source={ref} />
                    ) : (
                      <small key={id}>За пределами схемы</small>
                    )
                  })}
                </div>
              </div>
            ))}
          </div>
        ) : null,
      )}
      <small>Без точной цели · {answer.impact.unknown_count}</small>
    </details>
  )
}

export function AnswerCard({
  answer,
  run,
  choose,
  disabled,
}: {
  answer: Answer
  run: Run
  choose: (id: string) => void
  disabled: boolean
}) {
  const { open, graph, compare, tests, snapshot } = useProject()
  const [error, setError] = useState<unknown>()
  const evidence = new Map(answer.evidence.map((e) => [e.id, e]))
  const usage = run.usage
  const russian = /[а-яё]/i.test(run.question)
  const labels = { fact: "Факт", inference: "Вывод", proposal: "Предложение" }
  const StatusIcon = answer.status === "answered" ? CheckCircle2 : CircleHelp
  const comparison = answer.comparison
  const canDraw = !!answer.graph?.nodes.length
  const report = answer.test_report
  const text = [
    answer.goal || run.question,
    snapshot.sha,
    ...answer.claims.map((item) =>
      [item.group, item.text, ...item.evidence_ids.map((id) => evidence.get(id)?.url)]
        .filter(Boolean)
        .join("\n"),
    ),
    ...answer.limitations,
  ].join("\n\n")
  async function save(format: "md" | "json") {
    try {
      setError(undefined)
      await exportAnswer(run.run_id, format)
    } catch (error) {
      setError(error)
    }
  }

  return (
    <div className="answer">
      <div className="answer-head">
        <span className={`tag ${answer.status === "answered" ? "" : "warning"}`}>
          <StatusIcon size={14} />
          {statuses[answer.status]}
        </span>
        <span>{modes[run.effective_mode]}</span>
        {usage.duration_ms !== undefined && usage.duration_ms !== null && (
          <span>{elapsed(usage.duration_ms)}</span>
        )}
      </div>
      {(canDraw || comparison) && (
        <div className="answer-links actions">
          {canDraw && (
            <Button className="small tinted" onClick={() => graph({ run: run.run_id })}>
              <GitFork size={15} />
              Открыть диаграмму
            </Button>
          )}
          {comparison && (
            <Button className="small tinted" onClick={() => compare(run.run_id)}>
              <GitCompareArrows size={16} />
              Изменения · {comparison.total}
            </Button>
          )}
        </div>
      )}
      {comparison && (
        <p className="pair">
          <code>
            {short(comparison.base.sha)} → {short(comparison.target.sha)}
          </code>
        </p>
      )}
      <div className="claims" lang={russian ? "ru" : "en"}>
        {answer.claims.map((claim, i) => (
          <div className="claim" key={i}>
            {claim.group && claim.group !== answer.claims[i - 1]?.group && <h4>{claim.group}</h4>}
            <p>
              <span className={`kind ${claim.kind}`}>
                {russian ? labels[claim.kind] : claim.kind}
              </span>{" "}
              {claim.text}
            </p>
            <div className="citations">
              {claim.evidence_ids.map((id) => {
                const ev = evidence.get(id)
                return ev ? (
                  <EvidenceLink key={id} source={ev} open={open} version={!!comparison} />
                ) : null
              })}
            </div>
            {claim.origin === "static" && (
              <small>{russian ? "Из структуры кода" : "From static analysis"}</small>
            )}
          </div>
        ))}
      </div>
      {answer.limitations.length > 0 && (
        <div className="limits">
          <h4>
            {answer.status === "insufficient_evidence" ? "Чего не хватает" : "Границы ответа"}
          </h4>
          {answer.limitations.map((text, i) => (
            <p key={i} lang={russian ? "ru" : "en"}>
              {text}
            </p>
          ))}
        </div>
      )}
      {answer.follow_up && (
        <p className="follow" lang={russian ? "ru" : "en"}>
          {answer.follow_up}
        </p>
      )}
      {!!answer.choices?.length && (
        <div className="choices stack">
          {answer.choices.map((item) => (
            <button
              type="button"
              className="record"
              key={item.id}
              disabled={disabled}
              onClick={() => choose(item.id)}
            >
              <b>{item.label}</b>
              <small>{locationLabel(item)}</small>
            </button>
          ))}
        </div>
      )}
      {report && (
        <Button className="small outline" onClick={() => tests(report.test_run_id)}>
          <ListChecks size={16} />
          Отчёт · {testStatuses[report.status as S["TestInfo"]["status"]] || report.status}
        </Button>
      )}
      <ImpactRoutes answer={answer} />
      {answer.history && (
        <details>
          <summary>История · {answer.history.path}</summary>
          {answer.history.items.map((c) => (
            <p key={c.sha}>
              <External href={`https://github.com/${snapshot.repo}/commit/${c.sha}`}>
                {short(c.sha)} · {stamp(c.date)}
              </External>{" "}
              {c.message}
            </p>
          ))}
        </details>
      )}
      <div className="answer-files actions">
        <CopyButton
          text={text}
          label={run.effective_mode === "plan" ? "Скопировать план" : "Скопировать ответ"}
          className="small"
        >
          {run.effective_mode === "plan" ? "Скопировать план" : "Копировать"}
        </CopyButton>
        <Button className="small" onClick={() => save("md")} aria-label="Скачать Markdown">
          <Download size={14} />
          MD
        </Button>
        <Button className="small" onClick={() => save("json")} aria-label="Скачать JSON">
          <Download size={14} />
          JSON
        </Button>
      </div>
      <Notice error={error} />
      <details className="run-meta">
        <summary>
          {
            {
              model: "Модель",
              limited: "Ограниченный режим",
              extractive: "Статический анализ",
              system: "Системный ответ",
            }[answer.generation]
          }{" "}
          · источников {answer.evidence.length}
        </summary>
        <p>
          Инструментов {usage.tools} · генераций {usage.generations}. Токены входа{" "}
          {number(usage.input_tokens)}, ответа {number(usage.output_tokens)}.
        </p>
        {usage.microdollars > 0 && (
          <p>
            Стоимость {usage.microdollars / 1000000} {usage.currency}
          </p>
        )}
        <div className="citations">
          {answer.evidence.map((e) => (
            <EvidenceLink key={e.id} open={open} source={e} version={!!comparison} />
          ))}
        </div>
      </details>
      <Rating answer={answer} run={run} />
    </div>
  )
}
