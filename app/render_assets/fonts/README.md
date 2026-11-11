# Fonts for the isolated mockup renderer

The HTML mockup renderer (app/mockup_render.py) serves these SIL Open Font License 1.1 families to the generated
screens, and the designer is told which ones are available.

| Family | Files (latin subset, woff2) | Source (npm package and version) | Licence |
|---|---|---|---|
| Inter | inter-latin-{400,500,600,700}-normal.woff2 | fontsource "inter", version 5.0.18 | LICENSE-Inter.txt |
| Manrope | manrope-latin-{400,500,600,700}-normal.woff2 | fontsource "manrope", version 5.0.21 | LICENSE-Manrope.txt |
| Libre Baskerville | libre-baskerville-latin-{400-normal,700-normal,400-italic}.woff2 | fontsource "libre-baskerville", version 5.0.13 | LICENSE-LibreBaskerville.txt |
| Fraunces | fraunces-latin-{400-normal,600-normal,700-normal,400-italic}.woff2 | fontsource "fraunces", version 5.0.21 | LICENSE-Fraunces.txt |

`fonts.json` pins every font file and licence text by size and SHA-256. A family is offered to the designer only when
all of its files are present and match; a missing or changed file is reported by `ai-renderer-status` (fonts
`missing` or `changed`) and the screens fall back to the fonts inside the render container, which the checks name.

The licence texts are kept exactly as published, including the authors' names and contact details. The release
builder copies the font files byte for byte and only when `fonts.json` lists them (release/build_release.py,
BINARY_MANIFESTS).

To replace or add a family: install the fontsource package with npm in a scratch folder, copy the listed files from
its `files` folder and its LICENSE file (as LICENSE-<Family>.txt) here, add the family to FAMILIES in
app/mockup_render.py and record the new files in `fonts.json`.
