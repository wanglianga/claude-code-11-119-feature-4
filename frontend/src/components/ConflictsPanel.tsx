import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { Conflict } from '../types'
import { badgeClass, statusLabel } from '../labels'

function VersionPane({
  title,
  content,
  refInfo,
}: {
  title: string
  content: string | null | undefined
  refInfo: string | null
}) {
  return (
    <div className="versionPane">
      <h4>{title}</h4>
      {content === null || content === undefined ? (
        <div className="muted">（该端无此文件 / 已删除）</div>
      ) : (
        <pre>{content}</pre>
      )}
      {refInfo &&
        (refInfo.startsWith('/api/') ? (
          <div className="kv">
            副本获取：<a href={refInfo} target="_blank" rel="noreferrer">{refInfo}</a>
          </div>
        ) : (
          <div className="kv">
            副本位置（适配器保留区）：<code>{refInfo}</code>
          </div>
        ))}
    </div>
  )
}

export function ConflictsPanel({ notify, refresh }: { notify: (m: string) => void; refresh: () => void }) {
  const [list, setList] = useState<Conflict[]>([])
  const [cur, setCur] = useState<Conflict | null>(null)
  const [merged, setMerged] = useState('')

  const load = useCallback(async () => {
    setList(await api.conflicts())
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function open(id: string) {
    const c = await api.conflict(id)
    setCur(c)
    setMerged(c.a_content ?? c.b_content ?? c.baseline_content ?? '')
  }

  async function resolve(strategy: string) {
    if (!cur) return
    try {
      await api.resolve(cur.id, strategy, strategy === 'merged' ? merged : undefined)
      notify(`冲突 ${cur.id} 已按「${strategy}」处理`)
      setCur(null)
      load()
      refresh()
    } catch (e) {
      notify(`处理失败：${(e as Error).message}`)
    }
  }

  return (
    <div>
      <div className="card">
        <h3>冲突列表（{list.filter((c) => c.status === 'open').length} 待处理）</h3>
        <table>
          <thead>
            <tr>
              <th>冲突号</th>
              <th>路径</th>
              <th>类型</th>
              <th>副本方式</th>
              <th>状态</th>
              <th>处理结果</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {list.map((c) => (
              <tr key={c.id}>
                <td className="mono">{c.id}</td>
                <td className="mono">{c.rel}</td>
                <td>{c.ctype === 'edit_edit' ? '两端都改' : '一改一删'}</td>
                <td>{c.mode === 'vault' ? '服务端冲突库' : '两端保留副本'}</td>
                <td>
                  <span className={badgeClass(c.status)}>{statusLabel(c.status)}</span>
                </td>
                <td className="muted">{c.resolution ?? '—'}</td>
                <td>
                  <button onClick={() => open(c.id)}>查看/处理</button>
                </td>
              </tr>
            ))}
            {list.length === 0 && (
              <tr>
                <td colSpan={7} className="muted">
                  暂无冲突记录。
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {cur && (
        <div className="card">
          <h3>
            冲突 {cur.id}：<span className="mono">{cur.rel}</span>
            <span className="muted" style={{ fontSize: 12, marginLeft: 8 }}>
              修订 甲 rev{cur.a_rev} / 乙 rev{cur.b_rev}
            </span>
          </h3>
          <div className="grid3">
            <VersionPane title="共同基线（旧）" content={cur.baseline_content} refInfo={null} />
            <VersionPane title="甲端版本" content={cur.a_content} refInfo={cur.a_ref} />
            <VersionPane title="乙端版本" content={cur.b_content} refInfo={cur.b_ref} />
          </div>
          {cur.status === 'open' && (
            <>
              <h4>合并稿（将原子写入两端并更新基线）</h4>
              <textarea
                rows={6}
                style={{ width: '100%' }}
                value={merged}
                onChange={(e) => setMerged(e.target.value)}
              />
              <div className="row">
                <button className="primary" onClick={() => resolve('merged')}>
                  写入合并稿到两端
                </button>
                {cur.a_content !== null && cur.a_content !== undefined && (
                  <button onClick={() => resolve('keep_a')}>采用甲端版本</button>
                )}
                {cur.b_content !== null && cur.b_content !== undefined && (
                  <button onClick={() => resolve('keep_b')}>采用乙端版本</button>
                )}
                {cur.ctype === 'edit_delete' && (
                  <button className="danger" onClick={() => resolve('confirm_delete')}>
                    确认删除（存活侧也删除，转隔离区）
                  </button>
                )}
                <button onClick={() => setCur(null)}>暂不处理</button>
              </div>
              <div className="muted" style={{ marginTop: 6 }}>
                不处理也不影响其他路径同步；冲突会留在待办里直到解决。
              </div>
            </>
          )}
        </div>
      )}
    </div>
  )
}
