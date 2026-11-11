"""
    L2 原子写模块

    模块定位：
        这一层不解决"多个并发写互相覆盖"的问题（互斥覆盖由 L1 锁表、L3 版本控制负责），
        它只保证一件事：
        **任何时刻，磁盘上的文件要么是完整的旧内容，要么是完整的新内容**，
        绝对不存在"写了一半、内容截断"的中间态。

    为什么有了 L1 读写锁还需要原子写：
        L1 锁只能约束"走框架 Registry 注册流程的调用"，而外部编辑器、
        另一个独立进程、甚至以后忘了加锁的新代码，都不会主动来拿你的锁。
        原子写是文件系统层面的最后一道防线，即使无锁读者也永远读到完整文件。
"""

# from __future__ import annotations：让 Python 3.7+ 支持延迟注解解析，
# 这样写 `str | None` 这类新语法在旧版本 Python 也不会在定义时报错，
# 类型注解只在类型检查时求值、运行时不提前解析
from __future__ import annotations

# 导入 os 模块：提供文件路径处理、文件描述符操作、系统调用（open/replace/fsync/chmod 等）
import os
# 导入 threading 模块：用于获取当前线程标识，保证多线程下临时文件名不冲突
import threading
# 导入 time 模块：用于生成纳秒级时间戳、重试时的指数退避睡眠
import time


def read_exact(path: str) -> tuple[bytes, str]:
    """按原始字节精确读取文件，返回 (原始字节数据, 解码后的文本字符串)

    函数职责：
        用二进制模式读取、再手动解码，是为了避开 Python 文本模式的"通用换行符"自动翻译：
        当使用 newline=None 文本模式读取时，Python 会把 Windows 的 \\r\\n 悄悄转换成 \\n，
        写回时在 Windows 上再转换回 \\r\\n，在 Linux 上则不转换——
        两条路径都会在不知不觉中修改文件的行尾风格，导致整文件 diff 噪音。
        二进制读取可以完整保留文件的原始字节，行尾风格完全由我们自己控制。

    参数：
        path: 要读取的文件的路径字符串
    返回值：
        二元组：第一个元素是文件原始字节，第二个元素是 UTF-8 解码后的文本
    """
    # 以二进制只读模式（"rb"）打开文件，with 语句保证文件描述符自动关闭
    with open(path, "rb") as f:
        # 一次性读取文件全部字节，不做任何编码转换、换行翻译
        data = f.read()
    # 返回原始字节，同时调用 decode_text 手动解码为文本
    return data, decode_text(data)


def decode_text(data: bytes) -> str:
    """把原始字节按照 UTF-8 严格解码为字符串，非 UTF-8 文件直接拒绝处理

    参数：
        data: 从文件读出的原始字节序列
    返回值：
        解码后的 Unicode 字符串
    异常：
        如果文件不是合法 UTF-8 编码，抛出 RuntimeError，避免强行编辑导致编码损坏
    """
    try:
        # 严格按 UTF-8 解码字节，遇到非法字节序列会抛出 UnicodeDecodeError
        return data.decode("utf-8")
    # 捕获解码失败异常
    except UnicodeDecodeError as exc:
        # 抛出运行时错误，明确告知用户拒绝编辑的原因；
        # `from exc` 保留原始异常栈，方便定位是哪个字节、哪个位置解码失败
        raise RuntimeError(f"文件不是 UTF-8 编码，拒绝编辑以免进一步损坏: {exc}") from exc


def detect_newline(data: bytes) -> str:
    """检测文件原本使用的换行符风格

    参数：
        data: 文件的原始字节数据
    返回值：
        如果文件中存在 CRLF（\\r\\n）则返回 "\\r\\n"（Windows 风格），
        否则返回 "\\n"（Unix/LF 风格）
    """
    # 通过字节级判断 b"\r\n" 是否存在，确定换行风格
    return "\r\n" if b"\r\n" in data else "\n"


def restore_newline(text: str, style: str) -> str:
    """把内部统一成 \\n 的文本，还原成文件原本的换行符风格

    函数职责：
        框架内部做文本匹配/替换时，通常会把所有换行统一归一化为 \\n 方便处理；
        如果写回时不还原原风格，一次"只改一行"的编辑会把整个 CRLF 文件全部转成 LF，
        导致版本控制里出现整文件 diff，严重干扰代码审查。

    参数：
        text: 内部处理后的、统一使用 \\n 的文本
        style: 原文件的换行风格，"\\r\\n" 或 "\\n"
    返回值：
        还原换行风格后的文本
    """
    # 原文件是 Windows CRLF 风格
    if style == "\r\n":
        # 第一步先把可能残留的 \\r\\n 全部转成 \\n（先归一化，避免重复转换）
        # 第二步再把所有 \\n 统一替换成 \\r\\n，保证行尾完全一致
        return text.replace("\r\n", "\n").replace("\n", "\r\n")
    # 原文件是 Unix LF 风格：只需要把所有残留的 \\r\\n 转成 \\n 即可
    return text.replace("\r\n", "\n")


def atomic_write_text(path: str, text: str, mode_from: str | None = None) -> None:
    """原子写入文本：同目录临时文件 + 强制刷盘 + 原子替换，保证对外只见完整版本

    实现原理（经典 write-temp-rename 原子写模式）：
        1. 先在目标文件同目录写一个临时文件，把新内容完整写入并刷入磁盘
        2. 调用 os.replace 原子地把临时文件重命名为目标文件名
        3. rename 操作在同文件系统下是原子的，读者要么看到旧文件、要么看到新文件

    参数：
        path: 目标文件路径
        text: 要写入的完整文本内容
        mode_from: 可选，参考权限的文件路径；如果传入则把临时文件权限设置成和该文件一致
    """
    # 解析真实路径：如果 path 是符号链接，要写入链接指向的真实目标，
    # 而不是把符号链接本身替换成普通文件，避免破坏链接结构
    real = os.path.realpath(path)
    # 取目标文件所在的目录路径；如果文件在当前目录且 dirname 返回空字符串，则用 "." 表示当前目录
    parent = os.path.dirname(real) or "."
    # 递归创建父目录，exist_ok=True 表示目录已存在时不报错
    os.makedirs(parent, exist_ok=True)

    # 为什么不用标准库 tempfile.mkstemp：
    # mkstemp 固定以 0600 权限创建文件（仅属主可读写），在 Windows 上会附带
    # "仅属主"的安全描述符；os.replace 之后目标文件会继承这个受限权限，
    # 导致同机其他进程（编辑器、git 等）无法读取。
    # 这里手动创建临时文件，让新文件继承目录的默认 ACL，和普通编辑器保存行为完全一致。

    # 拼接临时文件路径，文件名包含：
    # - 进程 PID（os.getpid）：区分不同进程
    # - 线程标识（threading.get_ident）：区分同进程不同线程
    # - 纳秒时间戳（time.time_ns）：保证同一线程连续创建也不会重名
    # 前缀 .claw-tmp 让它在类 Unix 系统下是隐藏文件
    tmp = os.path.join(parent, f".claw-tmp-{os.getpid()}-{threading.get_ident()}-{time.time_ns()}.tmp")
    # 打开/创建临时文件，标志位含义：
    # - O_CREAT：文件不存在则创建
    # - O_EXCL：和 O_CREAT 一起使用，文件已存在则创建失败，防止意外覆盖已有文件
    # - O_WRONLY：只写模式
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        # 把底层文件描述符包装成文本文件对象：
        # - encoding="utf-8"：明确使用 UTF-8 编码写入
        # - newline=""：关闭 Python 自动换行转换，换行符完全由我们传入的 text 控制
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            # 把完整文本写入文件对象的用户态缓冲区
            f.write(text)
            # flush：把 Python 缓冲区数据推送到操作系统内核缓冲区，但还没保证落到物理磁盘
            f.flush()
            # fsync：强制要求操作系统把内核缓冲区 associated with 该文件的脏数据真正刷到物理磁盘，
            # 即使之后立刻断电，临时文件内容也不会丢失/截断
            os.fsync(f.fileno())

        # 如果指定了权限参考路径，且参考文件存在
        if mode_from and os.path.exists(mode_from):
            try:
                # 读取参考文件的权限位（st_mode），把临时文件 chmod 成相同权限
                os.chmod(tmp, os.stat(mode_from).st_mode)
            except OSError:
                # 权限修改失败（比如 Windows 上不支持 POSIX 权限、或文件被占用）时忽略，
                # 不阻断主写入流程，权限是兼容性增强而非原子性必要条件
                pass

        # 带重试地执行原子替换：把临时文件原子重命名为目标路径
        _replace_with_retry(tmp, real)
        # 替换完成后 fsync 目录，保证目录项（rename 结果）也真正落盘
        _fsync_dir(parent)
    except BaseException:
        # 捕获所有异常（包括 KeyboardInterrupt、SystemExit 等 BaseException 子类）：
        # 无论写入成功还是失败，临时文件都绝不能留在工作区里
        # 否则模型执行 ls 时会把临时文件当成业务文件读进去，污染上下文
        try:
            # 尝试删除残留临时文件
            os.remove(tmp)
        except OSError:
            # 删除失败（文件已经被替换、或权限不足）则忽略，不覆盖原始异常
            pass
        # 重新抛出原始异常，让调用方感知写入失败
        raise


def _replace_with_retry(tmp: str, real: str, attempts: int = 6) -> None:
    """带指数退避重试的原子替换操作，专门处理 Windows 文件占用问题

    背景：
        Windows 上目标文件可能被杀毒软件扫描、编辑器、索引服务短暂占用，
        此时 os.replace 会抛出 PermissionError，等待几十毫秒后重试通常就能成功。

    参数：
        tmp: 临时文件路径
        real: 目标文件真实路径
        attempts: 最大尝试次数，默认 6 次
    """
    # 初始重试延迟 20 毫秒
    delay = 0.02
    # 循环尝试指定次数
    for i in range(attempts):
        try:
            # os.replace 是跨平台原子重命名操作：
            # 如果目标文件存在会被原子覆盖，同文件系统下保证原子性
            os.replace(tmp, real)
            # 替换成功直接返回，结束函数
            return
        except PermissionError:
            # 捕获权限错误（Windows 下文件被占用的典型表现）
            # 如果已经是最后一次尝试，不再重试，直接把异常向上抛出
            if i == attempts - 1:
                raise
            # 睡眠当前延迟时长，等待占用方释放文件句柄
            time.sleep(delay)
            # 指数退避：延迟翻倍，避免频繁重试加剧占用
            delay *= 2


def _fsync_dir(path: str) -> None:
    """对目录本身执行 fsync，确保目录项修改（rename/create/unlink）落盘

    背景：
        POSIX 系统上，rename 操作只修改目录这个特殊文件的内容，
        仅 fsync 被重命名的文件不足以保证 rename 结果持久化；
        崩溃后可能出现文件 inode 存在但目录项丢失的情况。
        Windows 不支持对目录 fsync，调用会报错，直接忽略即可。

    参数：
        path: 需要刷盘的目录路径
    """
    try:
        # 以只读模式打开目录，拿到目录的文件描述符
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        # 打开失败（权限不足、路径不存在、平台不支持）直接返回，不做处理
        return
    try:
        # 对目录文件描述符执行 fsync，强制把目录项变更刷入物理磁盘
        os.fsync(fd)
    except OSError:
        # 部分平台/文件系统不支持目录 fsync（典型如 Windows），忽略错误
        pass
    finally:
        # 无论 fsync 成功失败，都必须关闭目录文件描述符，避免句柄泄漏
        os.close(fd)
