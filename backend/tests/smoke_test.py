"""端到端冒烟测试：覆盖本任务要求的关键行为。直接运行：python tests/smoke_test.py"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    if cond:
        PASS.append(name)
        print(f"  PASS {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL {name} {extra}")


def wait_op(client, op_id, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        op = client.get(f"/api/operations/{op_id}").json()
        if op["status"] != "running":
            return op
        time.sleep(0.1)
    raise TimeoutError(f"op {op_id} still running")


def run_op(client, **kw):
    op_id = client.post("/api/operations", json=kw).json()["operation_id"]
    return wait_op(client, op_id)


def main():
    tmp = tempfile.mkdtemp(prefix="sync-test-")
    app = create_app(data_dir=tmp, static_dir="/nonexistent")
    c = TestClient(app)
    st = c.get("/api/state").json()
    print("== 初始状态 ==")
    check("启动生成两棵演示目录并建立基线", st["baseline_count"] >= 9, st["baseline_count"])
    check("初始无待办", st["pending_count"] == 0, st["pending"])

    print("== 双改冲突（旧/甲/乙）+ vault 副本 + 合并稿解决 ==")
    c.post("/api/demo/scenario/edit_edit_conflict")
    diff = c.get("/api/diff").json()
    acts = {a["rel"]: a["action"] for a in diff["actions"]}
    check("letter.txt 判定为双改冲突", acts.get("docs/letter.txt") == "conflict_edit_edit", acts)
    op = run_op(c)
    check("含冲突仍可完成其余路径", op["status"] == "completed_with_conflicts", op["status"])
    cf = [x for x in c.get("/api/conflicts?status=open").json() if x["rel"] == "docs/letter.txt"][0]
    det = c.get(f"/api/conflicts/{cf['id']}").json()
    check("冲突记录基线“旧”", det["baseline_content"] == "旧\n", repr(det["baseline_content"]))
    check("冲突记录甲版", det["a_content"] == "甲\n")
    check("冲突记录乙版", det["b_content"] == "乙\n")
    check("vault 副本获取路径已记录", bool(det["a_ref"] and det["a_ref"].startswith("/api/vault/")), det["a_ref"])
    va = c.get(det["a_ref"])
    check("vault 副本字节可获取", va.status_code == 200 and va.content == "甲\n".encode())
    r = c.post(f"/api/conflicts/{cf['id']}/resolve", json={"strategy": "merged", "content": "甲乙合并\n"})
    check("合并稿解决成功", r.status_code == 200, r.text)
    fa = c.get("/api/adapter/A/file", params={"path": "docs/letter.txt"}).json()
    fb = c.get("/api/adapter/B/file", params={"path": "docs/letter.txt"}).json()
    check("两端均为合并稿", fa["content"] == "甲乙合并\n" and fb["content"] == "甲乙合并\n")
    check("解决后无待办", c.get("/api/state").json()["pending_count"] == 0)

    print("== 改删冲突 + 确认删除 + 隔离区恢复 ==")
    c.post("/api/demo/scenario/edit_delete_conflict")
    op = run_op(c)
    check("改删冲突操作完成", op["status"] == "completed_with_conflicts", op["status"])
    cf = [x for x in c.get("/api/conflicts?status=open").json() if x["rel"] == "docs/plan.md"][0]
    check("冲突类型 edit_delete", cf["ctype"] == "edit_delete")
    det = c.get(f"/api/conflicts/{cf['id']}").json()
    check("乙端版本为已删除", det["b_content"] is None and det["a_content"] is not None)
    r = c.post(f"/api/conflicts/{cf['id']}/resolve", json={"strategy": "confirm_delete"})
    check("确认删除成功", r.status_code == 200, r.text)
    ra = c.get("/api/adapter/A/file", params={"path": "docs/plan.md"})
    check("甲端文件已删除", ra.status_code == 404)
    q = [x for x in c.get("/api/quarantine").json() if x["rel"] == "docs/plan.md" and x["status"] == "quarantined"]
    check("删除转入可恢复隔离区", len(q) >= 1, q)
    rr = c.post(f"/api/quarantine/{q[0]['id']}/restore")
    check("隔离区可恢复", rr.status_code == 200, rr.text)
    op = run_op(c)
    check("恢复后再同步回两端一致", c.get("/api/state").json()["pending_count"] == 0)

    print("== 新文件复制 + 空目录同步 ==")
    c.post("/api/demo/scenario/new_file_a")
    c.post("/api/demo/scenario/empty_dir_b")
    diff = c.get("/api/diff").json()
    acts = {a["rel"]: a["action"] for a in diff["actions"]}
    check("新文件判定复制", acts.get("docs/only-a.md") == "copy_a_to_b", acts)
    check("空目录判定创建", acts.get("new-empty-dir") == "mkdir_a", acts)
    op = run_op(c)
    check("复制与建目录完成", op["status"] == "completed", op["status"])
    check("空目录在甲端真实存在", os.path.isdir(os.path.join(tmp, "rootA", "new-empty-dir")))
    check("新文件字节一致",
          open(os.path.join(tmp, "rootB", "docs/only-a.md"), "rb").read() ==
          open(os.path.join(tmp, "rootA", "docs/only-a.md"), "rb").read())

    print("== 传输中途源变化 + 提交后丢响应 + 同步期间编辑另一文件 ==")
    res = c.post("/api/demo/scenario/transfer_faults").json()
    op = wait_op(c, res["operation_id"])
    items = {i["rel"]: i for i in op["items"]}
    check("源中途变化项失败且目标未写入",
          items["media/notes.txt"]["status"] == "failed" and
          "source_changed_mid_transfer" in (items["media/notes.txt"]["error"] or ""), items.get("media/notes.txt"))
    nb = c.get("/api/adapter/B/file", params={"path": "media/notes.txt"}).json()
    check("目标仍是旧内容（未写入半成品）", "演示视频" not in nb["content"], nb["content"])
    check("丢响应项经请求号核查后完成", items["readme.md"]["status"] == "done", items.get("readme.md"))
    rid = items["readme.md"]["request_id"]
    req = c.get(f"/api/adapter/B/requests/{rid}").json()
    check("按请求号可查到提交事实", req["status"] == "committed" and req["result_revision"] is not None, req)
    ra = c.get("/api/adapter/A/file", params={"path": "readme.md"}).json()
    rb = c.get("/api/adapter/B/file", params={"path": "readme.md"}).json()
    check("丢响应项两端内容一致", ra["digest"] == rb["digest"])
    st = c.get("/api/state").json()
    pend = {p["rel"] for p in st["pending"]}
    check("仍待办路径包含源变化项与同步期间新建文件",
          {"media/notes.txt", "docs/during-sync.txt"} <= pend, pend)
    op = run_op(c)
    st = c.get("/api/state").json()
    check("再次同步后待办清零", st["pending_count"] == 0, st["pending"])

    print("== 取消留下明确部分完成 + 恢复继续 ==")
    res = c.post("/api/demo/scenario/slow_bulk").json()
    op_id = res["operation_id"]
    time.sleep(0.9)
    c.post(f"/api/operations/{op_id}/cancel")
    op = wait_op(c, op_id)
    check("操作被取消", op["status"] == "cancelled", op["status"])
    done = [i for i in op["items"] if i["status"] == "done"]
    cancelled = [i for i in op["items"] if i["status"] == "cancelled"]
    check("部分完成部分取消", len(done) >= 1 and len(cancelled) >= 1, (len(done), len(cancelled)))
    c.post(f"/api/operations/{op_id}/recover")
    op = wait_op(c, op_id)
    check("恢复后全部完成", op["status"] == "completed", op["status"])
    check("8 份文件均已同步", c.get("/api/state").json()["pending_count"] == 0)

    print("== 重启恢复：提交后丢响应的事实从同一操作继续 ==")
    # 人为制造一个 commit_unknown 项，模拟服务在丢响应后重启
    c.post("/api/adapter/A/write", json={"path": "docs/restart.txt", "content": "重启恢复演示\n"})
    op_id = c.post("/api/operations", json={"faults": {"lost_response": "docs/restart.txt"}}).json()["operation_id"]
    op = wait_op(c, op_id)
    it = [i for i in op["items"] if i["rel"] == "docs/restart.txt"][0]
    # 该项已被自动核查完成；回滚其状态以模拟“核查前服务重启”
    s = app.state.sync
    s.db.execute("UPDATE items SET status='commit_unknown' WHERE id=?", (it["id"],))
    s.db.execute("UPDATE operations SET status='running', finished_at=NULL WHERE id=?", (op_id,))
    s.db.execute("DELETE FROM baseline WHERE rel='docs/restart.txt'")
    app2 = create_app(data_dir=tmp, static_dir="/nonexistent", auto_seed=False)
    c2 = TestClient(app2)
    op2 = c2.get(f"/api/operations/{op_id}").json()
    it2 = [i for i in op2["items"] if i["rel"] == "docs/restart.txt"][0]
    check("重启后操作标记为中断", op2["status"] == "interrupted", op2["status"])
    check("重启后按请求号核查完成该项", it2["status"] == "done", it2)
    check("重启恢复后基线已更新", c2.get("/api/state").json()["pending_count"] == 0)

    print("== 路径安全与阻塞 ==")
    r = c.post("/api/adapter/A/write", json={"path": "../evil.txt", "content": "x"})
    check("路径越界被拒绝", r.status_code == 400, r.status_code)
    os.symlink("readme.md", os.path.join(tmp, "rootA", "link.md"))
    c.post("/api/adapter/A/write", json={"path": "collision", "content": "我是文件\n"})
    os.makedirs(os.path.join(tmp, "rootB", "collision"), exist_ok=True)
    diff = c.post("/api/scan").json()
    kinds = {(i["rel"], i["kind"]) for i in diff["issues"]}
    check("符号链接列为阻塞", ("link.md", "symlink") in kinds, kinds)
    acts = {a["rel"]: a["action"] for a in diff["actions"]}
    check("文件与目录同名列为阻塞", acts.get("collision") == "blocked", acts.get("collision"))
    os.unlink(os.path.join(tmp, "rootA", "link.md"))

    print("== 修订单调与预期修订核对 ==")
    w1 = c.post("/api/adapter/A/write", json={"path": "docs/rev.txt", "content": "v1\n"}).json()
    w2 = c.post("/api/adapter/A/write", json={"path": "docs/rev.txt", "content": "v2\n"}).json()
    check("修订单调递增", w2["revision"] == w1["revision"] + 1, (w1, w2))
    req = c.get(f"/api/adapter/A/requests/{w1['request_id']}").json()
    check("请求号查询写结果", req["status"] == "committed" and req["result_revision"] == w1["revision"])
    d = c.post("/api/adapter/A/delete", json={"path": "docs/rev.txt"}).json()
    check("删除也登记修订", d["revision"] == w2["revision"] + 1, d)
    w3 = c.post("/api/adapter/A/write", json={"path": "docs/rev.txt", "content": "v3\n"}).json()
    check("重建后续修订继续递增", w3["revision"] == d["revision"] + 1, w3)

    print(f"\n结果: {len(PASS)} 通过, {len(FAIL)} 失败")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)


if __name__ == "__main__":
    main()
