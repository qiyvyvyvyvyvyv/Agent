"""
py-tiny-claw 飞书服务端入口（程序启动主文件）。

本文件负责组装整个 Agent 系统并连接飞书，职责可以拆成三块：
1. 构造大模型 Provider（大脑）、工具注册中心（手脚），把二者交给 AgentEngine；
2. 用引擎实例创建 FeishuBot（飞书桥接层）；
3. 通过「长连接（WebSocket）」接收飞书事件：程序主动连飞书并保持连接，
   事件沿连接下发，不需要公网回调地址。

【两种事件接收方式】
- 长连接（当前启用）：本程序主动连飞书，无需公网地址/内网穿透，本地开发直接可用。
- Webhook（HTTP 回调，已注释备用）：需要公网可达的回调地址，飞书主动 POST 过来；
  对应下面被注释的 make_webhook_handler 与 HTTPServer 启动代码。

运行前必须通过环境变量提供 DEEPSEEK_API_KEY（模型服务鉴权）；
飞书相关的 FEISHU_APP_ID / FEISHU_APP_SECRET 等在 FeishuBot 内部读取。
"""

import os
import sys

# 引擎：持有 Provider、Registry、工作区目录，负责跑「思考 → 行动 → 观察」的主循环。
from internal.engine.loop import AgentEngine
# 模型 Provider 工厂：按 OpenAI 兼容协议对接 DeepSeek 模型。
from internal.provider.openai import new_zhipu_openai_provider
# 四个内置工具：写文件、执行 Shell 命令、读文件、编辑文件。
from internal.tools.read_file import ReadFileTool
from internal.tools.registry import new_registry
from internal.tools.write_file import WriteFileTool
from internal.tools.bash import BashTool
from internal.tools.edit_file import EditFileTool

# ======================== 日志配置 ========================
# logging.basicConfig 是全局基础配置：level=INFO 表示 INFO 及以上级别才输出；
# format 定义每条日志的展示格式（时间 + 消息），datefmt 指定时间样式。
# 注意：basicConfig 必须在首次输出日志之前调用，重复调用不会二次生效。
import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    datefmt="%Y/%m/%d %H:%M:%S")
# 用 __name__ 作为 logger 名称，便于在日志里区分消息来自哪个模块。
log = logging.getLogger(__name__)

# ======================== 飞书 SDK ========================
# 长连接模式不需要标准库 http.server；下面的导入在切回 Webhook 方式时再放开。
# from http.server import BaseHTTPRequestHandler, HTTPServer
import lark_oapi as lark
# FeishuBot：把飞书收到的消息转给引擎，再把引擎事件回发到飞书会话。
from internal.feishu.bot import FeishuBot


# ======================================================================
# 【以下为 Webhook（HTTP 回调）方式的备用代码，当前长连接模式下注释停用】
# 切回 Webhook 时：取消本段注释，并放开上面 http.server 的导入即可。
# ----------------------------------------------------------------------
# def make_webhook_handler(dispatcher: lark.EventDispatcherHandler):
#     """把 lark SDK 的事件分发器包装成标准库 http.server 的 Handler。
#
#     为什么需要这层包装：
#     - 标准库 HTTPServer 要求传入一个继承 BaseHTTPRequestHandler 的类来处理请求；
#     - 飞书 SDK 的 dispatcher 有自己的请求/响应对象（RawRequest / RawResponse），
#       不能被标准库直接识别；
#     - 本函数做一次「协议适配」：把标准库收到的原始 HTTP 请求转成 RawRequest 交给
#       dispatcher.do()，再把返回的 RawResponse 写回标准库响应。
#     """
#     class WebhookHandler(BaseHTTPRequestHandler):
#         """标准库请求处理器：只处理 POST 到 /webhook/event 的飞书事件推送。"""
#
#         def do_POST(self):
#             """标准库约定：收到 POST 请求时自动调用此方法。"""
#             # 只认事件回调路径；其他路径一律返回 404，避免把普通访问误当成事件处理。
#             if self.path != "/webhook/event":
#                 self.send_response(404)
#                 self.end_headers()
#                 return
#
#             # Content-Length 给出请求体字节数；rfile 是请求体的只读流，按长度读出原始字节。
#             body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
#
#             # 构造飞书 SDK 的原始请求对象，把标准库拿到的 URI、请求体、请求头填进去。
#             raw_req = lark.RawRequest()
#             raw_req.uri = self.path
#             raw_req.body = body
#             raw_req.headers = {k: v for k, v in self.headers.items()}
#
#             # 交给 SDK 分发器校验、解密，并路由到对应事件回调（bot.py 里注册的函数）。
#             raw_resp = dispatcher.do(raw_req)
#
#             # 把 SDK 响应写回标准库响应：先状态码，再响应头，最后响应体。
#             self.send_response(raw_resp.status_code)
#             for k, v in (raw_resp.headers or {}).items():
#                 self.send_header(k, v)
#             self.end_headers()
#             if raw_resp.content:
#                 self.wfile.write(raw_resp.content)
#
#         def log_message(self, fmt, *args):
#             """静默标准库默认的访问日志，避免和项目 logging 日志混在一起刷屏。"""
#             pass
#
#     return WebhookHandler
# ======================================================================


def main():
    """程序主入口：组装依赖、创建引擎与机器人，通过长连接接收飞书事件。"""

    # 启动前快速校验模型 API Key：缺失则直接退出并提示，
    # 避免服务起来后第一次请求模型才报鉴权错误（fail-fast）。
    if not os.getenv("DEEPSEEK_API_KEY"):
        sys.exit("请先导出 DEEPSEEK_API_KEY")

    # 工作区目录锁定为当前进程的工作目录：所有文件工具（读写编辑）和命令执行
    # 都被限制在这个目录下，防止 Agent 越界操作其他路径。
    work_dir = os.getcwd()
    work_dir += "/workspace"

    # 构造大模型 Provider：入参为模型名。
    # 说明：当前工厂内部实际固定使用 DeepSeek 兼容接口（base_url 指向 api.deepseek.com），
    # 模型名在工厂内写死为 deepseek-flash；这里传入 "deepseek-flash" 保持调用一致性。
    llm_provider = new_zhipu_openai_provider("deepseek-flash")

    # 创建工具注册中心：内部用 dict 保存「工具名 -> 工具实例」的映射。
    registry = new_registry()
    # 逐个把工具挂到注册中心。每个工具都绑定同一个 work_dir，保证作用域一致。
    # 顺序即注册顺序；模型通过工具定义（名称/描述/参数 schema）选择要调用的工具。
    registry.register(WriteFileTool(work_dir))   # 写文件
    registry.register(BashTool(work_dir))        # 执行 Shell 命令
    registry.register(ReadFileTool(work_dir))   # 读文件
    registry.register(EditFileTool(work_dir))    # 编辑文件

    # 组装 Agent 引擎：
    #   provider          大脑（负责生成回复与工具调用决策）；
    #   registry          手脚（提供可用工具并执行）；
    #   work_dir          工作区目录；
    #   enable_thinking=True  开启慢思考模式（引擎先不带工具做一轮规划，再恢复工具行动）。
    eng = AgentEngine(llm_provider, registry, work_dir, True)

    # 用引擎创建飞书机器人：FeishuBot 内部读取飞书凭证并构建 SDK 客户端，
    # 本身不含 Agent 逻辑，只做「飞书消息 <-> 引擎」的桥接。
    bot = FeishuBot(eng)

    # ---------- 长连接（WebSocket）方式：当前启用 ----------
    # 构建已绑定事件分发器的长连接客户端；事件回调注册复用 bot.py 里的分发器。
    ws_client = bot.build_ws_client()
    log.info("🚀 py-tiny-claw 已通过长连接（WebSocket）连接飞书，等待事件推送...")
    # start() 会阻塞当前线程：内部建立 WebSocket 连接、维持心跳，并在收到事件时
    # 调用注册好的回调；断线后由 SDK 自动重连，直到进程被终止。
    try:
        ws_client.start()
    except Exception as e:
        # 连接/运行异常（如凭证错误、网络不通）时退出并输出原因。
        sys.exit(f"长连接启动失败: {e}")

    # ---------- Webhook（HTTP 回调）方式：备用，当前注释停用 ----------
    # 切回 Webhook 时，取消下面注释并注释掉上面的长连接启动段：
    #
    # handler = make_webhook_handler(bot.get_event_dispatcher())
    # port = 48080
    # log.info("🚀 py-tiny-claw 飞书服务端已启动，正在监听 :%d 端口", port)
    # try:
    #     HTTPServer(("", port), handler).serve_forever()
    # except Exception as e:
    #     sys.exit(f"服务器启动失败: {e}")


# Python 直接运行本文件时执行 main()；被其他模块 import 时不会自动启动服务。
if __name__ == "__main__":
    main()
