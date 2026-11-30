"""演示数据：启动时生成两棵演示目录；场景按钮模拟两端的真实编辑（全部经过适配器）。"""
from .adapter import new_id
from .db import now_iso

SEED_DIRS = ["docs", "shared", "media", "empty-dir"]
SEED_FILES = {
    "readme.md": "# 双向同步演示\n\n这是甲乙两端共享的演示文件，原始版本。\n",
    "docs/plan.md": "旧版计划：第一阶段搭建同步引擎，第二阶段接入界面。\n",
    "docs/letter.txt": "旧\n",
    "shared/config.ini": "[sync]\nmode = two-way\ninterval = manual\n",
    "media/notes.txt": "素材清单：\n- 首页横幅\n- 产品截图\n",
}

SCENARIOS = {
    "edit_edit_conflict": "基线“旧”，甲端改为“甲”、乙端改为“乙”（docs/letter.txt）→ 双改冲突",
    "edit_delete_conflict": "甲端改写 docs/plan.md，乙端删除它 → 改删冲突",
    "new_file_a": "仅甲端新增 docs/only-a.md → 首次出现可复制",
    "empty_dir_b": "仅乙端新增空目录 new-empty-dir → 空目录同步",
    "mixed_changes": "混合变更：甲端改配置+新增周报，乙端改 readme+删素材",
    "transfer_faults": "一键演示：传输中途源变化 + 目标提交后丢响应 + 同步期间乙端新建文件",
    "slow_bulk": "甲端新增 8 份文件并以慢速同步（便于演示取消/中途编辑）",
}


def seed(engine, adapters):
    """生成两棵相同演示目录，并把两端已核对相同的内容登记为基线。"""
    a, b = adapters["A"], adapters["B"]
    for d in SEED_DIRS:
        a.mkdir_console(d)
        b.mkdir_console(d)
    for rel, content in SEED_FILES.items():
        a.write(rel, content.encode("utf-8"))
        b.write(rel, content.encode("utf-8"))
    op_id = new_id("op")
    engine.db.execute(
        "INSERT INTO operations(id,kind,status,created_at,finished_at) VALUES(?,'init','completed',?,?)",
        (op_id, now_iso(), now_iso()))
    scans = {rid: ad.scan() for rid, ad in adapters.items()}
    paths = set(scans["A"]["entries"]) | set(scans["B"]["entries"])
    n = 0
    for rel in sorted(paths):
        ea, eb = scans["A"]["entries"].get(rel), scans["B"]["entries"].get(rel)
        if not ea or not eb or ea["type"] != eb["type"]:
            continue
        if ea["type"] == "file":
            if ea["digest"] != eb["digest"]:
                continue
            engine.store_blob(a.read(rel)[0])
            engine.set_baseline(rel, "file", ea["digest"], ea["revision"], eb["revision"], op_id)
        else:
            engine.set_baseline(rel, "dir", None, ea["revision"], eb["revision"], op_id)
        n += 1
    engine._log(op_id, f"演示目录已生成：两端一致，{n} 条路径登记为共同基线")
    engine.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('seeded','1')")
    return op_id


def apply_scenario(engine, adapters, name):
    a, b = adapters["A"], adapters["B"]
    if name == "edit_edit_conflict":
        a.write("docs/letter.txt", "甲\n".encode("utf-8"))
        b.write("docs/letter.txt", "乙\n".encode("utf-8"))
        return {"message": "已把 docs/letter.txt 在甲端改为“甲”、乙端改为“乙”（基线为“旧”）"}
    if name == "edit_delete_conflict":
        a.write("docs/plan.md", "甲端重写后的计划：先落地冲突处理，再优化传输。\n".encode("utf-8"))
        b.delete_console("docs/plan.md")
        return {"message": "甲端已改写 docs/plan.md，乙端已删除它（转入乙端隔离区）"}
    if name == "new_file_a":
        a.write("docs/only-a.md", "# 仅甲端新增\n\n这份文件只出现在甲端，等待首次复制。\n".encode("utf-8"))
        return {"message": "已在甲端新增 docs/only-a.md"}
    if name == "empty_dir_b":
        b.mkdir_console("new-empty-dir")
        return {"message": "已在乙端新增空目录 new-empty-dir"}
    if name == "mixed_changes":
        a.write("shared/config.ini", "[sync]\nmode = two-way\ninterval = 5m\n".encode("utf-8"))
        a.write("docs/report.md", "# 周报\n\n本周完成同步引擎初版。\n".encode("utf-8"))
        b.write("readme.md", "# 双向同步演示\n\n乙端补充了一行说明。\n".encode("utf-8"))
        b.delete_console("media/notes.txt")
        return {"message": "已制造一组混合变更（改配置/新增周报/改 readme/删素材）"}
    if name == "transfer_faults":
        a.write("readme.md", "# 双向同步演示\n\n甲端在演示前更新了 readme。\n".encode("utf-8"))
        a.write("media/notes.txt", "素材清单：\n- 首页横幅\n- 产品截图\n- 演示视频\n".encode("utf-8"))
        op_id = engine.create_operation(faults={
            "source_change": "media/notes.txt",
            "lost_response": "readme.md",
            "edit_during_sync": {"root": "B", "rel": "docs/during-sync.txt",
                                 "content": "同步进行期间，乙端新建了这份文件。\n"},
        })
        return {"message": "已启动带故障注入的同步：media/notes.txt 传输中途源变化、"
                           "readme.md 提交后丢响应、同步期间乙端新建 docs/during-sync.txt",
                "operation_id": op_id}
    if name == "slow_bulk":
        for i in range(1, 9):
            a.write(f"media/asset-{i}.txt", f"素材 {i} 号，甲端新增。\n".encode("utf-8"))
        op_id = engine.create_operation(faults={"slow_ms": 400})
        return {"message": "甲端已新增 8 份文件，慢速同步已启动（可演示取消/同步期间编辑）",
                "operation_id": op_id}
    raise ValueError(f"未知场景: {name}")
