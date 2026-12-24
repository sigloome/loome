// Shared panel <-> worker contract for wb.fetch proxy.

export interface WbFetchRequest {
  url: string
  method?: string
  headers?: Record<string, string>
  body?: string | null
}

export interface WbFetchResponse {
  status: number
  headers: Record<string, string>
  body: string
  chunkId?: string
  chunkCount?: number
}

export interface WbFetchChunkRequest {
  chunkId: string
  index: number
}

export interface WbFetchChunkResponse {
  chunk: string
}

declare module 'orca' {
  interface PluginRequests {
    'wb.fetch': { input: WbFetchRequest; output: WbFetchResponse }
    'wb.fetch.chunk': { input: WbFetchChunkRequest; output: WbFetchChunkResponse }
  }
}
