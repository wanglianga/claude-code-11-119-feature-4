async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(url, init)
  if (!r.ok) {
    let msg = `${r.status}`
    try {
      const j = await r.json()
      msg = j.detail || msg
    } catch {
      /* ignore */
    }
    throw new Error(msg)
  }
  return r.json() as Promise<T>
}

function post<T>(url: string, body?: unknown): Promise<T> {
  return req<T>(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? '{}' : JSON.stringify(body),
  })
}

import type {
  Conflict,
  DiffResp,
  OpDetail,
  OpSummary,
  QuarantineRow,
  RequestRow,
  StateResp,
  TreeEntry,
} from './types'

export const api = {
  state: () => req<StateResp>('/api/state'),
  scan: () => post<DiffResp>('/api/scan'),
  diff: (scope: string[]) =>
    req<DiffResp>(scope.length ? `/api/diff?scope=${encodeURIComponent(scope.join(','))}` : '/api/diff'),
  createOp: (body: { scope: string[]; faults: Record<string, unknown>; conflict_mode: string }) =>
    post<{ operation_id: string }>('/api/operations', body),
  ops: () => req<OpSummary[]>('/api/operations'),
  op: (id: string) => req<OpDetail>(`/api/operations/${id}`),
  cancelOp: (id: string) => post(`/api/operations/${id}/cancel`),
  recoverOp: (id: string) => post(`/api/operations/${id}/recover`),
  conflicts: (status = '') => req<Conflict[]>(`/api/conflicts${status ? `?status=${status}` : ''}`),
  conflict: (id: string) => req<Conflict>(`/api/conflicts/${id}`),
  resolve: (id: string, strategy: string, content?: string) =>
    post(`/api/conflicts/${id}/resolve`, { strategy, content }),
  tree: (root: string) => req<TreeEntry[]>(`/api/adapter/${root}/tree`),
  file: (root: string, path: string) =>
    req<{ rel: string; digest: string; revision: number; size: number; content: string | null }>(
      `/api/adapter/${root}/file?path=${encodeURIComponent(path)}`,
    ),
  write: (root: string, path: string, content: string) =>
    post<{ request_id: string; revision: number }>(`/api/adapter/${root}/write`, { path, content }),
  append: (root: string, path: string, content: string) =>
    post<{ request_id: string; revision: number }>(`/api/adapter/${root}/append`, { path, content }),
  del: (root: string, path: string) =>
    post<{ request_id: string; revision: number }>(`/api/adapter/${root}/delete`, { path }),
  mkdir: (root: string, path: string) =>
    post<{ request_id: string; revision: number }>(`/api/adapter/${root}/mkdir`, { path }),
  requestInfo: (root: string, rid: string) =>
    req<RequestRow>(`/api/adapter/${root}/requests/${encodeURIComponent(rid)}`),
  quarantine: () => req<QuarantineRow[]>('/api/quarantine'),
  restore: (qid: string) => post(`/api/quarantine/${qid}/restore`),
  purge: (qid: string) => post(`/api/quarantine/${qid}/purge`),
  scenario: (name: string) => post<{ message: string; operation_id?: string }>(`/api/demo/scenario/${name}`),
  reset: () => post('/api/demo/reset'),
}
