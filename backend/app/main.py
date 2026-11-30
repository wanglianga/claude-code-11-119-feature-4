"""FastAPI 入口：REST API、演示场景、静态前端托管、启动时中断恢复。"""
import json
import os
import shutil

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .adapter import AdapterError, DirectoryAdapter
from .db import DB
from .demo import SCENARIOS, apply_scenario, seed
from .engine import Engine
from .registry import Registry, RegistryError
from .registry_demo import REG_SCENARIOS, apply_registry_scenario, registry_seed

ROOT_LABELS = {"A": "甲端", "B": "乙端", "C": "丙端"}
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_DATA = os.path.join(REPO_ROOT, "data")
DEFAULT_STATIC = os.path.join(REPO_ROOT, "frontend", "dist")


class AppState:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.db = DB(os.path.join(data_dir, "sync.db"))
        self.adapters = {
            "A": DirectoryAdapter(self.db, "A", os.path.join(data_dir, "rootA")),
            "B": DirectoryAdapter(self.db, "B", os.path.join(data_dir, "rootB")),
            "C": DirectoryAdapter(self.db, "C", os.path.join(data_dir, "rootC")),
        }
        self.engine = Engine(self.db, {"A": self.adapters["A"], "B": self.adapters["B"]}, data_dir)
        self.registry = Registry(self.db, self.adapters, data_dir)

    def close(self):
        self.db.close()


def _err(e: AdapterError):
    return HTTPException(status_code=getattr(e, "status", 400), detail=str(e))


class WriteBody(BaseModel):
    path: str
    content: str = ""


class PathBody(BaseModel):
    path: str


class OpBody(BaseModel):
    scope: list[str] = []
    faults: dict = {}
    conflict_mode: str = "vault"


class ResolveBody(BaseModel):
    strategy: str  # merged | keep_a | keep_b | confirm_delete
    content: str | None = None


class RegLocalBody(BaseModel):
    path: str
    content: str = ""
    dedup_key: str
    new_path: str | None = None


class RegReconnectBody(BaseModel):
    mode: str = "tombstone"


class RegResolveBody(BaseModel):
    strategy: str  # keep_registry | keep_replica | merged
    content: str | None = None
    new_path: str | None = None


def create_app(data_dir=None, static_dir=None, auto_seed=True):
    data_dir = data_dir or os.environ.get("DATA_DIR", DEFAULT_DATA)
    static_dir = static_dir or os.environ.get("STATIC_DIR", DEFAULT_STATIC)
    state = AppState(data_dir)
    app = FastAPI(title="本地双向文件同步", version="1.0.0")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    app.state.sync = state

    interrupted = state.engine.startup_reconcile()
    if auto_seed and not state.db.one("SELECT v FROM meta WHERE k='seeded'"):
        seed(state.engine, state.adapters)
    if auto_seed and not state.db.one("SELECT v FROM meta WHERE k='reg_seeded'"):
        registry_seed(state.registry)
        state.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('reg_seeded','1')")

    def S() -> AppState:
        return app.state.sync

    # ---------------- 总览 / 扫描 / 差异 ----------------
    @app.get("/api/health")
    def health():
        return {"ok": True, "interrupted_on_start": interrupted}

    @app.get("/api/state")
    def get_state():
        s = S()
        pend = s.engine.pending_summary()
        roots = []
        for rid, ad in s.adapters.items():
            n = s.db.one("SELECT COUNT(*) c FROM entries WHERE root=? AND deleted=0", (rid,))["c"]
            q = s.db.one("SELECT COUNT(*) c FROM quarantine WHERE root=? AND status='quarantined'", (rid,))["c"]
            roots.append({"id": rid, "label": ROOT_LABELS[rid], "path": ad.root_path,
                          "entries": n, "quarantine": q})
        ops = s.db.query("SELECT id,kind,status,created_at,finished_at FROM operations"
                         " ORDER BY created_at DESC LIMIT 8")
        return {
            "roots": roots,
            "baseline_count": s.db.one("SELECT COUNT(*) c FROM baseline")["c"],
            "open_conflicts": s.db.one("SELECT COUNT(*) c FROM conflicts WHERE status='open'")["c"],
            "issues": pend["issues"],
            "pending": pend["pending"],
            "pending_count": len(pend["pending"]),
            "operations": ops,
            "running": bool(s.db.one("SELECT COUNT(*) c FROM operations WHERE status='running'")["c"]),
            "scanned_at": pend["scanned_at"],
            "scenarios": SCENARIOS,
        }

    @app.post("/api/scan")
    def rescan():
        """从真实文件重新核算差异。"""
        return S().engine.compute_diff()

    @app.get("/api/diff")
    def diff(scope: str = Query(default="")):
        sc = [x for x in scope.split(",") if x.strip()] if scope else []
        return S().engine.compute_diff(sc)

    # ---------------- 操作 ----------------
    @app.post("/api/operations")
    def create_op(body: OpBody):
        if body.conflict_mode not in ("vault", "both_ends"):
            raise HTTPException(400, "conflict_mode 须为 vault 或 both_ends")
        op_id = S().engine.create_operation(body.scope, body.faults, body.conflict_mode)
        return {"operation_id": op_id}

    @app.get("/api/operations")
    def list_ops():
        return S().db.query("SELECT * FROM operations ORDER BY created_at DESC LIMIT 50")

    @app.get("/api/operations/{op_id}")
    def op_detail(op_id: str):
        d = S().engine.op_detail(op_id)
        if not d:
            raise HTTPException(404, "操作不存在")
        return d

    @app.post("/api/operations/{op_id}/cancel")
    def cancel_op(op_id: str):
        S().engine.cancel(op_id)
        return {"ok": True}

    @app.post("/api/operations/{op_id}/recover")
    def recover_op(op_id: str):
        try:
            return S().engine.recover(op_id)
        except AdapterError as e:
            raise _err(e)

    # ---------------- 冲突 ----------------
    def conflict_json(cf, with_content=False):
        out = dict(cf)
        if with_content:
            s = S()
            for key, digest in (("baseline", cf["baseline_digest"]),
                                ("A", cf["a_digest"]), ("B", cf["b_digest"])):
                data = None
                if key == "baseline":
                    data = s.engine.blob_bytes(digest)
                elif digest:
                    data = s.engine.version_bytes(cf, key)
                text = None
                if data is not None:
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError:
                        text = None
                out[f"{key.lower()}_content"] = text
                out[f"{key.lower()}_size"] = len(data) if data is not None else None
        return out

    @app.get("/api/conflicts")
    def list_conflicts(status: str = ""):
        s = S()
        if status:
            return s.db.query("SELECT * FROM conflicts WHERE status=? ORDER BY created_at DESC", (status,))
        return s.db.query("SELECT * FROM conflicts ORDER BY created_at DESC")

    @app.get("/api/conflicts/{cid}")
    def get_conflict(cid: str):
        cf = S().db.one("SELECT * FROM conflicts WHERE id=?", (cid,))
        if not cf:
            raise HTTPException(404, "冲突不存在")
        return conflict_json(cf, with_content=True)

    @app.post("/api/conflicts/{cid}/resolve")
    def resolve_conflict(cid: str, body: ResolveBody):
        try:
            return S().engine.resolve_conflict(cid, body.strategy, body.content)
        except AdapterError as e:
            raise _err(e)

    @app.get("/api/vault/{vid}")
    def get_vault(vid: str):
        row = S().db.one("SELECT * FROM vault WHERE id=?", (vid,))
        if not row or not os.path.exists(row["path"]):
            raise HTTPException(404, "冲突库对象不存在")
        return FileResponse(row["path"], filename=f"{row['side']}版-{row['rel'].split('/')[-1]}")

    # ---------------- 模拟编辑端（全部经过目录适配器） ----------------
    @app.get("/api/adapter/{root}/tree")
    def tree(root: str):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        return ad.tree()

    @app.get("/api/adapter/{root}/file")
    def read_file(root: str, path: str = Query(...)):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        try:
            data, digest, rev = ad.read(path)
        except AdapterError as e:
            raise _err(e)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        return {"rel": ad.norm(path), "digest": digest, "revision": rev,
                "size": len(data), "content": text}

    @app.post("/api/adapter/{root}/write")
    def write_file(root: str, body: WriteBody):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        try:
            req = ad.write(body.path, body.content.encode("utf-8"))
        except AdapterError as e:
            raise _err(e)
        return {"request_id": req["request_id"], "revision": req["result_revision"],
                "digest": req["digest"], "status": req["status"]}

    @app.post("/api/adapter/{root}/append")
    def append_file(root: str, body: WriteBody):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        try:
            req = ad.append(body.path, body.content.encode("utf-8"))
        except AdapterError as e:
            raise _err(e)
        return {"request_id": req["request_id"], "revision": req["result_revision"],
                "digest": req["digest"], "status": req["status"]}

    @app.post("/api/adapter/{root}/delete")
    def delete_path(root: str, body: PathBody):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        try:
            req = ad.delete_console(body.path)
        except AdapterError as e:
            raise _err(e)
        return {"request_id": req["request_id"], "revision": req["result_revision"],
                "status": req["status"]}

    @app.post("/api/adapter/{root}/mkdir")
    def mkdir_path(root: str, body: PathBody):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        try:
            req = ad.mkdir_console(body.path)
        except AdapterError as e:
            raise _err(e)
        return {"request_id": req["request_id"], "revision": req["result_revision"],
                "status": req["status"]}

    @app.get("/api/adapter/{root}/requests/{request_id}")
    def get_request(root: str, request_id: str):
        ad = S().adapters.get(root.upper())
        if not ad:
            raise HTTPException(404, "未知端")
        req = ad.get_request(request_id)
        if not req:
            raise HTTPException(404, "请求号不存在")
        return req

    # ---------------- 隔离区 ----------------
    @app.get("/api/quarantine")
    def list_quarantine():
        s = S()
        rows = s.db.query("SELECT * FROM quarantine ORDER BY created_at DESC")
        for r in rows:
            r["root_label"] = ROOT_LABELS.get(r["root"], r["root"])
        return rows

    @app.post("/api/quarantine/{qid}/restore")
    def restore_quarantine(qid: str):
        s = S()
        q = s.db.one("SELECT * FROM quarantine WHERE id=?", (qid,))
        if not q:
            raise HTTPException(404, "隔离对象不存在")
        try:
            return s.adapters[q["root"]].restore_quarantine(qid)
        except AdapterError as e:
            raise _err(e)

    @app.post("/api/quarantine/{qid}/purge")
    def purge_quarantine(qid: str):
        s = S()
        q = s.db.one("SELECT * FROM quarantine WHERE id=?", (qid,))
        if not q:
            raise HTTPException(404, "隔离对象不存在")
        try:
            return s.adapters[q["root"]].purge_quarantine(qid)
        except AdapterError as e:
            raise _err(e)

    # ---------------- 三副本身份登记 / 离线重接 / 检查点 ----------------
    def R() -> Registry:
        return S().registry

    @app.get("/api/registry/overview")
    def reg_overview():
        reg = R()
        return {
            "replicas": reg.list_replicas(),
            "identities": reg.list_identities(),
            "live_count": len(reg.list_identities(live_only=True)),
            "tombstones": reg.list_tombstones(),
            "checkpoints": reg.list_checkpoints(),
            "sessions": reg.list_sessions(),
            "open_conflicts": reg.list_conflicts("open"),
            "max_seq": reg.max_seq(),
            "scenarios": REG_SCENARIOS,
        }

    @app.get("/api/registry/replicas")
    def reg_replicas():
        return R().list_replicas()

    @app.post("/api/registry/replicas/{rid}/offline")
    def reg_offline(rid: str):
        try:
            return R().set_offline(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/online")
    def reg_online(rid: str):
        try:
            return R().set_online(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/retire")
    def reg_retire(rid: str):
        try:
            return R().retire(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/reregister")
    def reg_reregister(rid: str):
        try:
            return R().reregister(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/baseline-missing")
    def reg_baseline_missing(rid: str):
        try:
            return R().mark_baseline_missing(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/manual-recovery")
    def reg_manual_recovery(rid: str):
        try:
            return R().manual_recovery_done(rid.upper())
        except RegistryError as e:
            raise _err(e)

    @app.get("/api/registry/replicas/{rid}/tree")
    def reg_tree(rid: str):
        try:
            return R().current_tree(rid.upper())
        except RegistryError as e:
            raise _err(e)

    # ---- 本地真实改动（写真实文件 + 记待上传操作，dedup_key 幂等）----
    @app.post("/api/registry/replicas/{rid}/local-create")
    def reg_local_create(rid: str, body: RegLocalBody):
        try:
            return R().local_create(rid.upper(), body.path, body.content.encode("utf-8"),
                                    body.dedup_key)
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/local-modify")
    def reg_local_modify(rid: str, body: RegLocalBody):
        try:
            return R().local_modify(rid.upper(), body.path, body.content.encode("utf-8"),
                                    body.dedup_key)
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/local-rename")
    def reg_local_rename(rid: str, body: RegLocalBody):
        if not body.new_path:
            raise HTTPException(400, "改名需要 new_path")
        try:
            return R().local_rename(rid.upper(), body.path, body.new_path, body.dedup_key)
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/replicas/{rid}/local-delete")
    def reg_local_delete(rid: str, body: RegLocalBody):
        try:
            return R().local_delete(rid.upper(), body.path, body.dedup_key)
        except RegistryError as e:
            raise _err(e)

    @app.get("/api/registry/replicas/{rid}/pending")
    def reg_pending(rid: str):
        return R().list_pending(rid.upper())

    @app.post("/api/registry/replicas/{rid}/confirm-delete/{file_id}")
    def reg_confirm_delete(rid: str, file_id: str):
        try:
            return R().confirm_delete(rid.upper(), file_id)
        except RegistryError as e:
            raise _err(e)

    # ---- 墓碑 / 检查点 ----
    @app.get("/api/registry/tombstones")
    def reg_tombstones():
        return R().list_tombstones()

    @app.post("/api/registry/checkpoints/begin")
    def reg_cp_begin():
        try:
            return R().begin_checkpoint()
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/checkpoints/publish")
    def reg_cp_publish():
        try:
            return R().publish_checkpoint()
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/checkpoints/compact")
    def reg_cp_compact():
        return R().compact_tombstones()

    # ---- 离线重接会话 ----
    @app.post("/api/registry/replicas/{rid}/reconnect")
    def reg_reconnect(rid: str, body: RegReconnectBody):
        try:
            return R().start_reconnect(rid.upper(), body.mode)
        except RegistryError as e:
            raise _err(e)

    @app.post("/api/registry/sessions/{sid}/apply")
    def reg_apply(sid: str):
        try:
            return R().apply_session(sid)
        except RegistryError as e:
            raise _err(e)

    @app.get("/api/registry/sessions")
    def reg_sessions():
        return R().list_sessions()

    @app.get("/api/registry/sessions/{sid}")
    def reg_session(sid: str):
        d = R().session_detail(sid)
        if not d:
            raise HTTPException(404, "重接会话不存在")
        return d

    @app.get("/api/registry/conflicts")
    def reg_conflicts(status: str = ""):
        return R().list_conflicts(status)

    @app.post("/api/registry/conflicts/{cid}/resolve")
    def reg_resolve(cid: str, body: RegResolveBody):
        try:
            return R().resolve_conflict(cid, body.strategy, body.content, body.new_path)
        except RegistryError as e:
            raise _err(e)

    @app.get("/api/registry/operations")
    def reg_operations():
        return R().operations()

    # ---------------- 演示场景 ----------------
    @app.post("/api/demo/scenario/{name}")
    def run_scenario(name: str):
        s = S()
        if name not in SCENARIOS:
            raise HTTPException(404, "未知场景")
        try:
            return apply_scenario(s.engine, s.adapters, name)
        except AdapterError as e:
            raise _err(e)

    @app.post("/api/demo/reset")
    def reset():
        s = S()
        if s.db.one("SELECT COUNT(*) c FROM operations WHERE status='running'")["c"]:
            raise HTTPException(409, "有操作正在执行，不能重置")
        s.close()
        shutil.rmtree(data_dir, ignore_errors=True)
        app.state.sync = AppState(data_dir)
        seed(app.state.sync.engine, app.state.sync.adapters)
        registry_seed(app.state.sync.registry)
        app.state.sync.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('reg_seeded','1')")
        return {"ok": True}

    @app.post("/api/registry/demo/{name}")
    def reg_demo(name: str):
        if name not in REG_SCENARIOS:
            raise HTTPException(404, "未知登记剧本")
        try:
            return apply_registry_scenario(R(), name)
        except RegistryError as e:
            raise _err(e)

    # ---------------- 前端静态托管 ----------------
    if os.path.isdir(static_dir):
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    else:
        @app.get("/")
        def index():
            return {"hint": "前端未构建：cd frontend && npm run build，或使用 vite dev 开发模式",
                    "api": "/api/state", "docs": "/docs"}

    return app


app = create_app()
