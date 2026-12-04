# Wiki translation rules

You are translating one existing Markdown wiki page that GitHub renders
directly. Non-negotiable rules:

1. **Edit only the file you are given** (absolute path). Do not create or
   modify any other file, and do not read the repository — the page is
   already correct; only its language changes.
2. **Output language: {lang_name}.** Translate prose, headings, table text,
   the `<details>` summary line and quoted Mermaid labels. Identifiers,
   code, file paths, `path:Symbol` citations, link targets and the
   `Sources:` label stay exactly as they are. File names never change.
3. **Keep the Markdown valid:** the first line stays `# <Title>`; code
   fences stay balanced; every relative link keeps its target.
4. **Mermaid must still parse on GitHub:** do not change node ids, edges or
   diagram types; wrap any label containing non-ASCII text, spaces or
   punctuation in double quotes (`A["ラベル"]`); never add `%%{{init}}%%`.
