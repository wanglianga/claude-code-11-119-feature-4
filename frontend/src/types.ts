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

// ---------------- 三副本身份登记 / 离线重接 ----------------
export interface RegReplica {
  id: string
  label: string
  root_path: string
  status: string // online | offline | retired
  epoch: number
  last_seen: string | null
  baseline_missing: number
  note: string
  updated_at: string
  baseline_count: number
  pending_count: number
}

export interface RegIdentity {
  file_id: string
  origin_replica: string
  current_path: string
  type: string
  live: number
  created_at: string
  updated_at: string
  digest: string | null
}

export interface RegTombstone {
  file_id: string
  path: string
  digest: string | null
  deleted_seq: number
  deleted_by: string
  confirmed_by: string
  checkpoint_seq: number | null
  created_at: string
}

export interface RegCheckpoint {
  seq: number
  status: string
  live_json: string
  cover_seq: number
  building_since: string | null
  published_at: string | null
  note: string
}

export interface RegSessionItem {
  id: string
  session_id: string
  file_id: string | null
  path: string
  verdict: string
  status: string
  digest: string | null
  baseline_digest: string | null
  detail: string
  dedup_key: string | null
  updated_at: string
}

export interface RegConflict {
  id: string
  session_id: string | null
  file_id: string | null
  path: string
  ctype: string
  status: string
  replica: string
  replica_digest: string | null
  registry_state: string
  occupant_id: string | null
  detail: string
  created_at: string
  resolved_at: string | null
}

export interface RegSession {
  id: string
  replica: string
  replica_epoch: number
  mode: string
  status: string
  manifest_range: string
  compared_json: string
  wait_reason: string
  created_at: string
  updated_at: string
  items: RegSessionItem[]
  conflicts: RegConflict[]
  compared: unknown[]
}

export interface RegOverview {
  replicas: RegReplica[]
  identities: RegIdentity[]
  live_count: number
  tombstones: RegTombstone[]
  checkpoints: RegCheckpoint[]
  sessions: RegSession[]
  open_conflicts: RegConflict[]
  max_seq: number
  scenarios: Record<string, string>
}
