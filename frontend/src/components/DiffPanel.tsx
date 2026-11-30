import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { DiffResp } from '../types'
import { actionLabel, badgeClass, shortDigest } from '../labels'

export function DiffPanel({
  notify,
  onStarted,
}: {
  notify: (m: string) => void
  onStarted: (opId: string) => void
}) {
  const [diff, setDiff] = useState<DiffResp | null>(null)
  const [scopeText, setScopeText] = useState('')
  const [mode, setMode] = useState('vault')
  const [faultSrc, setFaultSrc] = useState('')
  const [faultLost, setFaultLost] = useState('')
  const [slowMs, setSlowMs] = useState('')
  const [busy, setBusy] = useState(false)

  const scope = scopeText
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)

  const load = useCallback(async () => {
    try {
      setDiff(await api.diff(scope))
    } catch (e) {
      notify(`核算差异失败：${(e as Error).message}`)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeText])

  useEffect(() => {
    load()
  }, [load])

  async function execute() {
    setBusy(true)
    try {
      const faults: Record<string, unknown> = {}
      if (faultSrc.trim()) faults.source_change = faultSrc.trim()
      if (faultLost.trim()) faults.lost_response = faultLost.trim()
      if (slowMs.trim()) faults.slow_ms = Number(slowMs)
      const r = await api.createOp({ scope, faults, conflict_mode: mode })
      notify(`同步操作 ${r.operation_id} 已启动，下方为逐路径进度`)
      onStarted(r.operation_id)
    } catch (e) {
      notify(`启动失败：${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  const actions = diff?.actions ?? []
  const actionable = actions.filter((a) => a.action !== 'blocked')

  return (
    <div>
      <div className="card">
        <h3>同步范围（留空 = 整棵树；多个前缀用逗号分隔，如 docs,shared）</h3>
        <div className="row">
          <input
            style={{ flex: 1 }}
            value={scopeText}
            onChange={(e) => setScopeText(e.target.value)}
            placeholder="docs, shared/config.ini …"
          />
          <button onClick={load}>重新核算</button>
        </div>
      </div>

      <div className="card">
        <h3>
          差异预览（{actionable.length} 条待执行
          {actions.length !== actionable.length ? `，${actions.length - actionable.length} 条阻塞` : ''}）
          <span className="muted" style={{ fontSize: 12, marginLeft: 8 }}>
            核算于 {diff?.scanned_at ?? '—'}
          </span>
        </h3>
        {actions.length === 0 ? (
          <div className="muted">范围内两端一致，无需同步。</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>路径</th>
                <th>动作</th>
                <th>摘要</th>
                <th>修订 甲/乙</th>
                <th>原因</th>
              </tr>
            </thead>
            <tbody>
              {actions.map((a) => (
                <tr key={a.rel} className={a.action === 'blocked' ? 'rowBlocked' : ''}>
                  <td className="mono">{a.rel}</td>
                  <td>
                    <span
                      className={badgeClass(
                        a.action.startsWith('conflict') ? 'conflict' : a.action === 'blocked' ? 'blocked' : 'pending',
                      )}
                    >
                      {actionLabel(a.action)}
                    </span>
                  </td>
                  <td className="mono">{shortDigest(a.planned_digest)}</td>
                  <td className="mono">
                    {a.rev_a} / {a.rev_b}
                  </td>
                  <td className="muted">{a.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="card">
        <h3>执行</h3>
        <div className="row">
          <label>
            冲突副本方式：
            <select value={mode} onChange={(e) => setMode(e.target.value)}>
              <option value="vault">集中到服务端冲突库（少占两端空间，需经应用取另一版）</option>
              <option value="both_ends">两端保留区各留不可变副本（离开应用也能看，多占空间）</option>
            </select>
          </label>
        </div>
        <details>
          <summary>故障注入（演示用，可留空）</summary>
          <div className="row" style={{ marginTop: 8 }}>
            <input
              value={faultSrc}
              onChange={(e) => setFaultSrc(e.target.value)}
              placeholder="传输中途改源的路径，如 media/notes.txt"
            />
            <input
              value={faultLost}
              onChange={(e) => setFaultLost(e.target.value)}
              placeholder="提交后丢响应的路径，如 readme.md"
            />
            <input
              value={slowMs}
              onChange={(e) => setSlowMs(e.target.value)}
              placeholder="每条路径延时毫秒（慢速演示）"
              style={{ width: 200 }}
            />
          </div>
        </details>
        <div className="row" style={{ marginTop: 8 }}>
          <button className="primary" disabled={busy || actionable.length === 0} onClick={execute}>
            执行同步（{actionable.length} 条路径）
          </button>
        </div>
      </div>
    </div>
  )
}
