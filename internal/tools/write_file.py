import json
import os
from internal.concurrency import VERSIONS, Access, digest_of, fault_delay, resolve
from internal.concurrency.atomic import atomic_write_text, read_exact
from internal.schema.message import ToolDefinition
from internal.tools.registry import BaseTool
class WriteFileTool(BaseTool):
    def __init__(self, work_dir: str):
        """
        工具初始化
        :param work_dir: 工作区
        """
        self.work_dir = work_dir

    def name(self) -> str:
        """
        工具名称
        """
        return "write_file"

    def definition(self) -> ToolDefinition:
        """
        工具描述
        """
        return ToolDefinition(
            name=self.name(),
            description="创建或覆盖写入一个文件。如果目录不存在会自动创建。请提供相对于工作区的相对路径。",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "要写入的文件路径，如 src/main.py",
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的完整文件内容",
                    },
                },
                "required": ["path", "content"],
            },
        )

    def access(self, args: str) -> Access:
        """整文件覆盖：只写不读"""
        target = resolve(self.work_dir, json.loads(args).get("path", ""))
        return Access(write=frozenset({target.key}))

    def execute(self, args: str) -> str:
        """
        工具执行
        :param args: 参数
        :return: 返回结果
        """
        try:
            input_args = json.loads(args)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"参数解析失败: {e}") from e
        path = input_args.get("path", "")
        content = input_args.get("content", "")
        # 拼接工作区路径，并归一化成统一的身份（大小写/斜杠/".."都折叠）
        target = resolve(self.work_dir, path)
        # 覆盖一个已存在的文件时，"我看到的是哪一版"同样成立：
        # 基于旧内容写的整文件覆盖，会把别人的改动整片抹掉。
        if os.path.isfile(target.path):
            try:
                raw, _ = read_exact(target.path)
            except OSError as e:
                raise RuntimeError(f"读取原文件失败，请确认路径是否正确: {e}") from e
            VERSIONS.check(target.key, digest_of(raw))
        # 自动创建父目录（对应 Go 的 os.MkdirAll）
        try:
            # 作用：创建 `full_path` 文件所在的目录（多级目录），目录已存在也不会报错。**
            # 1. `os.path.dirname(full_path)`
            # 拿到**文件路径里的目录部分**。
            # > 例子：`full_path = "/data/log/run.txt"`
            # > `os.path.dirname(full_path)` → `"/data/log"`
            # > ⚠️ 注意：它**不会创建 run.txt 这个文件**，只处理文件夹。
            # 2. `os.makedirs(path, exist_ok=True)`
            # `os.makedirs` = **递归创建多层目录**（可以一次性创建多级嵌套文件夹）
            # - `exist_ok=True`：如果这个目录**已经存在，不抛异常，直接跳过**
            # - 如果不加 `exist_ok=True`，目录已存在时会抛出 `FileExistsError`
            # > 对比：`os.mkdir()` 只能创建**单级目录**，上级目录不存在就报错；`makedirs` 可以一口气建好所有上级文件夹。
            os.makedirs(os.path.dirname(target.path), exist_ok=True)
        except OSError as e:
            raise RuntimeError(f"创建父目录失败: {e}") from e
        fault_delay("write_file")
        try:
            # 原子写：要么整份旧内容，要么整份新内容，不存在"写了一半"
            atomic_write_text(target.path, content)
        except OSError as e:
            raise RuntimeError(f"写入文件失败: {e}") from e
        rev = VERSIONS.commit(target.key, digest_of(content.encode("utf-8")))
        return f"成功将内容写入到文件: {path}（rev={rev}）"
