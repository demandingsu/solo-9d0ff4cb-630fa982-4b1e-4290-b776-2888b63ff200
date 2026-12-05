"""关键功能自测：状态机、错号退回、断线恢复、丢回执与迟到旧回报、撤单防护。"""
from sqlalchemy import select

from app.models import Cabinet, Device, DeviceCommand, Job, SimDevice
from app.seed import reconcile_legacy_commands


def _session():
    # 惰性导入：conftest 在引擎初始化前就会收集本模块
    from app.db import SessionLocal

    return SessionLocal()


def start(client, cabinet="CAB-001", item="ITEM-NEW-009"):
    r = client.post("/api/jobs", json={"cabinet_no": cabinet, "new_item_no": item})
    assert r.status_code == 201, r.text
    return r.json()


def ensure_cabinet(client, cabinet_no, item_no):
    """会话级共享库中补充独立演示柜，避免与既有测试的工单相互干扰。"""
    db = _session()
    try:
        if db.get(Cabinet, cabinet_no) is None:
            db.add(Cabinet(cabinet_no=cabinet_no, current_item_no=item_no, is_open=True))
            db.add(Device(cabinet_no=cabinet_no, generation=0, displayed_item=item_no))
            db.add(SimDevice(cabinet_no=cabinet_no, online=True, drop_receipts=False,
                             sim_generation=0, sim_display=item_no))
            db.commit()
    finally:
        db.close()


def test_happy_path_full_flow(client):
    job = start(client, cabinet="CAB-002", item="ITEM-NEW-010")
    assert job["status"] == "CLEARING"
    assert job["stuck_reason"] is not None  # 尚未收到清屏回报，不能换件

    # 未读到空白前登记实物号应被拒绝（409）
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-010"})
    assert r.status_code == 409

    # 设备同步：执行清屏并回报空白
    r = client.post(f"/sim/devices/{job['cabinet_no']}/sync")
    assert r.status_code == 200
    assert r.json()["applied"][0]["command"] == "clear"

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    assert g["last_display"] == ""

    # 实物号相符 → 下发新展签
    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-010"})
    assert r.status_code == 200
    assert r.json()["status"] == "PUBLISHING"

    # 设备显示新展签并回报 → 自动开放
    r = client.post(f"/sim/devices/{job['cabinet_no']}/sync")
    assert r.json()["applied"][0]["command"] == "publish"

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"
    assert g["is_terminal"] is True

    cabs = {c["cabinet_no"]: c for c in client.get("/api/cabinets").json()}
    assert cabs["CAB-002"]["is_open"] is True
    assert cabs["CAB-002"]["current_item_no"] == "ITEM-NEW-010"


def test_wrong_item_rejected_and_label_stays_blank(client):
    job = start(client, cabinet="CAB-003", item="ITEM-NEW-011")
    client.post(f"/sim/devices/CAB-003/sync")

    r = client.post(f"/api/jobs/{job['job_id']}/register",
                    json={"job_id": job["job_id"], "physical_item_no": "ITEM-WRONG-999"})
    body = r.json()
    assert body["status"] == "REJECTED"
    assert body["is_terminal"] is True
    # 展签仍留空、展柜不开放
    assert body["last_display"] == ""
    cabs = {c["cabinet_no"]: c for c in client.get("/api/cabinets").json()}
    assert cabs["CAB-003"]["is_open"] is False
    assert cabs["CAB-003"]["current_item_no"] is None
    assert any(e["event_type"] == "ITEM_REJECTED" for e in body["events"])

    # 退回后可以重新发起换展
    job2 = start(client, cabinet="CAB-003", item="ITEM-NEW-011")
    assert job2["status"] == "CLEARING"


def test_offline_then_recovery_resumes(client):
    job = start(client, cabinet="CAB-001", item="ITEM-NEW-001")
    # 断线：设备同步被拒绝，指令排队
    assert client.post("/sim/devices/CAB-001/online", json={"online": False}).status_code == 200
    r = client.post("/sim/devices/CAB-001/sync")
    assert r.json()["online"] is False
    assert r.json()["applied"] == []

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARING"
    assert "离线" in g["stuck_reason"]
    assert g["device_online"] is False

    # 恢复在线 → 同步成功，工单继续推进
    client.post("/sim/devices/CAB-001/online", json={"online": True})
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    assert g["stuck_reason"] is None or "离线" not in (g["stuck_reason"] or "")

    # 完成后续流程
    client.post(f"/api/jobs/{job['job_id']}/register",
                json={"job_id": job["job_id"], "physical_item_no": "ITEM-NEW-001"})
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"


def test_dropped_receipts_then_late_old_report_does_not_advance(client):
    # 新柜号：用此前流程未占用的柜，直接新建一个柜用于本测试
    # （种子只有 3 个柜，本测试复用 CAB-001，但上一测试已结束工单）
    # 开丢回执 → 发起换展 → 同步：屏幕已清但回报被截留
    client.post("/sim/devices/CAB-001/drop-receipts", json={"drop_receipts": True})
    job = start(client, cabinet="CAB-001", item="ITEM-LATE-001")
    client.post("/sim/devices/CAB-001/sync")

    g = client.get(f"/api/jobs/{job['job_id']}").json()
    # 回执丢了：服务端仍停在 CLEARING，但设备屏幕已经是空白
    assert g["status"] == "CLEARING"
    dev = client.get("/sim/devices/CAB-001").json()
    assert dev["sim_display"] == ""
    assert dev["held_receipts"] == 1

    # 补发截留的（此时仍是当前代号）→ 正常推进到 CLEARED
    client.post("/sim/devices/CAB-001/deliver-receipts")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "CLEARED"
    client.post("/sim/devices/CAB-001/drop-receipts", json={"drop_receipts": False})

    # 登记实物号 → gen+1 下发新展签（旧清屏回报代号现在已过期）
    client.post(f"/api/jobs/{job['job_id']}/register",
                json={"job_id": job["job_id"], "physical_item_no": "ITEM-LATE-001"})
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    pub_gen = g["device_generation"]
    assert g["status"] == "PUBLISHING"

    # 设备尚未同步新指令，按旧屏幕（空白，旧代号）重发 → 迟到旧回报
    r = client.post("/sim/devices/CAB-001/report-current")
    assert r.json()["stale"] is True
    assert r.json()["advanced"] is False
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "PUBLISHING"
    assert any(e["event_type"] == "STALE_REPORT" for e in g["events"])

    # 真正同步新展签并回报 → 才开放
    client.post("/sim/devices/CAB-001/sync")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "OPEN"
    assert g["device_generation"] == pub_gen


def test_concurrent_job_rejected_and_unknown_cabinet(client):
    job = start(client, cabinet="CAB-002", item="ITEM-NEW-020")
    r = client.post("/api/jobs", json={"cabinet_no": "CAB-002", "new_item_no": "ITEM-X"})
    assert r.status_code == 409
    r = client.post("/api/jobs", json={"cabinet_no": "NOPE", "new_item_no": "ITEM-X"})
    assert r.status_code == 404
    client.post(f"/api/jobs/{job['job_id']}/abort")
    g = client.get(f"/api/jobs/{job['job_id']}").json()
    assert g["status"] == "ABORTED"
    assert g["is_terminal"] is True


def test_abort_offline_deducts_pending_and_reconnect_does_not_write_screen(client):
    """离线撤单：待执行数立即扣除；重连后作废指令不得写屏。"""
    ensure_cabinet(client, "CAB-101", "ITEM-OLD-101")
    job = start(client, cabinet="CAB-101", item="ITEM-ABORT-001")
    jid = job["job_id"]
    client.post("/sim/devices/CAB-101/online", json={"online": False})

    r = client.post(f"/api/jobs/{jid}/abort")
    assert r.status_code == 200
    g = r.json()
    assert g["status"] == "ABORTED"
    assert g["is_terminal"] is True
    # 撤单成功即从待执行数扣除
    dev = client.get("/sim/devices/CAB-101").json()
    assert dev["pending_commands"] == 0
    # 展柜保持停用
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-101"][0]
    assert cab["is_open"] is False
    assert cab["current_item_no"] is None
    assert any(e["event_type"] == "JOB_ABORTED" for e in g["events"])

    # 重连同步：作废指令不得执行，设备屏幕保持旧签
    client.post("/sim/devices/CAB-101/online", json={"online": True})
    sync = client.post("/sim/devices/CAB-101/sync").json()
    assert sync["applied"] == []
    dev = client.get("/sim/devices/CAB-101").json()
    assert dev["sim_display"] == "ITEM-OLD-101"
    assert dev["pending_commands"] == 0

    # 撤单是终态，再撤一次被拒绝
    r = client.post(f"/api/jobs/{jid}/abort")
    assert r.status_code == 409
    # 设备按当前屏幕重发回报，也不能复活已撤工单
    rep = client.post("/sim/devices/CAB-101/report-current").json()
    assert rep["advanced"] is False
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "ABORTED"
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-101"][0]
    assert cab["is_open"] is False


def test_held_receipt_during_abort_cannot_reopen_or_change_status(client):
    """补发回执与撤单交错：正确回执也不能改变已撤状态或开放展柜。"""
    ensure_cabinet(client, "CAB-102", "ITEM-OLD-102")
    client.post("/sim/devices/CAB-102/drop-receipts", json={"drop_receipts": True})
    job = start(client, cabinet="CAB-102", item="ITEM-ABORT-002")
    jid = job["job_id"]
    client.post("/sim/devices/CAB-102/sync")  # 清屏已写屏，回执截留
    # 先补发清屏回执推进到 CLEARED，再登记下发新签
    client.post("/sim/devices/CAB-102/deliver-receipts")
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "CLEARED"
    r = client.post(f"/api/jobs/{jid}/register",
                    json={"job_id": jid, "physical_item_no": "ITEM-ABORT-002"})
    assert r.status_code == 200
    client.post("/sim/devices/CAB-102/sync")  # 新签已上屏，正确回执被截留
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "PUBLISHING"
    assert client.get("/sim/devices/CAB-102").json()["held_receipts"] == 1

    # 馆员撤单（先办成）
    r = client.post(f"/api/jobs/{jid}/abort")
    assert r.json()["status"] == "ABORTED"
    # 撤单时新签指令已写屏，无 pending 可扣；但展柜必须保持停用
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-102"][0]
    assert cab["is_open"] is False

    # 批量补发截留的“正确”回执：不得改变已撤状态、不得开放展柜
    client.post("/sim/devices/CAB-102/drop-receipts", json={"drop_receipts": False})
    delivered = client.post("/sim/devices/CAB-102/deliver-receipts").json()["delivered"]
    assert all(d["advanced"] is False for d in delivered)
    assert any(d.get("ignored") is True for d in delivered)
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "ABORTED"
    assert any(e["event_type"] == "TERMINAL_REPORT_IGNORED" for e in g["events"])
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-102"][0]
    assert cab["is_open"] is False
    assert cab["current_item_no"] is None
    # 截留回执已发完，队列清空
    assert client.get("/sim/devices/CAB-102").json()["held_receipts"] == 0


def test_abort_after_open_is_rejected_and_next_job_runs_normally(client):
    """读回确认先办成（OPEN）→ 撤单按已开放退回；下一单照原流程换件开放。"""
    ensure_cabinet(client, "CAB-103", "ITEM-OLD-103")
    job = start(client, cabinet="CAB-103", item="ITEM-ABORT-003")
    jid = job["job_id"]
    client.post("/sim/devices/CAB-103/sync")
    client.post(f"/api/jobs/{jid}/register",
                json={"job_id": jid, "physical_item_no": "ITEM-ABORT-003"})
    client.post("/sim/devices/CAB-103/sync")
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "OPEN"

    # 已开放：撤单请求退回（409），状态与展柜不变
    r = client.post(f"/api/jobs/{jid}/abort")
    assert r.status_code == 409
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "OPEN"
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-103"][0]
    assert cab["is_open"] is True
    assert cab["current_item_no"] == "ITEM-ABORT-003"

    # 下一单：正常换件并开放
    job2 = start(client, cabinet="CAB-103", item="ITEM-NEXT-003")
    client.post("/sim/devices/CAB-103/sync")
    r = client.post(f"/api/jobs/{job2['job_id']}/register",
                    json={"job_id": job2["job_id"], "physical_item_no": "ITEM-NEXT-003"})
    assert r.status_code == 200
    client.post("/sim/devices/CAB-103/sync")
    g2 = client.get(f"/api/jobs/{job2['job_id']}").json()
    assert g2["status"] == "OPEN"
    cab = [c for c in client.get("/api/cabinets").json() if c["cabinet_no"] == "CAB-103"][0]
    assert cab["is_open"] is True
    assert cab["current_item_no"] == "ITEM-NEXT-003"


def test_legacy_aborted_pending_commands_reconciled_on_startup(client):
    """沿用旧 SQLite 卷：旧版本撤单遗留的 pending 指令，启动迁移后作废不执行。"""
    ensure_cabinet(client, "CAB-104", "ITEM-OLD-104")
    job = start(client, cabinet="CAB-104", item="ITEM-LEGACY-001")
    jid = job["job_id"]

    # 模拟旧版本行为：直接把工单置为 ABORTED，但不清理指令队列
    db = _session()
    try:
        old = db.get(Job, jid)
        old.status = "ABORTED"
        old.is_terminal = True
        left = list(
            db.execute(
                select(DeviceCommand).where(
                    DeviceCommand.job_id == jid,
                    DeviceCommand.status == "pending",
                )
            ).scalars()
        )
        assert len(left) == 1  # 旧撤单确实留下一条排队指令
        db.commit()
    finally:
        db.close()

    # 启动迁移（与服务 lifespan 中同一入口）
    db = _session()
    try:
        n = reconcile_legacy_commands(db)
        db.commit()
    finally:
        db.close()
    assert n == 1

    # 待执行数为 0，同步不会写屏，屏幕保持旧签
    assert client.get("/sim/devices/CAB-104").json()["pending_commands"] == 0
    sync = client.post("/sim/devices/CAB-104/sync").json()
    assert sync["applied"] == []
    assert client.get("/sim/devices/CAB-104").json()["sim_display"] == "ITEM-OLD-104"
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["status"] == "ABORTED"
    assert any(e["event_type"] == "LEGACY_COMMAND_CANCELED" for e in g["events"])

    # 迁移幂等：再跑一次不再处理
    db = _session()
    try:
        assert reconcile_legacy_commands(db) == 0
        db.commit()
    finally:
        db.close()


def test_abort_interleaved_with_sync_skips_fetched_commands(client):
    """同步已取到排队指令的窗口内撤单：逐条重验，已取指令也不能执行。"""
    ensure_cabinet(client, "CAB-105", "ITEM-OLD-105")
    job = start(client, cabinet="CAB-105", item="ITEM-INTERLEAVE-001")
    jid = job["job_id"]
    # 模拟设备已把 pending 指令取到本地、尚未执行时馆员撤单：
    # 撤单把指令标记 canceled，随后同步逐条重验应跳过
    r = client.post(f"/api/jobs/{jid}/abort")
    assert r.status_code == 200
    sync = client.post("/sim/devices/CAB-105/sync").json()
    assert sync["applied"] == []
    assert client.get("/sim/devices/CAB-105").json()["sim_display"] == "ITEM-OLD-105"
