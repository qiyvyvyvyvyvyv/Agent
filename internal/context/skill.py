"""
SkillLoader —— 工作区技能（Agent Skills）扫描与解析器。

职责：
  扫描工作区下的 `.claw/skills` 目录，递归找出其中的每个 SKILL.md，
  解析出技能名称、触发条件和正文指令，拼成一段可注入系统提示词的技能清单。

什么是"技能"：
  技能是挂在 Agent 上的标准化外挂能力说明。每个 SKILL.md 用一小段元信息
  （name / description）说明"这个技能是干什么的、什么场景下触发"，正文（body）
  则是具体执行指南。模型在符合 description 描述的场景下，按正文指令行事。

设计要点：
  - 技能按目录组织，可随项目一起提交、随工作区增减；
  - 解析不依赖 PyYAML，只手写读取最外层 `---` 包裹的 frontmatter，取 name /
    description 两个简单字段，body 作为正文保留；
  - 单个技能文件损坏不影响其他技能：读失败就跳过该文件。
"""

import os
from dataclasses import dataclass


@dataclass
class Skill:
    """单个技能的结构化信息（不可变值对象）。

    字段：
      name        技能名称，来自 SKILL.md 的 name 字段；
      description 触发条件 / 适用场景，来自 description 字段；
      body        技能正文（执行指南），frontmatter 之后的 Markdown 内容。
    """
    name: str = ""
    description: str = ""
    body: str = ""


class SkillLoader:
    """扫描并解析工作区技能目录的加载器，绑定一个工作区根目录。"""

    def __init__(self, work_dir: str):
        """
        :param work_dir: 当前工作区根目录，技能目录定位为 work_dir/.claw/skills。
        """
        self.work_dir = work_dir

    def load_all(self) -> str:
        """
        加载全部技能，拼成一段提示词文本；没有任何技能时返回空字符串。

        :return: 技能清单文本（含名称、触发条件、执行指南）；目录不存在、读取失败
                 或未加载到有效技能时返回 ""。
        """
        # 技能目录固定为工作区下的 `.claw/skills`
        skill_base_dir = os.path.join(self.work_dir, "claw", "skills")
        # 目录不存在属于"未配置技能"的正常情况，直接返回空，不抛异常
        if not os.path.exists(skill_base_dir):
            return ""

        # 收集各段技能说明文本，最后统一 join
        builder: list[str] = []
        # 先写一段引导语，告诉模型下面这些是外挂技能以及使用方式
        builder.append("\n### 可用专业技能 (Agent Skills)\n")
        builder.append("以下是你拥有的标准化外挂技能，请在符合 description 描述的场景下严格遵循其正文指令：\n\n")

        # 递归遍历技能目录，收集所有 SKILL.md（对应 Go 版的 filepath.WalkDir）
        try:
            for root, _dirs, files in os.walk(skill_base_dir):
                for file_name in files:
                    # 只识别约定文件名 SKILL.md，其他文件不作为技能
                    if file_name == "SKILL.md":
                        path = os.path.join(root, file_name)
                        try:
                            with open(path, "r", encoding="utf-8") as f:
                                content = f.read()
                        except OSError:
                            # 单个技能文件读失败：跳过它，继续处理其余技能，
                            # 避免一个坏文件拖垮整个技能加载。
                            continue
                        # 解析出名称 / 触发条件 / 正文
                        skill = parse_skill_md(content)
                        # 按固定结构追加：技能名称 → 触发条件 → 执行指南正文
                        builder.append(f"#### 技能名称: {skill.name}\n")
                        builder.append(f"**触发条件**: {skill.description}\n\n")
                        builder.append("**执行指南**:\n")
                        builder.append(skill.body)
                        # 技能之间用分隔线隔开，便于模型区分不同技能边界
                        builder.append("\n\n---\n")
        except OSError:
            # 目录遍历本身失败（如权限问题）：按"无技能"处理，返回空
            return ""

        result = "".join(builder)
        # 如果结果过短（只有开头两行引导语，没有任何实际技能），说明并没有加载到
        # 有效技能，返回空字符串，避免把一段无意义的标题塞进模型上下文。
        if len(result) < 50:
            return ""
        return result


def parse_skill_md(content: str) -> Skill:
    """
    解析 SKILL.md 的 YAML frontmatter（只提取 name / description 两个字段）。

    约定格式：
        ---
        name: 技能名
        description: 触发条件 / 适用场景
        ---
        这里是正文（执行指南 Markdown）

    :param content: SKILL.md 的完整文本
    :return: 解析后的 Skill 对象；没有 frontmatter 时，整段文本作为 body。
    """
    # 默认值：名称、描述缺失时给占位文本，正文默认保留全文
    skill = Skill(name="Unknown Skill", description="No description provided.", body=content, )

    # 判断是否带 frontmatter：文件以 `---` 开头（兼容 LF / CRLF 换行）
    if content.startswith("---\n") or content.startswith("---\r\n"):
        # 按分隔符 `---` 切分，最多切 2 次：得到 [前导分隔符, frontmatter 内容, 正文]
        parts = content.split("---", 2)
        if len(parts) == 3:
            frontmatter = parts[1]
            # 分隔符之后的部分就是正文
            skill.body = parts[2].strip()
            # 逐行解析简单的 key: value 字段
            for line in frontmatter.split("\n"):
                line = line.strip()
                if line.startswith("name:"):
                    # 去掉 `name:` 前缀并去除两端空白，得到技能名
                    skill.name = line.removeprefix("name:").strip()
                elif line.startswith("description:"):
                    skill.description = line.removeprefix("description:").strip()
    return skill
