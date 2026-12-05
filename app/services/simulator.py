"""电子纸标签模拟器。

能力：
- 设备离线/上线：离线时拒绝拉取指令（模拟断线，指令在服务端排队）；
- 丢回执：指令照常执行、屏幕照常更新，但回报被截留进 held 队列；
- 补发回执：把截留的旧回报送出，验证服务端的“迟到旧回报不推进”规则；
- 同步：在线设备拉取所有排队指令，逐条执行并回报。
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Device, DeviceCommand, Job, SimDevice, SimHeldReceipt
from . import jobs


def ensure_sim_device(db: Session, cabinet_no: str) -> SimDevice:
    sim = db.get(SimDevice, cabinet_no)
    if sim is None:
        sim = SimDevice(cabinet_no=cabinet_no, online=True, drop_receipts=False,
                        sim_generation=0, sim_display=None)
        db.add(sim)
        db.flush()
    return sim


def _hold_or_report(db: Session, sim: SimDevice, generation: int, display: str | None) -> dict:
    if sim.drop_receipts:
        db.add(SimHeldReceipt(cabinet_no=sim.cabinet_no, generation=generation,
                              displayed_item=display))
        return {"receipt": "held", "generation": generation}
    return jobs.ingest_report(db, sim.cabinet_no, generation, display)


def sync(db: Session, cabinet_no: str) -> dict:
    """设备一次“联网同步”：拉取排队指令、执行、回报。

    撤单可能与同步/批量补发交错发生，因此每条指令执行前都以当前事务中的
    最新状态重新核验：指令已作废或其归属工单已终态，则跳过且不写屏、不回报。
    """
    sim = ensure_sim_device(db, cabinet_no)
    if not sim.online:
        return {"cabinet_no": cabinet_no, "online": False, "applied": [],
                "skipped": [], "note": "设备离线，未拉取指令"}

    stmt = (
        select(DeviceCommand)
        .where(DeviceCommand.cabinet_no == cabinet_no, DeviceCommand.status == "pending")
        .order_by(DeviceCommand.id)
    )
    commands = list(db.execute(stmt).scalars())
    applied = []
    skipped = []
    for cmd in commands:
        # 同步期间撤单可能已把指令标记为 canceled / 工单置为终态，逐条重验
        owner = db.get(Job, cmd.job_id) if cmd.job_id else None
        if cmd.status != "pending" or owner is None or owner.is_terminal:
            if cmd.status == "pending":
                # 工单已终态/无归属而指令还挂在队列里（兼容旧数据/并发窗口），现场作废
                cmd.status = "canceled"
            if owner is None:
                skipped.append({
                    "generation": cmd.generation,
                    "command": cmd.command,
                    "reason": "指令无归属工单，作废，不写屏",
                })
                continue
            skipped.append({
                "generation": cmd.generation,
                "command": cmd.command,
                "reason": f"归属工单已终态（{owner.status}），指令作废，不写屏",
            })
            jobs._log(
                db,
                owner,
                "COMMAND_SKIPPED_TERMINAL",
                f"同步时跳过 gen={cmd.generation} 的 {cmd.command} 指令：工单已 {owner.status}，屏幕不更新",
            )
            continue
        display = "" if cmd.command == "clear" else cmd.payload
        sim.sim_generation = cmd.generation
        sim.sim_display = display
        cmd.status = "delivered"
        from ..models import utcnow
        cmd.delivered_at = utcnow()
        applied.append({"generation": cmd.generation, "command": cmd.command,
                        "display": display})
        receipt = _hold_or_report(db, sim, cmd.generation, display)
        applied[-1]["receipt"] = receipt
    db.commit()
    return {"cabinet_no": cabinet_no, "online": True,
            "applied": applied, "skipped": skipped}


def report_current(db: Session, cabinet_no: str) -> dict:
    """设备按当前屏幕状态重新回报一次（断线恢复后的重发场景）。"""
    sim = ensure_sim_device(db, cabinet_no)
    if not sim.online:
        return {"cabinet_no": cabinet_no, "online": False, "note": "设备离线，无法回报"}
    return jobs.ingest_report(db, cabinet_no, sim.sim_generation, sim.sim_display)


def apply_all_online(db: Session) -> list[dict]:
    sims = list(db.execute(select(SimDevice).where(SimDevice.online == True)).scalars())  # noqa: E712
    return [sync(db, s.cabinet_no) for s in sims]


def deliver_held(db: Session, cabinet_no: str) -> list[dict]:
    """补发全部截留回执（按截留先后），用于制造迟到的旧回报。"""
    ensure_sim_device(db, cabinet_no)
    stmt = (
        select(SimHeldReceipt)
        .where(SimHeldReceipt.cabinet_no == cabinet_no)
        .order_by(SimHeldReceipt.id)
    )
    held = list(db.execute(stmt).scalars())
    results = []
    for h in held:
        results.append(jobs.ingest_report(db, cabinet_no, h.generation, h.displayed_item))
        db.delete(h)
    db.commit()
    return results


def discard_held(db: Session, cabinet_no: str) -> int:
    stmt = select(SimHeldReceipt).where(SimHeldReceipt.cabinet_no == cabinet_no)
    held = list(db.execute(stmt).scalars())
    for h in held:
        db.delete(h)
    db.commit()
    return len(held)


def device_view(db: Session, cabinet_no: str) -> dict:
    sim = ensure_sim_device(db, cabinet_no)
    device = db.get(Device, cabinet_no)
    pending = db.execute(
        select(DeviceCommand).where(
            DeviceCommand.cabinet_no == cabinet_no, DeviceCommand.status == "pending"
        )
    ).scalars().all()
    held = db.execute(
        select(SimHeldReceipt).where(SimHeldReceipt.cabinet_no == cabinet_no)
    ).scalars().all()
    return {
        "cabinet_no": cabinet_no,
        "online": sim.online,
        "drop_receipts": sim.drop_receipts,
        "sim_generation": sim.sim_generation,
        "sim_display": sim.sim_display,
        "server_generation": device.generation if device else 0,
        "server_display": device.displayed_item if device else None,
        "pending_commands": len(pending),
        "held_receipts": len(held),
    }
