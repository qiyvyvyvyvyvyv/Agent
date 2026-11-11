"""
    L3 版本账本 + CAS（Compare-And-Swap，比较并交换，乐观并发控制）

    为什么有了 L1 互斥锁还不够：
        模型典型的工作流是"读一次文件 -> 思考两轮（可能耗时几十秒） -> 再写回"，
        这个窗口里不能一直持有互斥锁，否则临界区会被 LLM 的推理时间撑得过长，
        锁的并发性会完全丧失。跨调用、跨 Turn 的正确性只能靠乐观并发：
        写之前做一次校验——"我现在要改的内容，是不是我当初读到的那一版"。

    设计细节：
        版本账本维护在进程内存中，不会进入模型上下文：
        - 不消耗对话 token
        - 模型不需要感知版本号 rev 的存在
        只有真正发生版本冲突时，才把版本号写进错误消息，提示模型重新读取文件后再修改。
"""
# 延迟类型注解解析
from __future__ import annotations

# hashlib：提供 SHA-256 等安全哈希算法，用于计算文件内容摘要
import hashlib
# threading：提供互斥锁保护版本账本内部字典
import threading


def digest_of(data: bytes) -> str:
    """计算字节数据的 SHA-256 摘要，返回十六进制字符串

    摘要的作用：
        用固定长度的哈希值代表文件内容，只要内容发生一个字节变化，摘要就完全不同；
        比较摘要比逐字节比较整个文件高效，且天然用于检测内容是否被修改。

    参数：
        data: 文件的原始字节内容
    返回值：
        64 字符长度的十六进制 SHA-256 摘要字符串
    """
    # hashlib.sha256 创建哈希对象，update 字节后 hexdigest 返回十六进制结果
    return hashlib.sha256(data).hexdigest()


class VersionConflict(RuntimeError):
    """版本冲突异常：写操作的前提不成立，磁盘上的内容已经不是模型当初读到的那一版

    继承 RuntimeError，携带冲突路径和读到的版本号，错误消息直接指导模型重读。
    """

    def __init__(self, key: str, read_rev: int | None, note: str = ""):
        # 发生冲突的文件身份键
        self.key = key
        # 模型当初读取时的版本号
        self.read_rev = read_rev
        # 调用父类构造异常消息
        super().__init__(
            # 如果没有自定义 note 则使用默认提示
            f"版本冲突：{note or f'文件在你读取之后被改过（读到 rev={read_rev}）'}。"
            # 明确告知模型修改被拒绝，需要重新读取
            f"这次修改已被拒绝，请重新 read_file 后再改。"
        )


class VersionStore:
    """版本账本：为每个文件身份维护当前版本、内容摘要，以及模型最近读到的版本回执

    账本中每条记录包含：
        - 当前版本号 rev
        - 当前磁盘内容摘要 digest
        - 模型最近一次"看到过"的版本回执 receipt（rev, digest）

    说明：工具的实际读写流程由调用方在 L1 锁保护下完成，
    本类只需要用自己的锁保护内部字典的并发访问即可。
    """

    def __init__(self):
        # 内部互斥锁，保护下面三个字典的所有读写
        self._mu = threading.Lock()
        # 文件身份 -> 当前版本号（revision），初始从 1 开始递增
        self._rev: dict[str, int] = {}
        # 文件身份 -> 当前磁盘内容的 SHA-256 摘要
        self._digest: dict[str, str] = {}
        # 文件身份 -> 模型最近一次读到的 (版本号, 摘要) 回执，即模型"看到过"的版本
        self._receipt: dict[str, tuple[int, str]] = {}

    # ---------- 内部工具方法 ----------
    def _touch(self, key: str, digest: str) -> int:
        """根据新摘要更新版本；只有内容真的发生变化时才递增 rev

        设计目的：避免同一内容反复读写把版本号无意义刷高，
        版本号只在内容真正变化时才向前推进。

        参数：
            key: 文件身份
            digest: 当前观测到的内容摘要
        返回值：
            该文件当前的版本号
        """
        # 只有新摘要和已记录摘要不同，才说明内容变化
        if self._digest.get(key) != digest:
            # 版本号在当前基础上 +1；不存在则从 0+1=1 开始
            self._rev[key] = self._rev.get(key, 0) + 1
            # 更新当前摘要
            self._digest[key] = digest
        # 返回当前版本号；不存在时返回 0
        return self._rev.get(key, 0)

    # ---------- 读侧接口 ----------
    def observe(self, key: str, digest: str) -> int:
        """read_file 执行后调用：记录模型当前看到的是哪一版，生成读回执

        参数：
            key: 文件身份
            digest: 本次读到的文件内容摘要
        返回值：
            读到的版本号
        """
        with self._mu:
            # 先根据读到的内容更新版本（处理文件被外部修改的情况）
            rev = self._touch(key, digest)
            # 记录模型本次读到的版本和摘要，作为后续写时 CAS 比较的基准
            self._receipt[key] = (rev, digest)
            return rev

    # ---------- 写侧接口 ----------
    def check(self, key: str, current_digest: str) -> int:
        """写入之前的 CAS 校验（调用方必须已持有路径锁，current_digest 是刚从磁盘读出的摘要）

        校验规则：
            1. 模型从来没读过这个文件（如新建文件、纯 write_file 场景）-> 直接放行
            2. 模型读过，且磁盘当前摘要和读到的摘要一致 -> 放行
            3. 模型读过，但磁盘摘要已经变化 -> 抛出 VersionConflict 拒绝写入

        参数：
            key: 文件身份
            current_digest: 当前磁盘上实际内容的摘要
        返回值：
            校验通过时返回基准版本号
        """
        with self._mu:
            # 取出模型的读回执
            receipt = self._receipt.get(key)
            # 没有回执说明模型没读过，不做冲突检查，直接返回当前版本
            if receipt is None:
                return self._rev.get(key, 0)
            # 解包模型当初读到的版本和摘要
            read_rev, read_digest = receipt
            # 读到的摘要和当前磁盘摘要不一致，说明读取之后文件被其他人修改过
            if read_digest != current_digest:
                # 先更新当前磁盘版本
                cur = self._touch(key, current_digest)
                # 抛出冲突异常，携带新旧版本号
                raise VersionConflict(
                    key, read_rev,
                    note=f"文件在你读取之后被改过（你读到的是 rev={read_rev}，磁盘上现在是 rev={cur}）",
                )
            # 摘要一致，校验通过，返回读到的版本号
            return read_rev

    def commit(self, key: str, new_digest: str) -> int:
        """写入成功之后调用：推进版本号，并把模型的知识回执更新到新版本

        为什么提交时要同步刷新 receipt：
            模型是基于自己已知的 old_text/new_text 做的确定性替换，
            它对刚写入的新内容完全已知，不需要强制再 read 一遍，
            直接把回执更新到新版本即可，减少一次不必要的读操作。

        参数：
            key: 文件身份
            new_digest: 写入后的新内容摘要
        返回值：
            新的版本号
        """
        with self._mu:
            # 内容变化则递增版本号
            rev = self._touch(key, new_digest)
            # 把模型的读回执更新为新版本，模型当前认知与磁盘保持一致
            self._receipt[key] = (rev, new_digest)
            return rev

    # ---------- 观测/调试接口 ----------
    def snapshot(self) -> dict[str, tuple[int, str]]:
        """返回账本当前状态的快照字典，用于调试/状态展示

        返回值：
            字典：文件身份 -> (当前版本号, 当前摘要)
        """
        with self._mu:
            # 遍历所有已知 key，组装快照；缺失值用 0/空字符串兜底
            return {k: (self._rev.get(k, 0), self._digest.get(k, "")) for k in self._rev}
