import { useCallback, useEffect, useState } from 'react'
import { api } from './api'
import type { StateResp } from './types'
import { Overview } from './components/Overview'
import { DiffPanel } from './components/DiffPanel'
import { ConflictsPanel } from './components/ConflictsPanel'
import { OperationsPanel } from './components/OperationsPanel'
import { EditConsole } from './components/EditConsole'
import { RegistryPanel } from './components/RegistryPanel'

const TABS = [
  { key: 'overview', label: '总览' },
  { key: 'registry', label: '副本与重接' },
  { key: 'diff', label: '差异预览' },
  { key: 'conflicts', label: '冲突处理' },
  { key: 'ops', label: '操作记录' },
  { key: 'edit', label: '模拟编辑台' },
] as const

type TabKey = (typeof TABS)[number]['key']

export default function App() {
  const [tab, setTab] = useState<TabKey>('overview')
  const [state, setState] = useState<StateResp | null>(null)
  const [toast, setToast] = useState('')
  const [focusOp, setFocusOp] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      setState(await api.state())
    } catch {
      /* 后端未就绪时静默，下轮再试 */
    }
  }, [])

  useEffect(() => {
    refresh()
    const t = setInterval(refresh, 2000)
    return () => clearInterval(t)
  }, [refresh])

  function notify(m: string) {
    setToast(m)
    setTimeout(() => setToast(''), 6000)
  }

  return (
    <div className="wrap">
      <header>
        <h1>本地双向文件同步</h1>
        {state && (
          <div className="row">
            <span className="badge info">基线 {state.baseline_count}</span>
            <span className={state.pending_count ? 'badge warn' : 'badge ok'}>待办 {state.pending_count}</span>
            <span className={state.open_conflicts ? 'badge bad' : 'badge ok'}>冲突 {state.open_conflicts}</span>
            {state.running && <span className="badge run">同步中…</span>}
          </div>
        )}
      </header>
      <nav>
        {TABS.map((t) => (
          <button key={t.key} className={tab === t.key ? 'tab active' : 'tab'} onClick={() => setTab(t.key)}>
            {t.label}
            {t.key === 'conflicts' && state && state.open_conflicts > 0 && (
              <span className="dot">{state.open_conflicts}</span>
            )}
          </button>
        ))}
      </nav>
      {toast && <div className="toast">{toast}</div>}
      <main>
        {!state ? (
          <div className="card">正在连接后端…</div>
        ) : (
          <>
            {tab === 'overview' && <Overview state={state} refresh={refresh} notify={notify} />}
            {tab === 'registry' && <RegistryPanel notify={notify} />}
            {tab === 'diff' && (
              <DiffPanel
                notify={notify}
                onStarted={(opId) => {
                  setFocusOp(opId)
                  setTab('ops')
                  refresh()
                }}
              />
            )}
            {tab === 'conflicts' && <ConflictsPanel notify={notify} refresh={refresh} />}
            {tab === 'ops' && <OperationsPanel focus={focusOp} notify={notify} refresh={refresh} />}
            {tab === 'edit' && <EditConsole notify={notify} refresh={refresh} />}
          </>
        )}
      </main>
      <footer className="muted">
        演示应用：两端目录真实读写文件字节；操作号 {state?.operations[0]?.id ?? '—'} 为最近操作。
        {focusOp && (
          <a
            href="#"
            onClick={(e) => {
              e.preventDefault()
              setFocusOp(null)
            }}
          >
            清除操作聚焦
          </a>
        )}
      </footer>
    </div>
  )
}
