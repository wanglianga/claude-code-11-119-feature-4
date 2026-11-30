"""目录适配器：登记根内所有读写/删除的唯一入口。

- 保存相对路径、内容摘要（sha256）与每路径单调修订；
- 写入 = 先写临时对象并核完整摘要（stage），提交时按预期修订原子核对（commit）；
- 每个请求有请求号，提交成功后丢响应可按请求号查询真实结果（幂等重放）；
- 删除先转可恢复隔离区，不直接永久清除；
- 保留区 .sync_reserved/（临时对象、隔离区、冲突副本）不参与普通扫描；
- 只处理普通文件和目录；符号链接、路径越界直接拒绝/列为阻塞。
"""
import hashlib
import os
import shutil
import uuid
from pathlib import PurePosixPath

from .db import now_iso

RESERVED = ".sync_reserved"


class AdapterError(Exception):
    status = 400


class PathIssue(AdapterError):
    pass


class NotFound(AdapterError):
    status = 404


class RevisionMismatch(AdapterError):
    status = 409

    def __init__(self, rel, expected, current):
        super().__init__(f"修订不匹配 {rel}: 预期 {expected}, 实际 {current}")
        self.rel = rel
        self.expected = expected
        self.current = current


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_id(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:12]


class DirectoryAdapter:
    def __init__(self, db, root_id: str, root_path: str):
        self.db = db
        self.root_id = root_id
        self.root_path = os.path.realpath(root_path)
        os.makedirs(self.root_path, exist_ok=True)
        for sub in ("tmp", "quarantine", "conflicts"):
            os.makedirs(os.path.join(self.root_path, RESERVED, sub), exist_ok=True)
        self.db.execute(
            "INSERT OR IGNORE INTO roots(id, path, created_at) VALUES(?,?,?)",
            (root_id, self.root_path, now_iso()),
        )

    # ---------------- 路径安全 ----------------
    def norm(self, rel: str) -> str:
        rel = (rel or "").replace("\\", "/").strip()
        if not rel or rel in (".", "/"):
            raise PathIssue("路径为空")
        p = PurePosixPath(rel)
        if p.is_absolute():
            raise PathIssue(f"路径越界(绝对路径): {rel}")
        parts = [x for x in p.parts if x not in ("", ".")]
        if any(x == ".." for x in parts):
            raise PathIssue(f"路径越界(..): {rel}")
        norm = "/".join(parts)
        if norm == RESERVED or norm.startswith(RESERVED + "/"):
            raise PathIssue(f"路径位于适配器保留区: {rel}")
        return norm

    def abs_path(self, rel: str) -> str:
        rel = self.norm(rel)
        candidate = os.path.realpath(os.path.join(self.root_path, rel))
        if candidate != self.root_path and not candidate.startswith(self.root_path + os.sep):
            raise PathIssue(f"路径越界(符号链接逃逸): {rel}")
        cur = self.root_path
        for part in rel.split("/"):
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise PathIssue(f"路径包含符号链接: {rel}")
        return candidate

    # ---------------- 登记表 ----------------
    def _entry(self, rel):
        return self.db.one("SELECT * FROM entries WHERE root=? AND rel=?", (self.root_id, rel))

    def current_revision(self, rel) -> int:
        """当前修订：不存在且无墓碑时为 0，否则为登记/墓碑修订。"""
        row = self._entry(rel)
        return row["revision"] if row else 0

    def _upsert(self, rel, type_, digest, revision, size, deleted):
        self.db.execute(
            "INSERT INTO entries(root,rel,type,digest,revision,size,deleted,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(root,rel) DO UPDATE SET type=excluded.type,digest=excluded.digest,"
            "revision=excluded.revision,size=excluded.size,deleted=excluded.deleted,updated_at=excluded.updated_at",
            (self.root_id, rel, type_, digest, revision, size, deleted, now_iso()),
        )

    def _ensure_parents(self, rel):
        parts = rel.split("/")[:-1]
        cur = ""
        for part in parts:
            cur = part if not cur else cur + "/" + part
            ap = os.path.join(self.root_path, cur)
            row = self._entry(cur)
            if row and not row["deleted"] and row["type"] == "dir" and os.path.isdir(ap):
                continue
            if os.path.exists(ap) and not os.path.isdir(ap):
                raise PathIssue(f"父路径被文件占用: {cur}")
            os.makedirs(ap, exist_ok=True)
            rev = (row["revision"] if row else 0) + 1
            self._upsert(cur, "dir", None, rev, 0, 0)

    # ---------------- 扫描（读真实文件字节） ----------------
    def scan(self):
        """遍历真实文件系统计算摘要；修订号以适配器登记为准。

        未经适配器出现/修改/删除的路径会被补登记（修订照常递增）并记入问题列表，
        而不是当作不存在或静默忽略。
        """
        entries = {}
        issues = []
        for dirpath, dirnames, filenames in os.walk(self.root_path, followlinks=False):
            rel_dir = os.path.relpath(dirpath, self.root_path)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            if rel_dir == RESERVED or rel_dir.startswith(RESERVED + "/"):
                dirnames[:] = []
                continue
            for d in list(dirnames):
                full = os.path.join(dirpath, d)
                rel = f"{rel_dir}/{d}" if rel_dir else d
                if os.path.islink(full):
                    issues.append({"side": self.root_id, "rel": rel, "kind": "symlink",
                                   "message": f"符号链接(目录)已阻塞: {rel}"})
                    dirnames.remove(d)
                    continue
                entries[rel] = {"rel": rel, "type": "dir", "digest": None, "size": 0}
            for f in filenames:
                full = os.path.join(dirpath, f)
                rel = f"{rel_dir}/{f}" if rel_dir else f
                if os.path.islink(full):
                    issues.append({"side": self.root_id, "rel": rel, "kind": "symlink",
                                   "message": f"符号链接(文件)已阻塞: {rel}"})
                    continue
                if not os.path.isfile(full):
                    issues.append({"side": self.root_id, "rel": rel, "kind": "special",
                                   "message": f"非常规文件已阻塞: {rel}"})
                    continue
                with open(full, "rb") as fh:
                    data = fh.read()
                entries[rel] = {"rel": rel, "type": "file", "digest": sha256_bytes(data), "size": len(data)}
        known = {r["rel"]: r for r in self.db.query(
            "SELECT * FROM entries WHERE root=? AND deleted=0", (self.root_id,))}
        for rel, e in entries.items():
            row = known.get(rel)
            if row is None:
                tomb = self._entry(rel)
                rev = (tomb["revision"] if tomb else 0) + 1
                self._upsert(rel, e["type"], e["digest"], rev, e["size"], 0)
                e["revision"] = rev
                issues.append({"side": self.root_id, "rel": rel, "kind": "external",
                               "message": f"登记了未经适配器出现的路径: {rel} (rev {rev})"})
            elif row["type"] != e["type"] or (e["type"] == "file" and row["digest"] != e["digest"]):
                rev = row["revision"] + 1
                self._upsert(rel, e["type"], e["digest"], rev, e["size"], 0)
                e["revision"] = rev
                issues.append({"side": self.root_id, "rel": rel, "kind": "external",
                               "message": f"登记了未经适配器的修改: {rel} (rev {rev})"})
            else:
                e["revision"] = row["revision"]
        for rel, row in known.items():
            if rel not in entries:
                self._upsert(rel, row["type"], None, row["revision"] + 1, 0, 1)
                issues.append({"side": self.root_id, "rel": rel, "kind": "external",
                               "message": f"登记了未经适配器的删除: {rel}"})
        return {"entries": entries, "issues": issues}

    def stat(self, rel: str):
        """确认单个路径的真实状态。缺扫描结果不等于文件不存在——以 stat 实际核对为准。"""
        rel = self.norm(rel)
        ap = os.path.join(self.root_path, rel)
        row = self._entry(rel)
        if os.path.islink(ap):
            raise PathIssue(f"路径包含符号链接: {rel}")
        if os.path.isdir(ap):
            if not row or row["deleted"] or row["type"] != "dir":
                rev = (row["revision"] if row else 0) + 1
                self._upsert(rel, "dir", None, rev, 0, 0)
            else:
                rev = row["revision"]
            return {"present": True, "rel": rel, "type": "dir", "digest": None, "revision": rev, "size": 0}
        if os.path.isfile(ap):
            with open(ap, "rb") as fh:
                data = fh.read()
            digest = sha256_bytes(data)
            if not row or row["deleted"] or row["type"] != "file" or row["digest"] != digest:
                rev = (row["revision"] if row else 0) + 1
                self._upsert(rel, "file", digest, rev, len(data), 0)
            else:
                rev = row["revision"]
            return {"present": True, "rel": rel, "type": "file", "digest": digest, "revision": rev, "size": len(data)}
        if row and not row["deleted"]:
            self._upsert(rel, row["type"], None, row["revision"] + 1, 0, 1)
            return {"present": False, "rel": rel, "revision": row["revision"] + 1}
        return {"present": False, "rel": rel, "revision": row["revision"] if row else 0}

    def read(self, rel: str):
        st = self.stat(rel)
        if not st["present"] or st["type"] != "file":
            raise NotFound(f"文件不存在: {rel}")
        with open(os.path.join(self.root_path, rel), "rb") as fh:
            data = fh.read()
        return data, sha256_bytes(data), st["revision"]

    # ---------------- 写入：暂存 -> 原子提交 ----------------
    def _tmp_path(self, request_id):
        return os.path.join(self.root_path, RESERVED, "tmp", request_id)

    def stage(self, request_id, rel, data: bytes, expected_digest=None):
        """先写临时对象并核完整摘要（写入 + 回读双向核对）。"""
        rel = self.norm(rel)
        req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
        if req:
            return req
        digest = sha256_bytes(data)
        if expected_digest and digest != expected_digest:
            raise AdapterError(f"暂存摘要校验失败: {rel}")
        tmp = self._tmp_path(request_id)
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        with open(tmp, "rb") as fh:
            back = fh.read()
        if sha256_bytes(back) != digest:
            os.unlink(tmp)
            raise AdapterError(f"暂存回读校验失败: {rel}")
        ts = now_iso()
        self.db.execute(
            "INSERT INTO requests(request_id,root,op,rel,status,digest,size,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (request_id, self.root_id, "write", rel, "staged", digest, len(data), ts, ts))
        return self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))

    def abort_stage(self, request_id):
        req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
        if req and req["status"] == "staged":
            tmp = self._tmp_path(request_id)
            if os.path.exists(tmp):
                os.unlink(tmp)
            self.db.execute(
                "UPDATE requests SET status='failed', error='aborted', updated_at=? WHERE request_id=?",
                (now_iso(), request_id))

    def commit(self, request_id, rel, expected_revision: int):
        """按预期修订原子核对后提交；同一请求号重复提交返回首次结果（丢响应幂等）。"""
        rel = self.norm(rel)
        with self.db.lock:
            req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
            if not req:
                raise NotFound(f"未知请求号: {request_id}")
            if req["status"] == "committed":
                return req
            if req["status"] != "staged":
                raise AdapterError(f"请求状态不可提交: {req['status']}")
            current = self.current_revision(rel)
            if current != expected_revision:
                self.db.execute(
                    "UPDATE requests SET status='failed', error=?, updated_at=? WHERE request_id=?",
                    (f"revision_mismatch expected={expected_revision} current={current}", now_iso(), request_id))
                raise RevisionMismatch(rel, expected_revision, current)
            tmp = self._tmp_path(request_id)
            if not os.path.exists(tmp):
                self.db.execute(
                    "UPDATE requests SET status='failed', error='tmp_missing', updated_at=? WHERE request_id=?",
                    (now_iso(), request_id))
                raise AdapterError("临时对象缺失")
            with open(tmp, "rb") as fh:
                data = fh.read()
            if sha256_bytes(data) != req["digest"]:
                self.db.execute(
                    "UPDATE requests SET status='failed', error='tmp_digest_mismatch', updated_at=? WHERE request_id=?",
                    (now_iso(), request_id))
                raise AdapterError("临时对象摘要不符")
            self._ensure_parents(rel)
            ap = self.abs_path(rel)
            os.replace(tmp, ap)  # 原子替换
            new_rev = current + 1
            self._upsert(rel, "file", req["digest"], new_rev, len(data), 0)
            self.db.execute(
                "UPDATE requests SET status='committed', expected_revision=?, result_revision=?, updated_at=? WHERE request_id=?",
                (expected_revision, new_rev, now_iso(), request_id))
            return self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))

    # ---------------- 删除：先转可恢复隔离 ----------------
    def delete(self, request_id, rel, expected_revision: int):
        rel = self.norm(rel)
        with self.db.lock:
            req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
            if req:
                if req["status"] == "committed":
                    return req
                raise AdapterError(f"请求号已使用: {request_id}")
            row = self._entry(rel)
            current = row["revision"] if row else 0
            if current != expected_revision:
                raise RevisionMismatch(rel, expected_revision, current)
            ap = self.abs_path(rel)
            if not row or row["deleted"] or not os.path.exists(ap):
                raise NotFound(f"路径不存在: {rel}")
            if row["type"] == "dir" and os.listdir(ap):
                raise AdapterError(f"目录非空，不能删除: {rel}")
            qid = new_id("q")
            qpath = os.path.join(self.root_path, RESERVED, "quarantine", qid + "_" + rel.replace("/", "__"))
            os.replace(ap, qpath)  # 转入隔离区，可恢复
            new_rev = current + 1
            self._upsert(rel, row["type"], None, new_rev, 0, 1)
            ts = now_iso()
            self.db.execute(
                "INSERT INTO quarantine(id,root,rel,type,digest,revision,qpath,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,'quarantined',?)",
                (qid, self.root_id, rel, row["type"], row["digest"], new_rev, qpath, ts))
            self.db.execute(
                "INSERT INTO requests(request_id,root,op,rel,status,expected_revision,result_revision,digest,created_at,updated_at)"
                " VALUES(?,?,?,?,'committed',?,?,?,?,?)",
                (request_id, self.root_id, "delete", rel, expected_revision, new_rev, row["digest"], ts, ts))
            return self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))

    def mkdir(self, request_id, rel, expected_revision: int = 0):
        rel = self.norm(rel)
        with self.db.lock:
            req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
            if req:
                if req["status"] == "committed":
                    return req
                raise AdapterError(f"请求号已使用: {request_id}")
            row = self._entry(rel)
            current = row["revision"] if row else 0
            if current != expected_revision:
                raise RevisionMismatch(rel, expected_revision, current)
            if row and not row["deleted"]:
                raise AdapterError(f"路径已存在: {rel}")
            ap = self.abs_path(rel)
            if os.path.exists(ap):
                raise AdapterError(f"路径已存在(未登记): {rel}")
            self._ensure_parents(rel)
            os.makedirs(ap)
            new_rev = current + 1
            self._upsert(rel, "dir", None, new_rev, 0, 0)
            ts = now_iso()
            self.db.execute(
                "INSERT INTO requests(request_id,root,op,rel,status,expected_revision,result_revision,created_at,updated_at)"
                " VALUES(?,?,?,?,'committed',?,?,?,?)",
                (request_id, self.root_id, "mkdir", rel, expected_revision, new_rev, ts, ts))
            return self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))

    # ---------------- 模拟编辑端便捷入口（同样经过 stage/commit/delete） ----------------
    def write(self, rel, data: bytes, request_id=None, expected_revision=None):
        rel = self.norm(rel)
        request_id = request_id or new_id("w")
        if expected_revision is None:
            expected_revision = self.current_revision(rel)
        self.stage(request_id, rel, data)
        return self.commit(request_id, rel, expected_revision)

    def append(self, rel, data: bytes, request_id=None):
        rel = self.norm(rel)
        try:
            old, _, _ = self.read(rel)
        except NotFound:
            old = b""
        return self.write(rel, old + data, request_id=request_id)

    def delete_console(self, rel, request_id=None):
        rel = self.norm(rel)
        return self.delete(request_id or new_id("d"), rel, self.current_revision(rel))

    def mkdir_console(self, rel, request_id=None):
        rel = self.norm(rel)
        return self.mkdir(request_id or new_id("m"), rel, self.current_revision(rel))

    def move(self, request_id, old_rel, new_rel, expected_revision=None):
        """改名/移动：同一物理对象换路径，登记表上旧路径落墓碑、新路径继承修订+1。

        身份不在这里决定（身份由登记处管理）；适配器只保证真实文件原子移动且可核对。
        """
        old_rel = self.norm(old_rel)
        new_rel = self.norm(new_rel)
        with self.db.lock:
            req = self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))
            if req:
                if req["status"] == "committed":
                    return req
                raise AdapterError(f"请求号已使用: {request_id}")
            row = self._entry(old_rel)
            current = row["revision"] if row else 0
            if expected_revision is not None and current != expected_revision:
                raise RevisionMismatch(old_rel, expected_revision, current)
            if not row or row["deleted"]:
                raise NotFound(f"源路径不存在: {old_rel}")
            src = self.abs_path(old_rel)
            if not os.path.exists(src):
                raise NotFound(f"源路径真实文件缺失: {old_rel}")
            dst = self.abs_path(new_rel)
            if os.path.exists(dst):
                raise AdapterError(f"目标路径已被占用: {new_rel}")
            if row["type"] == "file":
                self._ensure_parents(new_rel)
            else:
                self._ensure_parents(new_rel)
            os.replace(src, dst)
            new_rev = current + 1
            self._upsert(old_rel, row["type"], None, new_rev, 0, 1)
            if row["type"] == "file":
                with open(dst, "rb") as fh:
                    data = fh.read()
                digest = sha256_bytes(data)
                self._upsert(new_rel, "file", digest, new_rev + 1, len(data), 0)
                result_rev = new_rev + 1
            else:
                self._upsert(new_rel, "dir", None, new_rev + 1, 0, 0)
                digest = None
                result_rev = new_rev + 1
            ts = now_iso()
            self.db.execute(
                "INSERT INTO requests(request_id,root,op,rel,status,expected_revision,result_revision,digest,created_at,updated_at)"
                " VALUES(?,?,?,?,'committed',?,?,?,?,?)",
                (request_id, self.root_id, "rename", new_rel, current, result_rev, digest, ts, ts))
            return self.db.one("SELECT * FROM requests WHERE request_id=?", (request_id,))

    # ---------------- 请求号查询 / 隔离区 / 保留区 ----------------
    def get_request(self, request_id):
        return self.db.one("SELECT * FROM requests WHERE request_id=? AND root=?",
                           (request_id, self.root_id))

    def list_quarantine(self):
        return self.db.query(
            "SELECT * FROM quarantine WHERE root=? ORDER BY created_at DESC", (self.root_id,))

    def restore_quarantine(self, qid):
        with self.db.lock:
            q = self.db.one("SELECT * FROM quarantine WHERE id=?", (qid,))
            if not q or q["root"] != self.root_id:
                raise NotFound("隔离对象不存在")
            if q["status"] != "quarantined":
                raise AdapterError(f"隔离对象已处理: {q['status']}")
            rel = q["rel"]
            ap = self.abs_path(rel)
            if os.path.exists(ap):
                raise AdapterError(f"原路径已被占用: {rel}")
            self._ensure_parents(rel)
            os.replace(q["qpath"], ap)
            row = self._entry(rel)
            new_rev = (row["revision"] if row else 0) + 1
            if q["type"] == "file":
                with open(ap, "rb") as fh:
                    digest = sha256_bytes(fh.read())
                size = os.path.getsize(ap)
                self._upsert(rel, "file", digest, new_rev, size, 0)
            else:
                self._upsert(rel, "dir", None, new_rev, 0, 0)
            self.db.execute(
                "UPDATE quarantine SET status='restored', resolved_at=? WHERE id=?",
                (now_iso(), qid))
            return {"rel": rel, "revision": new_rev}

    def purge_quarantine(self, qid):
        with self.db.lock:
            q = self.db.one("SELECT * FROM quarantine WHERE id=?", (qid,))
            if not q or q["root"] != self.root_id:
                raise NotFound("隔离对象不存在")
            if q["status"] != "quarantined":
                raise AdapterError(f"隔离对象已处理: {q['status']}")
            if os.path.isdir(q["qpath"]):
                shutil.rmtree(q["qpath"])
            elif os.path.exists(q["qpath"]):
                os.unlink(q["qpath"])
            self.db.execute(
                "UPDATE quarantine SET status='purged', resolved_at=? WHERE id=?",
                (now_iso(), qid))
            return {"rel": q["rel"], "purged": True}

    def write_reserved(self, subdir, name, data: bytes) -> str:
        """在适配器保留区写不可变副本（如冲突副本），返回相对根的路径。不参与普通扫描。"""
        if subdir not in ("conflicts",):
            raise PathIssue(f"非法保留区子目录: {subdir}")
        dest_rel = f"{RESERVED}/{subdir}/{name}"
        dest = os.path.join(self.root_path, dest_rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            raise AdapterError(f"保留区副本已存在(不可变): {dest_rel}")
        with open(dest, "wb") as fh:
            fh.write(data)
        os.chmod(dest, 0o444)  # 不可变
        return dest_rel

    def tree(self):
        return self.db.query(
            "SELECT rel, type, digest, revision, size, updated_at FROM entries"
            " WHERE root=? AND deleted=0 ORDER BY rel", (self.root_id,))
