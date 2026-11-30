"""同步引擎：以共同基线核算差异、逐路径执行、两端确认、冲突处理与中断恢复。

核心规则（以最近一次两端已核对相同的逐路径内容为共同基线）：
- 一侧改、另一侧未改 -> 传播；一侧删、另一侧未改 -> 删除（先转隔离区）；
- 改与删并发、或双方改成不同内容 -> 冲突；首次出现且只在一端 -> 复制；
- 缺扫描结果不等于文件不存在：凡涉及"不存在"的判定都经适配器 stat 实际核对；
- 每个文件单独记两端确认与操作号，两端都核对后才更新该路径基线；
- 取消/中断留下明确的部分完成，重启从同一操作事实继续，且不覆盖后来的改动
  （所有提交都按预期修订原子核对，过期计划一律跳过而不是强写）。
"""
import json
import os
import threading
import time

from .adapter import AdapterError, RESERVED, new_id, sha256_bytes
from .db import now_iso

OTHER = {"A": "B", "B": "A"}


def in_scope(rel: str, scope) -> bool:
    if not scope:
        return True
    for s in scope:
        s = (s or "").strip().strip("/")
        if not s:
            continue
        if rel == s or rel.startswith(s + "/"):
            return True
    return False


class Engine:
    def __init__(self, db, adapters, data_dir):
        self.db = db
        self.adapters = adapters  # {"A": DirectoryAdapter, "B": DirectoryAdapter}
        self.data_dir = data_dir
        self.blobs_dir = os.path.join(data_dir, "blobs")
        os.makedirs(self.blobs_dir, exist_ok=True)
        self._threads = {}

    # ---------------- 内容块（基线/冲突副本字节） ----------------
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

    # ---------------- 基线 ----------------
    def set_baseline(self, rel, type_, digest, rev_a, rev_b, source):
        self.db.execute(
            "INSERT INTO baseline(rel,type,digest,rev_a,rev_b,updated_at,source) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(rel) DO UPDATE SET type=excluded.type,digest=excluded.digest,"
            "rev_a=excluded.rev_a,rev_b=excluded.rev_b,updated_at=excluded.updated_at,source=excluded.source",
            (rel, type_, digest, rev_a, rev_b, now_iso(), source))

    def drop_baseline(self, rel):
        self.db.execute("DELETE FROM baseline WHERE rel=?", (rel,))

    # ---------------- 差异核算（从真实文件重新计算） ----------------
    def compute_diff(self, scope=None):
        scans = {rid: ad.scan() for rid, ad in self.adapters.items()}
        issues = scans["A"]["issues"] + scans["B"]["issues"]
        base = {r["rel"]: r for r in self.db.query("SELECT * FROM baseline")}
        paths = set(base) | set(scans["A"]["entries"]) | set(scans["B"]["entries"])
        actions = []
        for rel in sorted(paths):
            if not in_scope(rel, scope):
                continue
            a = scans["A"]["entries"].get(rel)
            b = scans["B"]["entries"].get(rel)
            # 缺扫描结果不等于文件不存在：涉及缺席判定时用 stat 实际核对
            if a is None and (rel in base or b is not None):
                st = self.adapters["A"].stat(rel)
                if st["present"]:
                    a = {"rel": rel, "type": st["type"], "digest": st["digest"],
                         "size": st["size"], "revision": st["revision"]}
            if b is None and (rel in base or a is not None):
                st = self.adapters["B"].stat(rel)
                if st["present"]:
                    b = {"rel": rel, "type": st["type"], "digest": st["digest"],
                         "size": st["size"], "revision": st["revision"]}
            rev_a = a["revision"] if a else self.adapters["A"].current_revision(rel)
            rev_b = b["revision"] if b else self.adapters["B"].current_revision(rel)
            act = self._classify(rel, a, b, base.get(rel), rev_a, rev_b)
            if act:
                actions.append(act)
        actions.sort(key=self._order_key)
        return {"actions": actions, "issues": issues, "scanned_at": now_iso()}

    def _classify(self, rel, a, b, base, rev_a, rev_b):
        bd = base["digest"] if base else None
        btype = base["type"] if base else None

        def act(action, type_, reason, digest=None, ps=0, pd=0):
            return {"rel": rel, "type": type_, "action": action, "reason": reason,
                    "planned_digest": digest, "planned_rev_src": ps, "planned_rev_dst": pd,
                    "rev_a": rev_a, "rev_b": rev_b}

        if a and b:
            if a["type"] != b["type"]:
                return act("blocked", a["type"], "文件与目录同名，先列为阻塞")
            if a["type"] == "dir":
                if base:
                    return None
                return act("ensure_baseline", "dir", "两端一致的空目录，登记基线")
            if a["digest"] == b["digest"]:
                if base and bd == a["digest"]:
                    return None
                return act("ensure_baseline", "file", "两端内容一致，登记基线", a["digest"])
            if bd and btype == "file":
                if a["digest"] == bd:
                    return act("copy_b_to_a", "file", "乙端修改、甲端未改 → 传播到甲端",
                               b["digest"], rev_b, rev_a)
                if b["digest"] == bd:
                    return act("copy_a_to_b", "file", "甲端修改、乙端未改 → 传播到乙端",
                               a["digest"], rev_a, rev_b)
            return act("conflict_edit_edit", "file", "两端改成不同内容 → 冲突")
        if a and not b:
            if a["type"] == "dir":
                if base:
                    return act("delete_a", "dir", "乙端删除目录、甲端未改 → 删除甲端目录",
                               None, rev_a, rev_b)
                return act("mkdir_b", "dir", "仅甲端有的目录 → 在乙端创建", None, rev_a, rev_b)
            if bd and btype == "file":
                if a["digest"] == bd:
                    return act("delete_a", "file", "乙端删除、甲端未改 → 删除甲端",
                               a["digest"], rev_a, rev_b)
                return act("conflict_edit_delete", "file", "甲端修改而乙端删除 → 冲突")
            return act("copy_a_to_b", "file", "首次出现且只在甲端 → 复制到乙端",
                       a["digest"], rev_a, rev_b)
        if b and not a:
            if b["type"] == "dir":
                if base:
                    return act("delete_b", "dir", "甲端删除目录、乙端未改 → 删除乙端目录",
                               None, rev_b, rev_a)
                return act("mkdir_a", "dir", "仅乙端有的目录 → 在甲端创建", None, rev_b, rev_a)
            if bd and btype == "file":
                if b["digest"] == bd:
                    return act("delete_b", "file", "甲端删除、乙端未改 → 删除乙端",
                               b["digest"], rev_b, rev_a)
                return act("conflict_edit_delete", "file", "乙端修改而甲端删除 → 冲突")
            return act("copy_b_to_a", "file", "首次出现且只在乙端 → 复制到甲端",
                       b["digest"], rev_b, rev_a)
        if base:
            return act("drop_baseline", btype or "file", "两端均已删除 → 清除基线")
        return None

    @staticmethod
    def _order_key(act):
        a = act["action"]
        depth = act["rel"].count("/")
        if a == "ensure_baseline":
            return (0, depth, act["rel"])
        if a in ("mkdir_a", "mkdir_b"):
            return (1, depth, act["rel"])
        if a in ("copy_a_to_b", "copy_b_to_a"):
            return (2, depth, act["rel"])
        if a in ("delete_a", "delete_b"):
            return (3, 0, act["rel"]) if act["type"] == "file" else (4, -depth, act["rel"])
        if a == "drop_baseline":
            return (5, depth, act["rel"])
        return (6, depth, act["rel"])  # conflicts / blocked

    # ---------------- 操作生命周期 ----------------
    def create_operation(self, scope=None, faults=None, conflict_mode="vault", kind="sync"):
        diff = self.compute_diff(scope)
        actionable = [x for x in diff["actions"] if x["action"] != "blocked"]
        blocked = [x for x in diff["actions"] if x["action"] == "blocked"]
        op_id = new_id("op")
        self.db.execute(
            "INSERT INTO operations(id,kind,status,scope,faults,conflict_mode,log,created_at)"
            " VALUES(?,?,'running',?,?,?,'[]',?)",
            (op_id, kind, json.dumps(scope or []), json.dumps(faults or {}), conflict_mode, now_iso()))
        for seq, act in enumerate(actionable, 1):
            self.db.execute(
                "INSERT INTO items(id,op_id,seq,rel,type,action,status,planned_digest,"
                " planned_rev_src,planned_rev_dst,updated_at) VALUES(?,?,?,?,?,?,'pending',?,?,?,?)",
                (f"{op_id}-{seq:03d}", op_id, seq, act["rel"], act["type"], act["action"],
                 act["planned_digest"], act["planned_rev_src"], act["planned_rev_dst"], now_iso()))
        self._log(op_id, f"操作创建：{len(actionable)} 条路径待处理"
                         + (f"，{len(blocked)} 条阻塞" if blocked else ""))
        for x in blocked:
            self._log(op_id, f"[{x['rel']}] 阻塞：{x['reason']}")
        self._start(op_id)
        return op_id

    def _start(self, op_id):
        t = threading.Thread(target=self._run, args=(op_id,), daemon=True)
        self._threads[op_id] = t
        t.start()

    def _op(self, op_id):
        return self.db.one("SELECT * FROM operations WHERE id=?", (op_id,))

    def _log(self, op_id, msg):
        with self.db.lock, self.db.conn:
            row = self.db.conn.execute("SELECT log FROM operations WHERE id=?", (op_id,)).fetchone()
            log = json.loads(row["log"]) if row else []
            log.append(f"{now_iso()} {msg}")
            self.db.conn.execute("UPDATE operations SET log=? WHERE id=?", (json.dumps(log, ensure_ascii=False), op_id))

    def _cancel_requested(self, op_id):
        row = self._op(op_id)
        return bool(row and row["cancel_requested"])

    def cancel(self, op_id):
        self.db.execute("UPDATE operations SET cancel_requested=1 WHERE id=?", (op_id,))
        self._log(op_id, "用户请求取消：停止调度后续路径，已完成的保留")

    def _run(self, op_id):
        op = self._op(op_id)
        faults = json.loads(op["faults"] or "{}")
        fired_edit = False
        try:
            items = self.db.query(
                "SELECT * FROM items WHERE op_id=? AND status='pending' ORDER BY seq", (op_id,))
            for it in items:
                if self._cancel_requested(op_id):
                    self._log(op_id, "取消生效：剩余路径保持待办")
                    break
                if faults.get("slow_ms"):
                    time.sleep(min(int(faults["slow_ms"]), 5000) / 1000)
                if not fired_edit and faults.get("edit_during_sync"):
                    fired_edit = True
                    spec = faults["edit_during_sync"]
                    ad = self.adapters[spec["root"]]
                    ad.write(spec["rel"], spec["content"].encode("utf-8"))
                    self._log(op_id, f"故障注入：同步期间在 {spec['root']} 端编辑了 {spec['rel']}（不在本批计划内）")
                self._exec_item(op_id, it)
            if self._cancel_requested(op_id):
                self.db.execute(
                    "UPDATE items SET status='cancelled', updated_at=? WHERE op_id=? AND status='pending'",
                    (now_iso(), op_id))
            self._reconcile(op_id)
        except Exception as e:  # 引擎自身异常也要留下明确事实
            self._log(op_id, f"引擎异常: {e}")
        self._finalize(op_id)

    def _finalize(self, op_id):
        rows = self.db.query("SELECT status, COUNT(*) c FROM items WHERE op_id=? GROUP BY status", (op_id,))
        counts = {r["status"]: r["c"] for r in rows}
        op = self._op(op_id)
        if op["cancel_requested"]:
            status = "cancelled"
        elif counts.get("conflict"):
            status = "completed_with_conflicts"
        elif counts.get("failed") or counts.get("aborted") or counts.get("skipped_stale"):
            status = "completed_with_failures"
        else:
            status = "completed"
        self.db.execute("UPDATE operations SET status=?, finished_at=? WHERE id=?",
                        (status, now_iso(), op_id))
        self._log(op_id, f"操作结束: {status} {counts}")

    # ---------------- 单路径执行 ----------------
    def _set_item(self, item_id, status, **kw):
        sets = ["status=?", "updated_at=?"]
        params = [status, now_iso()]
        for k, v in kw.items():
            sets.append(f"{k}=?")
            params.append(v)
        params.append(item_id)
        self.db.execute(f"UPDATE items SET {', '.join(sets)} WHERE id=?", params)

    def _skip_stale(self, op_id, it, msg):
        self._set_item(it["id"], "skipped_stale", error=msg)
        self._log(op_id, f"[{it['rel']}] 跳过：{msg}（不覆盖后来的改动，留待重新核算）")

    def _fail(self, op_id, it, code, msg):
        self._set_item(it["id"], "failed", error=f"{code}: {msg}")
        self._log(op_id, f"[{it['rel']}] 失败({code})：{msg}")

    def _exec_item(self, op_id, it):
        action = it["action"]
        self._set_item(it["id"], "in_progress")
        try:
            if action in ("copy_a_to_b", "copy_b_to_a"):
                src, dst = ("A", "B") if action == "copy_a_to_b" else ("B", "A")
                self._exec_copy(op_id, it, src, dst)
            elif action in ("delete_a", "delete_b"):
                self._exec_delete(op_id, it, action[-1].upper())
            elif action in ("mkdir_a", "mkdir_b"):
                self._exec_mkdir(op_id, it, action[-1].upper())
            elif action == "ensure_baseline":
                self._exec_ensure_baseline(op_id, it)
            elif action == "drop_baseline":
                self.drop_baseline(it["rel"])
                self._set_item(it["id"], "done")
                self._log(op_id, f"[{it['rel']}] 两端均已删除，基线已清除")
            elif action.startswith("conflict"):
                self._exec_conflict(op_id, it)
        except Exception as e:
            self._set_item(it["id"], "failed", error=str(e))
            self._log(op_id, f"[{it['rel']}] 失败: {e}")

    def _exec_copy(self, op_id, it, src, dst):
        op = self._op(op_id)
        faults = json.loads(op["faults"] or "{}")
        rel = it["rel"]
        sa, da = self.adapters[src], self.adapters[dst]
        st = sa.stat(rel)
        if not st["present"] or st["type"] != "file":
            return self._skip_stale(op_id, it, "源已不存在")
        if st["digest"] != it["planned_digest"] or st["revision"] != it["planned_rev_src"]:
            return self._skip_stale(op_id, it, "源在开始前已变化")
        data, digest, rev_s = sa.read(rel)
        rid = it["request_id"] or f"{op_id[:6]}-{it['seq']:03d}w"
        self._set_item(it["id"], "staging", request_id=rid)
        da.stage(rid, rel, data, expected_digest=digest)
        self._set_item(it["id"], "staged")
        self._log(op_id, f"[{rel}] 已暂存 {len(data)} 字节到 {dst} 端临时对象（请求号 {rid}）")
        if faults.get("source_change") == rel:
            sa.write(rel, data + b"\n(mid-transfer edit)\n")
            self._log(op_id, f"[{rel}] 故障注入：传输中途源文件被修改")
        # 提交时再次核源与目标修订
        st2 = sa.stat(rel)
        if st2["revision"] != rev_s or st2["digest"] != digest:
            da.abort_stage(rid)
            return self._fail(op_id, it, "source_changed_mid_transfer",
                              "传输中途源发生变化，已中止，目标未写入")
        cur_dst = da.current_revision(rel)
        if cur_dst != it["planned_rev_dst"]:
            da.abort_stage(rid)
            return self._skip_stale(op_id, it, "目标在传输期间变化")
        if faults.get("lost_response") == rel:
            da.commit(rid, rel, cur_dst)  # 目标实际已提交
            self._set_item(it["id"], "commit_unknown")
            self._log(op_id, f"[{rel}] 故障注入：目标已提交但响应丢失，待按请求号 {rid} 核查")
            return
        req = da.commit(rid, rel, cur_dst)
        self._set_item(it["id"], "committed", result_rev_dst=req["result_revision"])
        self._confirm_copy(op_id, it, src, dst, digest, rev_s, req["result_revision"])

    def _confirm_copy(self, op_id, it, src, dst, digest, rev_s, rev_d):
        rel = it["rel"]
        sa, da = self.adapters[src], self.adapters[dst]
        ss, ds = sa.stat(rel), da.stat(rel)
        if not (ss["present"] and ss["digest"] == digest and ss["revision"] == rev_s):
            return self._fail(op_id, it, "source_changed_after_commit",
                              "目标已提交，但源在提交后又变化；基线不更新，留待重新核算")
        if not (ds["present"] and ds["digest"] == digest):
            return self._fail(op_id, it, "confirm_failed", "目标确认失败")
        rev_a = rev_s if src == "A" else rev_d
        rev_b = rev_d if src == "A" else rev_s
        self.store_blob(sa.read(rel)[0])
        self.set_baseline(rel, "file", digest, rev_a, rev_b, op_id)
        self._set_item(it["id"], "done", confirm_src=1, confirm_dst=1,
                       result_rev_src=rev_s, result_rev_dst=rev_d)
        self._log(op_id, f"[{rel}] 两端已确认（源 rev {rev_s} / 目标 rev {rev_d}），基线已更新")

    def _exec_delete(self, op_id, it, side):
        rel = it["rel"]
        ad = self.adapters[side]
        st = ad.stat(rel)
        if not st["present"]:
            self._log(op_id, f"[{rel}] 待删除侧已不存在，直接确认")
        else:
            if st["type"] == "file" and (
                    st["digest"] != it["planned_digest"] or st["revision"] != it["planned_rev_src"]):
                return self._skip_stale(op_id, it, "待删除侧在开始前已变化")
            rid = it["request_id"] or f"{op_id[:6]}-{it['seq']:03d}d"
            self._set_item(it["id"], "in_progress", request_id=rid)
            req = ad.delete(rid, rel, st["revision"])
            self._log(op_id, f"[{rel}] 已删除并转入 {side} 端隔离区（请求号 {rid}，rev {req['result_revision']}）")
        s1 = self.adapters[side].stat(rel)
        s2 = self.adapters[OTHER[side]].stat(rel)
        if s1["present"] or s2["present"]:
            return self._fail(op_id, it, "confirm_failed", "删除后两端确认失败")
        self.drop_baseline(rel)
        self._set_item(it["id"], "done", confirm_src=1, confirm_dst=1)
        self._log(op_id, f"[{rel}] 两端确认均已不存在，基线已清除")

    def _exec_mkdir(self, op_id, it, side):
        rel = it["rel"]
        ad = self.adapters[side]
        st = ad.stat(rel)
        if st["present"] and st["type"] == "dir":
            self._log(op_id, f"[{rel}] 目标目录已存在，直接确认")
        elif st["present"]:
            return self._fail(op_id, it, "type_collision", "目标处存在同名文件")
        else:
            rid = it["request_id"] or f"{op_id[:6]}-{it['seq']:03d}m"
            self._set_item(it["id"], "in_progress", request_id=rid)
            ad.mkdir(rid, rel, expected_revision=st["revision"])
            self._log(op_id, f"[{rel}] 已在 {side} 端创建目录（请求号 {rid}）")
        s1 = self.adapters["A"].stat(rel)
        s2 = self.adapters["B"].stat(rel)
        if not (s1["present"] and s1["type"] == "dir" and s2["present"] and s2["type"] == "dir"):
            return self._fail(op_id, it, "confirm_failed", "目录确认失败")
        self.set_baseline(rel, "dir", None, s1["revision"], s2["revision"], op_id)
        self._set_item(it["id"], "done", confirm_src=1, confirm_dst=1)
        self._log(op_id, f"[{rel}] 目录两端已确认，基线已登记")

    def _exec_ensure_baseline(self, op_id, it):
        rel = it["rel"]
        sa = self.adapters["A"].stat(rel)
        sb = self.adapters["B"].stat(rel)
        if not (sa["present"] and sb["present"] and sa["type"] == sb["type"]):
            return self._skip_stale(op_id, it, "登记基线前状态已变化")
        if sa["type"] == "file":
            if sa["digest"] != sb["digest"]:
                return self._skip_stale(op_id, it, "登记基线前内容已分叉")
            self.store_blob(self.adapters["A"].read(rel)[0])
            self.set_baseline(rel, "file", sa["digest"], sa["revision"], sb["revision"], op_id)
        else:
            self.set_baseline(rel, "dir", None, sa["revision"], sb["revision"], op_id)
        self._set_item(it["id"], "done", confirm_src=1, confirm_dst=1)
        self._log(op_id, f"[{rel}] 两端一致，基线已登记")

    # ---------------- 冲突 ----------------
    def _exec_conflict(self, op_id, it):
        op = self._op(op_id)
        mode = op["conflict_mode"]
        rel = it["rel"]
        sa = self.adapters["A"].stat(rel)
        sb = self.adapters["B"].stat(rel)
        base = self.db.one("SELECT * FROM baseline WHERE rel=?", (rel,))
        a_digest = sa["digest"] if sa["present"] and sa["type"] == "file" else None
        b_digest = sb["digest"] if sb["present"] and sb["type"] == "file" else None
        ctype = "edit_delete" if (a_digest is None) != (b_digest is None) else "edit_edit"
        existing = self.db.one(
            "SELECT * FROM conflicts WHERE rel=? AND status='open'", (rel,))
        if existing:
            self.db.execute(
                "UPDATE conflicts SET a_digest=?, b_digest=?, a_rev=?, b_rev=? WHERE id=?",
                (a_digest, b_digest, sa["revision"] if sa["present"] else 0,
                 sb["revision"] if sb["present"] else 0, existing["id"]))
            self._set_item(it["id"], "conflict", detail=existing["id"])
            self._log(op_id, f"[{rel}] 已有未解决冲突 {existing['id']}，已刷新两端版本")
            return
        cid = new_id("cf")
        basename = rel.split("/")[-1]
        a_data = self.adapters["A"].read(rel)[0] if a_digest else None
        b_data = self.adapters["B"].read(rel)[0] if b_digest else None
        a_ref = b_ref = None
        if mode == "vault":
            # 集中保留在服务端冲突库：少传副本，但需通过应用取得另一版
            for side, data, digest in (("A", a_data, a_digest), ("B", b_data, b_digest)):
                if data is not None:
                    self.store_blob(data)
                    vid = new_id("v")
                    self.db.execute(
                        "INSERT INTO vault(id,conflict_id,side,rel,digest,size,path,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (vid, cid, side, rel, digest, len(data),
                         os.path.join(self.blobs_dir, digest), now_iso()))
                    if side == "A":
                        a_ref = f"/api/vault/{vid}"
                    else:
                        b_ref = f"/api/vault/{vid}"
        else:
            # 两端保留不可变副本：离开应用也能各自查看，但多占两端空间
            for side, ad in self.adapters.items():
                if a_data is not None:
                    p = ad.write_reserved("conflicts", f"{cid}/A版-{basename}", a_data)
                    if side == "A":
                        a_ref = p
                if b_data is not None:
                    p = ad.write_reserved("conflicts", f"{cid}/B版-{basename}", b_data)
                    if side == "B":
                        b_ref = p
            if a_ref is None and a_data is not None:
                a_ref = f"{RESERVED}/conflicts/{cid}/A版-{basename}"
            if b_ref is None and b_data is not None:
                b_ref = f"{RESERVED}/conflicts/{cid}/B版-{basename}"
        baseline_ref = base["digest"] if base else None
        self.db.execute(
            "INSERT INTO conflicts(id,rel,ctype,status,mode,baseline_digest,a_digest,b_digest,"
            " a_rev,b_rev,a_ref,b_ref,baseline_ref,op_id,item_id,created_at)"
            " VALUES(?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, rel, ctype, mode, baseline_ref, a_digest, b_digest,
             sa["revision"] if sa["present"] else 0, sb["revision"] if sb["present"] else 0,
             a_ref, b_ref, baseline_ref, op_id, it["id"], now_iso()))
        self._set_item(it["id"], "conflict", detail=cid)
        self._log(op_id, f"[{rel}] 冲突已登记（{ctype}，副本方式 {mode}，冲突号 {cid}）；其余路径继续")

    def version_bytes(self, cf, side):
        """取冲突某一版的字节：现网文件优先，其次冲突库/保留区副本。"""
        rel = cf["rel"]
        digest = cf["a_digest"] if side == "A" else cf["b_digest"]
        if not digest:
            return None
        try:
            st = self.adapters[side].stat(rel)
            if st["present"] and st["digest"] == digest:
                return self.adapters[side].read(rel)[0]
        except AdapterError:
            pass
        data = self.blob_bytes(digest)
        if data is not None:
            return data
        ref = cf["a_ref"] if side == "A" else cf["b_ref"]
        if ref and not ref.startswith("/api/"):
            for ad in self.adapters.values():
                p = os.path.join(ad.root_path, ref)
                if os.path.exists(p):
                    with open(p, "rb") as fh:
                        return fh.read()
        return None

    def resolve_conflict(self, cid, strategy, content=None):
        cf = self.db.one("SELECT * FROM conflicts WHERE id=?", (cid,))
        if not cf:
            raise AdapterError("冲突不存在")
        if cf["status"] != "open":
            raise AdapterError("冲突已处理")
        rel = cf["rel"]
        op_id = new_id("op")
        self.db.execute(
            "INSERT INTO operations(id,kind,status,created_at) VALUES(?,'resolve','running',?)",
            (op_id, now_iso()))
        self._log(op_id, f"处理冲突 {cid}（{rel}）：策略 {strategy}")

        if strategy == "confirm_delete":
            if cf["ctype"] != "edit_delete":
                raise AdapterError("仅改删冲突可确认删除")
            survivor = "A" if cf["a_digest"] else "B"
            surv_digest = cf["a_digest"] if survivor == "A" else cf["b_digest"]
            st = self.adapters[survivor].stat(rel)
            if not st["present"] or st["digest"] != surv_digest:
                raise AdapterError("存活侧内容已变化，请重新核算后再确认删除")
            rid = new_id("r")
            self.adapters[survivor].delete(rid, rel, st["revision"])
            self._log(op_id, f"[{rel}] 存活侧已删除并转隔离区（请求号 {rid}）")
            self.drop_baseline(rel)
            merged_digest = None
        else:
            if strategy == "merged":
                if content is None:
                    raise AdapterError("缺少合并稿内容")
                data = content.encode("utf-8")
            elif strategy == "keep_a":
                data = self.version_bytes(cf, "A")
            elif strategy == "keep_b":
                data = self.version_bytes(cf, "B")
            else:
                raise AdapterError(f"未知策略: {strategy}")
            if data is None:
                raise AdapterError("所选版本内容不可得")
            target_digest = sha256_bytes(data)
            for side in ("A", "B"):
                ad = self.adapters[side]
                st = ad.stat(rel)
                req = ad.write(rel, data, expected_revision=st["revision"])
                self._log(op_id, f"[{rel}] 合并稿已写入 {side} 端（请求号 {req['request_id']}，rev {req['result_revision']}）")
            da = self.adapters["A"].stat(rel)
            db_ = self.adapters["B"].stat(rel)
            if da["digest"] != target_digest or db_["digest"] != target_digest:
                raise AdapterError("合并写入后两端确认失败")
            self.store_blob(data)
            self.set_baseline(rel, "file", target_digest, da["revision"], db_["revision"], f"resolve:{cid}")
            merged_digest = target_digest
            self._log(op_id, f"[{rel}] 两端已确认一致，基线已更新")

        self.db.execute(
            "UPDATE conflicts SET status='resolved', resolution=?, merged_digest=?, resolved_at=? WHERE id=?",
            (strategy, merged_digest, now_iso(), cid))
        self.db.execute("UPDATE operations SET status='completed', finished_at=? WHERE id=?",
                        (now_iso(), op_id))
        return {"operation_id": op_id, "merged_digest": merged_digest}

    # ---------------- 丢响应核查 / 中断恢复 ----------------
    def _reconcile(self, op_id):
        """按请求号核查 commit_unknown 项：提交成功后丢响应的恢复入口。"""
        for it in self.db.query(
                "SELECT * FROM items WHERE op_id=? AND status='commit_unknown'", (op_id,)):
            src, dst = ("A", "B") if it["action"] == "copy_a_to_b" else ("B", "A")
            rid = it["request_id"]
            req = self.adapters[dst].get_request(rid) if rid else None
            rel = it["rel"]
            if req and req["status"] == "committed":
                self._log(op_id, f"[{rel}] 按请求号 {rid} 核查：目标已提交 rev {req['result_revision']}，继续两端确认")
                self._confirm_copy(op_id, it, src, dst, it["planned_digest"],
                                   it["planned_rev_src"], req["result_revision"])
            elif req and req["status"] == "staged":
                cur = self.adapters[dst].current_revision(rel)
                if cur == it["planned_rev_dst"]:
                    try:
                        req2 = self.adapters[dst].commit(rid, rel, cur)
                        self._log(op_id, f"[{rel}] 按请求号 {rid} 核查：提交未到达，已按原请求号补交 rev {req2['result_revision']}")
                        self._confirm_copy(op_id, it, src, dst, it["planned_digest"],
                                           it["planned_rev_src"], req2["result_revision"])
                    except AdapterError as e:
                        self._fail(op_id, it, "commit_retry_failed", str(e))
                else:
                    self._skip_stale(op_id, it, "目标修订已变化，补交取消")
            else:
                self._fail(op_id, it, "request_unknown", f"请求号 {rid} 无有效记录")

    def recover(self, op_id):
        """从同一操作事实继续：核查在途项，重排未完成项；不覆盖后来的改动。"""
        op = self._op(op_id)
        if not op:
            raise AdapterError("操作不存在")
        if op["status"] not in ("interrupted", "cancelled", "completed_with_failures"):
            raise AdapterError(f"当前状态不可恢复: {op['status']}")
        for it in self.db.query(
                "SELECT * FROM items WHERE op_id=? AND status='in_progress'", (op_id,)):
            if it["request_id"]:
                self._set_item(it["id"], "commit_unknown")
            else:
                self._set_item(it["id"], "aborted", error="中断时未发出请求")
        self._reconcile(op_id)
        n = self.db.execute(
            "UPDATE items SET status='pending', updated_at=? WHERE op_id=?"
            " AND status IN ('pending','aborted','cancelled')", (now_iso(), op_id)).rowcount
        self.db.execute(
            "UPDATE operations SET status='running', cancel_requested=0, finished_at=NULL WHERE id=?",
            (op_id,))
        self._log(op_id, f"恢复执行：{n} 条路径重新排队（按当前真实状态重新核对）")
        self._start(op_id)
        return {"requeued": n}

    def startup_reconcile(self):
        """服务重启：running 操作标记为中断，在途项按请求号核查事实。"""
        interrupted = []
        for op in self.db.query("SELECT * FROM operations WHERE status='running'"):
            op_id = op["id"]
            self._log(op_id, "服务重启：操作标记为中断，在途项按请求号核查")
            for it in self.db.query(
                    "SELECT * FROM items WHERE op_id=? AND status='in_progress'", (op_id,)):
                if it["request_id"]:
                    self._set_item(it["id"], "commit_unknown")
                else:
                    self._set_item(it["id"], "aborted", error="服务重启时未发出请求")
            self._reconcile(op_id)
            self.db.execute("UPDATE operations SET status='interrupted', finished_at=? WHERE id=?",
                            (now_iso(), op_id))
            interrupted.append(op_id)
        return interrupted

    # ---------------- 查询 ----------------
    def pending_summary(self, scope=None):
        diff = self.compute_diff(scope)
        pend = [a for a in diff["actions"] if a["action"] != "ensure_baseline"]
        return {"pending": pend, "issues": diff["issues"], "scanned_at": diff["scanned_at"]}

    def op_detail(self, op_id):
        op = self._op(op_id)
        if not op:
            return None
        op["log"] = json.loads(op["log"] or "[]")
        op["scope"] = json.loads(op["scope"] or "[]")
        op["faults"] = json.loads(op["faults"] or "{}")
        op["items"] = self.db.query("SELECT * FROM items WHERE op_id=? ORDER BY seq", (op_id,))
        return op
