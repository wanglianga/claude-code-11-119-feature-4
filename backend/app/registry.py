"""三副本身份登记、离线重接与删除知识服务。

与原两端路径级同步引擎并存：本模块面向“登记副本”模型，核心规则——

- 每个文件分配**永不复用的身份**（file_id）；文件夹路径只是当前位置，不充当身份：
  改名/移动携带原身份（adapter.move + 更新 current_path），删除后在同路径重建是**新身份**。
- 每个登记副本另存两类本地事实：不可变的**已确认基线**（rg_replica_baselines，
  身份+路径+摘要+已覆盖操作位置 seq）与**本地待上传操作**（rg_pending_ops，带 dedup_key，
  同一操作重报命中同键，不重复创建身份）。
- 删除知识两条路，都支持同一种离线重接，且元信息不因几天未连接而失效：
  1) 逐身份墓碑 rg_tombstones：对落后副本补差直接，长期累积元信息；
  2) 检查点 rg_checkpoints：含全部存活身份/路径/摘要与已覆盖操作位置，可裁剪旧墓碑，
     但落后副本必须把当前清单与它仍保有的旧基线、本地操作完整比较，不能把整目录当新件上传。
- 离线重接区分三类，不按连接时刻决定谁较新，而按身份+基线摘要+本地操作判定：
  未改旧件（保留删除）/ 并发修改（改删冲突）/ 真正新建（新身份+路径占用核对）。
- 本地旧基线丢失 -> 整副本标为待人工恢复，不猜哪些文件是删除后复活。
- 检查点只在存活清单与覆盖操作位置全部固定后发布；生成期间的新修改进入后续状态，
  旧检查点抹不掉它。重接会话可中断继续。
- 退出登记的副本旧资格（epoch）失效，重现必须重新登记并保全本地内容。
"""
import json
import os

from .adapter import AdapterError, DirectoryAdapter, new_id, sha256_bytes
from .db import now_iso

REPLICA_LABELS = {"A": "甲端", "B": "乙端", "C": "丙端"}


class RegistryError(AdapterError):
    pass


class RetiredError(RegistryError):
    status = 403


class ManualRecoveryError(RegistryError):
    status = 409


class Registry:
    def __init__(self, db, adapters, data_dir):
        self.db = db
        self.adapters = adapters  # {"A": adapter, "B": ..., "C": ...}
        self.data_dir = data_dir
        self.blobs_dir = os.path.join(data_dir, "registry_blobs")
        os.makedirs(self.blobs_dir, exist_ok=True)

    # ---------------- 基础工具 ----------------
    def store_blob(self, data: bytes) -> str:
        digest = sha256_bytes(data)
        p = os.path.join(self.blobs_dir, digest)
        if not os.path.exists(p):
            tmp = p + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, p)
        return digest

    def blob_bytes(self, digest):
        if not digest:
            return None
        p = os.path.join(self.blobs_dir, digest)
        if os.path.exists(p):
            with open(p, "rb") as fh:
                return fh.read()
        return None

    def _log_op(self, op, file_id=None, path=None, digest=None, actor="system", session_id=None):
        cur = self.db.execute(
            "INSERT INTO rg_operations(op,file_id,path,digest,actor,session_id,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (op, file_id, path, digest, actor, session_id, now_iso()))
        return cur.lastrowid

    def max_seq(self):
        row = self.db.one("SELECT MAX(seq) m FROM rg_operations")
        return row["m"] or 0

    def _replica(self, rid):
        r = self.db.one("SELECT * FROM rg_replicas WHERE id=?", (rid,))
        if not r:
            raise RegistryError(f"副本未登记: {rid}")
        return r

    def _require_active(self, rid):
        r = self._replica(rid)
        if r["status"] == "retired":
            raise RetiredError(f"副本 {rid} 已退出登记（旧 epoch {r['epoch']}），须重新登记后才能写回")
        return r

    def _ad(self, rid):
        ad = self.adapters.get(rid)
        if not ad:
            raise RegistryError(f"副本没有目录适配器: {rid}")
        return ad

    # ---------------- 副本登记 / 离线 / 退出 / 重新登记 ----------------
    def register_replica(self, rid, label=None, root_path=None):
        existing = self.db.one("SELECT * FROM rg_replicas WHERE id=?", (rid,))
        if existing:
            return existing
        if root_path is None:
            root_path = self._ad(rid).root_path
        self.db.execute(
            "INSERT INTO rg_replicas(id,label,root_path,status,epoch,last_seen,updated_at)"
            " VALUES(?,?,?,'online',1,?,?)",
            (rid, label or REPLICA_LABELS.get(rid, rid), root_path, now_iso(), now_iso()))
        self._log_op("register", path=root_path, actor=rid)
        return self._replica(rid)

    def set_offline(self, rid):
        self._require_active(rid)
        self.db.execute("UPDATE rg_replicas SET status='offline', updated_at=? WHERE id=?",
                        (now_iso(), rid))
        return self._replica(rid)

    def set_online(self, rid):
        r = self._require_active(rid)
        self.db.execute("UPDATE rg_replicas SET status='online', last_seen=?, updated_at=? WHERE id=?",
                        (now_iso(), now_iso(), rid))
        return self._replica(rid)

    def retire(self, rid):
        """退出登记：本地内容（真实目录/隔离区）原样保全，仅作废旧资格。"""
        r = self._replica(rid)
        self.db.execute("UPDATE rg_replicas SET status='retired', updated_at=? WHERE id=?",
                        (now_iso(), rid))
        self._log_op("retire", path=rid, actor=rid)
        return self._replica(rid)

    def reregister(self, rid):
        """旧副本重现：重新登记，epoch+1，保全本地内容；旧 epoch 的写回将被拒绝。"""
        r = self._replica(rid)
        new_epoch = r["epoch"] + 1
        # 旧待上传操作标记为旧资格，留痕但不再自动套用
        self.db.execute(
            "UPDATE rg_pending_ops SET status='superseded', updated_at=? WHERE replica=? AND status='pending'",
            (now_iso(), rid))
        self.db.execute(
            "UPDATE rg_replicas SET status='online', epoch=?, baseline_missing=1, last_seen=?, updated_at=? WHERE id=?",
            (new_epoch, now_iso(), now_iso(), rid))
        seq = self._log_op("reregister", path=rid, actor=rid)
        return {"replica": rid, "epoch": new_epoch, "seq": seq,
                "note": "已重新登记并保全本地内容；旧资格作废，基线需人工恢复后才能自动重接"}

    def mark_baseline_missing(self, rid, note="本地不可变基线丢失"):
        self._require_active(rid)
        self.db.execute("UPDATE rg_replicas SET baseline_missing=1, note=?, updated_at=? WHERE id=?",
                        (note, now_iso(), rid))
        return self._replica(rid)

    def manual_recovery_done(self, rid):
        """人工核对并重建基线后解除标记（不自动猜测，必须显式确认）。"""
        r = self._replica(rid)
        if not r["baseline_missing"]:
            return r
        self.db.execute("UPDATE rg_replicas SET baseline_missing=0, note='', updated_at=? WHERE id=?",
                        (now_iso(), rid))
        return self._replica(rid)

    # ---------------- 身份 ----------------
    def _identity(self, file_id):
        return self.db.one("SELECT * FROM rg_identities WHERE file_id=?", (file_id,))

    def _live_id_at(self, path):
        return self.db.one(
            "SELECT * FROM rg_identities WHERE current_path=? AND live=1 ORDER BY updated_at DESC LIMIT 1",
            (path,))

    def _replica_known_id(self, rid, path):
        """离线副本按自己保有的事实识别身份：不可变基线 → 本地待上传新建 → 当前存活身份。"""
        b = self.db.one(
            "SELECT * FROM rg_replica_baselines WHERE replica=? AND path=?", (rid, path))
        if b:
            return self._identity(b["file_id"])
        # 离线新建的文件全局身份尚未在册，但待上传操作里已固定 file_id
        p = self.db.one(
            "SELECT * FROM rg_pending_ops WHERE replica=? AND op='create' AND new_path=?"
            " ORDER BY created_at DESC LIMIT 1", (rid, path))
        if p:
            ident = self._identity(p["file_id"])
            if ident:
                return ident
            return {"file_id": p["file_id"], "current_path": path, "live": 1, "type": "file"}
        return self._live_id_at(path)

    def alloc_id(self):
        return "fid_" + new_id("")

    def confirm_baseline(self, rid, file_id, path, digest, seq=None):
        """登记副本的不可变已确认基线：身份+路径+摘要+已覆盖操作位置。"""
        if seq is None:
            seq = self.max_seq()
        self.db.execute(
            "INSERT INTO rg_replica_baselines(replica,file_id,path,digest,seq,updated_at)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(replica,file_id) DO UPDATE SET"
            " path=excluded.path,digest=excluded.digest,seq=excluded.seq,updated_at=excluded.updated_at",
            (rid, file_id, path, digest, seq, now_iso()))

    def _get_pending(self, rid, dedup_key):
        return self.db.one("SELECT * FROM rg_pending_ops WHERE replica=? AND dedup_key=?",
                           (rid, dedup_key))

    def _record_pending(self, rid, dedup_key, op, file_id, old_path, new_path, digest, session_id=None):
        pid = new_id("po")
        self.db.execute(
            "INSERT INTO rg_pending_ops(id,replica,dedup_key,op,file_id,old_path,new_path,digest,"
            " status,session_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?)",
            (pid, rid, dedup_key, op, file_id, old_path, new_path, digest,
             session_id, now_iso(), now_iso()))
        return self.db.one("SELECT * FROM rg_pending_ops WHERE id=?", (pid,))

    # ---- 本地真实改动 ----
    # 在线：真实落盘 + 即时改全局身份/墓碑/操作位置；
    # 离线：只真实落盘 + 记“本地待上传操作”，不动全局状态，重接时再按身份核对分类。
    # 两种情况都用 dedup_key 幂等：同一操作重报命中同键，绝不重复创建身份。
    def local_create(self, rid, path, data: bytes, dedup_key, session_id=None):
        """新建 = 全新身份。同一 dedup_key 重报不重复创建身份。"""
        r = self._require_active(rid)
        existed = self._get_pending(rid, dedup_key)
        if existed:
            return {"idempotent": True, "pending": existed, "file_id": existed["file_id"]}
        digest = self.store_blob(data)
        file_id = self.alloc_id()  # 身份随待上传操作固定，离线重报也复用同一身份
        self._ad(rid).write(path, data)  # 真实落盘（经适配器 stage/commit）
        po = self._record_pending(rid, dedup_key, "create", file_id, None, path, digest, session_id)
        seq = None
        if r["status"] == "online":
            ts = now_iso()
            self.db.execute(
                "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                " VALUES(?,?,?,'file',1,?,?)",
                (file_id, rid, path, ts, ts))
            seq = self._log_op("create", file_id, path, digest, actor=rid, session_id=session_id)
        return {"idempotent": False, "file_id": file_id, "seq": seq, "pending": po,
                "offline": seq is None}

    def local_modify(self, rid, path, data: bytes, dedup_key, session_id=None):
        """修改既有身份：身份不变。离线只真实落盘+记待上传，不改不可变基线与全局状态。"""
        r = self._require_active(rid)
        existed = self._get_pending(rid, dedup_key)
        if existed:
            return {"idempotent": True, "pending": existed, "file_id": existed["file_id"]}
        ident = self._replica_known_id(rid, path)
        if not ident:
            raise RegistryError(f"路径没有副本已知身份可修改: {path}")
        digest = self.store_blob(data)
        self._ad(rid).write(path, data)
        po = self._record_pending(rid, dedup_key, "modify", ident["file_id"], path, path,
                                  digest, session_id)
        seq = None
        if r["status"] == "online":
            seq = self._log_op("modify", ident["file_id"], path, digest, actor=rid,
                               session_id=session_id)
        return {"idempotent": False, "file_id": ident["file_id"], "seq": seq, "pending": po,
                "offline": seq is None}

    def local_rename(self, rid, old_path, new_path, dedup_key, session_id=None):
        """改名不换身份：同一 file_id。离线只动真实文件并记待上传，全局位置重接后再迁。"""
        r = self._require_active(rid)
        existed = self._get_pending(rid, dedup_key)
        if existed:
            return {"idempotent": True, "pending": existed, "file_id": existed["file_id"]}
        ident = self._replica_known_id(rid, old_path)
        if not ident:
            raise RegistryError(f"源路径没有副本已知身份: {old_path}")
        self._ad(rid).move(new_id("mv"), old_path, new_path)  # 真实原子移动
        po = self._record_pending(rid, dedup_key, "rename", ident["file_id"], old_path,
                                  new_path, None, session_id)
        seq = None
        if r["status"] == "online":
            self.db.execute("UPDATE rg_identities SET current_path=?, updated_at=? WHERE file_id=?",
                            (new_path, now_iso(), ident["file_id"]))
            seq = self._log_op("rename", ident["file_id"], new_path, None, actor=rid,
                               session_id=session_id)
        return {"idempotent": False, "file_id": ident["file_id"], "seq": seq, "pending": po,
                "offline": seq is None}

    def local_delete(self, rid, path, dedup_key, session_id=None):
        """删除：在线即落墓碑（身份 live=0，永不复用）；离线只转隔离区+记待上传，重接再核对。"""
        r = self._require_active(rid)
        existed = self._get_pending(rid, dedup_key)
        if existed:
            return {"idempotent": True, "pending": existed, "file_id": existed["file_id"]}
        ident = self._replica_known_id(rid, path)
        if not ident:
            raise RegistryError(f"路径没有副本已知身份可删除: {path}")
        st = self._ad(rid).stat(path)
        if st["present"]:
            self._ad(rid).delete_console(path)  # 转可恢复隔离区，不永久清除
        base = self.db.one(
            "SELECT digest FROM rg_replica_baselines WHERE replica=? AND file_id=?",
            (rid, ident["file_id"]))
        digest = base["digest"] if base else None
        po = self._record_pending(rid, dedup_key, "delete", ident["file_id"], path, None,
                                  digest, session_id)
        seq = None
        if r["status"] == "online":
            if ident["live"]:
                self.db.execute("UPDATE rg_identities SET live=0, updated_at=? WHERE file_id=?",
                                (now_iso(), ident["file_id"]))
            seq = self._log_op("delete", ident["file_id"], path, digest,
                               actor=rid, session_id=session_id)
            self.db.execute(
                "INSERT INTO rg_tombstones(file_id,path,digest,deleted_seq,deleted_by,confirmed_by,created_at)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET"
                " path=excluded.path,deleted_seq=excluded.deleted_seq,deleted_by=excluded.deleted_by",
                (ident["file_id"], path, digest, seq, rid, json.dumps([rid]), now_iso()))
        return {"idempotent": False, "file_id": ident["file_id"], "seq": seq, "pending": po,
                "offline": seq is None}

    # ---------------- 删除确认（在线副本）与墓碑 ----------------
    def confirm_delete(self, rid, file_id):
        """在线副本确认某身份已删除：移除本地副本（转隔离区），追加 confirmed_by。"""
        self._require_active(rid)
        t = self.db.one("SELECT * FROM rg_tombstones WHERE file_id=?", (file_id,))
        if not t:
            raise RegistryError("没有该身份的删除墓碑")
        confirmed = json.loads(t["confirmed_by"])
        if rid in confirmed:
            return {"file_id": file_id, "already": True}
        # 该副本若仍持有旧文件，转隔离区
        ident = self._identity(file_id)
        ad = self._ad(rid)
        st = ad.stat(ident["current_path"]) if ident else None
        if st and st["present"]:
            ad.delete_console(ident["current_path"])
        confirmed.append(rid)
        self.db.execute("UPDATE rg_tombstones SET confirmed_by=? WHERE file_id=?",
                        (json.dumps(confirmed), file_id))
        return {"file_id": file_id, "confirmed_by": confirmed}

    def tombstone_for(self, file_id):
        return self.db.one("SELECT * FROM rg_tombstones WHERE file_id=?", (file_id,))

    # ---------------- 检查点（删除知识第二条路）----------------
    def begin_checkpoint(self):
        """开始生成：此刻冻结存活清单与覆盖操作位置；之后的新修改不进入本检查点。"""
        active = self.db.one("SELECT * FROM rg_checkpoints WHERE status='building'")
        if active:
            return active
        cover_seq = self.max_seq()
        live = self._live_snapshot()
        cur = self.db.execute(
            "INSERT INTO rg_checkpoints(seq,status,live_json,cover_seq,building_since,note)"
            " VALUES(NULL,'building',?,?,?,'')",
            (json.dumps(live, ensure_ascii=False), cover_seq, now_iso()))
        return self.db.one("SELECT * FROM rg_checkpoints WHERE seq=?", (cur.lastrowid,))

    def _live_snapshot(self):
        """全部存活身份的当前清单：身份 + 当前路径 + 类型 + 最近摘要。"""
        rows = self.db.query(
            "SELECT file_id, current_path path, type FROM rg_identities WHERE live=1 ORDER BY current_path")
        out = []
        for r in rows:
            op = self.db.one(
                "SELECT digest FROM rg_operations WHERE file_id=? AND digest IS NOT NULL"
                " ORDER BY seq DESC LIMIT 1", (r["file_id"],))
            out.append({"file_id": r["file_id"], "path": r["path"], "type": r["type"],
                        "digest": op["digest"] if op else None})
        return out

    def publish_checkpoint(self):
        """仅在存活清单与覆盖操作位置固定（building 期已冻结）后发布。

        生成期间到达的新修改 seq > cover_seq，属于后续状态，旧检查点抹不掉它们。
        """
        cp = self.db.one("SELECT * FROM rg_checkpoints WHERE status='building' ORDER BY cover_seq DESC LIMIT 1")
        if not cp:
            raise RegistryError("没有生成中的检查点")
        latest_seq = self.max_seq()
        new_after = latest_seq - cp["cover_seq"]
        # 先把更早的已发布检查点降为 superseded（行保留，不抹历史）
        self.db.execute(
            "UPDATE rg_checkpoints SET status='superseded' WHERE status='published' AND cover_seq<?",
            (cp["cover_seq"],))
        # 仅发布当前这一个 building 检查点；生成期间新到的操作（seq>cover_seq）不被纳入
        self.db.execute(
            "UPDATE rg_checkpoints SET status='published', published_at=?, note=? WHERE seq=?",
            (now_iso(),
             f"发布时另有 {new_after} 条操作进入后续状态（seq>{cp['cover_seq']}），不在本检查点内",
             cp["seq"]))
        # 覆盖范围内的旧删除墓碑可被裁剪（检查点存活清单已承载等价语义）
        self.db.execute(
            "UPDATE rg_tombstones SET checkpoint_seq=? WHERE checkpoint_seq IS NULL AND deleted_seq<=?",
            (cp["cover_seq"], cp["cover_seq"]))
        self._log_op("checkpoint", path=f"cover_seq={cp['cover_seq']}", actor="system")
        return self.db.one("SELECT * FROM rg_checkpoints WHERE seq=?", (cp["seq"],))

    def latest_checkpoint(self):
        return self.db.one(
            "SELECT * FROM rg_checkpoints WHERE status='published' ORDER BY cover_seq DESC LIMIT 1")

    def compact_tombstones(self):
        """裁剪已被检查点覆盖的旧删除明细（检查点仍保留存活清单，语义不丢）。"""
        rows = self.db.query(
            "SELECT file_id FROM rg_tombstones WHERE checkpoint_seq IS NOT NULL")
        n = len(rows)
        self.db.execute("DELETE FROM rg_tombstones WHERE checkpoint_seq IS NOT NULL")
        return {"compacted": n}

    # ---------------- 离线重接 ----------------
    def current_tree(self, rid):
        """读副本真实目录（经适配器扫描），返回 path -> 条目；剔除适配器保留区。"""
        from .adapter import RESERVED
        entries = self._ad(rid).scan()["entries"]
        return {p: e for p, e in entries.items()
                if p != RESERVED and not p.startswith(RESERVED + "/")}

    def start_reconnect(self, rid, mode="tombstone"):
        """开始离线重接：完整比较当前清单 vs 副本旧基线 + 本地待上传操作。

        绝不把本地整目录当新文件上传；每个当前文件都要能由旧基线身份或本地操作解释。
        """
        r = self._require_active(rid)
        if mode not in ("tombstone", "checkpoint"):
            raise RegistryError("mode 须为 tombstone 或 checkpoint")
        sid = new_id("rs")
        manifest_range = ""
        if mode == "checkpoint":
            cp = self.latest_checkpoint()
            if not cp:
                raise RegistryError("没有已发布检查点，无法用 checkpoint 模式重接")
            manifest_range = f"checkpoint@cover_seq={cp['cover_seq']}"
        else:
            manifest_range = f"tombstones@max_seq={self.max_seq()}"
        self.db.execute(
            "INSERT INTO rg_sessions(id,replica,replica_epoch,mode,status,manifest_range,created_at,updated_at)"
            " VALUES(?,?,?,?,'reading',?,?,?)",
            (sid, rid, r["epoch"], mode, manifest_range, now_iso(), now_iso()))

        # 旧基线缺失：不猜，整批标人工恢复
        if r["baseline_missing"]:
            tree = self.current_tree(rid)
            for path in sorted(tree):
                self._add_session_item(sid, None, path, "manual_recovery", "blocked",
                                       tree[path].get("digest"), None,
                                       "本地不可变基线丢失，无法判定是删除后复活还是新建，待人工恢复")
            self._set_session(sid, "waiting", wait_reason="baseline_missing：待人工恢复")
            return self.session_detail(sid)

        self._set_session(sid, "comparing")
        self._compare(sid, rid, r["epoch"], mode)
        return self.session_detail(sid)

    def _set_session(self, sid, status, wait_reason=None, compared=None, manifest_range=None):
        sets = ["status=?", "updated_at=?"]
        params = [status, now_iso()]
        if wait_reason is not None:
            sets.append("wait_reason=?")
            params.append(wait_reason)
        if compared is not None:
            sets.append("compared_json=?")
            params.append(json.dumps(compared, ensure_ascii=False))
        if manifest_range is not None:
            sets.append("manifest_range=?")
            params.append(manifest_range)
        params.append(sid)
        self.db.execute(f"UPDATE rg_sessions SET {', '.join(sets)} WHERE id=?", params)

    def _add_session_item(self, sid, file_id, path, verdict, status, digest, baseline_digest,
                          detail, dedup_key=None):
        iid = new_id("si")
        self.db.execute(
            "INSERT INTO rg_session_items(id,session_id,file_id,path,verdict,status,digest,"
            " baseline_digest,detail,dedup_key,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (iid, sid, file_id, path, verdict, status, digest, baseline_digest, detail,
             dedup_key, now_iso()))
        return iid

    def _add_conflict(self, sid, rid, file_id, path, ctype, replica_digest, registry_state,
                      occupant_id=None, detail=""):
        cid = new_id("rcf")
        self.db.execute(
            "INSERT INTO rg_conflicts(id,session_id,file_id,path,ctype,status,replica,replica_digest,"
            " registry_state,occupant_id,detail,created_at) VALUES(?,?,?,?,?,'open',?,?,?,?,?,?)",
            (cid, sid, file_id, path, ctype, rid, replica_digest, registry_state,
             occupant_id, detail, now_iso()))
        return cid

    def _compare(self, sid, rid, epoch, mode):
        tree = self.current_tree(rid)                       # path -> 真实当前条目
        baselines = {b["file_id"]: b for b in self.db.query(
            "SELECT * FROM rg_replica_baselines WHERE replica=?", (rid,))}
        base_by_path = {b["path"]: b for b in baselines.values()}
        pending = self.db.query(
            "SELECT * FROM rg_pending_ops WHERE replica=? AND status='pending' ORDER BY created_at",
            (rid,))
        pend_by_key = {p["dedup_key"]: p for p in pending}
        # 本地操作解释过的路径/身份，避免把同一改动重复当新件
        explained_paths = set()
        cp_live = {}
        if mode == "checkpoint":
            cp = self.latest_checkpoint()
            for e in json.loads(cp["live_json"]):
                cp_live[e["file_id"]] = e

        compared = []
        conflict_paths = set()
        renamed_ids = {p["file_id"] for p in pending if p["op"] == "rename"}

        # 1) 先逐条处理本地待上传操作（离线期间的真实改动），dedup 幂等
        for p in pending:
            explained_paths.add(p["new_path"] or p["old_path"])
            if p["op"] == "create":
                if p["file_id"] in renamed_ids:
                    # 同一身份“先建后改名”：新建项被改名项覆盖，置 superseded，后续会话不再重处理
                    self.db.execute(
                        "UPDATE rg_pending_ops SET status='superseded', updated_at=?"
                        " WHERE id=?", (now_iso(), p["id"]))
                    self._add_session_item(
                        sid, p["file_id"], p["new_path"], "already_applied", "done", p["digest"],
                        None, "该新建已被同身份的改名操作覆盖，以改名项为准", dedup_key=p["dedup_key"])
                    compared.append({"path": p["new_path"], "verdict": "create_superseded_by_rename"})
                    continue
                self._classify_create(sid, rid, p, tree, mode, cp_live, compared)
            elif p["op"] == "modify":
                self._classify_modify(sid, rid, p, tree, compared)
            elif p["op"] == "delete":
                self._classify_local_delete(sid, rid, p, compared)
            elif p["op"] == "rename":
                self._classify_rename(sid, rid, p, tree, compared)

        # 2) 再扫当前真实树：凡不能由本地操作解释的，必须命中旧基线身份
        for path, e in sorted(tree.items()):
            if path in explained_paths:
                continue
            base = base_by_path.get(path)
            digest = e.get("digest")
            if not base:
                if e.get("type") == "dir":
                    # 适配器写文件时自动建立的父目录：无内容、不存在“删除后复活”歧义，自动补登身份
                    self._add_session_item(sid, None, path, "ensure_dir", "open", None, None,
                                           "自动建立的父目录，补登目录身份（不猜文件复活）")
                    compared.append({"path": path, "verdict": "ensure_dir"})
                    continue
                # 当前文件既无旧基线身份、又无本地新建操作 -> 不能猜，阻塞待人工
                self._add_session_item(sid, None, path, "manual_recovery", "blocked", digest, None,
                                       "当前文件无法由旧基线或本地待上传操作解释，禁止整目录当新件上传")
                compared.append({"path": path, "verdict": "manual_recovery"})
                continue
            file_id = base["file_id"]
            ident = self._identity(file_id)
            if digest == base["digest"]:
                # 副本未改的旧件
                if ident and not ident["live"]:
                    # 登记处已删除（且 B 已确认）-> 未改旧件：保留删除
                    t = self.tombstone_for(file_id)
                    confirmed = json.loads(t["confirmed_by"]) if t else []
                    iid = self._add_session_item(
                        sid, file_id, path, "unchanged_old", "open", digest, base["digest"],
                        f"副本未改旧件；登记处已删除，确认方={confirmed}，重接后保留删除")
                    compared.append({"path": path, "verdict": "unchanged_old", "item": iid})
                else:
                    self._add_session_item(sid, file_id, path, "already_applied", "done",
                                           digest, base["digest"], "未改且登记处仍存活，无需动作")
                    compared.append({"path": path, "verdict": "already_applied"})
            else:
                # 副本在旧身份上改了内容，但没有对应本地 modify 操作记录 -> 并发修改
                self._raise_concurrent(sid, rid, file_id, path, digest, base, ident, compared,
                                        conflict_paths, reason="副本真实内容相对旧基线已改")
        self._set_session(sid, "comparing", compared=compared)

        open_conflicts = self.db.one(
            "SELECT COUNT(*) c FROM rg_conflicts WHERE session_id=? AND status='open'", (sid,))["c"]
        blocked = self.db.one(
            "SELECT COUNT(*) c FROM rg_session_items WHERE session_id=? AND status='blocked'", (sid,))["c"]
        if open_conflicts or blocked:
            self._set_session(sid, "waiting",
                              wait_reason=f"重接等待：{open_conflicts} 个冲突、{blocked} 个人工阻塞待处理")
        else:
            self._set_session(sid, "resolving", wait_reason="")

    def _classify_create(self, sid, rid, p, tree, mode, cp_live, compared):
        path, file_id, digest, key = p["new_path"], p["file_id"], p["digest"], p["dedup_key"]
        ident = self._identity(file_id)
        # 路径占用核对：登记处该路径是否已有别的存活身份
        occupant = self._live_id_at(path)
        if occupant and occupant["file_id"] != file_id:
            cid = self._add_conflict(
                sid, rid, file_id, path, "path_occupied", digest, "occupied_by_new",
                occupant_id=occupant["file_id"],
                detail=f"同名路径已被存活身份 {occupant['file_id']} 占用；本地新件 {file_id} 需换路径或人工裁决")
            self._add_session_item(sid, file_id, path, "path_occupied", "conflict", digest, None,
                                   f"路径占用冲突 {cid}", dedup_key=key)
            compared.append({"path": path, "verdict": "path_occupied", "conflict": cid})
            return
        # 旧身份（同名）在登记处是删除态 -> 这是“删后新建同名、不同身份”，属真正新建
        if ident and not ident["live"]:
            self._add_session_item(sid, file_id, path, "genuine_new", "open", digest, None,
                                   "旧身份已删除，同路径重建为全新身份（身份不复用）", dedup_key=key)
            compared.append({"path": path, "verdict": "genuine_new"})
            return
        # 普通真正新建：登记入册（幂等：身份在 local_create 时已分配，这里只核对）
        self._add_session_item(sid, file_id, path, "genuine_new", "open", digest, None,
                               "本地待上传新建，登记为真正新身份", dedup_key=key)
        compared.append({"path": path, "verdict": "genuine_new"})

    def _registry_digest(self, file_id):
        op = self.db.one(
            "SELECT digest FROM rg_operations WHERE file_id=? AND digest IS NOT NULL"
            " ORDER BY seq DESC LIMIT 1", (file_id,))
        return op["digest"] if op else None

    def _classify_modify(self, sid, rid, p, tree, compared):
        file_id, path, digest, key = p["file_id"], p["new_path"], p["digest"], p["dedup_key"]
        ident = self._identity(file_id)
        base = self.db.one(
            "SELECT * FROM rg_replica_baselines WHERE replica=? AND file_id=?", (rid, file_id))
        base_digest = base["digest"] if base else None
        if ident and not ident["live"]:
            # 在已删除身份上继续修改 -> 改删冲突
            cid = self._add_conflict(
                sid, rid, file_id, path, "edit_delete", digest, "deleted",
                detail="副本在已删除身份上继续修改 → 改删冲突")
            self._add_session_item(sid, file_id, path, "concurrent_modify", "conflict",
                                   digest, base_digest, f"改删冲突 {cid}", dedup_key=key)
            compared.append({"path": path, "verdict": "concurrent_modify", "conflict": cid})
            return
        reg_digest = self._registry_digest(file_id)
        if reg_digest == digest:
            self._add_session_item(sid, file_id, path, "already_applied", "done", digest,
                                   base_digest, "副本与登记处已收敛为同一内容", dedup_key=key)
            compared.append({"path": path, "verdict": "already_applied"})
        elif reg_digest is None or reg_digest == base_digest:
            # 登记处相对旧基线未改 -> 仅副本修改，直接接收（不按连接时刻判新旧）
            self._add_session_item(sid, file_id, path, "accept_modify", "open", digest,
                                   base_digest, "仅副本修改、登记处未改 → 接收副本版本",
                                   dedup_key=key)
            compared.append({"path": path, "verdict": "accept_modify"})
        else:
            # 双方都改成不同内容 -> 双改冲突
            cid = self._add_conflict(
                sid, rid, file_id, path, "edit_edit", digest, "live",
                detail=f"副本与登记处并发改成不同内容（登记处 {reg_digest[:10]} / 副本 {digest[:10]}）")
            self._add_session_item(sid, file_id, path, "concurrent_modify", "conflict",
                                   digest, base_digest, f"双改冲突 {cid}", dedup_key=key)
            compared.append({"path": path, "verdict": "concurrent_modify", "conflict": cid})

    def _raise_concurrent(self, sid, rid, file_id, path, digest, base, ident, compared,
                          conflict_paths, reason="", dedup_key=None):
        if path in conflict_paths:
            return
        base_digest = base["digest"] if base else None
        if ident and not ident["live"]:
            cid = self._add_conflict(sid, rid, file_id, path, "edit_delete", digest, "deleted",
                                     detail=reason + "；身份已删除 → 改删冲突")
            verdict = "concurrent_modify"
            status = "conflict"
        else:
            reg_digest = self._registry_digest(file_id)
            if reg_digest is not None and reg_digest != base_digest and reg_digest != digest:
                cid = self._add_conflict(sid, rid, file_id, path, "edit_edit", digest, "live",
                                         detail=reason + "；双方改成不同内容 → 双改冲突")
                verdict, status = "concurrent_modify", "conflict"
            else:
                # 登记处未改或已收敛：接收副本版本，不开冲突
                self._add_session_item(sid, file_id, path, "accept_modify", "open", digest,
                                       base_digest, reason + "；登记处未改 → 接收副本版本",
                                       dedup_key=dedup_key)
                compared.append({"path": path, "verdict": "accept_modify"})
                return
        conflict_paths.add(path)
        self._add_session_item(sid, file_id, path, verdict, status, digest,
                               base_digest, f"冲突 {cid}", dedup_key=dedup_key)
        compared.append({"path": path, "verdict": verdict, "conflict": cid})

    def _classify_local_delete(self, sid, rid, p, compared):
        # 副本本地删除：若登记处仍存活，作为待上传删除在 apply 阶段落墓碑；这里先登记结论
        file_id, path, key = p["file_id"], p["old_path"], p["dedup_key"]
        ident = self._identity(file_id)
        if ident and not ident["live"]:
            self._add_session_item(sid, file_id, path, "already_applied", "done", p["digest"], None,
                                   "本地删除与登记处删除一致，身份已是删除态", dedup_key=key)
        else:
            self._add_session_item(sid, file_id, path, "accept_delete", "open", p["digest"], None,
                                   "副本本地删除、登记处仍存活 → 应用删除并落墓碑", dedup_key=key)
        compared.append({"path": path, "verdict": "local_delete"})

    def _classify_rename(self, sid, rid, p, tree, compared):
        file_id, key = p["file_id"], p["dedup_key"]
        occupant = self._live_id_at(p["new_path"])
        if occupant and occupant["file_id"] != file_id:
            cid = self._add_conflict(
                sid, rid, file_id, p["new_path"], "path_occupied", None, "occupied_by_new",
                occupant_id=occupant["file_id"],
                detail=f"改名目标路径已被 {occupant['file_id']} 占用，需换路径或人工裁决")
            self._add_session_item(sid, file_id, p["new_path"], "path_occupied", "conflict",
                                   None, None, f"路径占用冲突 {cid}", dedup_key=key)
            compared.append({"path": p["new_path"], "verdict": "path_occupied", "conflict": cid})
            return
        self._add_session_item(sid, file_id, p["new_path"], "accept_rename", "open", None, None,
                               f"改名不换身份 {p['old_path']} → {p['new_path']}（同一 {file_id}）",
                               dedup_key=key)
        compared.append({"path": p["new_path"], "verdict": "accept_rename"})

    # ---------------- 会话执行（可中断继续，幂等）----------------
    def apply_session(self, sid):
        s = self.db.one("SELECT * FROM rg_sessions WHERE id=?", (sid,))
        if not s:
            raise RegistryError("重接会话不存在")
        if s["status"] in ("done", "aborted"):
            return self.session_detail(sid)
        rid, epoch = s["replica"], s["replica_epoch"]
        self._require_active(rid)
        applied, skipped = [], []
        for it in self.db.query(
                "SELECT * FROM rg_session_items WHERE session_id=? ORDER BY rowid", (sid,)):
            if it["status"] in ("done", "conflict", "blocked"):
                skipped.append(it["path"])
                continue
            self._apply_item(rid, epoch, sid, it, applied)
        # 重新评估会话状态
        open_conflicts = self.db.one(
            "SELECT COUNT(*) c FROM rg_conflicts WHERE session_id=? AND status='open'", (sid,))["c"]
        blocked = self.db.one(
            "SELECT COUNT(*) c FROM rg_session_items WHERE session_id=? AND status='blocked'", (sid,))["c"]
        pending_open = self.db.one(
            "SELECT COUNT(*) c FROM rg_session_items WHERE session_id=? AND status='open'", (sid,))["c"]
        if open_conflicts or blocked:
            self._set_session(sid, "waiting",
                              wait_reason=f"重接等待：{open_conflicts} 冲突、{blocked} 人工阻塞")
        elif pending_open:
            self._set_session(sid, "resolving", wait_reason="")
        else:
            self._set_session(sid, "done", wait_reason="")
            # 会话完成：对应待上传操作标记 applied
            self.db.execute(
                "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND session_id=?",
                (now_iso(), rid, sid))
        return self.session_detail(sid)

    def _apply_item(self, rid, epoch, sid, it, applied):
        verdict, path, file_id = it["verdict"], it["path"], it["file_id"]
        ad = self._ad(rid)
        if verdict == "unchanged_old":
            # 保留删除：副本未改旧件，登记处已删 -> 删除本地旧件（转隔离区），追加确认
            st = ad.stat(path)
            if st["present"]:
                ad.delete_console(path)
            t = self.tombstone_for(file_id)
            if t:
                confirmed = json.loads(t["confirmed_by"])
                if rid not in confirmed:
                    confirmed.append(rid)
                    self.db.execute("UPDATE rg_tombstones SET confirmed_by=? WHERE file_id=?",
                                    (json.dumps(confirmed), file_id))
            self._touch_item(it["id"], "done", "未改旧件：已保留删除，本地旧件转隔离区")
            applied.append(path)
        elif verdict == "genuine_new":
            # 真正新建：身份在本地操作时已分配；离线新建的全局身份在此补建（同一身份，幂等）
            ident = self._identity(file_id)
            if not ident:
                ts = now_iso()
                self.db.execute(
                    "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                    " VALUES(?,?,?,'file',1,?,?)",
                    (file_id, rid, path, ts, ts))
                self._log_op("create", file_id, path, it["digest"], actor=rid, session_id=sid)
            elif not ident["live"]:
                # 同名旧身份已删，但本项 file_id 是另一个新身份，正常在册即可
                pass
            self.confirm_baseline(rid, file_id, path, it["digest"])
            self._touch_item(it["id"], "done", "真正新身份已登记（离线补建，身份不复用）并刷新副本基线")
            if it["dedup_key"]:
                self.db.execute(
                    "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND dedup_key=?",
                    (now_iso(), rid, it["dedup_key"]))
            applied.append(path)
        elif verdict == "accept_modify":
            # 仅副本修改、登记处未改：接收副本版本，记全局操作位置并刷新该副本基线
            self._log_op("modify", file_id, path, it["digest"], actor=rid, session_id=sid)
            self.confirm_baseline(rid, file_id, path, it["digest"])
            self._touch_item(it["id"], "done", "已接收副本修改，身份不变")
            if it["dedup_key"]:
                self.db.execute(
                    "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND dedup_key=?",
                    (now_iso(), rid, it["dedup_key"]))
            applied.append(path)
        elif verdict == "accept_delete":
            # 副本本地删除、登记处仍存活：落墓碑，身份 live=0，永不复用
            ident = self._identity(file_id)
            if ident and ident["live"]:
                self.db.execute("UPDATE rg_identities SET live=0, updated_at=? WHERE file_id=?",
                                (now_iso(), file_id))
            seq = self._log_op("delete", file_id, path, it["digest"], actor=rid, session_id=sid)
            self.db.execute(
                "INSERT INTO rg_tombstones(file_id,path,digest,deleted_seq,deleted_by,confirmed_by,created_at)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET"
                " path=excluded.path,deleted_seq=excluded.deleted_seq,deleted_by=excluded.deleted_by",
                (file_id, path, it["digest"], seq, rid, json.dumps([rid]), now_iso()))
            self._touch_item(it["id"], "done", "副本删除已应用，墓碑已记录")
            if it["dedup_key"]:
                self.db.execute(
                    "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND dedup_key=?",
                    (now_iso(), rid, it["dedup_key"]))
            applied.append(path)
        elif verdict == "already_applied":
            self._touch_item(it["id"], "done", it["detail"])
            if it["dedup_key"]:
                self.db.execute(
                    "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND dedup_key=?",
                    (now_iso(), rid, it["dedup_key"]))
        elif verdict == "ensure_dir":
            # 自动补登父目录身份（幂等：已存在身份则复用）
            existing = self._live_id_at(path)
            if existing:
                dir_id = existing["file_id"]
            else:
                dir_id = self.alloc_id()
                ts = now_iso()
                self.db.execute(
                    "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                    " VALUES(?,?,?,'dir',1,?,?)",
                    (dir_id, rid, path, ts, ts))
                self._log_op("create", dir_id, path, None, actor=rid, session_id=sid)
            self.confirm_baseline(rid, dir_id, path, None)
            self._touch_item(it["id"], "done", f"父目录已补登身份 {dir_id}")
            applied.append(path)
        elif verdict == "accept_rename":
            # 改名不换身份：迁移全局身份的当前位置，记操作位置并刷新该副本基线
            po = self.db.one(
                "SELECT * FROM rg_pending_ops WHERE replica=? AND dedup_key=?",
                (rid, it["dedup_key"])) if it["dedup_key"] else None
            old_path = po["old_path"] if po else None
            self.db.execute("UPDATE rg_identities SET current_path=?, updated_at=? WHERE file_id=?",
                            (path, now_iso(), file_id))
            self._log_op("rename", file_id, path, None, actor=rid, session_id=sid)
            self.confirm_baseline(rid, file_id, path, it["digest"])
            self._touch_item(it["id"], "done",
                             f"改名已应用，身份 {file_id} 不变（{old_path} → {path}）")
            if it["dedup_key"]:
                self.db.execute(
                    "UPDATE rg_pending_ops SET status='applied', updated_at=? WHERE replica=? AND dedup_key=?",
                    (now_iso(), rid, it["dedup_key"]))
            applied.append(path)
        elif verdict in ("concurrent_modify", "path_occupied", "manual_recovery"):
            # 冲突/人工项不在自动执行范围，保持等待
            return

    def _touch_item(self, iid, status, detail):
        self.db.execute("UPDATE rg_session_items SET status=?, detail=?, updated_at=? WHERE id=?",
                        (status, detail, now_iso(), iid))

    def resolve_conflict(self, cid, strategy, content=None, new_path=None):
        """处理登记冲突：keep_registry（保留删除/占用）| keep_replica（采用副本）| merged。"""
        cf = self.db.one("SELECT * FROM rg_conflicts WHERE id=?", (cid,))
        if not cf:
            raise RegistryError("冲突不存在")
        if cf["status"] != "open":
            raise RegistryError("冲突已处理")
        rid, path, file_id = cf["replica"], cf["path"], cf["file_id"]
        ad = self._ad(rid)
        if strategy == "keep_registry":
            # 采用登记处状态：改删冲突 => 确认删除；路径占用 => 本地新件挪到人工路径
            if cf["ctype"] == "path_occupied" and new_path:
                req = new_id("mv")
                ad.move(req, path, new_path)
                detail = f"本地新件改名到 {new_path}，原路径留给占用身份 {cf['occupant_id']}"
            else:
                st = ad.stat(path)
                if st["present"]:
                    ad.delete_console(path)
                if cf["ctype"] == "edit_delete":
                    t = self.tombstone_for(file_id)
                    if t:
                        confirmed = json.loads(t["confirmed_by"])
                        if rid not in confirmed:
                            confirmed.append(rid)
                            self.db.execute("UPDATE rg_tombstones SET confirmed_by=? WHERE file_id=?",
                                            (json.dumps(confirmed), file_id))
                detail = "采用登记处状态，本地副本已转隔离区"
        elif strategy == "keep_replica":
            data = ad.read(path)[0] if ad.stat(path)["present"] else self.blob_bytes(cf["replica_digest"])
            if data is None:
                raise RegistryError("副本版本字节不可得")
            digest = self.store_blob(data)
            # 复活/采用副本：若是删除身份，分配新身份（删除身份永不复用）
            new_id_ = self.alloc_id()
            ts = now_iso()
            self.db.execute(
                "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                " VALUES(?,?,?,'file',1,?,?)",
                (new_id_, rid, path, ts, ts))
            self._log_op("create", new_id_, path, digest, actor=rid)
            self.confirm_baseline(rid, new_id_, path, digest)
            detail = f"采用副本内容，分配新身份 {new_id_}（旧删除身份不复用）"
        elif strategy == "merged":
            if content is None:
                raise RegistryError("缺少合并稿")
            data = content.encode("utf-8")
            digest = self.store_blob(data)
            ad.write(path, data)
            new_id_ = self.alloc_id()
            ts = now_iso()
            self.db.execute(
                "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                " VALUES(?,?,?,'file',1,?,?)",
                (new_id_, rid, path, ts, ts))
            self._log_op("create", new_id_, path, digest, actor=rid)
            self.confirm_baseline(rid, new_id_, path, digest)
            detail = f"合并稿落盘，分配新身份 {new_id_}"
        else:
            raise RegistryError(f"未知策略: {strategy}")
        self.db.execute(
            "UPDATE rg_conflicts SET status='resolved', detail=?, resolved_at=? WHERE id=?",
            (detail, now_iso(), cid))
        # 关联会话项解锁
        self.db.execute(
            "UPDATE rg_session_items SET status='done', detail=? WHERE session_id=? AND path=? AND status='conflict'",
            (f"冲突 {cid} 已解决：{detail}", cf["session_id"], path))
        return {"conflict_id": cid, "detail": detail}

    # ---------------- 查询 ----------------
    def list_replicas(self):
        out = []
        for r in self.db.query("SELECT * FROM rg_replicas ORDER BY id"):
            base_n = self.db.one(
                "SELECT COUNT(*) c FROM rg_replica_baselines WHERE replica=?", (r["id"],))["c"]
            pend_n = self.db.one(
                "SELECT COUNT(*) c FROM rg_pending_ops WHERE replica=? AND status='pending'",
                (r["id"],))["c"]
            d = dict(r)
            d["baseline_count"] = base_n
            d["pending_count"] = pend_n
            out.append(d)
        return out

    def list_identities(self, live_only=False):
        sql = "SELECT * FROM rg_identities"
        if live_only:
            sql += " WHERE live=1"
        sql += " ORDER BY current_path"
        rows = self.db.query(sql)
        for r in rows:
            op = self.db.one(
                "SELECT digest FROM rg_operations WHERE file_id=? AND digest IS NOT NULL"
                " ORDER BY seq DESC LIMIT 1", (r["file_id"],))
            r["digest"] = op["digest"] if op else None
        return rows

    def list_tombstones(self):
        return self.db.query("SELECT * FROM rg_tombstones ORDER BY deleted_seq DESC")

    def list_checkpoints(self):
        return self.db.query("SELECT * FROM rg_checkpoints ORDER BY cover_seq DESC")

    def list_pending(self, rid=None):
        if rid:
            return self.db.query(
                "SELECT * FROM rg_pending_ops WHERE replica=? ORDER BY created_at", (rid,))
        return self.db.query("SELECT * FROM rg_pending_ops ORDER BY created_at")

    def list_sessions(self):
        return self.db.query("SELECT * FROM rg_sessions ORDER BY created_at DESC")

    def session_detail(self, sid):
        s = self.db.one("SELECT * FROM rg_sessions WHERE id=?", (sid,))
        if not s:
            return None
        s["items"] = self.db.query(
            "SELECT * FROM rg_session_items WHERE session_id=? ORDER BY rowid", (sid,))
        s["conflicts"] = self.db.query(
            "SELECT * FROM rg_conflicts WHERE session_id=? ORDER BY created_at", (sid,))
        s["compared"] = json.loads(s["compared_json"] or "[]")
        return s

    def list_conflicts(self, status=""):
        if status:
            return self.db.query("SELECT * FROM rg_conflicts WHERE status=? ORDER BY created_at DESC",
                                 (status,))
        return self.db.query("SELECT * FROM rg_conflicts ORDER BY created_at DESC")

    def operations(self, limit=100):
        return self.db.query("SELECT * FROM rg_operations ORDER BY seq DESC LIMIT ?", (limit,))

    # ---------------- 初始化三副本共享基线 ----------------
    def seed_shared(self, files: dict, dirs=None):
        """在 A/B/C 三副本写入同一批共享文件/目录，分配身份并登记三份不可变确认基线。"""
        for rid in ("A", "B", "C"):
            self.register_replica(rid)
        seeded = []
        for d in (dirs or []):
            dir_id = self.alloc_id()
            for rid in ("A", "B", "C"):
                ad = self._ad(rid)
                if not ad.stat(d)["present"]:
                    ad.mkdir_console(d)  # 幂等：已存在则不重建（可能由原引擎种子建立）
            ts = now_iso()
            self.db.execute(
                "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                " VALUES(?,?,?,'dir',1,?,?)",
                (dir_id, "A", d, ts, ts))
            seq = self._log_op("create", dir_id, d, None, actor="seed")
            for rid in ("A", "B", "C"):
                self.confirm_baseline(rid, dir_id, d, None, seq)
            seeded.append({"path": d, "file_id": dir_id, "digest": None, "type": "dir"})
        for path, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            digest = self.store_blob(data)
            file_id = self.alloc_id()
            ts = now_iso()
            for rid in ("A", "B", "C"):
                self._ad(rid).write(path, data)
            self.db.execute(
                "INSERT INTO rg_identities(file_id,origin_replica,current_path,type,live,created_at,updated_at)"
                " VALUES(?,?,?,'file',1,?,?)",
                (file_id, "A", path, ts, ts))
            seq = self._log_op("create", file_id, path, digest, actor="seed")
            for rid in ("A", "B", "C"):
                self.confirm_baseline(rid, file_id, path, digest, seq)
            seeded.append({"path": path, "file_id": file_id, "digest": digest})
        return seeded
