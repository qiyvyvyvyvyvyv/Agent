"""
TerminalReporter —— 控制台（终端）版的事件上报器。

它是 Reporter 抽象基类的一个具体实现（观察者模式里的"具体观察者"）：
  - 引擎在 Agent 循环的关键节点调用 Reporter 接口的四个回调；
  - 本类把这些事件直接 print 到终端，供本地运行和调试时查看；
  - 与 FeishuReporter（发到飞书会话）实现的是同一套接口，二者可以互换，
    引擎代码不需要为不同输出渠道做改动。

四个回调与引擎时机的对应关系：
  on_thinking      模型进入慢思考 / 规划阶段（Phase 1）；
  on_tool_call     模型决定调用工具、工具真正执行之前；
  on_tool_result   工具执行结束，带回成功 / 失败结果；
  on_message       模型产出面向用户的最终回复。
"""

# 注意：Reporter.py 是模块，抽象基类也叫 Reporter，因此直接从模块文件里导入类，
# 这样基类才是类本身；若写成 `from internal.engine import Reporter`，拿到的是模块，
# 继承时会报 "module() takes at most 2 arguments" 错误。
from internal.engine.Reporter import Reporter


class TerminalReporter(Reporter):
    """把引擎事件以纯文本形式打印到终端的上报器。"""

    def on_thinking(self):
        """模型正在推理思考时触发：提示用户当前不是卡住，而是在做规划。"""
        print("\n[🤔 思考中] 模型正在推理...")

    def on_tool_call(self, tool_name: str, args: str):
        """
        工具调用前触发：展示要调用的工具名和入参，便于审计和排查。

        :param tool_name: 工具名（如 bash、read_file）
        :param args: 工具入参（通常是 JSON 字符串 / 命令文本）
        """
        print(f"[🛠️ 调用工具] {tool_name}")
        # 把换行符、回车符转成可见的转义形式（\n / \r），避免参数里的换行把
        # 终端排版打乱；否则一条参数可能被拆成好几行。
        display_args = args.replace("\n", "\\n").replace("\r", "\\r")
        # 参数过长时截断，防止工具输出把终端刷屏
        if len(display_args) > 150:
            display_args = display_args[:150] + "... (已截断)"
        print(f"   参数: {display_args}")

    def on_tool_result(self, tool_name: str, result: str, is_error: bool):
        """
        工具执行结束后触发：按成功 / 失败分别展示结果。

        :param tool_name: 被调用的工具名
        :param result: 工具返回的输出文本（成功为 stdout，失败为错误信息）
        :param is_error: 是否执行失败；True 表示报错，False 表示成功
        """
        if is_error:
            # 失败用 ❌ 标记，并在下方打印具体错误信息
            print(f"[❌ 执行失败] {tool_name}")
            # 错误信息非空才显示，避免空结果占位
            if result != "":
                print(f"   错误: {result}")
        else:
            # 成功用 ✅ 标记；成功结果正文不在这里展开，避免终端过长
            print(f"[✅ 执行成功] {tool_name}")

    def on_message(self, content: str):
        """
        模型产出最终回复时触发：打印面向用户的 Agent 回复。

        :param content: 模型回复正文
        """
        # 空内容直接返回，避免打印一条空的"Agent 回复"占位
        if content == "":
            return
        print(f"\n🤖 Agent 回复:\n{content}\n")


def new_terminal_reporter() -> TerminalReporter:
    """
    构造终端上报器的工厂函数（对应 Go 版的 NewTerminalReporter）。

    :return: 一个无状态的 TerminalReporter 实例。
             终端上报器不保存跨轮次状态，每次需要时新建即可。
    """
    return TerminalReporter()
