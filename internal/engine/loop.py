"""
    Agent 引擎
"""
from internal.concurrency.scheduler import plan_turn, run_turn
from internal.provider.openai import OpenAIProvider
from internal.schema.message import Message, ROLE_SYSTEM, ROLE_USER
from internal.tools.registry import Registry
# 引擎只依赖抽象 Reporter 接口，不依赖飞书等具体渠道实现：
# 既符合依赖倒置，也避免 loop <-> feishu.bot 互相导入形成循环依赖。
from internal.engine.Reporter import Reporter
from internal.context.composer import PromptComposer

"""
    logging模块解释
    - logging 是 Python 内置标准日志库，用来替代print打印程序运行信息（INFO、WARN、ERROR 等日志）。
    - getLogger(name)：获取一个日志器（logger）实例，name 是日志器的名称，通常使用 __name__。
    - setLevel(level)：设置日志级别，level 可以是 DEBUG、INFO、WARN、ERROR 等。
    为什么规范写法要用 getLogger(__name__)，而不是直接 logging.info()
    - 区分日志来源
    注意事项
    getLogger(__name__) 只是拿到 logger 对象，不等于自动开启日志
    如果你只写这一行，不做 logging 基础配置，默认只会输出 WARNING 及以上级别日志，INFO 日志默认不会打印出来
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s"
    )
"""
import logging
log = logging.getLogger(__name__)

class AgentEngine:
    """Agent 引擎：持有 Provider(大脑) 与 Registry(手脚)，并锁定一个工作区目录。"""
    def __init__(self, provider: OpenAIProvider, registry: Registry, work_dir: str, enable_thinking: bool):
        self.provider = provider                # 大脑
        self.registry = registry                # 工具注册表
        self.work_dir = work_dir                # 工作区目录
        self.enable_thinking = enable_thinking  # 是否启用思考模式
        self.composer = PromptComposer(work_dir) # 组装提示词

    def run(self, user_prompt: str, reporter: Reporter) -> None:
        log.info("[Engine] 引擎启动，锁定工作区: %s", self.work_dir)
        log.info("[Engine] 慢思考模式 (Thinking Phase): %s", self.enable_thinking)
        system_msg = self.composer.build()
        context_history: list[Message] = [system_msg, Message(role=ROLE_USER, content=user_prompt), ]
        # 轮数计数器
        turn_count = 0
        while True:
            turn_count += 1
            log.info("\n========== [Turn %d] 开始 ==========", turn_count)
            # 获取可用工具
            available_tools = self.registry.get_available_tools()
            # ================= Phase 1: 慢思考 =================
            if self.enable_thinking:
                reporter.on_thinking()
                log.info("[Engine][Phase 1] 剥夺工具访问权，强制进入慢思考与规划阶段...")
                try:
                    # 传入 None 剥夺工具
                    think_resp = self.provider.generate(context_history, None)
                except Exception as e:
                    raise RuntimeError(f"Thinking 阶段生成失败: {e}") from e
                if think_resp.content != "":
                    print(f"🧠 [内部思考 Trace]: {think_resp.content}")
                    # 将思考内容添加到上下文历史
                    context_history.append(think_resp)
            # ================= Phase 2: 行动 =================
            log.info("[Engine][Phase 2] 恢复工具挂载，等待模型采取行动...")
            try:
                action_resp = self.provider.generate(context_history, available_tools)
            except Exception as e:
                raise RuntimeError(f"Action 阶段生成失败: {e}") from e
            # 将行动内容添加到上下文历史
            context_history.append(action_resp)
            if action_resp.content != "":
                print(f"🤖 [对外回复]: {action_resp.content}")
            # ================= 执行判断 =================
            if len(action_resp.tool_calls) == 0:
                reporter.on_message(action_resp.content)
                log.info("[Engine] 模型未请求调用工具，任务宣告完成。")
                break
            log.info("[Engine] 模型请求调用 %d 个工具...", len(action_resp.tool_calls))
            # ================= L4：先把这一批调用的依赖关系算清楚 =================
            #
            # 模型在一个 assistant message 里给出的顺序，就是它声明的 happens-before。
            # 我们不猜语义，只按"资源是否冲突"把它翻译成一张分层图：
            #   同层 = 互不冲突 = 可以真并行
            #   跨层 = 有冲突   = 必须按声明顺序串行
            plan = plan_turn(self.registry.access_for, action_resp.tool_calls)
            for level, layer in enumerate(plan.layers):
                names = ", ".join(f"#{i} {plan.calls[i].name}" for i in layer)
                args = ", ".join(f"{plan.calls[i].name}({plan.calls[i].arguments})" for i in layer)
                reporter.on_tool_call(f"  [波次 {level + 1}/{len(plan.layers)}] 并行执行: {names}", args)
                log.info("  [波次 %d/%d] 并行执行: %s", level + 1, len(plan.layers), names)
            for i, j, why in plan.reasons:
                reporter.on_tool_call(f"  [串行] {i} 必须在 {j} 之后：{why}", '')
                log.info("  [串行] #%d 必须在 #%d 之后：%s", i, j, why)

            report = run_turn(self.registry, plan)

            # 结果必须按**声明顺序**回写：OpenAI 协议要求 tool_call_id 一一对应，
            # 并行完成的顺序是乱的，按完成顺序回写会让模型把结果对错调用。
            for idx, tool_call in enumerate(action_resp.tool_calls):
                result = report.results[idx]
                log.info("  -> 🛠️ #%d %s (%.0fms)", idx, tool_call.name,
                         report.seconds[idx] * 1000)
                if result.is_error:
                    reporter.on_tool_result(tool_call.name, result.output, result.is_error)
                    log.info("  -> ❌ 工具执行报错: %s", result.output)
                else:
                    reporter.on_tool_result(tool_call.name, result.output, result.is_error)
                    log.info("  -> ✅ 工具执行成功 (返回 %d 字节)", len(result.output))
                observation_msg = Message(role=ROLE_USER, content=result.output, tool_call_id=tool_call.id, )
                # 将工具执行结果添加到上下文历史
                context_history.append(observation_msg)
