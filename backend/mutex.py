"""批次写锁：冲坯 / 浮选槽 / 垛位争用。

corkfloat-01 起，液位—密度关键段使用固定互斥段键
``液位密度互斥``（见 :data:`LEVEL_DENSITY_LOCK_KEY`），
临界区由 ``backend.float_seal_flow`` 在共事务写密度点前后持有。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from backend.cf01 import MUTEX_SEGMENT
from backend.rules import RuleError

#: 题面指定的互斥段名（原文，禁止改写）。
LEVEL_DENSITY_LOCK_KEY = MUTEX_SEGMENT


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def acquire_atomic(
    conn: sqlite3.Connection, lock_key: str, holder: str, note: str = ""
) -> dict:
    """原子抢锁，跨连接/跨线程安全。

    - 锁不存在：INSERT（唯一约束兜底并发）后提交；
    - 锁存在且持有人是自己：续租并刷新备注；
    - 锁存在且持有人是他人：抛 RuleError；
    - 并发 INSERT 撞唯一约束：回滚后按当前持有人报竞争失败。
    """
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if row is not None:
        if row["holder"] == holder:
            conn.execute(
                "UPDATE flow_locks SET note=?, since=? WHERE lock_key=?",
                (note or row["note"], _now(), lock_key),
            )
            conn.commit()
            return dict(
                conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
            )
        raise RuleError(f"互斥段「{lock_key}」已被 {row['holder']} 占用，{holder} 暂不能进入")

    try:
        conn.execute(
            """
            INSERT INTO flow_locks(lock_key, holder, note, since)
            VALUES(?,?,?,?)
            """,
            (lock_key, holder, note, _now()),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
        holder_now = row["holder"] if row else "他人"
        raise RuleError(
            f"互斥段「{lock_key}」竞争失败：锁已被 {holder_now} 持有"
        ) from None
    return dict(conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone())


def acquire(conn: sqlite3.Connection, lock_key: str, holder: str, note: str = "") -> dict:
    """兼容既有 /api/locks/acquire 调用的抢锁入口（语义已改为原子抢占）。"""
    return acquire_atomic(conn, lock_key, holder, note)


def release(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        return
    if row["holder"] != holder:
        raise RuleError("无权释放他人持有的锁")
    conn.execute("DELETE FROM flow_locks WHERE lock_key=?", (lock_key,))
    conn.commit()


def release_if_holder(conn: sqlite3.Connection, lock_key: str, holder: str) -> bool:
    """临界区 finally 清理：仅当自己持有才删除，绝不误放他人锁。"""
    row = conn.execute("SELECT holder FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row or row["holder"] != holder:
        return False
    conn.execute("DELETE FROM flow_locks WHERE lock_key=?", (lock_key,))
    conn.commit()
    return True


@contextmanager
def held(conn: sqlite3.Connection, lock_key: str, holder: str, note: str = "") -> Iterator[dict]:
    """互斥段上下文：进入抢锁，退出按持有人清理。"""
    lock = acquire_atomic(conn, lock_key, holder, note)
    try:
        yield lock
    finally:
        release_if_holder(conn, lock_key, holder)


def list_locks(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM flow_locks ORDER BY lock_key")]


def touch(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    """续租：仅持有人可刷新时间戳。"""
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        raise RuleError("锁不存在")
    if row["holder"] != holder:
        raise RuleError("非持有人无法续租")
    conn.execute("UPDATE flow_locks SET since=? WHERE lock_key=?", (_now(), lock_key))
    conn.commit()
