"""
Reporter —— Agent 引擎的「事件回调接口」（观察者模式 / Observer Pattern）。

为什么需要这个抽象类，而不是让引擎直接 print 或直接调飞书 API？
1. 解耦「引擎逻辑」和「输出渠道」：
   引擎只负责跑 Agent 循环（思考、调工具、收结果），它不应该关心这些过程
   最终是打印到控制台、写进日志、还是发到飞书/钉钉群。如果把输出逻辑硬编码
   进引擎，以后每接一个新平台都要改引擎核心代码，违反开闭原则（OCP）。
2. 依赖倒置（DIP）：引擎依赖的是 Reporter 这个抽象接口，而不是某个具体实现。
   具体怎么展示事件，由外部传入的子类决定（例如控制台 Reporter、飞书 Reporter）。
3. 统一事件契约：所有渠道必须实现同样的几个回调方法，引擎在固定时机调用即可，
   保证不同渠道拿到的事件时机和数据结构完全一致。

ABC = Abstract Base Class，抽象基类；
@abstractmethod 标记的方法是「抽象方法」：
   - 子类必须实现这些方法，否则无法实例化；
   - 基类本身只定义接口契约，方法体用 ... 占位，不提供具体逻辑。
"""

from abc import ABC, abstractmethod


class Reporter(ABC):
    """Agent 运行过程事件上报接口。

    引擎在 Agent 循环的关键节点会调用下面这些方法，
    具体子类负责把事件转成用户能看到的形式（终端文字、IM 消息等）。
    """

    @abstractmethod
    def on_thinking(self):
        """模型进入「慢思考 / 规划」阶段时触发。

        为什么需要它：让用户知道当前不是卡住了，而是模型在不带工具的情况下
        先做推理规划（对应引擎的 Phase 1），这一步通常没有文字输出，需要主动提示。
        """
        ...

    @abstractmethod
    def on_tool_call(self, tool_name: str, args: str):
        """模型决定调用某个工具时、工具真正执行前触发。

        参数：
            tool_name: 即将调用的工具名（如 bash、read_file）。
            args: 工具入参，通常是字符串形式的参数/命令。

        为什么需要它：工具调用可能有副作用（执行命令、改文件），
        必须在执行前把「要做什么、用什么参数」透明地展示给用户，便于审计和排查。
        """
        ...

    @abstractmethod
    def on_tool_result(self, tool_name: str, result: str, is_error: bool):
        """工具执行结束后触发，用于回传执行结果。

        参数：
            tool_name: 被调用的工具名。
            result: 工具的标准输出/错误输出文本。
            is_error: 是否执行失败。True 表示报错，False 表示成功。

        为什么单独区分 is_error 而不是让调用方自己判断字符串：
        成功/失败是结构化信息，不同渠道可以据此用不同样式（如红色警告、✅/⚠️）
        展示，避免靠匹配错误文本这种不可靠的方式判断状态。
        """
        ...

    @abstractmethod
    def on_message(self, content: str):
        """模型产出面向用户的最终回复（普通文本消息）时触发。

        参数：
            content: 模型回复的正文。

        为什么和工具事件分开：工具事件是「过程信息」，on_message 是「结论信息」，
        两者语义不同，渠道可能需要区别排版（例如过程消息折叠、最终消息突出）。
        """
        ...
