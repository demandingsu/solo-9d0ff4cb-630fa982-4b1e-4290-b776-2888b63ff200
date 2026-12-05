"""建表与演示种子数据。"""
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import config
from .db import Base, get_engine
from .models import Cabinet, Device, DeviceCommand, Job, SimDevice
from .services import simulator


def reconcile_legacy_commands(db: Session) -> int:
    """旧版本撤单不会清理指令队列。沿用旧 SQLite 卷启动时，把以下 pending 指令统一
    作废，禁止再写屏：
      1. 归属终态工单（撤单/退回/已开放）的指令；
      2. 没有归属工单的孤儿指令。
    幂等：已 canceled/delivered 的指令不动。
    """
    terminal_job_ids = list(
        db.execute(select(Job.id).where(Job.is_terminal == True)).scalars()  # noqa: E712
    )
    conditions = [DeviceCommand.job_id.is_(None)]
    if terminal_job_ids:
        conditions.append(DeviceCommand.job_id.in_(terminal_job_ids))
    legacy = list(
        db.execute(
            select(DeviceCommand).where(
                DeviceCommand.status == "pending", or_(*conditions)
            )
        ).scalars()
    )
    for cmd in legacy:
        cmd.status = "canceled"
        job = db.get(Job, cmd.job_id) if cmd.job_id else None
        if job is not None:
            from .services.jobs import _log

            _log(
                db,
                job,
                "LEGACY_COMMAND_CANCELED",
                f"启动迁移：终态工单 {job.status} 遗留的 gen={cmd.generation} "
                f"{cmd.command} 指令作废，不再执行/写屏",
            )
    return len(legacy)


def init_db(seed: bool = True) -> None:
    engine = get_engine()
    Base.metadata.create_all(engine)
    from .db import SessionLocal

    db: Session = SessionLocal()
    try:
        # 先迁移旧数据：旧版本撤单遗留的排队指令需要立即作废
        canceled_n = reconcile_legacy_commands(db)
        if canceled_n:
            db.commit()
        if seed:
            existing = db.execute(select(Cabinet)).first()
            if existing is None:
                for cabinet_no, item_no in config.SEED_CABINETS:
                    db.add(Cabinet(cabinet_no=cabinet_no, current_item_no=item_no, is_open=True))
                    db.add(Device(cabinet_no=cabinet_no, generation=0, displayed_item=item_no))
                    sim = simulator.ensure_sim_device(db, cabinet_no)
                    sim.sim_display = item_no
                db.commit()
    finally:
        db.close()
