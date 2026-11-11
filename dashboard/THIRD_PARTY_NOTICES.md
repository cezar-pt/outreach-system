# Third-party notices

## Quickly (adapted code)

The dashboard layout and these components are adapted from the Quickly frontend
(<https://github.com/AbdelftahZowail/Quickly>, `frontend/`):

- `src/components/Layout.jsx` (from `components/Layout.jsx` and `components/ui/Sidebar.jsx`)
- `src/components/ui/Button.jsx`, `Card.jsx`, `Field.jsx` (from `Input.jsx`), `FileUploadArea.jsx`
- `src/context.jsx` (toast and confirm patterns from `context/NotificationContext.jsx` and `context/ConfirmContext.jsx`)
- `src/index.css`, `tailwind.config.js` (base styles and the `primary` color convention)
- The campaign tab bar in `src/pages/CampaignDetail.jsx` (from `pages/CampaignDetail.jsx`)

No Quickly fonts, logo, icons or backend code are included.

```
MIT License

Copyright (c) 2025 Quickly Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Bundled npm packages

The built bundle in `dist/` contains code from these packages (versions in
`package-lock.json`), each under the MIT License:

- `react`, `react-dom`, `scheduler` — Copyright (c) Meta Platforms, Inc. and affiliates.
- `react-router`, `react-router-dom`, `@remix-run/router` — Copyright (c) React Training LLC 2015-2019,
  Copyright (c) Remix Software Inc. 2020-2021, Copyright (c) Shopify Inc. 2022-2023.
- `tailwindcss` (generated CSS, including its Preflight reset based on modern-normalize) — Copyright (c) Tailwind Labs, Inc.;
  modern-normalize Copyright (c) Sindre Sorhus.
- `@tailwindcss/forms` (generated CSS) — Copyright (c) Tailwind Labs, Inc.

The full MIT License text is reproduced above; the copyright lines listed here apply to it for each package.
Build tools (`vite`, `@vitejs/plugin-react`, `postcss`, `autoprefixer`) are used only to build and are not
part of `dist/`.
