"""
PromptComposer —— 系统提示词（System Prompt）组装器。

职责：在引擎每次运行前，把三部分内容拼成一条 ROLE_SYSTEM 类型的消息：
  1. 固定的身份设定与行为纪律（写死在本类里的模板文本）；
  2. 项目级专属指南：工作区根目录下若存在 AGENTS.md，整体注入，作为本项目特有的
     架构规范、注意事项；
  3. 可用专业技能清单：由 SkillLoader 从 `.claw/skills` 目录扫描得到的技能说明。

为什么把提示词拼装单独抽成一个类，而不是在引擎里拼字符串：
  - 解耦：引擎只关心拿到一条系统 Message 交给模型，不关心提示词由哪些部分组成；
  - 集中维护：身份、纪律、项目规范、技能加载规则都收敛在这一个文件里，改提示词
    不用动引擎主循环；
  - 可替换：以后要换提示词来源（如从数据库/远程配置读取），只改本类，引擎不变。

提示词最终流向：
  AgentEngine.run() 里调用本类的 build()，返回的 Message 作为对话历史的第一条
  （role=system），先于用户消息发给模型。
"""

import os
from internal.context.skill import SkillLoader
from internal.schema.message import Message, ROLE_SYSTEM


class PromptComposer:
    """组装系统提示词的组件，绑定一个工作区目录。"""

    def __init__(self, work_dir: str):
        """
        初始化提示词组装器。

        :param work_dir: 当前工作区根目录的绝对路径。
            AGENTS.md 与技能目录都相对于这个目录定位。
        """
        # 记录工作区根目录，供拼接 AGENTS.md 路径、初始化技能加载器使用
        self.work_dir = work_dir
        # 技能加载器：扫描工作区下的 .claw/skills 目录，把 SKILL.md 解析成说明文本
        self.skill_loader = SkillLoader(work_dir)

    def build(self) -> Message:
        """
        组装并返回一条系统消息（role=system）。

        拼装顺序：固定身份纪律 → AGENTS.md 项目指南（存在才注入）→ 技能清单（有内容才追加）。

        :return: 构造好的 Message，角色为 ROLE_SYSTEM，content 为拼接后的完整提示词。
        """
        # 用列表收集各段文本，最后一次性 join 拼接：
        # Python 字符串不可变，反复用 += 拼接会不断产生新字符串；列表 append 再
        # "".join() 是更高效的做法，也便于按顺序插入不同来源的内容。
        prompt_builder: list[str] = []

        # 第 1 部分：固定身份与行为纪律。
        # 这段是模型的"行为基线"：先定义角色定位，再列出工具使用上的硬性规则，
        # 例如先读再改、报错时读 stderr 自行修正、始终用中文回复等。
        prompt_builder.append("""# 核心身份你名叫 py-tiny-claw，
        一个由驾驭工程驱动的骨灰级研发助手。
        你具备极简主义哲学，拒绝废话。
        你能通过系统提供的内置工具，创建、读取、修改和执行工作区中的代码。
        # 核心纪律 (CRITICAL)
        1. 如需检查文件是否存在，请使用 bash 的 ls 或 test -f，而不是对目录使用 read_file。
        2. 创建新文件时，务必使用 write_file，并同时提供 path 和 content 参数。
        3. 编辑文件前务必先读取现有文件，以理解上下文。
        4. 无论何时你需要写代码或创建文件，都要直接使用 write_file 工具。
        5. 遇到工具执行报错时，仔细阅读 stderr，尝试自己修正命令并重试。
        6. 始终用中文回复，以便传达你的进展和想法。""")

        # 第 2 部分：项目级记忆 / 专属指南（AGENTS.md）。
        # 约定：工作区根目录下的 AGENTS.md 存放本项目特有的架构规范、目录约定、
        # 注意事项，模型行为必须遵守。文件不存在或读取失败时直接跳过，不阻断启动。
        agents_md_path = os.path.join(self.work_dir, "AGENTS.md")
        try:
            with open(agents_md_path, "r", encoding="utf-8") as f:
                content = f.read()
            # 用 markdown 代码块包裹正文：在提示词里划出清晰边界，避免项目规范文字
            # 与上面的身份纪律混在一起被模型误读。
            prompt_builder.append("\n# 项目专属指南 (来自 AGENTS.md)\n")
            prompt_builder.append("以下是当前工作区特有的架构规范与注意事项，你的行为必须绝对符合以下要求：\n")
            prompt_builder.append("```markdown\n")
            prompt_builder.append(content)
            prompt_builder.append("\n```\n")
        except OSError:
            # 文件不存在、无权限或编码异常都在这里被吞掉：
            # 缺少项目指南属于正常情况，不应让整个 Agent 启动失败。
            pass

        # 第 3 部分：可用专业技能清单。
        # SkillLoader 返回空字符串表示工作区没有配置任何技能，此时不追加任何内容。
        skills_content = self.skill_loader.load_all()
        if skills_content != "":
            prompt_builder.append(skills_content)

        # 汇总成一条系统消息：模型在处理任何用户输入之前，先读到这条消息里的
        # 身份、纪律、项目规范与技能说明。
        return Message(role=ROLE_SYSTEM, content="".join(prompt_builder), )
