"""登记副本（三副本身份/离线重接/检查点）端到端测试。

直接运行：.venv/bin/python tests/registry_test.py
覆盖：永不复用身份、改名不换身份、两类删除知识、离线重接三分类、
旧基线丢失人工恢复、检查点发布边界、重接中断续跑与 dedup 幂等、退出副本重现。
"""
import json
import os
import sys
import tempfile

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


def make_client():
    tmp = tempfile.mkdtemp(prefix="reg-test-")
    app = create_app(data_dir=tmp, static_dir="/nonexistent")
    return app, TestClient(app), tmp


def sid_of(c, name):
    return c.post(f"/api/registry/demo/{name}").json()["session"]


def main():
    app, c, tmp = make_client()
    reg = app.state.sync.registry

    print("== 三副本登记、共享基线与永不复用身份 ==")
    ov = c.get("/api/registry/overview").json()
    check("登记 A/B/C 三个副本", [r["id"] for r in ov["replicas"]] == ["A", "B", "C"])
    check("每副本各有不可变确认基线", all(r["baseline_count"] >= 4 for r in ov["replicas"]))
    fid_path = {i["current_path"]: i["file_id"] for i in ov["identities"]}
    check("身份为全局唯一且非路径", len(set(fid_path.values())) == len(fid_path))

    print("== 新建换身份、改名不换身份；路径只是当前位置 ==")
    c.post("/api/registry/replicas/C/offline")
    r1 = c.post("/api/registry/replicas/C/local-create",
                json={"path": "work/note.txt", "content": "v1\n", "dedup_key": "k1"}).json()
    r1b = c.post("/api/registry/replicas/C/local-create",
                 json={"path": "work/note.txt", "content": "v1\n", "dedup_key": "k1"}).json()
    check("同一操作重报不重复创建身份（dedup 幂等）", r1["file_id"] == r1b["file_id"] and r1b["idempotent"])
    rn = c.post("/api/registry/replicas/C/local-rename",
                json={"path": "work/note.txt", "new_path": "work/note-moved.txt", "dedup_key": "k2"}).json()
    check("改名不换身份", rn["file_id"] == r1["file_id"])
    ren_po = [p for p in c.get("/api/registry/replicas/C/pending").json() if p["dedup_key"] == "k2"][0]
    check("离线改名记为待上传操作且身份不变、路径迁移",
          ren_po["op"] == "rename" and ren_po["file_id"] == r1["file_id"]
          and ren_po["old_path"] == "work/note.txt" and ren_po["new_path"] == "work/note-moved.txt")
    check("离线改名不立即改全局身份（重接后才迁）", reg._identity(r1["file_id"]) is None)
    # 同路径重建必须是另一个身份
    r2 = c.post("/api/registry/replicas/C/local-create",
                json={"path": "work/note.txt", "content": "复活?不，是新件\n", "dedup_key": "k3"}).json()
    check("删/移后同路径新建换身份", r2["file_id"] != r1["file_id"])
    check("待上传操作按副本留存", len(c.get("/api/registry/replicas/C/pending").json()) >= 3)

    print("== A删 B认，离线 C 未改 → 保留删除（不按连接时刻判新旧）==")
    shared = "shared/共享稿.txt"
    fid = fid_path[shared]
    c.post("/api/registry/replicas/A/local-delete", json={"path": shared, "dedup_key": "d1"})
    c.post(f"/api/registry/replicas/B/confirm-delete/{fid}")
    s = c.post("/api/registry/replicas/C/reconnect", json={"mode": "tombstone"}).json()
    sid = s["id"]
    det = c.get(f"/api/registry/sessions/{sid}").json()
    item = [i for i in det["items"] if i["path"] == shared][0]
    check("未改旧件判为 unchanged_old", item["verdict"] == "unchanged_old")
    check("重接记录了清单读取范围", "tombstones@max_seq" in det["manifest_range"])
    c.post(f"/api/registry/sessions/{sid}/apply")
    det = c.get(f"/api/registry/sessions/{sid}").json()
    check("应用后会话完成", det["status"] == "done")
    check("C 端旧文件已删除（保留删除）", shared not in c.get("/api/registry/replicas/C/tree").json())
    tomb = [t for t in c.get("/api/registry/tombstones").json() if t["file_id"] == fid][0]
    check("删除知识为逐身份墓碑且三方确认", set(json.loads(tomb["confirmed_by"])) == {"A", "B", "C"})

    print("== 重接可中断续跑：重复 apply 幂等、不重复建身份 ==")
    id_count_before = len(reg.list_identities())
    c.post(f"/api/registry/sessions/{sid}/apply")  # 已 done 再调
    check("重复执行不新增身份", len(reg.list_identities()) == id_count_before)

    print("== A删 B认，离线 C 改原身份 → 改删冲突 ==")
    csv = "shared/名录.csv"
    fid_csv = fid_path[csv]
    c.post("/api/registry/replicas/A/local-delete", json={"path": csv, "dedup_key": "d2"})
    c.post(f"/api/registry/replicas/B/confirm-delete/{fid_csv}")
    c.post("/api/registry/replicas/C/local-modify",
           json={"path": csv, "content": "id,name\n1,甲\n2,乙\n3,丙\n4,C离线改\n", "dedup_key": "m1"})
    sid2 = c.post("/api/registry/replicas/C/reconnect", json={"mode": "tombstone"}).json()["id"]
    det2 = c.get(f"/api/registry/sessions/{sid2}").json()
    check("进入重接等待（有待办冲突）", det2["status"] == "waiting")
    cf = [x for x in det2["conflicts"] if x["ctype"] == "edit_delete"]
    check("生成改删冲突", len(cf) == 1 and cf[0]["path"] == csv)
    check("冲突项不自动执行", all(i["status"] != "done" for i in det2["items"] if i["verdict"] == "concurrent_modify"))
    # 采用登记处（保留删除）
    c.post(f"/api/registry/conflicts/{cf[0]['id']}/resolve", json={"strategy": "keep_registry"})
    c.post(f"/api/registry/sessions/{sid2}/apply")
    check("冲突解决后会话可收尾", c.get(f"/api/registry/sessions/{sid2}").json()["status"] == "done")

    print("== C 删后新建同名不同身份 → 真正新建 + 路径占用核对 ==")
    path = "work/recreate.txt"
    created = c.post("/api/registry/replicas/A/local-create",
                     json={"path": path, "content": "orig\n", "dedup_key": "rc0"}).json()
    old_id = created["file_id"]
    # 让 B/C 也确认该身份基线
    for rid in ("B", "C"):
        reg.confirm_baseline(rid, old_id, path, reg._registry_digest(old_id))
    c.post("/api/registry/replicas/A/local-delete", json={"path": path, "dedup_key": "rcd"})
    c.post(f"/api/registry/replicas/B/confirm-delete/{old_id}")
    c.post("/api/registry/replicas/C/local-delete", json={"path": path, "dedup_key": "rcdC"})
    new = c.post("/api/registry/replicas/C/local-create",
                 json={"path": path, "content": "全新内容\n", "dedup_key": "rcn"}).json()
    check("同名重建身份不同", new["file_id"] != old_id)
    sid3 = c.post("/api/registry/replicas/C/reconnect", json={"mode": "tombstone"}).json()["id"]
    det3 = c.get(f"/api/registry/sessions/{sid3}").json()
    check("判为真正新建", any(i["verdict"] == "genuine_new" and i["file_id"] == new["file_id"]
                              for i in det3["items"]))

    print("== 路径占用核对：登记处同路径已有别的存活身份 ==")
    occ_path = "work/occupy.txt"
    occ = c.post("/api/registry/replicas/A/local-create",
                 json={"path": occ_path, "content": "A 的件\n", "dedup_key": "occA"}).json()
    c_local = c.post("/api/registry/replicas/C/local-create",
                     json={"path": occ_path, "content": "C 的同名件\n", "dedup_key": "occC"}).json()
    check("占用双方身份不同", occ["file_id"] != c_local["file_id"])
    sid4 = c.post("/api/registry/replicas/C/reconnect", json={"mode": "tombstone"}).json()["id"]
    det4 = c.get(f"/api/registry/sessions/{sid4}").json()
    pc = [x for x in det4["conflicts"] if x["ctype"] == "path_occupied"]
    check("生成路径占用冲突", len(pc) == 1 and pc[0]["occupant_id"] == occ["file_id"])

    print("== 检查点第二条路：固定后发布，生成中修改进后续，旧检查点不抹掉 ==")
    begin = c.post("/api/registry/checkpoints/begin").json()
    cover = begin["cover_seq"]
    deleted = c.post("/api/registry/replicas/A/local-delete",
                     json={"path": "archive", "dedup_key": "cpdel"}).json()
    cp = c.post("/api/registry/checkpoints/publish").json()
    check("检查点发布", cp["status"] == "published")
    tomb = reg.tombstone_for(deleted["file_id"])
    check("生成期间删除的序列号晚于覆盖位置", tomb["deleted_seq"] > cover)
    compact = c.post("/api/registry/checkpoints/compact").json()
    check("晚于覆盖位置的墓碑不被裁剪", reg.tombstone_for(deleted["file_id"]) is not None)
    check("旧检查点仍保留可查", len(c.get("/api/registry/overview").json()["checkpoints"]) >= 1)

    print("== checkpoint 模式同样支持离线重接，且不整目录当新件 ==")
    sid5 = c.post("/api/registry/replicas/C/reconnect", json={"mode": "checkpoint"}).json()["id"]
    det5 = c.get(f"/api/registry/sessions/{sid5}").json()
    check("检查点模式记录清单读取范围", "checkpoint@cover_seq" in det5["manifest_range"])
    check("当前树每个文件都由旧基线/本地操作解释，无凭空新建",
          all(i["verdict"] != "manual_recovery" for i in det5["items"]))

    print("== 本地旧基线丢失 → 待人工恢复，不猜删除后复活 ==")
    c.post("/api/registry/replicas/C/baseline-missing")
    sid6 = c.post("/api/registry/replicas/C/reconnect", json={"mode": "tombstone"}).json()["id"]
    det6 = c.get(f"/api/registry/sessions/{sid6}").json()
    check("整批标人工恢复", det6["items"] and all(i["verdict"] == "manual_recovery" for i in det6["items"]))
    check("会话等待人工处理", det6["status"] == "waiting")
    c.post("/api/registry/replicas/C/manual-recovery")
    check("人工恢复标记可显式解除",
          [r for r in c.get("/api/registry/replicas").json() if r["id"] == "C"][0]["baseline_missing"] == 0)

    print("== 退出登记的旧副本重现：旧资格写回被拒，重新登记保全本地内容 ==")
    c.post("/api/registry/replicas/C/retire")
    denied = c.post("/api/registry/replicas/C/local-create",
                    json={"path": "x.txt", "content": "x", "dedup_key": "bad"})
    check("旧资格写回被拒(403)", denied.status_code == 403)
    entries_before = len(c.get("/api/registry/replicas/C/tree").json())
    rr = c.post("/api/registry/replicas/C/reregister").json()
    check("重新登记 epoch+1", rr["epoch"] == 2)
    check("本地内容保全", len(c.get("/api/registry/replicas/C/tree").json()) == entries_before)
    ok = c.post("/api/registry/replicas/C/local-create",
                json={"path": "y.txt", "content": "y", "dedup_key": "good"})
    check("新资格可正常写回", ok.status_code == 200)

    print(f"\n结果: {len(PASS)} 通过, {len(FAIL)} 失败")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)


if __name__ == "__main__":
    main()
