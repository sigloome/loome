// Minimal Node built-in declarations for standalone tsc without node_modules in plugin root.
declare const process: {
  env: Record<string, string | undefined>
}

declare const Buffer: {
  compare(a: Uint8Array, b: Uint8Array): number
}

declare function fetch(
  input: string,
  init?: {
    method?: string
    headers?: Record<string, string>
    body?: string
    signal?: AbortSignal
  }
): Promise<{
  ok: boolean
  status: number
  headers: { forEach(cb: (value: string, key: string) => void): void }
  text(): Promise<string>
  json(): Promise<unknown>
}>

declare module 'node:child_process' {
  export function execFile(
    file: string,
    args: readonly string[],
    options?: { timeout?: number; maxBuffer?: number },
    callback?: (error: Error | null, stdout: string, stderr: string) => void
  ): unknown

  export function spawn(
    command: string,
    args: readonly string[],
    options?: { detached?: boolean; stdio?: 'ignore' | 'inherit' | 'pipe' }
  ): { unref(): void }
}

declare module 'node:fs' {
  export function existsSync(path: string): boolean
}

declare module 'node:fs/promises' {
  export function readFile(path: string, encoding: 'utf8'): Promise<string>
  export function readFile(path: string): Promise<Uint8Array>
  export function readdir(path: string): Promise<string[]>
}

declare module 'node:os' {
  const os: { homedir(): string }
  export default os
}

declare module 'node:path' {
  const path: { join(...paths: string[]): string }
  export default path
}

declare module 'node:util' {
  export function promisify(
    fn: (
      file: string,
      args: readonly string[],
      options?: { timeout?: number; maxBuffer?: number }
    ) => unknown
  ): (
    file: string,
    args: readonly string[],
    options?: { timeout?: number; maxBuffer?: number }
  ) => Promise<{ stdout: string; stderr: string }>
}

declare module 'node:vm' {
  const vm: {
    runInNewContext(
      code: string,
      contextObject?: Record<string, unknown>,
      options?: { filename?: string }
    ): unknown
  }
  export default vm
}
