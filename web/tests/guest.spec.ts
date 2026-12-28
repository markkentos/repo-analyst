import { expect, test } from "@playwright/test"
import type { Page } from "@playwright/test"
import AxeBuilder from "@axe-core/playwright"
import { readFile } from "node:fs/promises"

const sha = "2c1b30d0503cfb064f1cb252e6614a06915a362a"
const base = "7fff56f5172c48b6f3aedf17ee14ef5c2533dfd1"
const btn = (page: Page, name: string) => page.getByRole("button", { name, exact: true })
const field = (page: Page) => page.getByRole("textbox", { name: "Текст вопроса" })
const mobile = (page: Page) => (page.viewportSize()?.width || 1440) < 800
async function panel(page: Page, name: string) {
  if (mobile(page)) await btn(page, name).click()
}
async function open(page: Page) {
  await page.goto("/")
  await expect(page.locator("button.example")).toHaveCount(3)
  await page.locator("button.flask").click()
  await expect(field(page)).toHaveValue("Как запрос попадает в обработчик маршрута?")
  await expect(page.locator(".repo .sha")).toHaveAttribute("title", new RegExp(sha))
}
async function fits(page: Page) {
  const area = await page.evaluate(() => ({
    body: document.body.scrollWidth,
    client: window.innerWidth,
  }))
  expect(area.body).toBeLessThanOrEqual(area.client)
}
async function ask(page: Page, text?: string, mode?: string) {
  const amount = await page.locator(".exchange").count()
  if (mode) await page.getByLabel("Режим", { exact: true }).selectOption(mode)
  if (text) await field(page).fill(text)
  await btn(page, "Отправить вопрос").click()
  await expect(page.locator(".exchange")).toHaveCount(amount + 1)
  await expect(page.locator(".exchange").last().locator(".answer")).toBeVisible()
}
async function importCart(page: Page, ref = "1.0", scope = "src/cart") {
  await page.goto("/")
  await page.getByLabel("URL на GitHub").fill("https://github.com/sample/cart")
  await page.getByLabel("Версия", { exact: true }).fill(ref)
  await page.getByLabel("Область анализа", { exact: true }).fill(scope)
  await btn(page, "Импортировать").click()
}

test.beforeEach(async ({ page }) => {
  page.on("pageerror", (error) => {
    throw error
  })
  page.on("dialog", async (dialog) => {
    await dialog.dismiss()
    throw new Error("Untrusted markup ran")
  })
})

test("guest can follow and return from evidence, continue in English and delete history", async ({
  page,
}) => {
  await open(page)
  await ask(
    page,
    "Как входящий HTTP-запрос доходит до обработчика маршрута во Flask? Всегда ли будет вызвана функция приложения?",
  )
  await expect(page.locator(".answer")).toContainText("preprocess_request")
  await expect(page.locator(".answer")).toContainText("OPTIONS")
  await expect(page.locator(".answer")).toContainText("view_functions")
  await expect(page.locator(".answer")).toContainText("full_dispatch_request")
  await expect(page.locator(".answer")).toContainText("finalize_request")
  await expect(page.locator(".answer")).toContainText("rule.endpoint")
  await expect(page.locator(".answer")).toContainText("только если")
  await fits(page)
  await field(page).fill("Черновик")
  const link = page.locator(".claim .citation").first()
  await link.focus()
  const y = await page.locator(".thread").evaluate((n) => n.scrollTop)
  await link.press("Enter")
  await expect(page.locator(".cm-cited").first()).toBeVisible()
  await expect(page.locator(".file-location")).toContainText("src/flask/app.py:913–920")
  await expect(page.locator(".file-location a")).toHaveAttribute(
    "href",
    `https://github.com/pallets/flask/blob/${sha}/src/flask/app.py#L913-L920`,
  )
  await btn(page, "Контекст").click()
  await expect(page.locator(".cm-cited")).toHaveCount(8)
  await expect(
    page.locator(".cm-cited").filter({ hasText: "self.dispatch_request()" }),
  ).toHaveCount(1)
  await fits(page)
  await btn(page, "Вернуться к ссылке").press("Enter")
  await expect(link).toBeFocused()
  expect(await page.locator(".thread").evaluate((n) => n.scrollTop)).toBe(y)
  await expect(field(page)).toHaveValue("Черновик")
  await ask(page, "Show only the branches there in English.")
  await expect(page.locator(".exchange").last().locator(".claims")).toHaveAttribute("lang", "en")
  await expect(page.locator(".exchange").last().locator(".claims")).toContainText(
    "dispatch_request",
  )
  await expect(page.locator(".repo .sha")).toHaveAttribute("title", new RegExp(sha))
  await page.reload()
  await expect(page.locator(".exchange")).toHaveCount(2)
  await btn(page, "История сессии").click()
  await btn(page, "Удалить диалог").click()
  await btn(page, "Удалить диалог").click()
  await expect(page.locator(".exchange")).toHaveCount(0)
  await page.reload()
  await expect(field(page)).toBeVisible()
  await expect(page.locator(".exchange")).toHaveCount(0)
  await btn(page, "История сессии").click()
  await expect(page.getByRole("dialog")).toContainText("Здесь пока пусто")
})

test("a call edge opens the exact call site and the text steps and exports match", async ({
  page,
}) => {
  await open(page)
  await ask(page, undefined, "trace")
  await btn(page, "Открыть диаграмму").click()
  await expect(page.locator(".edge-label")).toHaveCount(9)
  await fits(page)
  const wire = page.locator(".react-flow__edges svg").last()
  await expect
    .poll(() => wire.evaluate((el) => el.getBoundingClientRect().width))
    .toBeGreaterThan(0)
  const edge = page.getByRole("button", { name: /^Вызов · self\.wsgi_app/ })
  if (mobile(page)) await btn(page, "Показать всю схему").click()
  await edge.click()
  await expect(page.locator(".cm-cited")).toHaveText(
    /return self.wsgi_app\(environ, start_response\)/,
  )
  await expect(page.locator(".file-location a")).toHaveAttribute(
    "href",
    `https://github.com/pallets/flask/blob/${sha}/src/flask/app.py#L1536-L1536`,
  )
  await btn(page, "Вернуться к ссылке").click()
  await expect(edge).toBeFocused()
  await btn(page, "Шаги").click()
  await expect(page.locator(".diagram-steps ol>li")).toHaveCount(9)
  await expect(page.locator(".diagram-steps")).toContainText("rv is None")
  await page.getByRole("button", { name: /^Без точной цели/ }).click()
  await expect(page.locator(".unresolved")).toBeVisible()
  for (const kind of ["JSON", "PNG"]) {
    const waiting = page.waitForEvent("download")
    await btn(page, `Скачать диаграмму ${kind}`).click()
    const file = await waiting
    const bytes = await readFile(await file.path())
    if (kind === "JSON") {
      const data = JSON.parse(bytes.toString())
      expect(data.sha).toBe(sha)
      expect(data.edges).toHaveLength(9)
      expect(data.edges[0].site.start_line).toBe(1536)
      expect(bytes.toString()).not.toContain("snapshot_id")
    } else {
      expect(bytes.subarray(1, 4).toString()).toBe("PNG")
      expect(bytes.readUInt32BE(16)).toBeGreaterThan(1000)
    }
  }
  await page
    .getByRole("button", { name: /^Раскрыть соседей/ })
    .first()
    .click()
  await expect(page.getByLabel("Глубина", { exact: true })).toBeVisible()
  await page.getByLabel("Вид связи").selectOption("calls")
  await btn(page, "Вернуться к исходному центру").click()
  await expect(page.locator(".diagram-steps ol>li")).toHaveCount(9)
})

test("a scoped tag import retains its version and separates filtering, parse failures and exclusions", async ({
  page,
}) => {
  await importCart(page)
  await btn(page, "Открыть снимок").click()
  await expect(page.locator(".repo")).toContainText("src/cart")
  await expect(page.locator(".repo .sha")).toHaveAttribute("title", new RegExp("f{40}"))
  await page.reload()
  await expect(page.locator(".repo")).toContainText("src/cart")
  await expect(btn(page, "Запустить тесты")).toHaveCount(0)
  await panel(page, "Материалы")
  await page.getByRole("button", { name: /Отчёт о пропусках/ }).click()
  await expect(page.getByRole("dialog")).toContainText("broken.py")
  await page.getByRole("button", { name: /Исключены/ }).click()
  await expect(page.getByRole("dialog")).toContainText("SENSITIVE_PATH")
  await page.getByRole("button", { name: /Вне области/ }).click()
  await expect(page.getByRole("dialog")).toContainText("other/hidden.py")
  await page.keyboard.press("Escape")
  await page.getByRole("tab", { name: "Код", exact: true }).click()
  await page.getByRole("searchbox", { name: "Поиск по проекту" }).fill("zz-unknown")
  await expect(page.locator(".browse")).toContainText("Совпадений нет")
  await panel(page, "Вопрос")
  await ask(page, "Where is duplicate defined?")
  await expect(page.locator(".choices button")).toHaveCount(2)
  await page.locator(".choices button").filter({ hasText: "two.py" }).click()
  const last = page.locator(".exchange").nth(1)
  await expect(last.locator(".claims")).toHaveAttribute("lang", "en")
  await expect(last.locator(".claims .citation").first()).toContainText("two.py")
  await last.locator(".claims .citation").first().click()
  await expect(page.locator(".cm-cited")).toHaveText([
    "@wrap",
    "def duplicate():",
    "return 'вторая'",
  ])
  await expect(page.locator(".file-location a")).toHaveAttribute(
    "href",
    /^https:\/\/github\.com\/sample\/cart\/blob\/f{40}\/src\/cart\/two\.py#L3-L5$/,
  )
  await fits(page)
})

test("old lines resolve against the base SHA and a plan targets the current version", async ({
  page,
}) => {
  await open(page)
  await ask(page, "Что изменилось?", "compare")
  await page
    .getByRole("button", { name: /Изменения ·/ })
    .first()
    .click()
  await expect(page.locator(".direction")).toContainText(shortPair(base))
  await page.locator(".changed>summary").first().click()
  const line = page.locator(".diff-row.delete").first()
  const old = await line.locator("span").first().innerText()
  await line.click()
  await expect(page.locator(".file-location a")).toHaveAttribute(
    "href",
    new RegExp(`/${base}/.*#L${old}-L${old}$`),
  )
  await btn(page, "Вернуться к ссылке").click()
  await expect(line).toBeFocused()
  await btn(page, "План адаптации").click()
  await expect(page.getByLabel("Режим", { exact: true })).toHaveValue("plan")
  await ask(page)
  const plan = page.locator(".answer").last()
  await expect(plan).toContainText("Риски и допущения")
  await expect(plan).toContainText("Проверка")
  const waiting = page.waitForEvent("download")
  await plan.getByRole("button", { name: "Скачать Markdown" }).click()
  const file = await waiting
  const body = await readFile(await file.path(), "utf8")
  expect(body).toContain(sha)
  expect(body).not.toContain(base)
  expect(body).not.toContain("conversation_id")
})

function shortPair(value: string) {
  return value.slice(0, 8)
}

test("unsent feedback survives an error and edits replace a rating", async ({ page }) => {
  await open(page)
  await ask(page, "Где определён Flask.dispatch_request?", "ask")
  await btn(page, "Не помогло").click()
  await page.getByLabel("Что можно улучшить?").selectOption("wrong_source")
  await page.getByRole("combobox", { name: "Ссылка", exact: true }).selectOption({ index: 1 })
  const comment = page.getByLabel("Комментарий")
  await comment.fill("Нужна ещё одна строка")
  await page.route("**/feedback", (route) => route.abort(), { times: 1 })
  await btn(page, "Отправить отзыв").click()
  await expect(page.locator(".feedback .notice")).toBeVisible()
  await expect(comment).toHaveValue("Нужна ещё одна строка")
  await btn(page, "Отправить отзыв").click()
  await expect(page.locator(".rating")).toContainText("Отзыв сохранён")
  await btn(page, "Полезно").click()
  await btn(page, "Отправить отзыв").click()
  await expect(page.locator(".rating")).toContainText("Отзыв сохранён")
  await page.reload()
  await expect(btn(page, "Полезно")).toHaveAttribute("aria-pressed", "true")
  await page.getByRole("button", { name: /Гостевая сессия до/ }).click()
  await btn(page, "Завершить и удалить сессию").click()
  await btn(page, "Удалить сессию").click()
  await btn(page, "Начать новую сессию").click()
  await expect(page.locator(".example")).toHaveCount(3)
  await btn(page, "История сессии").click()
  await expect(page.getByRole("dialog")).toContainText("Здесь пока пусто")
})

test("a broken stream sends the cursor and switches to polling on a gap", async ({ page }) => {
  await open(page)
  let attempts = 0
  let cursor = ""
  await page.route("**/runs/*/events", async (route) => {
    attempts++
    if (attempts === 1) {
      await route.fulfill({
        contentType: "text/event-stream",
        body: 'id: 1\nevent: state\ndata: {"status":"queued","stage":"queued"}\n\n',
      })
    } else {
      cursor = route.request().headers()["last-event-id"] || ""
      await route.fulfill({
        status: 410,
        json: {
          error: {
            code: "EVENT_CURSOR_EXPIRED",
            message: "Курсор устарел.",
            retryable: false,
            request_id: "local",
          },
        },
      })
    }
  })
  await ask(page)
  expect(cursor).toBe("1")
  expect(attempts).toBe(2)
  await expect(page.locator(".answer")).toHaveCount(1)
  await expect(page.locator(".chat-top")).toContainText("19 из 20")
})

test("revoked access unmounts answers and the editor on renewal", async ({ page }) => {
  let deny = false
  await page.route(/\/api\/v1\/snapshots\/[\w-]+$/, async (route) => {
    if (deny) {
      await route.fulfill({
        status: 404,
        json: {
          error: {
            code: "NOT_FOUND",
            message: "Объект не найден.",
            retryable: false,
            request_id: "revoked",
          },
        },
      })
      return
    }
    const response = await route.fetch()
    await route.fulfill({ response, json: { ...(await response.json()), access_ttl_seconds: 1 } })
  })
  await open(page)
  await ask(page)
  await page.locator(".claim .citation").first().click()
  await expect(page.locator(".cm-cited").first()).toBeVisible()
  deny = true
  await expect(page.getByRole("alert")).toContainText("Материалы больше недоступны")
  await expect(page.locator(".cm-editor, .answer, .exchange")).toHaveCount(0)
  await btn(page, "К проектам").click()
  await expect(page.locator("button.example")).toHaveCount(3)
})

test("a guest signing out clears other open tabs", async ({ page, context }) => {
  await open(page)
  await ask(page)
  const second = await context.newPage()
  await second.goto("/")
  await second.getByRole("button", { name: /Гостевая сессия до/ }).click()
  await btn(second, "Завершить и удалить сессию").click()
  await btn(second, "Удалить сессию").click()
  for (const tab of [second, page]) {
    await expect(tab.getByRole("heading", { name: "Сессия завершена" })).toBeVisible()
    await expect(tab.locator(".answer, .exchange")).toHaveCount(0)
  }
  await second.close()
})

test("keyboard submission, cancellation and corrected retry", async ({ page }) => {
  await open(page)
  await field(page).press("Enter")
  await btn(page, "Остановить").click()
  await expect(page.locator(".thread")).toContainText("Ответ остановлен")
  await btn(page, "Изменить вопрос").click()
  await expect(field(page)).toHaveValue("Как запрос попадает в обработчик маршрута?")
  await ask(page, "Где объявлен full_dispatch_request?")
  await expect(page.locator(".claims")).toContainText("full_dispatch_request")
})

test("invalid roots and unknown refs are correctable without losing scope", async ({ page }) => {
  await page.goto("/")
  await page.getByLabel("URL на GitHub").fill("https://github.com/sample/cart/tree/main")
  await btn(page, "Импортировать").click()
  await expect(page.getByLabel("URL на GitHub")).toHaveAttribute("aria-invalid", "true")
  await importCart(page, "missing")
  await expect(page.getByLabel("Версия", { exact: true })).toHaveAttribute("aria-invalid", "true")
  await expect(page.getByLabel("Область анализа", { exact: true })).toHaveValue("src/cart")
  await page.getByLabel("Версия", { exact: true }).fill("v1")
  const scope = page.getByLabel("Область анализа", { exact: true })
  await scope.fill("src/missing")
  await btn(page, "Импортировать").click()
  await expect(scope).toHaveAttribute("aria-invalid", "true")
  await expect(scope).toHaveValue("src/missing")
  await expect(btn(page, "Открыть снимок")).toHaveCount(0)
  await scope.fill("src/cart")
  await btn(page, "Импортировать").click()
  await expect(btn(page, "Открыть снимок")).toBeVisible()
})

test("disabled generation offers cited search results without spending a run", async ({ page }) => {
  let submissions = 0
  await page.route("**/api/v1/session", async (route) => {
    const response = await route.fetch()
    const data = await response.json()
    data.capabilities.generator = "disabled"
    await route.fulfill({ response, json: data })
  })
  page.on("request", (req) => {
    if (req.url().endsWith("/runs") && req.method() === "POST") submissions++
  })
  await open(page)
  await field(page).fill("dispatch_request")
  await btn(page, "Найти материалы").click()
  await expect(page.locator(".thread")).toContainText("Сервис генерации отключён")
  await expect(page.locator(".found")).toContainText("dispatch_request")
  await expect(page.locator(".answer")).toHaveCount(0)
  await page.locator(".found .citation").first().click()
  await expect(page.locator(".cm-cited").first()).toBeVisible()
  await expect(page.locator(".file-location a")).toHaveAttribute("href", new RegExp(sha))
  expect(submissions).toBe(0)
})

test("core screens expose accessible names and legible contrast", async ({ page }) => {
  async function check() {
    const report = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
      .analyze()
    const found = report.violations.map((v) => [
      v.id,
      v.nodes.slice(0, 4).map((n) => [n.target, n.failureSummary]),
    ])
    expect.soft(found).toEqual([])
  }
  await page.goto("/")
  await expect(page.locator(".example")).toHaveCount(3)
  await check()
  await open(page)
  await ask(page)
  await check()
  await page.locator(".claim .citation").first().click()
  await expect(page.locator(".cm-cited").first()).toBeVisible()
  await check()
  await btn(page, "Вернуться к ссылке").click()
  await btn(page, "Открыть диаграмму").click()
  await expect(page.locator(".node-name").first()).toBeVisible()
  await check()
})
