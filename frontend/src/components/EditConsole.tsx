import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { QuarantineRow, RequestRow, TreeEntry } from '../types'
import { badgeClass, shortDigest, statusLabel } from '../labels'

export function EditConsole({ notify, refresh }: { notify: (m: string) => void; refresh: () => void }) {
  const [root, setRoot] = useState('A')
  const [path, setPath] = useState('docs/scratch.txt')
  const [content, setContent] = useState('')
  const [tree, setTree] = useState<TreeEntry[]>([])
  const [quar, setQuar] = useState<QuarantineRow[]>([])
  const [lastReq, setLastReq] = useState('')
  const [reqQuery, setReqQuery] = useState('')
  const [reqInfo, setReqInfo] = useState<RequestRow | null>(null)
  const [fileView, setFileView] = useState('')

  const load = useCallback(async () => {
    setTree(await api.tree(root))
    setQuar(await api.quarantine())
  }, [root])

  useEffect(() => {
    load()
  }, [load])

  async function run(fn: () => Promise<{ request_id: string; revision: number }>, what: string) {
    try {
      const r = await fn()
      setLastReq(r.request_id)
      setReqQuery(r.request_id)
      notify(`${what}成功：请求号 ${r.request_id}，rev ${r.revision}`)
      load()
      refresh()
    } catch (e) {
      notify(`${what}失败：${(e as Error).message}`)
    }
  }

  async function queryReq() {
    try {
      setReqInfo(await api.requestInfo(root, reqQuery.trim()))
    } catch (e) {
      setReqInfo(null)
      notify(`查询失败：${(e as Error).message}`)
    }
  }

  async function viewFile(rel: string) {
    try {
      const f = await api.file(root, rel)
      setFileView(`# ${f.rel}  rev ${f.revision}  ${f.digest.slice(0, 12)}…\n${f.content ?? '(二进制内容)'}`)
      setPath(rel)
    } catch (e) {
      notify((e as Error).message)
    }
  }

  return (
    <div>
      <div className="card">
        <h3>模拟编辑端（写/删/建目录全部经过目录适配器，产生单调修订与请求号）</h3>
        <div className="row">
          <label>
            目标端：
            <select value={root} onChange={(e) => setRoot(e.target.value)}>
              <option value="A">甲端（A）</option>
              <option value="B">乙端（B）</option>
            </select>
          </label>
          <input style={{ flex: 1 }} value={path} onChange={(e) => setPath(e.target.value)} placeholder="相对路径，如 docs/scratch.txt" />
        </div>
        <textarea
          rows={4}
          style={{ width: '100%' }}
          value={content}
          onChange={(e) => setContent(e.target.value)}
          placeholder="文件内容（写入/追加用）"
        />
        <div className="row">
          <button className="primary" onClick={() => run(() => api.write(root, path, content), '写入')}>
            写入（覆盖）
          </button>
          <button onClick={() => run(() => api.append(root, path, content), '追加')}>追加</button>
          <button onClick={() => run(() => api.mkdir(root, path), '建目录')}>建目录</button>
          <button className="danger" onClick={() => run(() => api.del(root, path), '删除')}>
            删除（转隔离区）
          </button>
        </div>
        {lastReq && (
          <div className="kv muted">
            最近一次请求号：<code>{lastReq}</code>
          </div>
        )}
      </div>

      <div className="card">
        <h3>按请求号查询（提交成功后丢响应时的核对入口）</h3>
        <div className="row">
          <input
            style={{ flex: 1 }}
            value={reqQuery}
            onChange={(e) => setReqQuery(e.target.value)}
            placeholder="输入请求号"
          />
          <button onClick={queryReq}>查询</button>
        </div>
        {reqInfo && (
          <table>
            <tbody>
              <tr>
                <td>请求号</td>
                <td className="mono">{reqInfo.request_id}</td>
              </tr>
              <tr>
                <td>操作</td>
                <td>
                  {reqInfo.op} → <span className="mono">{reqInfo.rel}</span>
                </td>
              </tr>
              <tr>
                <td>状态</td>
                <td>
                  <span className={badgeClass(reqInfo.status)}>{statusLabel(reqInfo.status)}</span>
                </td>
              </tr>
              <tr>
                <td>预期修订 → 结果修订</td>
                <td className="mono">
                  {reqInfo.expected_revision ?? '—'} → {reqInfo.result_revision ?? '—'}
                </td>
              </tr>
              <tr>
                <td>摘要</td>
                <td className="mono">{shortDigest(reqInfo.digest)}</td>
              </tr>
              {reqInfo.error && (
                <tr>
                  <td>错误</td>
                  <td>{reqInfo.error}</td>
                </tr>
              )}
            </tbody>
          </table>
        )}
      </div>

      <div className="card">
        <h3>{root === 'A' ? '甲端' : '乙端'}在册路径（{tree.length}）</h3>
        <table>
          <thead>
            <tr>
              <th>路径</th>
              <th>类型</th>
              <th>修订</th>
              <th>摘要</th>
              <th>大小</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {tree.map((t) => (
              <tr key={t.rel}>
                <td className="mono">{t.rel}</td>
                <td>{t.type === 'dir' ? '目录' : '文件'}</td>
                <td className="mono">{t.revision}</td>
                <td className="mono">{shortDigest(t.digest)}</td>
                <td className="mono">{t.size}</td>
                <td>{t.type === 'file' && <button onClick={() => viewFile(t.rel)}>查看</button>}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {fileView && <pre className="log">{fileView}</pre>}
      </div>

      <div className="card">
        <h3>隔离区（删除先转这里，可恢复；彻底清除需显式操作）</h3>
        <table>
          <thead>
            <tr>
              <th>所在端</th>
              <th>原路径</th>
              <th>状态</th>
              <th>删除时修订</th>
              <th>时间</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {quar.map((q) => (
              <tr key={q.id}>
                <td>{q.root_label}</td>
                <td className="mono">{q.rel}</td>
                <td>
                  <span className={badgeClass(q.status)}>{statusLabel(q.status)}</span>
                </td>
                <td className="mono">{q.revision}</td>
                <td className="muted">{q.created_at}</td>
                <td>
                  {q.status === 'quarantined' && (
                    <>
                      <button
                        onClick={() =>
                          api
                            .restore(q.id)
                            .then(() => {
                              notify(`已恢复 ${q.rel}`)
                              load()
                              refresh()
                            })
                            .catch((e) => notify(`恢复失败：${e.message}`))
                        }
                      >
                        恢复
                      </button>{' '}
                      <button
                        className="danger"
                        onClick={() => {
                          if (confirm(`彻底清除 ${q.rel}？此操作不可恢复。`))
                            api
                              .purge(q.id)
                              .then(() => {
                                notify(`已彻底清除 ${q.rel}`)
                                load()
                              })
                              .catch((e) => notify(`清除失败：${e.message}`))
                        }}
                      >
                        彻底清除
                      </button>
                    </>
                  )}
                </td>
              </tr>
            ))}
            {quar.length === 0 && (
              <tr>
                <td colSpan={6} className="muted">
                  隔离区为空。
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
