export const ACTION_LABELS: Record<string, string> = {
  copy_a_to_b: '复制 甲→乙',
  copy_b_to_a: '复制 乙→甲',
  delete_a: '删除甲端',
  delete_b: '删除乙端',
  mkdir_a: '甲端建目录',
  mkdir_b: '乙端建目录',
  conflict_edit_edit: '冲突·双改',
  conflict_edit_delete: '冲突·改删',
  ensure_baseline: '登记基线',
  drop_baseline: '清除基线',
  blocked: '阻塞',
}

export const STATUS_LABELS: Record<string, string> = {
  pending: '待处理',
  in_progress: '进行中',
  staging: '暂存中',
  staged: '已暂存',
  committed: '已提交',
  commit_unknown: '丢响应待核查',
  done: '完成',
  failed: '失败',
  conflict: '冲突待处理',
  cancelled: '已取消',
  aborted: '已中止',
  skipped_stale: '计划过期跳过',
  running: '执行中',
  completed: '完成',
  completed_with_conflicts: '完成(有冲突)',
  completed_with_failures: '完成(有失败)',
  interrupted: '已中断',
  open: '待处理',
  resolved: '已解决',
  quarantined: '隔离中',
  restored: '已恢复',
  purged: '已清除',
  staged_req: '已暂存',
  committed_req: '已提交',
}

export function statusLabel(s: string): string {
  return STATUS_LABELS[s] ?? s
}

export function actionLabel(a: string): string {
  return ACTION_LABELS[a] ?? a
}

export function badgeClass(s: string): string {
  if (['done', 'completed', 'resolved', 'restored'].includes(s)) return 'badge ok'
  if (['failed', 'blocked', 'conflict', 'open', 'completed_with_conflicts', 'completed_with_failures'].includes(s))
    return 'badge bad'
  if (['running', 'in_progress', 'staging', 'staged', 'committed', 'commit_unknown'].includes(s))
    return 'badge run'
  if (['cancelled', 'aborted', 'skipped_stale', 'interrupted', 'purged'].includes(s)) return 'badge warn'
  return 'badge'
}

export function shortDigest(d: string | null | undefined): string {
  return d ? d.slice(0, 10) : '—'
}
