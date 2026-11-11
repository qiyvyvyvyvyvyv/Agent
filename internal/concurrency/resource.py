"""
    L0 资源声明层（整个并发安全体系的最底层）

    要解决的核心问题：
        模型传入的路径只是"字符串"，但锁表和版本表需要的是文件的唯一"身份标识"。
        例如 `cmd/claw/main.py`、`./cmd/claw/main.py`、`cmd\\claw\\main.py`、`CMD/CLAW/MAIN.PY`
        这些写法在 Windows 上指向的是同一个文件，但字符串完全不同。
        如果不做归一化，不同写法会被当成不同文件加不同的锁，锁和版本控制会全部形同虚设。

    本层职责非常单一，只做两件事：
        1. resolve()  把 (工作目录, 模型给出的相对路径) 归一化成 (身份 key, 真实可 I/O 路径)
        2. conflict() 判断两次调用声明的资源集合是否存在交集，并给出人类可读的冲突理由
"""
# 延迟类型注解解析，兼容旧版本 Python
from __future__ import annotations

# os 模块：提供路径拼接、realpath、normcase、basename 等跨平台路径处理能力
import os
# 从 dataclasses 导入 dataclass 装饰器：自动生成 __init__、__repr__、__eq__、__hash__ 等样板方法
from dataclasses import dataclass


class PathEscape(RuntimeError):
    """路径越界异常：模型给出的路径经过解析后跑到了工作区目录之外

    双重作用：
        1. 防止通过路径变体绕过并发锁的保护范围
        2. 防止越权访问工作区外的系统敏感文件（如 ../../etc/passwd）
    """
    # 继承 RuntimeError 即可，不需要额外方法，靠类型名区分异常语义


@dataclass(frozen=True)
class Target:
    """单条路径解析的结果（不可变值对象）

    frozen=True 表示实例创建后属性不可修改，可哈希、可作为字典键/集合元素，
    保证路径身份不会被意外篡改。

    字段说明：
        key  : 归一化后的文件**身份标识**，只用于加锁、版本比对，不要用它做实际 I/O
        path : 真实可 I/O 的绝对路径，已经解析过符号链接，实际 open/read/write 都用这个
    """
    # 归一化身份键（经过 normcase 处理）
    key: str
    # 真实物理绝对路径
    path: str


def resolve(work_dir: str, rel_path: str) -> Target:
    """把模型给出的相对路径安全解析成 (身份键, 真实路径)

    归一化流程的每一步都对应一个实际踩过的坑：
        1. 斜杠统一：模型经常混用 / 和 \\，先统一成当前平台分隔符
        2. realpath：消掉路径中的 ".."、"." 相对片段，同时解析所有符号链接
        3. 前缀校验：确保最终路径没有通过 ../ 逃出工作区根目录
        4. normcase：Windows 下统一折叠大小写、斜杠方向，让同一文件只有一个身份

    参数：
        work_dir: 本次会话的工作区根目录绝对路径
        rel_path: 模型传入的相对路径字符串
    返回值：
        Target 封装的解析结果
    异常：
        路径为空或越界时抛出 PathEscape
    """
    # 先把工作目录本身解析成真实路径，消除工作目录自身的符号链接、相对片段
    base = os.path.realpath(work_dir)
    # 处理空值并去掉路径首尾空白字符；rel_path 为 None 时用空字符串兜底
    raw = (rel_path or "").strip()
    # 模型经常在 Windows 上把路径写成正斜杠，这里先把两种斜杠都统一替换成当前平台的分隔符 os.sep
    raw = raw.replace("\\", os.sep).replace("/", os.sep)
    # 空白/空路径直接拒绝
    if not raw:
        raise PathEscape("空路径")

    # 先拼接基础目录和相对路径，再调用 realpath 彻底解析所有 ../ 和符号链接，得到最终绝对路径
    full = os.path.realpath(os.path.join(base, raw))
    # 安全边界校验：
    # 允许路径恰好等于工作区根目录本身（比如 bash 以根目录为 cwd），
    # 其他子路径必须以 "根目录 + 分隔符" 为前缀，防止通过前缀字符串伪造（如 /workspace_evil 伪装成 /workspace 前缀）
    if full != base and not full.startswith(base + os.sep):
        # 路径越界，抛出异常并附带原始路径方便排查
        raise PathEscape(f"路径越界：{rel_path!r} 解析后落在工作区之外")
    # 封装结果：key 经过 normcase 归一化用于身份识别，path 保留真实路径用于 I/O
    return Target(key=os.path.normcase(full), path=full)


@dataclass(frozen=True)
class Access:
    """一次完整工具调用所声明的全部资源集合（不可变对象）

    工具在执行前必须先构造 Access 对象，显式声明自己会读哪些、写哪些、改哪些目录，
    锁表和调度器根据这个声明做冲突判断，不允许"先偷偷操作再补声明"。

    字段语义：
        read      : 本次调用只会读取、不会修改的文件身份集合
        write     : 本次调用会修改/覆盖的文件身份集合
                    注意 edit_file 这类工具是"先读再写"，read 和 write 两个集合都必须包含对应路径
        write_dirs: 会增删目录项（创建/删除/重命名文件或子目录）的目录身份集合
                    目录操作冲突的对象是"目录"本身，而不是单个文件
        wildcard  : 布尔标志，声明"我可能触碰工作区里任意文件"，典型如 bash 命令
                    通配符操作和所有其他操作都冲突
    """
    # 读集合，默认空不可变集合；frozenset 是可哈希的不可变集合，符合 frozen dataclass 的要求
    read: frozenset[str] = frozenset()
    # 写集合，默认空
    write: frozenset[str] = frozenset()
    # 目录写集合，默认空
    write_dirs: frozenset[str] = frozenset()
    # 通配符标志，默认 False
    wildcard: bool = False

    def keys(self) -> frozenset[str]:
        """返回本次调用涉及的所有文件级路径（读集合与写集合的并集），不包含目录和通配符"""
        # frozenset 的 | 运算符执行集合并集操作
        return self.read | self.write

    def describe(self) -> str:
        """生成人类可读的资源声明描述字符串，用于日志、调试、冲突提示"""
        # 通配符操作直接返回固定描述
        if self.wildcard:
            return "wildcard(整个工作区)"
        # 收集各部分描述片段
        parts = []
        # 存在读路径时，拼接 "读 文件名1,文件名2"；只取 basename 让输出简洁
        if self.read:
            parts.append("读 " + ",".join(sorted(os.path.basename(k) for k in self.read)))
        # 存在写路径时拼接写描述
        if self.write:
            parts.append("写 " + ",".join(sorted(os.path.basename(k) for k in self.write)))
        # 存在目录操作时拼接目录描述
        if self.write_dirs:
            parts.append("目录 " + ",".join(sorted(os.path.basename(k) for k in self.write_dirs)))
        # 用分号连接各片段；如果所有集合都为空，返回"无副作用"
        return "; ".join(parts) or "无副作用"


def _under(key: str, dir_key: str) -> bool:
    """判断文件路径 key 是否恰好等于目录 dir_key，或者位于该目录的子层级

    以下划线开头为内部工具函数，不对外暴露。
    同样通过加分隔符前缀判断，避免 /a/bc 被误判为 /a/b 目录下的路径。

    参数：
        key: 待判断的文件/子目录身份
        dir_key: 父目录身份
    """
    # 路径相等，或者以"父目录 + 路径分隔符"开头，说明在目录内
    return key == dir_key or key.startswith(dir_key + os.sep)


def _short(key: str) -> str:
    """取路径的文件名（basename）用于输出简洁提示，内部工具函数"""
    # 例如 /a/b/c.txt 返回 c.txt
    return os.path.basename(key)


def conflict_reason(a: Access, b: Access) -> str | None:
    """判断两个资源声明是否冲突，返回冲突理由字符串；返回 None 表示可以安全并行

    冲突判定遵循经典的读写互斥规则，按冲突严重程度依次检查：

    参数：
        a: 第一个调用的资源声明
        b: 第二个调用的资源声明
    返回值：
        字符串冲突说明，或 None（无冲突）
    """
    # 规则 1：任意一方是通配符（bash），两者必然冲突
    # 因为 bash 可能修改工作区任意文件，无法静态确定其影响范围
    if a.wildcard or b.wildcard:
        return "其中一方是 wildcard（bash 可能改动工作区任意文件）"

    # 规则 2：写-写冲突（双向写）：两个调用同时修改同一个文件
    # 集合 & 运算符取交集
    both_write = a.write & b.write
    if both_write:
        # 取交集中排序后的第一个文件名作为代表
        return f"双向写冲突：{_short(sorted(both_write)[0])} 被同时修改"

    # 规则 3：a 写、b 读的写-读冲突：b 可能读到 a 修改到一半的不一致内容
    a_write_b_read = a.write & b.read
    if a_write_b_read:
        return f"写-读冲突：{_short(sorted(a_write_b_read)[0])} 一边写一边读"

    # 规则 4：b 写、a 读的读-写冲突（反向的读写冲突，和上一条方向相反）
    b_write_a_read = b.write & a.read
    if b_write_a_read:
        return f"读-写冲突：{_short(sorted(b_write_a_read)[0])} 一边读一边写"

    # 规则 5：目录级冲突：
    # 当一方对某个目录执行创建/删除/重命名（修改目录项）时，
    # 另一方对该目录下任何文件的读写、或子目录操作都会冲突
    # （文件可能被删除/改名，路径直接失效）

    # 遍历 a 声明要修改的所有目录
    for d in a.write_dirs:
        # b 涉及的所有文件 + b 自己要修改的目录都要检查
        for k in b.keys() | b.write_dirs:
            # 如果 k 位于目录 d 内
            if _under(k, d):
                return f"目录冲突：{_short(d)} 的目录项被改，而另一方要碰它下面的 {_short(k)}"
    # 反向检查：b 修改目录、a 操作目录内路径
    for d in b.write_dirs:
        for k in a.keys() | a.write_dirs:
            if _under(k, d):
                return f"目录冲突：{_short(d)} 的目录项被改，而另一方要碰它下面的 {_short(k)}"
    # 所有规则检查通过，没有任何冲突，可以安全并行
    return None


def conflict(a: Access, b: Access) -> bool:
    """布尔版冲突判断：返回 True 表示冲突，False 表示可安全并行

    是 conflict_reason 的便捷包装，调用方只需要布尔结果时使用。
    """
    # 冲突理由不为 None 即存在冲突
    return conflict_reason(a, b) is not None
