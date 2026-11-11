"""
    L4 冲突图调度层：把"模型声明的工具调用顺序"严格转换成 happens-before（先行发生）关系

    背景：
        一次 assistant 消息中可以包含 N 个 tool_call，这些调用在消息中天然带有先后顺序，
        这个顺序就是模型表达的依赖意图。调度器的核心原则只有一条：
        **有冲突的调用严格按声明顺序串行执行，没有冲突的调用才允许并行执行**。

    冲突图的关键性质（简化实现的基础）：
        图中的边只会从更早的下标 i 指向更晚的下标 j（i < j），
        因此图永远不可能出现环，不需要通用的拓扑排序算法，
        只需要计算每个节点的层级：level[j] = max(level[i] + 1)，其中 i 与 j 存在冲突。
        同一层级的节点之间必然无冲突，可以全部并行；不同层级之间必须等上一层全部完成。
"""
# 延迟类型注解解析
from __future__ import annotations

# logging 模块：输出模块级日志，方便调试调度行为
import logging
# time 模块：高性能计时，测量每个工具的实际执行耗时
import time
# 导入线程池执行器：用于在同一层内并行执行多个无冲突的工具调用
from concurrent.futures import ThreadPoolExecutor
# dataclass 用于构造数据对象；field 用于指定复杂类型默认值工厂
from dataclasses import dataclass, field
# Callable 用于类型注解标注可调用对象（函数/方法）
from typing import Callable

# 从 L0 模块导入 Access 资源声明类型、conflict_reason 冲突原因判断函数
from internal.concurrency.resource import Access, conflict_reason
# 从 schema 模块导入工具调用、工具结果的消息类型定义
from internal.schema.message import ToolCall, ToolResult

# 创建当前模块的 logger，命名空间为模块完整路径
log = logging.getLogger(__name__)


@dataclass
class Plan:
    """一轮工具调用的静态执行计划（纯计算产物，不包含执行状态）

    字段说明：
        calls   : 原始工具调用列表，保持模型给出的原始顺序
        accesses: 每个调用对应的资源声明列表，下标与 calls 一一对应
        levels  : 每个调用所处的冲突层级，0 表示可以立刻执行，数字越大依赖越靠前的冲突节点
        layers  : 按层级分组的下标列表，layers[k] 是第 k 层可并行执行的所有调用下标
        reasons : 所有冲突边的列表，每个元素是 (i, j, 冲突原因字符串)，用于教学/日志
    """
    # 原始工具调用列表
    calls: list[ToolCall]
    # 资源声明列表
    accesses: list[Access]
    # 每个调用的层级
    levels: list[int]
    # 分层后的下标分组
    layers: list[list[int]]
    # 冲突原因列表，默认空列表；field(default_factory=list) 保证每个实例独立新建列表
    reasons: list[tuple[int, int, str]] = field(default_factory=list)

    @property
    def parallel_gain(self) -> int:
        """并行收益：相比完全串行执行，通过并行减少了多少个串行步骤

        总调用数减去总层数（串行需要 N 步，分层调度只需要 len(layers) 个串行屏障步）
        """
        return len(self.calls) - len(self.layers)


def plan_turn(access_fn: Callable[[ToolCall], Access], calls: list[ToolCall]) -> Plan:
    """为一轮工具调用生成静态执行计划（纯计算，不执行任何工具）

    参数：
        access_fn: 给定一个 ToolCall 返回其资源声明 Access 的函数
        calls    : 模型给出的原始工具调用列表
    返回值：
        计算完成的 Plan 对象
    """
    # 对每个调用调用 access_fn，得到全部资源声明
    accesses = [access_fn(c) for c in calls]
    # 调用总数 n
    n = len(calls)
    # 初始化所有节点层级为 0（无依赖时都在第 0 层）
    levels = [0] * n
    # 收集冲突边
    reasons: list[tuple[int, int, str]] = []

    # 双层循环：对每个靠后的节点 j，检查它和所有更早节点 i 的冲突关系
    for j in range(n):
        for i in range(j):
            # 计算 i 和 j 的冲突原因
            why = conflict_reason(accesses[i], accesses[j])
            # 无冲突则跳过，不添加依赖边
            if why is None:
                continue
            # 记录冲突边和原因
            reasons.append((i, j, why))
            # 因为 i 必须在 j 之前完成，j 的层级至少要比 i 高一层；
            # 取所有冲突前置节点的最大层级 +1，保证所有前置都完成后 j 才开始
            if levels[i] + 1 > levels[j]:
                levels[j] = levels[i] + 1

    # 总深度（层数）= 最大层级 +1；没有调用时深度为 0
    depth = (max(levels) + 1) if levels else 0
    # 为每一层创建一个空列表
    layers: list[list[int]] = [[] for _ in range(depth)]
    # 把每个调用下标放入对应层级的列表
    for idx, lv in enumerate(levels):
        layers[lv].append(idx)
    # 组装并返回 Plan
    return Plan(calls=calls, accesses=accesses, levels=levels, layers=layers, reasons=reasons)


def run_turn(
    registry,
    plan: Plan,
    max_workers: int = 4,
    on_layer_done: Callable[[int], None] | None = None,
) -> "RunReport":
    """按照执行计划分层执行：层内并行，层间是屏障（上一层全部完成才进入下一层）

    关键正确性要求：
        最终结果必须严格按照原始调用下标排列。
        OpenAI 协议要求 tool_call_id 与请求中的 tool_calls 一一对应，
        一旦顺序错位，模型可能把 ls 的输出错当成另一个文件的内容，导致后续逻辑完全混乱。

    参数：
        registry     : 工具注册表，提供 execute(call) 方法实际执行工具
        plan         : 已经计算好的执行计划
        max_workers  : 线程池最大工作线程数，默认 4
        on_layer_done: 可选回调，每完成一层时调用，参数是层索引，用于进度展示
    返回值：
        包含全部结果和统计信息的 RunReport
    """
    # 预分配结果列表，初始 None；长度等于调用数，保证下标一一对应
    results: list[ToolResult | None] = [None] * len(plan.calls)
    # 预分配每个调用的执行耗时列表
    seconds: list[float] = [0.0] * len(plan.calls)

    # 逐层执行
    for layer_index, layer in enumerate(plan.layers):
        # 空层直接跳过
        if not layer:
            continue
        # 优化：该层只有一个调用时，直接在当前线程执行，省去线程池创建/调度开销
        if len(layer) == 1:
            # 取出唯一调用下标
            idx = layer[0]
            # 记录开始时间
            started = time.perf_counter()
            # 安全执行（内部兜底所有异常）
            results[idx] = _safe_execute(registry, plan.calls[idx])
            # 计算并保存耗时
            seconds[idx] = time.perf_counter() - started
        else:
            # 该层有多个无冲突调用，使用线程池并行
            # 工作线程数取 max_workers 和当前层调用数的较小值，避免创建多余空闲线程
            with ThreadPoolExecutor(max_workers=min(max_workers, len(layer))) as pool:
                # 提交所有任务，字典映射 Future -> 原始下标，避免返回顺序错乱
                futures = {
                    # 提交任务，返回 Future 对象
                    pool.submit(_timed_execute, registry, plan.calls[idx]): idx
                    for idx in layer
                }
                # 遍历 Future 拿结果；future.result() 会阻塞直到任务完成，并重新抛出任务内未捕获异常
                # （_timed_execute 内部已经通过 _safe_execute 兜底，不会抛出）
                for future, idx in futures.items():
                    # _timed_execute 返回 (结果, 耗时) 二元组
                    results[idx], seconds[idx] = future.result()

        # 本层所有任务结束后，检查结果是否仍为 None
        for idx in layer:
            if results[idx] is None:
                # 即使线程意外死亡、或出现未预期的情况，也必须补一个错误结果，
                # 否则下一轮请求缺少对应 tool_call_id，会直接被 API 拒绝
                results[idx] = ToolResult(
                    # 绑定原始调用 ID
                    tool_call_id=plan.calls[idx].id,
                    # 明确错误信息
                    output="Error: 调度器未拿到该调用的结果",
                    # 标记为错误结果
                    is_error=True,
                )
        # 如果注册了层完成回调，触发回调
        if on_layer_done:  # 先判断调用方有没有传函数进来
            on_layer_done(layer_index)  # 传了就调用它，把"刚完成的是第几层"告诉它

    # 所有层执行完毕，组装执行报告；过滤 None（理论上上面已经兜底，这里双保险）
    return RunReport(
        results=[r for r in results if r is not None],
        seconds=seconds,
        plan=plan,
    )


def _timed_execute(registry, call: ToolCall):
    """带计时的执行包装，返回 (工具结果, 耗时秒) 二元组，供线程池提交

    内部函数，不对外暴露。
    """
    # 开始计时
    started = time.perf_counter()
    # 安全执行工具
    result = _safe_execute(registry, call)
    # 返回结果和耗时
    return result, time.perf_counter() - started


def _safe_execute(registry, call: ToolCall) -> ToolResult:
    """安全执行工具，兜底捕获所有异常，保证单个工具失败不会让整轮调度崩溃

    参数：
        registry: 工具注册表
        call    : 要执行的工具调用
    返回值：
        正常返回工具结果；发生任何异常时返回封装好的错误 ToolResult
    """
    try:
        # 调用注册表执行工具，返回正常 ToolResult
        return registry.execute(call)
    # 捕获 BaseException（包括 KeyboardInterrupt、SystemExit 之外的所有异常以及普通 Exception）
    # 调度器必须保证单个工具的任何异常都被兜住，否则线程池中的异常会导致整轮失败
    except BaseException as exc:  # noqa: BLE001 - 注释告知 linter 这里故意捕获 BaseException 是设计要求
        # 返回错误结果，保留调用 ID 和异常信息，模型可以看到错误并自我修正
        return ToolResult(
            tool_call_id=call.id,
            # !r 用 repr 格式输出异常，保留异常类型和详情
            output=f"Error: 工具 {call.name} 执行时调度器捕获到异常: {exc!r}",
            is_error=True,
        )


@dataclass
class RunReport:
    """一轮调度执行完成后的报告，包含结果、耗时和原始计划

    字段：
        results: 按原始顺序排列的工具结果列表
        seconds: 每个调用的执行耗时，下标与 plan.calls 对应
        plan   : 对应的静态执行计划
    """
    results: list[ToolResult]
    seconds: list[float]
    plan: Plan

    def describe(self) -> list[str]:
        """生成逐行的人类可读执行报告，用于控制台输出/教学演示"""
        lines = []
        # 遍历每个调用
        for i, call in enumerate(self.plan.calls):
            # 格式化标签：
            # #i：调用下标
            # call.name:<10：工具名左对齐占 10 字符宽度
            # Lx：该调用所在层级
            # xxxxms：执行耗时毫秒，6 字符宽度、0 位小数
            tag = f"#{i} {call.name:<10} L{self.plan.levels[i]} {self.seconds[i] * 1000:6.0f}ms"
            # 拼接资源声明描述
            lines.append(f"{tag}  {self.plan.accesses[i].describe()}")
        return lines
