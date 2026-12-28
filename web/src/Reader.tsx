import { useEffect, useRef } from "react"
import { Compartment, EditorState, StateEffect } from "@codemirror/state"
import {
  Decoration,
  EditorView,
  highlightSpecialChars,
  keymap,
  lineNumbers,
} from "@codemirror/view"
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language"
import { search, searchKeymap } from "@codemirror/search"
import { tags } from "@lezer/highlight"

async function syntax(language: string) {
  switch (language) {
    case "python":
      return (await import("@codemirror/lang-python")).python()
    case "typescript":
      return (await import("@codemirror/lang-javascript")).javascript({ typescript: true })
    case "javascript":
      return (await import("@codemirror/lang-javascript")).javascript()
    case "json":
      return (await import("@codemirror/lang-json")).json()
    case "markdown":
      return (await import("@codemirror/lang-markdown")).markdown()
    default:
      return []
  }
}

const highlights = HighlightStyle.define([
  { tag: [tags.comment, tags.meta], color: "#50635b", fontStyle: "italic" },
  { tag: [tags.keyword, tags.operatorKeyword, tags.modifier], color: "#7739a6", fontWeight: "600" },
  { tag: [tags.number, tags.bool, tags.null, tags.atom], color: "#985106" },
  { tag: [tags.string, tags.regexp, tags.special(tags.string)], color: "#087451" },
  { tag: [tags.typeName, tags.className, tags.namespace], color: "#1a55a0" },
  {
    tag: [
      tags.definition(tags.variableName),
      tags.function(tags.variableName),
      tags.function(tags.propertyName),
    ],
    color: "#155f99",
    fontWeight: "590",
  },
  { tag: [tags.self, tags.special(tags.variableName)], color: "#763bae" },
  { tag: [tags.heading, tags.strong], fontWeight: "700" },
  { tag: tags.link, color: "#1a55a0" },
])
const theme = EditorView.theme({
  "&": { height: "100%", fontSize: "13px", backgroundColor: "#fbfcfb", color: "#203a34" },
  ".cm-scroller": {
    fontFamily: "var(--mono)",
    overflow: "auto",
    lineHeight: "1.75",
    fontVariantLigatures: "none",
  },
  ".cm-content": { paddingBlock: "12px" },
  ".cm-line": { paddingInline: "12px 20px" },
  ".cm-gutters": { color: "#50665d", backgroundColor: "#f2f6f3", borderRight: "1px solid #e4ede7" },
  ".cm-lineNumbers .cm-gutterElement": { padding: "0 11px 0 10px", minWidth: "44px" },
  ".cm-cited": { background: "#fff0bc", boxShadow: "inset 3px 0 #e8ad30" },
  ".cm-panels": { background: "var(--mint)", color: "var(--ink)" },
  ".cm-panel.cm-search": { fontSize: "13px" },
  ".cm-panel.cm-search label": { display: "inline-flex", alignItems: "center", fontSize: "12px" },
  ".cm-panel.cm-search input[type=text]": {
    width: "160px",
    background: "white",
    padding: "5px 8px",
  },
  ".cm-button": {
    background: "white",
    border: "1px solid var(--line)",
    borderRadius: "6px",
    padding: "4px 8px",
  },
})
const phrases = {
  Find: "Найти",
  next: "Далее",
  previous: "Назад",
  all: "Все",
  "match case": "Регистр",
  "by word": "По словам",
  regexp: "Регулярное выражение",
  close: "Закрыть",
  "current match": "Текущее совпадение",
  "on line": "в строке",
  "replaced $ matches": "заменено совпадений $",
  "No matches": "Совпадений нет",
}

type Props = {
  text: string
  language: string
  first: number
  start: number
  end: number
  name: string
  anchor: number
}
export function Reader({ text, language, first, start, end, name, anchor }: Props) {
  const host = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!host.current) return
    const languageSlot = new Compartment()
    const state = EditorState.create({
      doc: text,
      extensions: [
        EditorState.readOnly.of(true),
        EditorView.editable.of(false),
        EditorView.contentAttributes.of({
          tabindex: "0",
          "aria-label": name,
          "aria-readonly": "true",
        }),
        EditorState.tabSize.of(4),
        EditorState.phrases.of(phrases),
        lineNumbers({ formatNumber: (n) => String(first + n - 1) }),
        languageSlot.of([]),
        syntaxHighlighting(highlights),
        highlightSpecialChars(),
        search({ top: true }),
        keymap.of(searchKeymap),
        theme,
      ],
    })
    const last = first + state.doc.lines - 1
    const line = Decoration.line({ class: "cm-cited" })
    const marks = []
    for (let i = Math.max(first, start); i <= Math.min(end, last); i++) {
      marks.push(line.range(state.doc.line(i - first + 1).from))
    }
    const view = new EditorView({ state, parent: host.current })
    const at = Math.min(last, Math.max(first, anchor)) - first + 1
    view.dispatch({
      effects: [
        StateEffect.appendConfig.of(EditorView.decorations.of(Decoration.set(marks))),
        EditorView.scrollIntoView(state.doc.line(at).from, { y: "start", yMargin: 48 }),
      ],
    })
    let active = true
    // A missing language module must never block plain source text.
    void syntax(language)
      .then((ext) => {
        if (active) view.dispatch({ effects: languageSlot.reconfigure(ext) })
      })
      .catch(() => undefined)
    return () => {
      active = false
      view.destroy()
    }
  }, [text, language, first, start, end, name, anchor])
  return <div ref={host} className="reader" />
}
