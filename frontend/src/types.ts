export interface RootInfo {
  id: string
  label: string
  path: string
  entries: number
  quarantine: number
}

export interface Issue {
  side: string
  rel: string
  kind: string
  message: string
}

export interface DiffAction {
  rel: string
  type: string
  action: string
  reason: string
  planned_digest: string | null
  planned_rev_src: number
  planned_rev_dst: number
  rev_a: number
  rev_b: number
}

export interface OpSummary {
  id: string
  kind: string
  status: string
  created_at: string
  finished_at: string | null
}

export interface StateResp {
  roots: RootInfo[]
  baseline_count: number
  open_conflicts: number
  issues: Issue[]
  pending: DiffAction[]
  pending_count: number
  operations: OpSummary[]
  running: boolean
  scanned_at: string
  scenarios: Record<string, string>
}

export interface DiffResp {
  actions: DiffAction[]
  issues: Issue[]
  scanned_at: string
}

export interface Item {
  id: string
  op_id: string
  seq: number
  rel: string
  type: string
  action: string
  status: string
  planned_digest: string | null
  planned_rev_src: number
  planned_rev_dst: number
  request_id: string | null
  result_rev_src: number | null
  result_rev_dst: number | null
  confirm_src: number
  confirm_dst: number
  error: string | null
  detail: string | null
  updated_at: string
}

export interface OpDetail {
  id: string
  kind: string
  status: string
  scope: string[]
  faults: Record<string, unknown>
  conflict_mode: string
  cancel_requested: number
  log: string[]
  created_at: string
  finished_at: string | null
  items: Item[]
}

export interface Conflict {
  id: string
  rel: string
  ctype: string
  status: string
  mode: string
  baseline_digest: string | null
  a_digest: string | null
  b_digest: string | null
  a_rev: number
  b_rev: number
  a_ref: string | null
  b_ref: string | null
  baseline_ref: string | null
  resolution: string | null
  merged_digest: string | null
  created_at: string
  resolved_at: string | null
  baseline_content?: string | null
  a_content?: string | null
  b_content?: string | null
}

export interface QuarantineRow {
  id: string
  root: string
  root_label: string
  rel: string
  type: string
  digest: string | null
  revision: number
  status: string
  created_at: string
}

export interface TreeEntry {
  rel: string
  type: string
  digest: string | null
  revision: number
  size: number
  updated_at: string
}

export interface RequestRow {
  request_id: string
  root: string
  op: string
  rel: string
  status: string
  expected_revision: number | null
  result_revision: number | null
  digest: string | null
  error: string | null
  created_at: string
  updated_at: string
}
