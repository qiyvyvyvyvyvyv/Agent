"""
    并发安全层（Harness 侧，不归大模型管）

    模块整体说明：
        本包是 py-tiny-claw 框架的并发控制核心，所有并发安全逻辑都在框架层（Harness）实现，
        不依赖大模型自身的自觉，避免多个工具调用/协程同时读写文件时产生竞态条件（Race Condition）。

    分层职责（从底层到上层共 5 层，下层为上层提供基础能力）：
        resource.py   L0  资源声明层：把"这次调用会碰哪些文件"变成可比较的集合，先声明再操作
        locktable.py  L1  路径级读写锁层：把临界区从"一次 I/O"扩到"一次完整工具调用"，防止操作中途被插队
        atomic.py     L2  原子写层：让任何没拿锁的读者也看不到写了一半的半截文件（崩溃也不会损坏原文件）
        version.py    L3  版本账本 + CAS 层：处理锁覆盖不到的跨调用/跨 Turn 窗口的乐观并发冲突
        scheduler.py  L4  冲突图调度层：把模型声明的执行顺序变成严格的 happens-before（先行发生）关系
        state.py          全局状态层：存放整个进程内共享的锁表、版本存储、调用轨迹等单例对象
"""

# 从 L0 资源声明模块导入：
# - Access：访问类型枚举（读/写），标记一次资源访问是读操作还是写操作
# - PathEscape：路径逃逸异常，当工具试图访问声明范围外的路径时抛出
# - Target：资源目标对象，封装一条"路径 + 访问方式"的声明
# - conflict：冲突判断函数，判断两组资源声明是否存在冲突
# - conflict_reason：冲突原因解释函数，返回具体是哪条路径、哪种访问方式冲突
# - resolve：路径解析函数，把相对路径规范化为绝对路径并做安全校验
from internal.concurrency.resource import Access, PathEscape, Target, conflict, conflict_reason, resolve

# 从 L1 锁表模块导入 LockTable：路径级读写锁管理器，
# 内部维护"路径 -> 读锁/写锁"的映射，提供 acquire/release 接口
from internal.concurrency.locktable import LockTable

# 从 L3 版本控制模块导入：
# - VersionConflict：版本冲突异常，CAS 比较发现版本不匹配时抛出
# - VersionStore：版本账本存储，记录每个文件的最新版本号/摘要
# - digest_of：文件摘要计算函数，根据文件内容生成哈希摘要用于版本比对
from internal.concurrency.version import VersionConflict, VersionStore, digest_of

# 从全局状态模块导入进程级单例：
# - LOCK_TABLE：全局唯一的锁表实例，所有协程共用同一把路径锁
# - TRACE：全局调用轨迹记录器，记录操作的先后顺序用于调度和调试
# - VERSIONS：全局唯一的版本账本实例，所有文件版本都登记在这里
# - fault_delay：故障延迟工具函数，模拟/处理并发冲突时的退避等待
from internal.concurrency.state import LOCK_TABLE, TRACE, VERSIONS, fault_delay

# __all__ 是 Python 包的公开接口白名单：
# 当外部代码使用 `from internal.concurrency import *` 时，
# 只有列在这个列表里的名字才会被导入，避免内部实现细节泄露。
__all__ = [
    # ===== L0 资源声明层对外暴露的类型与函数 =====
    "Access",           # 访问类型（读/写）枚举
    "PathEscape",       # 路径越界异常
    "Target",           # 资源访问目标声明
    "conflict",         # 冲突检测函数
    "conflict_reason",  # 冲突原因说明函数
    "resolve",          # 路径安全解析函数
    # ===== L1 锁表层对外暴露的类型 =====
    "LockTable",        # 路径读写锁管理器
    # ===== L3 版本控制层对外暴露的类型与函数 =====
    "VersionStore",     # 版本账本存储
    "VersionConflict",  # 版本冲突异常
    "digest_of",        # 内容摘要计算函数
    # ===== 全局单例与工具函数 =====
    "LOCK_TABLE",       # 全局锁表单例
    "VERSIONS",         # 全局版本账本单例
    "TRACE",            # 全局调用轨迹单例
    "fault_delay",      # 冲突退避延迟函数
]
