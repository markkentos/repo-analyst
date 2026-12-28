import { useEffect, useState } from "react"
import { ChevronLeft, Play } from "lucide-react"
import { useQueryClient } from "@tanstack/react-query"
import { Button, Modal, Notice, Sha, Spinner, Cancel, useSession, useAnnounce } from "./ui"
import { useList, useSubmit, useRead, useProgress } from "./hooks"
import { elapsed, running, stamp, testStatuses } from "./types"
import type { Job, S, Check } from "./types"
import { useProject } from "./board"
import { snapshotPath, asProblem } from "./api"

function Report({ reportId }: { reportId: string }) {
  const path = `/test-runs/${reportId}`
  const report = useRead<Check>(path)
  const data = report.data
  const jobPath = data && running(data.status) ? `/jobs/${data.job_id}` : undefined
  const progress = useProgress(jobPath)
  const announce = useAnnounce()
  const { refetch } = report
  useEffect(() => {
    if (progress.object && !running(progress.object.status)) void refetch()
  }, [progress.object, refetch])
  useEffect(() => {
    if (data && !running(data.status)) announce(`Проверки завершены. ${testStatuses[data.status]}`)
  }, [data, announce])
  if (!data)
    return report.error ? <Notice error={report.error} retry={report.refetch} /> : <Spinner />
  return (
    <section className="check-report stack">
      <div className="row spread">
        <h3>{testStatuses[data.status]}</h3>
        <Sha sha={data.sha} />
      </div>
      {jobPath ? (
        <div className="row spread">
          <Spinner label={progress.interrupted ? "Восстанавливаем соединение…" : progress.label} />
          <Cancel path={jobPath} onDone={progress.retry} />
        </div>
      ) : (
        <>
          <dl className="stats">
            {Object.entries({
              Собрано: data.collected,
              Выполнено: data.executed,
              Пройдено: data.passed,
              Ошибок: data.failed,
              Пропущено: data.skipped,
            }).map(([label, n]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{n}</dd>
              </div>
            ))}
          </dl>
          <small>
            {data.started_at ? stamp(data.started_at) : "Нет времени запуска"} ·{" "}
            {elapsed(data.duration_ms)} · {data.profile_id}
          </small>
          <ul className="record-list">
            {data.checks.map((item, i) => (
              <li key={i}>
                <code>{item.name}</code>
                <span className={`tag ${item.status === "passed" ? "" : "warning"}`}>
                  {testStatuses[item.status]}
                </span>
                <small>{elapsed(item.duration_ms)}</small>
              </li>
            ))}
          </ul>
          <details>
            <summary>Журнал запуска{data.truncated ? " · сокращён" : ""}</summary>
            <pre className="log">{data.log || "Записей нет."}</pre>
            <a className="external" href={data.log_url} download="repomind-checks.json">
              Скачать журнал JSON
            </a>
          </details>
        </>
      )}
      <Notice error={progress.error} retry={progress.retry} />
      <div className="check-details">
        <small>
          SHA <code>{data.sha}</code>
        </small>
        <small>
          Профиль <code>{data.profile_id}</code> · ревизия <code>{data.revision}</code>
        </small>
        <small>
          Образ <code>{data.image}</code>
        </small>
      </div>
      <p className="muted">
        Это результат отдельных проверок данной версии. Предлагаемые изменения не запускались.
      </p>
    </section>
  )
}

function Approved({ item, start }: { item: S["ProfileInfo"]; start: (id: string) => void }) {
  const session = useSession()
  const { snapshot } = useProject()
  const request = useSubmit<S["TestCreated"]>(session, "/test-runs")
  const left = session.quotas.tests?.remaining
  const client = useQueryClient()
  const denied = request.error && asProblem(request.error).code === "PROFILE_NOT_ALLOWED"
  async function send() {
    const body: S["TestBody"] = { snapshot_id: snapshot.snapshot_id, profile_id: item.profile_id }
    const result = await request.send(body)
    if (result) start(result.test_run_id)
  }
  useEffect(() => {
    if (denied)
      void client.invalidateQueries({
        queryKey: ["list", snapshotPath(snapshot.snapshot_id, "/test-profiles")],
      })
  }, [denied, snapshot.snapshot_id, client])
  return (
    <section className="profile stack">
      <div className="row spread">
        <h3>{item.name}</h3>
        <Sha sha={snapshot.sha} />
      </div>
      <p>{item.purpose}</p>
      <ul className="test-list">
        {item.tests.map((t) => (
          <li key={t}>
            <code>{t}</code>
          </li>
        ))}
      </ul>
      <small>
        Изолированная среда без сети · до {item.limits.wall_seconds} с · {item.limits.memory_mib}{" "}
        МиБ. Осталось запусков {left}.
      </small>
      <Notice error={request.error} />
      {!denied && (
        <div>
          <Button className="primary" disabled={left === 0 || request.busy} onClick={send}>
            <Play size={14} />
            Запустить {item.tests.length} проверки
          </Button>
        </div>
      )}
    </section>
  )
}

export default function Checks({
  profiles,
  close,
  reportId,
}: {
  profiles: S["ProfileInfo"][]
  close: () => void
  reportId?: string
}) {
  const { snapshot } = useProject()
  const [id, choose] = useState(reportId)
  const history = useList<Job>(!id ? "/jobs" : undefined, { kind: "test" })
  const rows = history.data?.filter((item) => item.snapshot_id === snapshot.snapshot_id)
  return (
    <Modal title={id ? "Отчёт о тестах" : "Запуск тестов"} close={close} wide>
      {id ? (
        <>
          <Button className="back small" onClick={() => choose(undefined)}>
            <ChevronLeft size={16} />К профилям и истории
          </Button>
          <Report reportId={id} />
        </>
      ) : (
        <div className="stack">
          {profiles.map((item) => (
            <Approved key={item.profile_id} item={item} start={choose} />
          ))}
          {!profiles.length && <p>Для этой версии нет доступных профилей.</p>}
          <Notice error={history.error} retry={history.refetch} />
          {rows?.length ? (
            <div>
              <h3>Прошлые запуски</h3>
              <ul className="record-list">
                {rows.map((j) => (
                  <li key={j.job_id}>
                    <button
                      className="record"
                      type="button"
                      onClick={() => choose(j.test_run_id || undefined)}
                    >
                      <b>{stamp(j.created_at)}</b>
                      <small>{running(j.status) ? "В процессе" : "Открыть отчёт"}</small>
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>
      )}
    </Modal>
  )
}
