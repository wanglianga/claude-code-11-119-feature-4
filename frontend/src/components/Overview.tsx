import { useState } from 'react'
import { api } from '../api'
import type { StateResp } from '../types'
import { actionLabel, badgeClass, statusLabel } from '../labels'

export function Overview({
  state,
  refresh,
  notify,
}: {
  state: StateResp
  refresh: () => void
  notify: (m: string) => void
}) {
  const [busy, setBusy] = useState(false)

  async function run(fn: () => Promise<unknown>) {
    setBusy(true)
    try {
      const r = (await fn()) as { message?: string }
      if (r && r.message) notify(r.message)
      refresh()
    } catch (e) {
      notify(`出错：${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      <div className="grid2">
        {state.roots.map((r) => (
          <div className="card" key={r.id}>
            <h3>
              {r.label}（{r.id}）
            </h3>
            <div className="kv">登记根：{r.path}</div>
            <div className="kv">在册路径：{r.entries} 条</div>
            <div className="kv">隔离区待处理：{r.quarantine} 项</div>
          </div>
        ))}
      </div>

      <div className="card">
        <h3>同步状态</h3>
        <div className="row">
          <span className="badge info">基线 {state.baseline_count} 条</span>
          <span className={state.open_conflicts ? 'badge bad' : 'badge ok'}>
            未解决冲突 {state.open_conflicts}
          </span>
          <span className={state.pending_count ? 'badge warn' : 'badge ok'}>
            仍待办路径 {state.pending_count}
          </span>
          <span className={state.running ? 'badge run' : 'badge'}>
            {state.running ? '有操作执行中' : '空闲'}
          </span>
          <button disabled={busy} onClick={() => run(() => api.scan())}>
            从真实文件重新核算差异
          </button>
          <button
            className="danger"
            disabled={busy || state.running}
            onClick={() => {
              if (confirm('重置将清空两端目录与全部记录并重新生成演示数据，确定？'))
                run(() => api.reset())
            }}
          >
            重置演示数据
          </button>
        </div>
        <div className="kv muted">最近核算：{state.scanned_at}</div>
      </div>

      {state.issues.length > 0 && (
        <div className="card">
          <h3>阻塞与登记提示（{state.issues.length}）</h3>
          <table>
            <tbody>
              {state.issues.map((i, idx) => (
                <tr key={idx}>
                  <td style={{ width: 60 }}>{i.side}端</td>
                  <td style={{ width: 110 }}>
                    <span className={i.kind === 'external' ? 'badge warn' : 'badge bad'}>{i.kind}</span>
                  </td>
                  <td>{i.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="card">
        <h3>仍待办的路径（{state.pending_count}）</h3>
        {state.pending.length === 0 ? (
          <div className="muted">两端已一致，没有待办路径。</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>路径</th>
                <th>待办动作</th>
                <th>原因</th>
              </tr>
            </thead>
            <tbody>
              {state.pending.map((p) => (
                <tr key={p.rel}>
                  <td className="mono">{p.rel}</td>
                  <td>
                    <span className={badgeClass(p.action.startsWith('conflict') ? 'conflict' : p.action === 'blocked' ? 'blocked' : 'pending')}>
                      {actionLabel(p.action)}
                    </span>
                  </td>
                  <td className="muted">{p.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="card">
        <h3>演示场景（所有改动都经过目录适配器）</h3>
        <div className="scenarios">
          {Object.entries(state.scenarios).map(([name, desc]) => (
            <button key={name} disabled={busy} onClick={() => run(() => api.scenario(name))} title={desc}>
              {desc}
            </button>
          ))}
        </div>
      </div>

      <div className="card">
        <h3>最近操作</h3>
        <table>
          <thead>
            <tr>
              <th>操作号</th>
              <th>类型</th>
              <th>状态</th>
              <th>开始</th>
              <th>结束</th>
            </tr>
          </thead>
          <tbody>
            {state.operations.map((o) => (
              <tr key={o.id}>
                <td className="mono">{o.id}</td>
                <td>{o.kind}</td>
                <td>
                  <span className={badgeClass(o.status)}>{statusLabel(o.status)}</span>
                </td>
                <td className="muted">{o.created_at}</td>
                <td className="muted">{o.finished_at ?? '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
