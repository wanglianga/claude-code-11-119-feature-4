import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { OpDetail, OpSummary } from '../types'
import { actionLabel, badgeClass, statusLabel } from '../labels'

export function OperationsPanel({
  focus,
  notify,
  refresh,
}: {
  focus: string | null
  notify: (m: string) => void
  refresh: () => void
}) {
  const [ops, setOps] = useState<OpSummary[]>([])
  const [cur, setCur] = useState<OpDetail | null>(null)

  const load = useCallback(async () => {
    setOps(await api.ops())
  }, [])

  useEffect(() => {
    load()
    const t = setInterval(load, 2000)
    return () => clearInterval(t)
  }, [load])

  useEffect(() => {
    if (focus) open(focus)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focus])

  useEffect(() => {
    if (!cur || cur.status !== 'running') return
    const t = setInterval(() => open(cur.id, true), 1000)
    return () => clearInterval(t)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cur?.id, cur?.status])

  async function open(id: string, quiet = false) {
    try {
      setCur(await api.op(id))
    } catch (e) {
      if (!quiet) notify((e as Error).message)
    }
  }

  async function act(fn: () => Promise<unknown>, msg: string) {
    try {
      await fn()
      notify(msg)
      if (cur) open(cur.id, true)
      load()
      refresh()
    } catch (e) {
      notify(`失败：${(e as Error).message}`)
    }
  }

  return (
    <div>
      <div className="card">
        <h3>操作记录</h3>
        <table>
          <thead>
            <tr>
              <th>操作号</th>
              <th>类型</th>
              <th>状态</th>
              <th>开始</th>
              <th>结束</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {ops.map((o) => (
              <tr key={o.id}>
                <td className="mono">{o.id}</td>
                <td>{o.kind}</td>
                <td>
                  <span className={badgeClass(o.status)}>{statusLabel(o.status)}</span>
                </td>
                <td className="muted">{o.created_at}</td>
                <td className="muted">{o.finished_at ?? '—'}</td>
                <td>
                  <button onClick={() => open(o.id)}>明细</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {cur && (
        <div className="card">
          <h3>
            操作 {cur.id}
            <span className={badgeClass(cur.status)} style={{ marginLeft: 8 }}>
              {statusLabel(cur.status)}
            </span>
          </h3>
          <div className="row">
            {cur.status === 'running' && (
              <button className="danger" onClick={() => act(() => api.cancelOp(cur.id), '已请求取消')}>
                取消（已完成的路径保留，剩余留作待办）
              </button>
            )}
            {['interrupted', 'cancelled', 'completed_with_failures'].includes(cur.status) && (
              <button
                className="primary"
                onClick={() => act(() => api.recoverOp(cur.id), '已从同一操作事实恢复执行')}
              >
                从同一操作事实恢复继续
              </button>
            )}
            <span className="muted">
              范围：{cur.scope.length ? cur.scope.join(', ') : '整棵树'}；冲突副本方式：{cur.conflict_mode}
            </span>
          </div>

          <h4>逐路径明细（每个文件单独记两端确认与操作号）</h4>
          <table>
            <thead>
              <tr>
                <th>#</th>
                <th>路径</th>
                <th>动作</th>
                <th>状态</th>
                <th>请求号</th>
                <th>源确认</th>
                <th>目标确认</th>
                <th>结果修订</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              {cur.items.map((i) => (
                <tr key={i.id}>
                  <td className="mono">{i.seq}</td>
                  <td className="mono">{i.rel}</td>
                  <td>{actionLabel(i.action)}</td>
                  <td>
                    <span className={badgeClass(i.status)}>{statusLabel(i.status)}</span>
                  </td>
                  <td className="mono" style={{ fontSize: 11 }}>
                    {i.request_id ?? '—'}
                  </td>
                  <td>{i.confirm_src ? '✓' : '—'}</td>
                  <td>{i.confirm_dst ? '✓' : '—'}</td>
                  <td className="mono">
                    {i.result_rev_src ?? '—'} → {i.result_rev_dst ?? '—'}
                  </td>
                  <td className="muted" style={{ maxWidth: 260 }}>
                    {i.error ?? i.detail ?? ''}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          <h4>操作日志</h4>
          <pre className="log">{cur.log.join('\n')}</pre>
        </div>
      )}
    </div>
  )
}
