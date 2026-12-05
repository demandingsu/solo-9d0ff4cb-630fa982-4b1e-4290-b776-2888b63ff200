"""换展工单状态机与电子纸回报对账。

状态流转：
  CLEARING --清屏回报为空白--> CLEARED --实物号相符并下发新签--> PUBLISHING
      --新签回报与展品号相符--> OPEN
  CLEARED --实物号不符--> REJECTED（终态，展签保持空白，展柜不开放）
  任意非终态 --馆员放弃--> ABORTED（终态）

防迟到旧回报：每个工单记录期望的设备代号 device_generation，
回报代号小于该值一律视为 STALE_REPORT，只记流水、绝不推进状态。
"""
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Cabinet, Device, DeviceCommand, Job, JobEvent, SimDevice, utcnow

TERMINAL_STATUSES = {"OPEN", "REJECTED", "ABORTED"}

# 状态对应的下一步提示
NEXT_ACTION = {
    "CLEARING": "等待电子纸清屏并回报空白；可在 /sim 让设备拉取指令并回报",
    "CLEARED": "馆员核对实物号后调用 /api/jobs/{job_id}/register 登记",
    "REJECTED": "实物号不符已退回，展签保持空白；可重新发起换展",
    "PUBLISHING": "等待电子纸显示新展签并回报；读回正确展品号后自动开放",
    "OPEN": "换展完成，展柜已开放",
    "ABORTED": "工单已放弃，展柜保持停用",
}


def _log(db: Session, job: Job, event_type: str, detail: str | None = None) -> JobEvent:
    evt = JobEvent(job_id=job.id, event_type=event_type, detail=detail)
    db.add(evt)
    return evt


def _active_job(db: Session, cabinet_no: str) -> Job | None:
    stmt = (
        select(Job)
        .where(Job.cabinet_no == cabinet_no, Job.is_terminal == False)  # noqa: E712
        .order_by(Job.created_at.desc())
    )
    return db.execute(stmt).scalars().first()


def start_job(db: Session, cabinet_no: str, new_item_no: str) -> Job:
    cabinet = db.get(Cabinet, cabinet_no)
    if cabinet is None:
        raise LookupError(f"展柜 {cabinet_no} 不存在")
    active = _active_job(db, cabinet_no)
    if active is not None:
        raise RuntimeError(f"展柜 {cabinet_no} 已有进行中的工单 {active.id}（状态 {active.status}）")

    device = db.get(Device, cabinet_no)
    if device is None:
        device = Device(cabinet_no=cabinet_no, generation=0)
        db.add(device)
        db.flush()
    new_generation = device.generation + 1
    device.generation = new_generation

    job = Job(
        id=str(uuid.uuid4()),
        cabinet_no=cabinet_no,
        new_item_no=new_item_no,
        status="CLEARING",
        is_terminal=False,
        device_generation=new_generation,
    )
    db.add(job)
    db.flush()
    _log(db, job, "JOB_CREATED", f"目标展品号 {new_item_no}，下发清屏指令 gen={new_generation}")

    db.add(
        DeviceCommand(
            cabinet_no=cabinet_no,
            generation=new_generation,
            command="clear",
            payload="",
            job_id=job.id,
        )
    )
    # 换展期间展柜停用、实物号暂撤
    cabinet.is_open = False
    cabinet.current_item_no = None
    db.commit()
    db.refresh(job)
    return job


def register_item(db: Session, job_id: str, physical_item_no: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise LookupError("工单不存在")
    if job.is_terminal:
        raise RuntimeError(f"工单已结束（{job.status}），不能登记实物号")
    if job.status != "CLEARED":
        raise RuntimeError(f"当前状态 {job.status} 不允许登记实物号（须先读到清屏后的空白）")

    if physical_item_no != job.new_item_no:
        job.status = "REJECTED"
        job.is_terminal = True
        _log(
            db,
            job,
            "ITEM_REJECTED",
            f"实物号 {physical_item_no} 与登记展品号 {job.new_item_no} 不符，退回；展签保持空白、展柜不开放",
        )
        db.commit()
        db.refresh(job)
        return job

    device = db.get(Device, job.cabinet_no)
    new_generation = (device.generation or 0) + 1
    device.generation = new_generation
    job.device_generation = new_generation
    job.status = "PUBLISHING"
    _log(db, job, "ITEM_REGISTERED", f"实物号 {physical_item_no} 相符，下发新展签 gen={new_generation}")
    db.add(
        DeviceCommand(
            cabinet_no=job.cabinet_no,
            generation=new_generation,
            command="publish",
            payload=job.new_item_no,
            job_id=job.id,
        )
    )
    db.commit()
    db.refresh(job)
    return job


def abort_job(db: Session, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise LookupError("工单不存在")
    if job.is_terminal:
        if job.status == "OPEN":
            raise RuntimeError("新签读回已确认、展柜已开放，撤单请求按已开放退回")
        raise RuntimeError(f"工单已结束（{job.status}），不能撤单")
    job.status = "ABORTED"
    job.is_terminal = True
    canceled = (
        db.execute(
            select(DeviceCommand).where(
                DeviceCommand.job_id == job.id,
                DeviceCommand.status == "pending",
            )
        )
        .scalars()
        .all()
    )
    for cmd in canceled:
        # 撤单立即生效：尚未写屏的指令当场作废，从待执行队列扣除，
        # 即使设备此前已取到该批指令，同步时也会按终态跳过（见 simulator.sync）
        cmd.status = "canceled"
    _log(
        db,
        job,
        "JOB_ABORTED",
        f"馆员撤单，展柜保持停用；作废 {len(canceled)} 条尚未写屏的排队指令"
        f"（代号 {sorted(c.generation for c in canceled)}）",
    )
    db.commit()
    db.refresh(job)
    return job


def ingest_report(db: Session, cabinet_no: str, generation: int, displayed_item: str | None) -> dict:
    """接收电子纸回报（设备主动上报或模拟器补送），按代号与指令归属对账。

    对账以“该代号指令归属的工单”为准，而不是当前进行中的工单：
    工单一旦进入终态（撤单/退回/开放），其指令的任何迟到、补发回报都只能记
    流水，绝不改变终态、绝不开放展柜。
    """
    device = db.get(Device, cabinet_no)
    if device is None:
        device = Device(cabinet_no=cabinet_no, generation=0)
        db.add(device)
        db.flush()
    # 设备事实回报照常留痕，便于追溯设备最后一次上报的屏幕内容
    device.last_report_generation = generation
    device.displayed_item = displayed_item
    device.updated_at = utcnow()

    result = {"advanced": False, "stale": False, "ignored": False, "status": None}

    # 先按代号定位指令及其归属工单（撤单后工单已非“进行中”，不能只查活跃工单）
    cmd = db.execute(
        select(DeviceCommand).where(
            DeviceCommand.cabinet_no == cabinet_no,
            DeviceCommand.generation == generation,
        )
    ).scalars().first()
    owner = db.get(Job, cmd.job_id) if cmd is not None and cmd.job_id else None

    if owner is not None and owner.is_terminal:
        # 终态工单（含已撤单）的回执：补发/迟到都不能改变终态、不能开放展柜
        _log(
            db,
            owner,
            "TERMINAL_REPORT_IGNORED",
            f"工单已为终态 {owner.status}，收到 gen={generation} 回报"
            f"（显示 {displayed_item!r}），忽略，不改变工单状态与展柜开放状态",
        )
        result["ignored"] = True
        result["status"] = owner.status
        db.commit()
        return result

    job = _active_job(db, cabinet_no)
    if job is None:
        db.commit()
        result["detail"] = "当前无进行中工单，仅更新设备最后回报"
        return result

    result["status"] = job.status

    if generation < job.device_generation:
        # 迟到的旧回报：只记流水，不推进任何状态
        _log(
            db,
            job,
            "STALE_REPORT",
            f"收到旧代号 gen={generation} 回报（当前期望 gen={job.device_generation}），忽略不推进",
        )
        result["stale"] = True
        db.commit()
        return result

    if generation > job.device_generation:
        _log(db, job, "UNKNOWN_REPORT", f"收到未知代号 gen={generation}，忽略")
        db.commit()
        return result

    # 代号与当前工单一致，按所处步骤核对读回内容
    if job.status == "CLEARING":
        if displayed_item == "" or displayed_item is None:
            job.status = "CLEARED"
            _log(db, job, "CLEAR_CONFIRMED", f"读回空白（gen={generation}），允许挪件/登记实物号")
            result["advanced"] = True
        else:
            _log(db, job, "CONFLICT", f"清屏步骤读回非空白：{displayed_item!r}，不允许换件")
    elif job.status == "PUBLISHING":
        if displayed_item == job.new_item_no:
            job.status = "OPEN"
            job.is_terminal = True
            cabinet = db.get(Cabinet, job.cabinet_no)
            cabinet.is_open = True
            cabinet.current_item_no = job.new_item_no
            _log(db, job, "OPEN_CONFIRMED", f"读回展品号 {displayed_item} 正确，展柜开放")
            result["advanced"] = True
        else:
            _log(db, job, "CONFLICT", f"新展签读回 {displayed_item!r}，应为 {job.new_item_no!r}，暂不开放")

    db.commit()
    db.refresh(job)
    result["status"] = job.status
    return result


def stuck_reason(db: Session, job: Job) -> str | None:
    if job.is_terminal:
        return None
    sim = db.get(SimDevice, job.cabinet_no)
    device = db.get(Device, job.cabinet_no)
    online = sim.online if sim else None
    last_gen = device.last_report_generation if device else None

    if online is False:
        return f"电子纸离线：{NEXT_ACTION[job.status]}（恢复在线后可继续）"
    if last_gen is None or last_gen < job.device_generation:
        return f"尚未收到 gen={job.device_generation} 的回报（最近回报 gen={last_gen}）"
    if last_gen > job.device_generation:
        return "回报代号异常，请查看工单流水"
    # 代号已到但内容不符（CONFLICT 已写流水）
    return f"回报内容与当前步骤不符，请查看工单流水；{NEXT_ACTION[job.status]}"


def serialize_job(db: Session, job: Job) -> dict:
    device = db.get(Device, job.cabinet_no)
    sim = db.get(SimDevice, job.cabinet_no)
    return {
        "job_id": job.id,
        "cabinet_no": job.cabinet_no,
        "new_item_no": job.new_item_no,
        "status": job.status,
        "is_terminal": job.is_terminal,
        "device_generation": job.device_generation,
        "next_action": NEXT_ACTION[job.status],
        "stuck_reason": stuck_reason(db, job),
        "last_display": device.displayed_item if device else None,
        "last_report_generation": device.last_report_generation if device else None,
        "device_online": sim.online if sim else None,
        "events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "detail": e.detail,
                "at": e.at,
            }
            for e in sorted(job.events, key=lambda x: x.id)
        ],
        "updated_at": job.updated_at,
    }
