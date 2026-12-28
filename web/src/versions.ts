import type { Snapshot } from "./types"
import { scopeText, short } from "./types"

function alternative(a: Snapshot, b: Snapshot) {
  return a.repo === b.repo && a.snapshot_id !== b.snapshot_id
}

export function versionLabel(version: Snapshot, versions: Snapshot[], tag = true) {
  const others = versions.filter(
    (v) => alternative(version, v) && v.sha === version.sha && v.scope === version.scope,
  )
  const name = tag && version.tag ? version.tag + " " : ""
  const description = `${name}${short(version.sha)} · ${scopeText(version.scope)}`
  if (!others.length) return description
  const prefix = short(version.index_version)
  const id = others.some((v) => short(v.index_version) === prefix) ? version.index_version : prefix
  return `${description} · индекс ${id}`
}

export function defaultBase(target: Snapshot, versions: Snapshot[]) {
  // A rollback copy with the same commit and scope is not a new source revision.
  const choices = versions.filter((v) => alternative(target, v))
  const changed = choices.filter((v) => v.sha !== target.sha)
  const sameScope = changed.filter((v) => v.scope === target.scope)
  const aligned = (v: Snapshot) => v.index_version === target.index_version
  return (
    sameScope.find(aligned) ??
    sameScope[0] ??
    changed.find(aligned) ??
    changed[0] ??
    choices.find((v) => v.scope !== target.scope)
  )?.snapshot_id
}
