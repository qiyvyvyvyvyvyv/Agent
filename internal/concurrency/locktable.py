"""
    L1 路径级读写锁模块（KeyedRWLock）

    核心设计思想：
        锁的保护边界不是"一次 open() 系统调用"，而是"一次完整的工具调用 execute()"。
        因为 edit_file 这类工具的语义事务是 read（读文件） -> 决策（模型计算修改） -> write（写回）
        三步组成的，如果锁只包住其中一步，读和写之间仍可能被其他操作插队，等于完全没加锁。

    另外设计了一道全局闸门（gate）用于处理 bash 这类全局操作：
        普通文件读写操作 = 持有 gate 读锁 + 持有自己路径对应的读写锁
        bash 命令执行    = 持有 gate 写锁（独占整个工作区）
    这样 bash 与所有文件工具天然互斥（bash 执行时不会有文件操作在跑），
    而普通文件操作之间只要不操作同一路径就可以并行。
"""
# 延迟类型注解解析，兼容旧 Python 版本的新式类型语法
from __future__ import annotations

# os 模块：本模块中主要用于路径相关的基础支持
import os
# threading 模块：提供 Lock、Condition 等基础同步原语
import threading
# time 模块：提供高性能计时器，用于统计锁等待耗时
import time
# 从 contextlib 导入 contextmanager 装饰器：把生成器函数变成支持 with 语法的上下文管理器
from contextlib import contextmanager

# 从 L0 资源模块导入 Access 类型：一次工具调用的资源访问声明，包含路径集合、写集合、通配符标志
from internal.concurrency.resource import Access


class RWLock:
    """
    写者优先的读写锁实现

    读写锁基本语义：
        - 多个读者可以同时持有读锁（读操作不修改数据，并发读安全）
        - 写锁必须独占：写者持锁时，其他读者/写者都不能获取锁
        - 读锁和写锁互斥，写锁和写锁互斥

    为什么必须采用"写者优先"策略：
        朴素的读者优先实现下，只要读者源源不断到来，写者就会一直等不到读者全部释放的空档，
        导致写者饥饿（Writer Starvation）。在模型侧的表现就是"某个工具莫名卡死几十秒"。
        写者优先通过记录等待写者数量，让新读者在有写者排队时也一起等待，避免写者饿死。
    """

    # __slots__ 显式声明实例允许的属性列表：
    # 1. 阻止实例自动创建 __dict__ 字典，节省内存（可能创建大量锁对象时效果明显）
    # 2. 防止误拼写新增不存在的属性
    __slots__ = ("_cond", "_readers", "_writer", "_waiting_writers")

    def __init__(self):
        # 条件变量 Condition：内部封装了一把锁 + 等待/通知队列，
        # 所有对锁状态的修改、等待、唤醒都通过它完成，保证等待/唤醒的原子性
        self._cond = threading.Condition()
        # 当前正在持有读锁的读者数量，初始为 0
        self._readers = 0
        # 是否有写者正持有写锁，布尔标志，初始 False
        self._writer = False
        # 正在等待获取写锁的写者数量，用于实现写者优先
        self._waiting_writers = 0

    def acquire_read(self):
        """获取读锁；如果有写者持锁或有写者正在排队，则阻塞等待"""
        # 进入条件变量的底层锁，保证检查状态+修改计数的原子性
        with self._cond:
            # while 循环（不能用 if）：
            # 被唤醒后必须重新检查条件，因为可能被其他线程抢先获取锁，避免虚假唤醒问题
            # 等待条件：当前有写者持锁，或者有写者在排队（写者优先，新读者让行等待写者）
            while self._writer or self._waiting_writers:
                # 释放底层锁并阻塞等待，直到被 notify 唤醒后重新竞争锁
                self._cond.wait()
            # 条件满足，成功获取读锁，读者计数 +1
            self._readers += 1

    def release_read(self):
        """释放读锁；最后一个读者释放时唤醒所有等待的线程"""
        with self._cond:
            # 读者计数减 1
            self._readers -= 1
            # 如果当前没有任何读者了
            if self._readers == 0:
                # notify_all 唤醒所有等待的写者/读者，让它们重新竞争锁
                # （写者优先策略下等待的写者会优先拿到锁）
                self._cond.notify_all()

    def acquire_write(self):
        """
        获取写锁（独占）；写锁获取期间任何其他读/写都无法进入
        先拿到 **Condition 内部的锁**，登记一个排队写者，然后判断是否有写者或读者；**有就 `wait()` 释放锁并睡眠，
        等它们全部完成并通知我；我被唤醒后重新拿锁、再检查条件**，直到没有任何写者和读者，才把自己标记为独占写者
        """
        with self._cond:
            # 先把"等待写者数"加 1，声明自己要排队写锁，
            # 这样新到的读者看到 _waiting_writers>0 就会等待，不会插队
            self._waiting_writers += 1
            try:
                # 同样用 while 防止虚假唤醒
                # 等待条件：有写者正持锁，或者仍有读者未释放读锁
                while self._writer or self._readers:
                    self._cond.wait()
            finally:
                # 无论成功获取还是被异常中断，排队结束，等待写者计数减 1
                self._waiting_writers -= 1
            # 条件满足，标记写者持锁
            self._writer = True

    def release_write(self):
        """释放写锁，并唤醒所有等待的读者/写者"""
        with self._cond:
            # 清除写者持锁标志
            self._writer = False
            # 唤醒所有等待者，让它们重新竞争
            self._cond.notify_all()


class _Entry:
    """锁表内部条目：把路径对应的读写锁和引用计数打包在一起

    以下划线开头表示这是模块内部实现类，不对外暴露
    """
    # 同样用 __slots__ 节省内存，每个条目只有两个属性
    __slots__ = ("lock", "refs")

    def __init__(self):
        # 该路径对应的读写锁实例
        self.lock = RWLock()
        # 引用计数：当前有多少个调用方正在持有/使用这把锁
        self.refs = 0


class LockTable:
    """路径字符串 -> 读写锁 的注册表（锁管理器）

    为什么需要引用计数回收机制：
        模型在一次会话中会尝试访问大量不同路径，如果锁只增不删，
        锁表会无限膨胀造成内存泄漏。
        但"引用归零即删除条目"和"取出锁+计数增加"这两个操作必须在同一把元锁（meta）
        保护下完成，否则会出现竞态：
        A 线程刚把引用归零删除条目，B 线程立刻创建一个新的空锁条目，
        同一路径同时存在两把不同的锁，不同线程拿到不同锁，互斥完全失效。
    """

    def __init__(self):
        # 元锁（meta lock）：保护 _entries 字典本身的所有增删改查，
        # 保证引用计数、条目创建、条目删除的原子性
        self._meta = threading.Lock()
        # 核心字典：键是规范化后的路径字符串，值是 _Entry 条目
        self._entries: dict[str, _Entry] = {}
        # 全局闸门读写锁：用于 bash 类通配操作和普通文件操作的互斥
        self._gate = RWLock()
        # 统计字段：真正发生锁排队等待的次数（教学演示/可观测性用）
        self.waits = 0
        # 统计字段：历史上最长的一次排队等待耗时，单位秒
        self.max_wait = 0.0

    # ---------- 引用计数内部方法 ----------
    def _handle(self, key: str) -> RWLock:
        """获取（或创建）指定路径对应的读写锁，并将引用计数 +1

        参数：
            key: 规范化路径字符串
        返回值：
            该路径对应的 RWLock 实例
        """
        # 元锁保护字典操作
        with self._meta:
            # 尝试取出已有条目
            entry = self._entries.get(key)
            # 条目不存在则新建并放入字典
            if entry is None:
                entry = self._entries[key] = _Entry()
            # 引用计数 +1，声明当前调用方正在使用这把锁
            entry.refs += 1
            # 返回锁对象
            return entry.lock

    def _drop(self, key: str) -> None:
        """释放路径锁的引用，引用计数减 1；归零时从字典中删除条目

        参数：
            key: 路径字符串
        """
        with self._meta:
            # 取出条目，不存在则直接返回（容错）
            entry = self._entries.get(key)
            if entry is None:
                return
            # 引用计数减 1
            entry.refs -= 1
            # 没有任何调用方使用时，从字典删除条目，回收内存
            if entry.refs == 0:
                del self._entries[key]

    # ---------- 对外统一加锁入口 ----------
    @contextmanager
    def hold(self, access: Access):
        """上下文管理器：根据一次资源访问声明，自动获取所有需要的锁并在退出时释放

        使用方式：
            with lock_table.hold(access_declaration):
                # 执行实际工具逻辑，期间所有需要的锁都已持有
                ...

        参数：
            access: L0 层构造的资源访问声明对象
        """
        # 如果声明是通配符（典型场景：bash 命令，可能操作工作区任意文件）
        if access.wildcard:
            # bash 需要独占整个工作区：获取 gate 写锁，
            # 等待所有正在执行的普通文件操作（gate 读者）全部结束
            self._timed(self._gate.acquire_write)
            try:
                # yield 把控制权交还给 with 块内的业务代码
                yield
            finally:
                # 无论业务成功还是抛异常，都必须释放 gate 写锁
                self._gate.release_write()
            # 通配符路径不需要处理单路径锁，直接返回
            return

        # 普通文件操作：记录所有已获取的锁，用于 finally 中按序释放
        # 每个元素是三元组：(路径, 锁对象, 是否是写锁)
        acquired: list[tuple[str, RWLock, bool]] = []
        # 先获取全局闸门的读锁：
        # 多个普通操作可以同时持有读锁并行，但会和 bash 的 gate 写锁互斥
        self._timed(self._gate.acquire_read)
        try:
            # 多把锁必须按全局统一顺序（这里按路径字符串排序）获取：
            # 否则可能出现 A 持有路径 x 等路径 y、B 持有路径 y 等路径 x 的循环等待，即死锁
            # 全局排序后所有线程都按相同顺序拿锁，不可能形成环
            for key in sorted(access.keys()):
                # 获取/创建该路径的锁并增加引用
                lock = self._handle(key)
                # 判断该路径在本次声明中是否属于写操作
                is_write = key in access.write
                # 写路径获取写锁，读路径获取读锁；_timed 会包装并统计等待耗时
                self._timed(lock.acquire_write if is_write else lock.acquire_read)
                # 记录已获取的锁，确保释放时不遗漏
                acquired.append((key, lock, is_write))
            # 所有锁都获取成功，执行业务代码
            yield
        finally:
            # 释放时按获取顺序的逆序释放（栈式 LIFO），是多锁编程的标准安全实践
            for key, lock, is_write in reversed(acquired):
                # 根据类型调用对应的释放方法
                if is_write:
                    lock.release_write()
                else:
                    lock.release_read()
                # 释放该路径锁的引用计数
                self._drop(key)
            # 最后释放全局闸门读锁
            self._gate.release_read()

    def _timed(self, acquire) -> None:
        """包装一次锁获取操作，统计实际发生等待的次数和耗时

        参数：
            acquire: 无参的锁获取方法（bound method），如 lock.acquire_read
        """
        # perf_counter 是单调递增的高精度计时器，适合测量短时间间隔，不受系统时间调整影响
        started = time.perf_counter()
        # 实际执行阻塞获取
        acquire()
        # 计算从开始到获取成功的总耗时
        cost = time.perf_counter() - started
        # 只有耗时超过 1ms 才认为发生了真正的排队，无竞争的快速拿锁不计入统计
        if cost > 0.001:
            with self._meta:
                # 排队次数 +1
                self.waits += 1
                # 更新最大等待耗时
                if cost > self.max_wait:
                    self.max_wait = cost

    def stats(self) -> str:
        """返回格式化的锁等待统计字符串，用于教学演示/状态汇报"""
        with self._meta:
            # 把秒换算成毫秒，保留 1 位小数
            return f"排队 {self.waits} 次，最长等待 {self.max_wait * 1000:.1f}ms"

    def reset_stats(self) -> None:
        """重置所有等待统计计数器"""
        with self._meta:
            # 排队次数清零
            self.waits = 0
            # 最大等待耗时清零
            self.max_wait = 0.0
