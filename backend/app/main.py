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

ROOT_LABELS = {"A": "甲端", "B": "乙端"}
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
        }
        self.engine = Engine(self.db, self.adapters, data_dir)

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
        return {"ok": True}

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
