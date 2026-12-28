import type { components } from "./contract"

export type S = components["schemas"]
export type Session = S["SessionInfo"]
export type Example = S["ExampleInfo"]
export type Snapshot = S["SnapshotInfo"]
export type Detail = S["SnapshotDetail"]
export type Run = S["RunInfo"]
export type Mode = S["Mode"]
export type Job = S["JobInfo"]
export type SourceLink = S["Location"]
export type Evidence = S["Evidence"]
export type Definition = S["Definition"]
export type Answer = S["Answer"]
export type Check = S["TestInfo"]
export type Page<T> = { items: T[]; next_cursor: string | null }
export type Tab = "overview" | "source" | "graph" | "changes"

export const modes: Record<Mode, string> = {
  auto: "Авто",
  ask: "Вопрос",
  trace: "Цепочка вызовов",
  impact: "Влияние",
  compare: "Сравнение",
  plan: "План",
}
export const statuses: Record<Answer["status"], string> = {
  answered: "Ответ готов",
  partial: "Частичный ответ",
  insufficient_evidence: "Недостаточно данных",
  needs_clarification: "Нужно уточнение",
}
export const stageNames: Record<string, string> = {
  queued: "В очереди",
  resolve: "Проверяем версию на GitHub",
  download: "Загружаем файлы",
  acquire: "Получаем файлы",
  filter: "Проверяем содержимое",
  parse: "Разбираем код",
  link: "Связываем определения",
  chunk: "Выделяем фрагменты",
  embed: "Готовим поиск",
  validate: "Проверяем ссылки",
  publish: "Сохраняем снимок",
  search: "Ищем определения",
  generate: "Готовим ответ",
  prepare: "Готовим среду",
  prepare_tests: "Проверяем профиль",
  execute: "Запускаем проверки",
  report: "Готовим отчёт",
  search_code: "Ищем в коде",
  read_source: "Читаем исходники",
  get_symbol: "Проверяем символ",
  neighbors: "Ищем связи",
  find_tests: "Проверяем тесты",
  compare_snapshots: "Сравниваем версии",
  get_history: "Запрашиваем коммиты",
  get_overview: "Читаем обзор",
  trace_path: "Прослеживаем вызовы",
}
export const generatorNames: Record<Session["capabilities"]["generator"], string> = {
  extractive: "Статический анализ",
  local: "Локальная модель",
  remote: "Внешняя модель",
  disabled: "Без генерации",
}
export const testStatuses: Record<Check["status"] | S["CheckInfo"]["status"], string> = {
  passed: "Пройдено",
  failed: "Не пройдено",
  skipped: "Пропущено",
  error: "Ошибка",
  no_tests: "Проверок не найдено",
  infra_error: "Ошибка среды",
  timed_out: "Время истекло",
  cancelled: "Отменено",
  queued: "В очереди",
  running: "Выполняется",
}
export const roles: Record<string, string> = {
  implementation: "Реализация",
  test: "Тесты",
  documentation: "Документация",
  example: "Примеры",
  configuration: "Настройки",
  compatibility: "Совместимость",
  interface: "Интерфейсы",
  stub: "Интерфейсы",
  source: "Код",
  other: "Другие файлы",
}
export const kinds: Record<string, string> = {
  file: "Файл",
  module: "Модуль",
  class: "Класс",
  function: "Функция",
  method: "Метод",
  variable: "Переменная",
  constant: "Константа",
  property: "Свойство",
}
export const relations: Record<string, string> = {
  calls: "Вызов",
  imports: "Импорт",
  inherits: "Наследование",
  decorated_by: "Декоратор",
  contains: "Содержит",
  references: "Обращение",
  tests: "Тест",
}

export function running(state?: string) {
  return state === "queued" || state === "running"
}
export function short(sha: string) {
  return sha.slice(0, 8)
}
export function lines(ref: Pick<SourceLink, "start_line" | "end_line">) {
  return ref.start_line === ref.end_line
    ? String(ref.start_line)
    : `${ref.start_line}–${ref.end_line}`
}
export function locationLabel(ref: SourceLink) {
  return `${ref.path}:${lines(ref)}`
}
export function stamp(value: string) {
  return new Date(value).toLocaleString("ru-RU", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  })
}
export function number(value: number) {
  return value.toLocaleString("ru-RU")
}
export function elapsed(ms: number) {
  return ms < 1000 ? `${ms} мс` : `${Number((ms / 1000).toFixed(1)).toLocaleString("ru-RU")} с`
}
export function scopeText(scope?: string | null) {
  return scope || "Весь репозиторий"
}
