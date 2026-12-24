/**
 * Production-only ESM facade for React's automatic JSX runtime.
 *
 * `react/jsx-runtime` ships as CommonJS, which forces Rollup/Terser to emit
 * namespace property lookups (`runtime.jsx(...)`) at JSX call sites instead of
 * mangled local bindings. Re-exporting named ESM bindings lets Rollup/Terser
 * bind and minify JSX calls directly while preserving React's real runtime.
 */
import * as runtime from 'react/jsx-runtime'

export const jsx = runtime.jsx
export const jsxs = runtime.jsxs
export const Fragment = runtime.Fragment
