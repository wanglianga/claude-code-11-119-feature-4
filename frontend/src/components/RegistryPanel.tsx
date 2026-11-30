import { useCallback, useEffect, useState } from 'react'
import { regApi } from '../api'
import type { RegOverview, RegSession } from '../types'
import {
  REG_CONFLICT_TYPE,
  REG_REPLICA_STATUS,
  REG_SESSION_STATUS,
  REG_VERDICT,
  badgeClass,
  shortDigest,
} from '../labels'

function verdictClass(v: string): string {
  if (v === 'manual_recovery' || v === 'path_occupied' || v === 'concurrent_modify') return 'badge bad'
  if (v === 'genuine_new' || v === 'accept_modify' || v === 'accept_delete') return 'badge info'
  if (v === 'unchanged_old') return 'badge warn'
  return 'badge ok'
}

export function RegistryPanel({ notify }: { notify: (m: string) => void }) {
  const [ov, setOv] = useState<RegOverview | null>(null)
  const [session, setSession] = useState<RegSession | null>(null)
  const [pendingOps, setPendingOps] = useState<Record<string, Array<{ dedup_key: string; op: string; old_path: string | null; new_path: string | null; status: string }>>>({})
  const [reconnectTarget, setReconnectTarget] = useState('C')
  const [mode, setMode] = useState('tombstone')
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const o = await regApi.overview()
      setOv(o)
      const pend: typeof pendingOps = {}
      for (const r of o.replicas) {
        pend[r.id] = (await regApi.pending(r.id)) as typeof pend[string]
      }
      setPendingOps(pend)
      if (session) {
        const fresh = await regApi.session(session.id)
        setSession(fresh)
      }
    } catch {
      /* 后端未就绪静默 */
    }
  }, [session])

  useEffect(() => {
    load()
    const t = setInterval(load, 2500)
    return () => clearInterval(t)
  }, [load])

  async function run(fn: () => Promise<unknown>, ok?: string) {
    setBusy(true)
    try {
      const r = (await fn()) as { message?: string }
      notify(ok || r?.message || '操作完成')
      await load()
    } catch (e) {
      notify(`出错：${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  async function startReconnect() {
    setBusy(true)
    try {
      const s = await regApi.reconnect(reconnectTarget, mode)
      setSession(s)
      notify(`已开始 ${reconnectTarget} 端重接（${mode === 'tombstone' ? '墓碑' : '检查点'}模式）：${s.wait_reason || '可执行'}`)
      await load()
    } catch (e) {
      notify(`重接失败：${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  if (!ov) return <div className="card">正在连接登记服务…</div>

  return (
    <div>
      <div className="card">
        <h3>登记副本（路径只是当前位置，身份永不复用）</h3>
        <div className="grid3">
          {ov.replicas.map((r) => (
            <div className="versionPane" key={r.id}>
              <div className="row">
                <strong>{r.label}（{r.id}）</strong>
                <span className={badgeClass(r.status === 'online' ? 'completed' : r.status === 'offline' ? 'interrupted' : 'failed')}>
                  {REG_REPLICA_STATUS[r.status] ?? r.status}
                </span>
              </div>
              <div className="kv muted mono">{r.root_path}</div>
              <div className="kv">登记纪元 epoch：{r.epoch}</div>
              <div className="kv">不可变基线：{r.baseline_count} 条 ｜ 待上传操作：{r.pending_count} 条</div>
              {r.baseline_missing === 1 && (
                <div className="kv">
                  <span className="badge bad">基线丢失·待人工恢复</span> {r.note}
                </div>
              )}
              <div className="row">
                <button disabled={busy} onClick={() => run(() => regApi.offline(r.id), `${r.id} 已置为离线`)}>离线</button>
                <button disabled={busy} onClick={() => run(() => regApi.online(r.id), `${r.id} 已上线`)}>上线</button>
                <button disabled={busy} onClick={() => run(() => regApi.baselineMissing(r.id), `已标记 ${r.id} 基线丢失`)}>模拟基线丢失</button>
                <button disabled={busy} onClick={() => run(() => regApi.manualRecovery(r.id), `${r.id} 人工恢复完成`)}>人工恢复</button>
                <button className="danger" disabled={busy} onClick={() => run(() => regApi.retire(r.id), `${r.id} 已退出登记（本地内容保全）`)}>退出登记</button>
                <button disabled={busy} onClick={() => run(() => regApi.reregister(r.id), `${r.id} 已重新登记（epoch+1）`)}>重新登记</button>
              </div>
            </div>
          ))}
        </div>
        <div className="kv muted">全局操作位置 max_seq：{ov.max_seq} ｜ 存活身份：{ov.live_count} ｜ 未解决登记冲突：{ov.open_conflicts.length}</div>
      </div>

      <div className="card">
        <h3>离线变更预览：各副本本地待上传操作（dedup 重报不重复建身份）</h3>
        <table>
          <thead>
            <tr><th>副本</th><th>操作</th><th>路径变化</th><th>dedup_key</th><th>状态</th></tr>
          </thead>
          <tbody>
            {Object.entries(pendingOps).flatMap(([rid, ops]) =>
              ops.map((p) => (
                <tr key={`${rid}-${p.dedup_key}`}>
                  <td>{rid}</td>
                  <td><span className="badge info">{p.op}</span></td>
                  <td className="mono">
                    {p.old_path ? p.old_path : ''}
                    {p.old_path && p.new_path && p.old_path !== p.new_path ? ' → ' : ''}
                    {p.new_path && p.new_path !== p.old_path ? p.new_path : ''}
                    {!p.old_path && p.new_path ? p.new_path : ''}
                  </td>
                  <td className="mono muted">{p.dedup_key}</td>
                  <td><span className={badgeClass(p.status === 'applied' ? 'completed' : p.status === 'superseded' ? 'interrupted' : 'running')}>{p.status}</span></td>
                </tr>
              )),
            )}
            {Object.values(pendingOps).every((o) => o.length === 0) && (
              <tr><td colSpan={5} className="muted">暂无本地待上传操作。</td></tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="card">
        <h3>演示剧本（真实落盘 + 身份/墓碑/检查点/重接）</h3>
        <div className="scenarios">
          {Object.entries(ov.scenarios).map(([name, desc]) => (
            <button key={name} disabled={busy} onClick={() => run(() => regApi.demo(name))}>
              {desc}
            </button>
          ))}
        </div>
      </div>

      <div className="card">
        <h3>离线重接（完整比较当前清单 vs 旧基线 + 本地待上传操作，不整目录当新件）</h3>
        <div className="row">
          <label>
            副本：
            <select value={reconnectTarget} onChange={(e) => setReconnectTarget(e.target.value)}>
              <option value="A">甲端 A</option>
              <option value="B">乙端 B</option>
              <option value="C">丙端 C</option>
            </select>
          </label>
          <label>
            删除知识来源：
            <select value={mode} onChange={(e) => setMode(e.target.value)}>
              <option value="tombstone">逐身份墓碑</option>
              <option value="checkpoint">检查点</option>
            </select>
          </label>
          <button className="primary" disabled={busy} onClick={startReconnect}>开始重接（读清单并比对）</button>
          <button disabled={busy || !session} onClick={() => session && run(() => regApi.apply(session.id), '已执行/续跑重接待办')}>
            执行 / 中断后续跑
          </button>
        </div>
        {session && (
          <>
            <div className="kv">
              会话 <code>{session.id}</code> ｜ 状态：
              <span className={badgeClass(session.status === 'done' ? 'completed' : session.status === 'waiting' ? 'completed_with_conflicts' : 'running')}>
                {REG_SESSION_STATUS[session.status] ?? session.status}
              </span>
              ｜ 清单读取范围：<code>{session.manifest_range}</code>
            </div>
            {session.wait_reason && <div className="kv">重接待办：{session.wait_reason}</div>}
            <table>
              <thead>
                <tr><th>路径</th><th>判定</th><th>状态</th><th>说明</th><th>身份/摘要</th></tr>
              </thead>
              <tbody>
                {session.items.map((i) => (
                  <tr key={i.id} className={i.status === 'blocked' ? 'rowBlocked' : ''}>
                    <td className="mono">{i.path}</td>
                    <td><span className={verdictClass(i.verdict)}>{REG_VERDICT[i.verdict] ?? i.verdict}</span></td>
                    <td>{i.status}</td>
                    <td className="muted">{i.detail}</td>
                    <td className="mono muted">{i.file_id ? i.file_id.slice(0, 10) : '—'} {shortDigest(i.digest)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {session.conflicts.length > 0 && (
              <>
                <h4>登记冲突（不自动执行，等待人工裁决）</h4>
                {session.conflicts.map((cf) => (
                  <ConflictRow key={cf.id} cf={cf} onAction={load} notify={notify} busy={busy} setBusy={setBusy} />
                ))}
              </>
            )}
          </>
        )}
      </div>

      <div className="card">
        <h3>删除知识：逐身份墓碑 与 检查点（两路支持同一重接）</h3>
        <div className="row">
          <button disabled={busy} onClick={() => run(() => regApi.beginCheckpoint(), '已冻结存活清单与覆盖位置，开始生成检查点')}>开始检查点</button>
          <button disabled={busy} onClick={() => run(() => regApi.publishCheckpoint(), '检查点已发布（仅固定后发布）')}>发布检查点</button>
          <button disabled={busy} onClick={() => run(() => regApi.compact(), '已裁剪被检查点覆盖的旧墓碑')}>裁剪旧墓碑</button>
        </div>
        <h4>检查点（{ov.checkpoints.length}）</h4>
        <table>
          <thead><tr><th>覆盖位置</th><th>状态</th><th>存活条目</th><th>说明</th></tr></thead>
          <tbody>
            {ov.checkpoints.map((cp) => (
              <tr key={cp.seq}>
                <td className="mono">{cp.cover_seq}</td>
                <td><span className={badgeClass(cp.status === 'published' ? 'completed' : 'running')}>{cp.status}</span></td>
                <td className="mono">{JSON.parse(cp.live_json || '[]').length}</td>
                <td className="muted">{cp.note}</td>
              </tr>
            ))}
            {ov.checkpoints.length === 0 && <tr><td colSpan={4} className="muted">尚无检查点</td></tr>}
          </tbody>
        </table>
        <h4>逐身份墓碑（{ov.tombstones.length}，删除身份永不复用）</h4>
        <table>
          <thead><tr><th>路径</th><th>身份</th><th>删除位置</th><th>删除方</th><th>已确认</th><th>检查点覆盖</th></tr></thead>
          <tbody>
            {ov.tombstones.map((t) => (
              <tr key={t.file_id}>
                <td className="mono">{t.path}</td>
                <td className="mono muted">{t.file_id.slice(0, 10)}</td>
                <td className="mono">{t.deleted_seq}</td>
                <td>{t.deleted_by}</td>
                <td>{t.confirmed_by}</td>
                <td>{t.checkpoint_seq ?? '未覆盖（仍需保留）'}</td>
              </tr>
            ))}
            {ov.tombstones.length === 0 && <tr><td colSpan={6} className="muted">尚无墓碑</td></tr>}
          </tbody>
        </table>
      </div>

      <div className="card">
        <h3>身份清单（{ov.identities.length}）</h3>
        <table>
          <thead><tr><th>当前路径（可随改名变化）</th><th>身份（永不复用）</th><th>类型</th><th>存活</th><th>摘要</th></tr></thead>
          <tbody>
            {ov.identities.map((i) => (
              <tr key={i.file_id}>
                <td className="mono">{i.current_path}</td>
                <td className="mono muted">{i.file_id.slice(0, 12)}</td>
                <td>{i.type === 'dir' ? '目录' : '文件'}</td>
                <td>{i.live ? <span className="badge ok">存活</span> : <span className="badge warn">已删</span>}</td>
                <td className="mono muted">{shortDigest(i.digest)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function ConflictRow({
  cf,
  onAction,
  notify,
  busy,
  setBusy,
}: {
  cf: RegOverview['open_conflicts'][number]
  onAction: () => Promise<void>
  notify: (m: string) => void
  busy: boolean
  setBusy: (b: boolean) => void
}) {
  const [newPath, setNewPath] = useState(`conflict-${cf.id.slice(0, 6)}.txt`)
  async function resolve(strategy: string, extra: Record<string, unknown> = {}) {
    setBusy(true)
    try {
      await regApi.resolveConflict(cf.id, { strategy, ...extra })
      notify(`冲突 ${cf.id} 已按「${strategy}」处理`)
      await onAction()
    } catch (e) {
      notify(`处理失败：${(e as Error).message}`)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="versionPane" style={{ marginBottom: 8 }}>
      <div className="kv">
        <span className="badge bad">{REG_CONFLICT_TYPE[cf.ctype] ?? cf.ctype}</span> <code>{cf.path}</code>
        <span className="muted"> — {cf.detail}</span>
      </div>
      <div className="row">
        <button disabled={busy} onClick={() => resolve('keep_registry', cf.ctype === 'path_occupied' ? { new_path: newPath } : {})}>
          {cf.ctype === 'path_occupied' ? '本地件改名让路（保留占用）' : '采用登记处（保留删除）'}
        </button>
        <button disabled={busy} onClick={() => resolve('keep_replica')}>采用副本（分配新身份）</button>
        {cf.ctype === 'path_occupied' && (
          <input value={newPath} onChange={(e) => setNewPath(e.target.value)} style={{ width: 200 }} />
        )}
      </div>
    </div>
  )
}
