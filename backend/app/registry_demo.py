"""登记副本体系的演示数据与剧本编排。

剧本全部经 Registry 的真实落盘 + 身份/墓碑/检查点/重接接口完成，可被前端按钮与测试复用。
每个剧本尽量自包含（使用独立路径），可在同一数据目录依次演示而不互相污染。
"""
import json

from .adapter import new_id  # noqa: F401

REG_SCENARIOS = {
    "reg_seed": "登记甲/乙/丙三副本并写入共享文件，建立三份不可变确认基线",
    "reg_delete_keep": "A 删除共享文件、B 确认；长期离线的 C 未改 → 重接保留删除",
    "reg_delete_conflict": "A 删除、B 确认；离线的 C 在原身份上继续改 → 改删冲突",
    "reg_recreate_samename": "C 离线删除后新建同名不同身份 → 真正新建 + 路径占用核对",
    "reg_baseline_lost": "C 本地不可变基线丢失后重接 → 整批待人工恢复，不猜删除后复活",
    "reg_checkpoint_delete_dir": "检查点生成期间又删目录：新删改进后续状态，旧检查点抹不掉",
    "reg_retired_return": "C 退出登记后旧资格写回被拒，重新登记（epoch+1）并保全本地内容",
}

SHARED = {
    "shared/共享稿.txt": "三副本共同确认的原始内容。\n",
    "shared/名录.csv": "id,name\n1,甲\n2,乙\n3,丙\n",
}


def registry_seed(reg: "Registry"):  # noqa: F821
    """登记 A/B/C，写入共享文件，分配身份并登记三份不可变确认基线。"""
    seeded = reg.seed_shared(SHARED, dirs=["shared", "archive"])
    return {"message": "已登记甲/乙/丙三副本并建立共享基线", "identities": seeded}


def _ensure_seed(reg):
    if not reg.db.one("SELECT 1 FROM rg_replicas WHERE id='A'"):
        registry_seed(reg)


def apply_registry_scenario(reg: "Registry", name: str):  # noqa: F821
    _ensure_seed(reg)
    if name == "reg_seed":
        return registry_seed(reg)

    if name == "reg_delete_keep":
        fid = reg.db.one(
            "SELECT file_id FROM rg_identities WHERE current_path='shared/共享稿.txt'")["file_id"]
        reg.set_offline("C")
        reg.local_delete("A", "shared/共享稿.txt", "dk-A-del-1")
        reg.confirm_delete("B", fid)
        sid = reg.start_reconnect("C", mode="tombstone")["id"]
        before = reg.session_detail(sid)
        reg.apply_session(sid)
        after = reg.session_detail(sid)
        return {"message": "A 删、B 认、C 未改离线重接：应保留删除（旧件转 C 隔离区）",
                "session": sid, "before": before, "after": after}

    if name == "reg_delete_conflict":
        fid = reg.db.one(
            "SELECT file_id FROM rg_identities WHERE current_path='shared/名录.csv'")["file_id"]
        reg.set_offline("C")
        reg.local_delete("A", "shared/名录.csv", "dk-A-del-2")
        reg.confirm_delete("B", fid)
        # C 在已删除的原身份上继续修改（离线，只落本地+待上传）
        reg.local_modify("C", "shared/名录.csv",
                         "id,name\n1,甲\n2,乙\n3,丙\n4,丙离线追加\n".encode("utf-8"),
                         "dk-C-mod-1")
        sid = reg.start_reconnect("C", mode="tombstone")["id"]
        detail = reg.session_detail(sid)
        return {"message": "A 删、B 认、C 离线改原身份：重接生成改删冲突，等待人工裁决",
                "session": sid, "detail": detail}

    if name == "reg_recreate_samename":
        path = "shared/重建样本.txt"
        # 先造一个三副本都有的身份，再让 A/B 删除确认
        reg.local_create("A", path, "原始版本\n".encode("utf-8"), "dk-seed-rc")
        fid_old = reg.db.one(
            "SELECT file_id FROM rg_identities WHERE current_path=?", (path,))["file_id"]
        for rid in ("B", "C"):
            reg.confirm_baseline(rid, fid_old, path,
                                 reg._registry_digest(fid_old))
        reg.set_offline("C")
        reg.local_delete("A", path, "dk-A-del-rc")
        reg.confirm_delete("B", fid_old)
        # C 离线：先删旧件，再在同路径新建（必须是全新身份）
        reg.local_delete("C", path, "dk-C-del-rc")
        created = reg.local_create("C", path, "删后同名重建的新内容\n".encode("utf-8"),
                                   "dk-C-create-rc")
        sid = reg.start_reconnect("C", mode="tombstone")["id"]
        detail = reg.session_detail(sid)
        return {"message": "C 删旧身份后同路径新建不同身份：判定真正新建并做路径占用核对",
                "session": sid, "new_file_id": created["file_id"], "old_file_id": fid_old,
                "detail": detail}

    if name == "reg_baseline_lost":
        reg.set_offline("C")
        reg.mark_baseline_missing("C", "演示：C 的不可变基线存储损坏")
        sid = reg.start_reconnect("C", mode="tombstone")["id"]
        detail = reg.session_detail(sid)
        return {"message": "C 旧基线丢失：重接整批标人工恢复，绝不猜测哪些是删除后复活",
                "session": sid, "detail": detail}

    if name == "reg_checkpoint_delete_dir":
        begin = reg.begin_checkpoint()
        cover = begin["cover_seq"]
        # 生成期间又删一个目录（进入后续状态，seq > cover_seq）
        deleted = reg.local_delete("A", "archive", "dk-A-del-dir")
        cp = reg.publish_checkpoint()
        cp_live = [e for e in json.loads(cp["live_json"]) if e["path"] == "archive"]
        tomb = reg.tombstone_for(deleted["file_id"])
        # 裁剪只清 deleted_seq<=cover_seq 的墓碑；该目录删除在覆盖位置之后，必须保留
        compact = reg.compact_tombstones()
        tomb_after = reg.tombstone_for(deleted["file_id"])
        return {"message": "检查点发布时该目录删除已发生：删除序列号晚于覆盖位置，不进旧检查点、墓碑不被裁剪，旧检查点仍保留",
                "checkpoint_cover_seq": cover,
                "archive_frozen_in_checkpoint": cp_live,   # 冻结瞬间仍存活，快照保留
                "archive_deleted_seq": tomb["deleted_seq"],
                "delete_after_cover": tomb["deleted_seq"] > cover,
                "tombstone_survives_compact": tomb_after is not None,
                "compacted_old_tombstones": compact["compacted"],
                "max_seq": reg.max_seq()}

    if name == "reg_retired_return":
        reg.set_offline("C")
        reg.retire("C")
        denied = None
        try:
            reg.local_create("C", "shared/越权写回.txt", b"x", "dk-C-retired-write")
        except Exception as e:  # 旧资格写回必须被拒
            denied = str(e)
        rereg = reg.reregister("C")
        # 本地内容仍在（真实目录未清）
        tree = reg.current_tree("C")
        return {"message": "退出副本旧资格写回被拒；重新登记后 epoch+1、本地内容保全，基线待人工恢复",
                "write_back_denied": denied, "reregister": rereg,
                "local_entries_preserved": len(tree)}

    raise ValueError(f"未知登记剧本: {name}")
