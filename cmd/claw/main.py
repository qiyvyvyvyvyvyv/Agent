"""
    Mock 模型
"""
import os
import sys
from internal.engine.loop import AgentEngine
from internal.provider.openai import new_zhipu_openai_provider
from internal.tools.read_file import ReadFileTool
from internal.tools.registry import new_registry
from internal.tools.write_file import WriteFileTool
from internal.tools.bash import BashTool
from internal.tools.edit_file import EditFileTool

# 日志配置
import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
datefmt="%Y/%m/%d %H:%M:%S")

def main():
    while True:
        print("终端模式已启动，输入你的问题（输入 exit 退出, /作为问题的结尾）：")
        prompt = ""
        while (c := input()) != "/":
            if c == "exit":
                break
            prompt = '\n'.join([prompt, c])
        if c == "exit":
            break
        work_dir = os.getcwd()
        llm_provider = new_zhipu_openai_provider("deepseek-flash")
        registry = new_registry()
        registry.register(WriteFileTool(work_dir))
        registry.register(BashTool(work_dir))
        registry.register(ReadFileTool(work_dir))
        registry.register(EditFileTool(work_dir))
        thinking_is_enabled = input("是否启用思考模式？(y/n, 默认 n): ")
        enable_thinking = thinking_is_enabled == "y" or thinking_is_enabled == "yes" or thinking_is_enabled == "Y"
        eng = AgentEngine(llm_provider, registry, work_dir, enable_thinking)
        try:
            eng.run(prompt)
        except Exception as e:
            sys.exit(f"引擎运行崩溃: {e}")

if __name__ == "__main__":
    main()