import { describe, expect, it } from "vitest"
import type { Snapshot } from "./types"
import { defaultBase, versionLabel } from "./versions"

const current: Snapshot = {
  repo: "acme/store",
  scope: "",
  snapshot_id: "current",
  sha: "f".repeat(40),
  index_version: "348f9eadfff",
  status: "ready",
  created_at: "2026-01-01",
  tag: "1.0",
  pinned: true,
  imported: false,
  warnings: [],
  admitted: 9,
}
const rollback = { ...current, snapshot_id: "rollback", index_version: "348f9ead555" }
const earlier = { ...current, snapshot_id: "earlier", sha: "a".repeat(40), tag: "0.9" }
const part = { ...current, snapshot_id: "part", scope: "src" }

describe("multiple published index generations", () => {
  it("only labels duplicate versions and handles coinciding short IDs", () => {
    expect(versionLabel(current, [current, part, earlier])).toBe("1.0 ffffffff · Весь репозиторий")
    expect(versionLabel(current, [current, rollback], false)).toBe(
      "ffffffff · Весь репозиторий · индекс 348f9eadfff",
    )
    expect(versionLabel(rollback, [current, rollback])).toContain("348f9ead555")
  })
  it("prefers different source revisions in the same scope and index", () => {
    expect(defaultBase(current, [current, rollback])).toBeUndefined()
    expect(defaultBase(current, [rollback, part])).toBe("part")
    const other = { ...earlier, snapshot_id: "old", index_version: "other" }
    expect(defaultBase(current, [rollback, part, other, earlier])).toBe("earlier")
    expect(defaultBase(current, [{ ...earlier, repo: "acme/other" }])).toBeUndefined()
  })
})
