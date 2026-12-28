import { resolve } from "node:path"
import { pathToFileURL } from "node:url"
import { expect, test } from "@playwright/test"

const recording = pathToFileURL(resolve("../docs/demo/flask.html")).href

test("offline Flask record opens real cited lines without a server", async ({ context, page }) => {
  const unexpected: string[] = []
  page.on("pageerror", (e) => unexpected.push(e.message))
  page.on("request", (req) => {
    if (req.url() !== recording) unexpected.push(req.url())
  })
  await context.setOffline(true)
  await page.goto(recording)
  await expect(page.getByText("Сохранённый разбор")).toBeVisible()
  await expect(page.locator(".clip:visible")).toHaveCount(1)
  await expect(page.locator(".clip")).toHaveCount(7)
  const branch = page.getByRole("link", {
    name: "full_dispatch_request → dispatch_request 916",
  })
  await branch.focus()
  await page.keyboard.press("Enter")
  const hot = page.locator(".clip:visible .hot")
  await expect(hot).toHaveCount(2)
  await expect(hot.first()).toContainText("if rv is None")
  await expect(hot.last()).toContainText("self.dispatch_request()")
  const pick = page.getByRole("link", { name: "app.py 901–902" })
  await pick.click()
  await expect(page.locator(".clip:visible")).toContainText("view_functions[rule.endpoint]")
  await expect(page.getByRole("link", { name: "На GitHub" })).toHaveAttribute(
    "href",
    "https://github.com/pallets/flask/blob/2c1b30d0503cfb064f1cb252e6614a06915a362a/src/flask/app.py#L901-L902",
  )
  const back = page.getByRole("button", { name: "К выбранной ссылке" })
  if ((page.viewportSize()?.width ?? 0) <= 940) {
    await back.click()
    await expect(pick).toBeFocused()
  }
  await expect(page.getByText("Недостаточно данных")).toBeVisible()
  await page.locator("footer summary").click()
  await expect(page.locator("footer pre")).toContainText("Copyright 2010 Pallets")
  expect(await page.evaluate(() => document.body.scrollWidth <= window.innerWidth)).toBe(true)
  expect(unexpected).toEqual([])
})
