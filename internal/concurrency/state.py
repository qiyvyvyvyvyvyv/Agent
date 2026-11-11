"""
    并发层的进程级单例对象与调试观测点

    为什么这里采用进程级单例模式：
        锁表、版本账本必须被进程内"所有工具实例"共享，而工具对象是各自独立创建的，
        工具注册表 Registry 也不需要感知当前工作目录。
        进程级单例是这里最简洁同时也正确的方案：
        因为 L0 已经把锁的 key 归一化为绝对路径，不同工作区的路径天然不同，不会互相污染。
"""
# 延迟类型注解解析
from __future__ import annotations

# os：读取环境变量，控制故障注入延迟
import os
# threading：提供锁，保护 TraceLog 事件列表
import threading
# time：高精度时间戳、睡眠延迟
import time
# logging：输出调试日志
import logging

# 导入锁表类
from internal.concurrency.locktable import LockTable
# 导入版本账本类
from internal.concurrency.version import VersionStore

# 模块级 logger
log = logging.getLogger(__name__)

# 全局唯一锁表单例：模块导入时初始化一次，整个进程所有工具共用
# 所有路径锁都登记在这一个对象中，保证不同工具实例看到的是同一把锁
LOCK_TABLE = LockTable()
# 全局唯一版本账本单例：所有文件的版本号、摘要都登记在这一个对象中
VERSIONS = VersionStore()


class TraceLog:
    """轻量事件流日志，用于演示和排障，记录的事件不会进入模型上下文

    设计目的：
        把并发层的加锁、等待、冲突等事件记录下来，方便人类观察调度过程；
        但这些事件不会被发送给大模型，避免污染模型上下文。
    """

    def __init__(self):
        # 保护内部事件列表的互斥锁，保证多线程并发追加/读取时列表不会损坏
        self._mu = threading.Lock()
        # 事件列表，每个事件是一个字典
        self._events: list[dict] = []

    def add(self, kind: str, **fields) -> None:
        """追加一条事件

        参数：
            kind: 事件类型字符串（如 acquire、release、conflict）
            **fields: 任意额外键值对字段，会被展开合并到事件字典中
        """
        with self._mu:
            # 事件包含：
            # t: perf_counter 单调时间戳
            # kind: 事件类型
            # **fields: 调用方传入的其他字段
            self._events.append({"t": time.perf_counter(), "kind": kind, **fields})

    def dump(self) -> list[dict]:
        """导出全部事件的快照副本，避免外部直接修改内部列表"""
        with self._mu:
            # list() 做一次浅拷贝，返回副本而不是内部列表引用
            return list(self._events)

    def clear(self) -> None:
        """清空所有已记录事件"""
        with self._mu:
            self._events.clear()


# 全局事件轨迹单例
TRACE = TraceLog()


def fault_delay(tag: str = "") -> None:
    """故障注入点：在工具"读完文件"与"写回文件"之间人为拉开时间窗口

    存在意义：
        TOCTOU（Time Of Check To Time Of Use，检查时与使用时不一致）这类竞态问题，
        在正常执行速度下窗口极短，是"偶尔坏一次"的幽灵 bug，难以稳定复现。
        通过人为注入延迟把时间窗口撑开，才能稳定复现并发冲突，验证锁和版本控制是否生效。
        生产环境不设置对应环境变量时，函数会立刻返回，没有任何性能开销。
    参数：
        tag: 可选标记字符串，用于日志中标识是哪个位置注入了延迟
    """
    # 从环境变量读取延迟配置，单位毫秒；未设置时得到空字符串
    ms = os.environ.get("CLAW_TOOL_DELAY_MS", "")
    # 环境变量为空，直接返回，不做任何延迟
    if not ms:
        return
    try:
        # 把环境变量字符串解析为整数毫秒数
        delay = int(ms)
    except ValueError:
        # 值不是合法整数时忽略，直接返回，不因为配置错误中断业务
        return
    # 只有正数延迟才生效
    if delay > 0:
        # 如果有标签，输出 debug 级日志记录注入位置
        if tag:
            log.debug("[fault] %s: 注入 %dms 延迟", tag, delay)
        # 毫秒转秒，阻塞睡眠，人为扩大竞态窗口
        time.sleep(delay / 1000.0)
