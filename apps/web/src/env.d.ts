/// <reference types="vite/client" />

/**
 * Ambient types.
 *
 * NOTE: there is deliberately NO `declare module '*.vue'` shim here.
 *
 * A catch-all `*.vue` module declaration makes TypeScript accept *any* `.vue`
 * import, including paths that do not exist, and types every component as
 * `DefineComponent<Record<string, unknown>, …>`. That silently disables prop
 * checking across the whole app and hides missing files (a router entry pointing
 * at a deleted view compiles fine). `vue-tsc` resolves `.vue` files natively, so
 * the shim is unnecessary — and actively harmful.
 *
 * If a plain `tsc` run (no vue-tsc) ever needs the shim, add it to a separate
 * `tooling.d.ts` that is excluded from the app project.
 */

declare module '*.svg' {
  const source: string
  export default source
}

interface ImportMetaEnv {
  /** Vite dev proxy target for /api, /health and /ready (see vite.config.ts). */
  readonly VITE_API_TARGET?: string
  /** Build output directory override used by compose `web-build`. */
  readonly VITE_OUT_DIR?: string
  readonly BASE_URL: string
  readonly MODE: string
  readonly DEV: boolean
  readonly PROD: boolean
  readonly SSR: boolean
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
