"""
飞书机器人入口模块。

整体职责：
1. 读取飞书应用凭证（app_id / app_secret），构建飞书 SDK 客户端；
2. 注册「消息接收事件」回调，把用户在飞书里发的消息转成 Agent 的输入；
3. 用后台线程驱动 AgentEngine 运行，避免阻塞飞书的事件回调线程；
4. 通过 FeishuReporter 把引擎运行过程中的事件实时回发到对应的飞书会话。

为什么用环境变量而不是把密钥写死在代码里：
- app_secret 属于敏感凭证，写进代码一旦提交到 Git 就会泄露；
- 用环境变量可以让同一份代码在开发、测试、生产环境使用不同凭证，
  这也是 12-Factor App 推荐的配置管理方式。
"""

import json
import logging
import os
import sys
import threading

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    P2ImChatAccessEventBotP2pChatEnteredV1,
)

from internal.engine.loop import AgentEngine
# 注意：这里导入的是 Reporter 模块本身（文件内定义了 Reporter 抽象基类），
# 下面 FeishuReporter 通过继承 Reporter.Reporter 来实现接口契约。
from internal.engine import Reporter

# 模块级 logger：用 __name__ 作为名称，便于在日志里区分消息来自哪个模块。
log = logging.getLogger(__name__)


class FeishuBot:
    """飞书机器人：负责接收飞书事件并驱动 Agent 引擎。"""

    def __init__(self, eng: AgentEngine):
        # 从环境变量读取飞书自建应用的凭证。
        app_id = os.getenv("FEISHU_APP_ID")
        app_secret = os.getenv("FEISHU_APP_SECRET")

        # 凭证缺失时直接退出进程：
        # 没有凭证后续所有 API 调用都会失败，与其运行时报一堆鉴权错误，
        # 不如在启动阶段快速失败（fail-fast），并明确告诉用户缺什么配置。
        if not app_id or not app_secret:
            sys.exit("请设置 FEISHU_APP_ID 和 FEISHU_APP_SECRET")

        # 通过 builder 模式构建飞书客户端，内部封装了 token 获取、签名等细节。
        client = lark.Client.builder().app_id(app_id).app_secret(app_secret).build()
        self.client = client
        self.app_id = app_id
        self.app_secret = app_secret
        # 持有引擎实例，机器人本身不实现 Agent 逻辑，只做「飞书 <-> 引擎」的桥接。
        self.engine = eng

        # 引擎串行锁（互斥锁）：同一时刻只允许一次 engine.run 在电脑上运行。
        #
        # 背景：每条飞书消息都会在一个独立的后台线程里调用 engine.run，
        # 多个会话/多条消息并发进来时，会同时跑进引擎、同时操作工作区文件，
        # 前面分析过的并发覆盖、版本基线互相踩踏等问题就会出现。
        #
        # 这把锁挂在 bot 实例上，所有消息后台线程共享同一把：
        #   - 谁先 acquire 成功，谁才能进入 engine.run；
        #   - 其余线程阻塞在 acquire 上排队，等持锁线程 with 块退出后释放锁，再依次进入；
        #   - 用 with 上下文管理器包裹，即使引擎抛异常，锁也一定会被释放，不会死锁。
        #
        # 注意边界：threading.Lock 是「进程内」锁，只在当前这个 main 进程内有效。
        # 如果同时开了多个 main 进程（多开程序 / 多实例部署），这把锁挡不住跨进程并发；
        # 那种场景需要换成文件锁（跨进程互斥），见文末说明。
        self._engine_lock = threading.Lock()

    def get_event_dispatcher(self) -> lark.EventDispatcherHandler:
        """构建并返回飞书事件分发器（事件回调的注册中心）。

        ======================== 一、什么是「事件」 ========================
        飞书里发生的一件事（用户给机器人发消息、机器人被拉进群、撤回消息等）
        称为事件。每个事件有一个字符串编号（事件类型 event_type），例如
        im.message.receive_v1。程序只需要为关心的事件写好处理函数，飞书在事件
        发生时把数据推过来，SDK 再按编号找到对应函数调用。

        ======================== 二、事件是怎么一步步送进代码的 ========================
        第 1 步【后台订阅】：在飞书开放平台应用的「事件订阅」页面勾选要接收的事件，
             并开通对应权限。这一步在网页后台完成，代码里做不了。
        第 2 步【触发推送】：用户/机器人在飞书内做出动作（如发消息），飞书服务器
             生成一条事件，通过两种通道之一推送给本程序：
               - Webhook：飞书把事件 HTTP POST 到你配置的回调地址；
               - 长连接（WebSocket）：本程序主动和飞书保持一条长连接，事件沿连接下发。
        第 3 步【校验解密】：SDK 收到推送后，用 encrypt_key / verify_token 校验
             签名、解密内容，确认数据确实来自飞书、未被篡改。
        第 4 步【按编号分发】：SDK 读取事件体里的 header.event_type，在注册表里查
             这个编号绑定了哪个回调函数；查不到就忽略，查到就把事件对象作为参数
             调用该函数——这就是本方法里 register 完成的绑定关系。
        第 5 步【函数内处理】：回调函数（本代码为 on_message_receive）从 event 对象
             中取出需要的字段（会话 ID、正文等），执行业务逻辑。

        ======================== 三、收到的事件体长什么样（v2.0） ========================
        推过来的是一段 JSON，整体分三层：schema、header、event。本代码用的就是 v2.0：
        {
          "schema": "2.0",                    // 事件格式版本；无此字段即为 v1.0
          "header": {                          // 事件头：标识「这是哪一条事件」
            "event_id": "5e3702a8...",         // 事件唯一标识；重复推送时可凭它去重（幂等）
            "event_type": "im.message.receive_v1", // 事件编号，SDK 靠它分发到对应函数
            "create_time": "1608725989000",    // 事件发送时间戳（毫秒），近似发生时间
            "token": "rvaYgkND...",            // 即 Verification Token，用于校验
            "app_id": "cli_9f5343c...",        // 接收事件的应用 ID
            "tenant_key": "2ca1d211..."        // 租户 key，即企业标识
          },
          "event": {                           // 事件体：具体业务数据，不同事件字段不同
            // 消息事件里是 sender、message.chat_id、message.content 等；
            // 进群/退群事件里是 chat_id、operator、users 等。
          }
        }
        在 Python SDK 里，这段 JSON 被封装成强类型对象传入回调：
             event.header.event_type   对应上面的 header.event_type
             event.event               对应上面的 event（业务数据层）
        本代码取消息正文：event.event.message.content；取会话：event.event.message.chat_id。

        ======================== 四、飞书有哪些事件类型 ========================
        事件按业务域分组，编号前缀即业务域代码。下面列出机器人开发最常见的
        「消息与群组（im）」事件；其余业务域在表格末尾举例。

        【消息类 im.message.*】
          im.message.receive_v1            接收消息：机器人收到用户/其他机器人发来的消息
                                          （本代码注册并处理的就是这一个）
          im.message.message_read_v1      消息已读：用户阅读了机器人发出的单聊消息
          im.message.recalled_v1           撤回消息：消息被撤回
          im.message.reaction.created_v1  新增表情：有人给某条消息添加了表情回应（如点赞）
          im.message.reaction.deleted_v1 删除表情：有人取消了某条消息上的表情回应

        【群组与成员类 im.chat.*】
          im.chat.member.bot.added_v1      机器人进群：机器人被添加到群聊
          im.chat.member.bot.deleted_v1    机器人被移出群：机器人被移出群聊
          im.chat.member.user.added_v1     用户进群：有普通用户加入群聊（含话题群）
          im.chat.member.user.deleted_v1   用户出群：用户主动退群或被移出群聊
          im.chat.member.user.withdrawn_v1 撤销拉人：撤销把某用户拉进群的操作
          im.chat.disbanded_v1             群解散：群聊被解散
          im.chat.updated_v1               群配置修改：群主转移、群名称/头像/描述/权限等变更

        【其他业务域（举例，机器人较少订阅）】
          contact.*   通讯录：员工入职、离职、部门/姓名/岗位变更
          vc.*        视频会议：会议开始、结束、被邀请入会等
          calendar.*  日程：日程创建、修改、取消
          approval.*  审批：审批实例通过、驳回、撤销
          drive.* / sheet.* / doc.*  云文档：文件被分享、评论、编辑、记录变更
        说明：事件全集以飞书开放平台文档为准；具体能收到哪些事件，还取决于应用
        申请的权限范围。

        ======================== 五、本方法做了什么 ========================
        1. 拿到加密 key、校验 token，供第 3 步校验解密使用；
        2. 定义回调函数 on_message_receive：写清「收到消息后具体怎么做」；
        3. 把 im.message.receive_v1 事件和该函数绑定（注册）；
        4. build 出分发器对象返回，交给 SDK 在收到推送时按第 4 步分发。

        【注意】代码里 register 只是本地绑定函数；还必须去飞书后台「事件订阅」里
        勾选对应事件、开通权限，飞书才会真正推送。两边缺一边都收不到。

        为什么需要单独封装成方法：事件注册逻辑和业务运行逻辑分离，
        上层（HTTP 服务启动处）只需要拿到 dispatcher 挂到 webhook 路由上即可。
        """
        # 加密 key 和校验 token 用于飞书事件订阅的安全校验：
        # SDK 用它们验证推送确实来自飞书服务器，而不是他人伪造的请求；
        # 给默认空字符串是为了在本地未配置加密时也能正常构建
        # （具体是否启用取决于飞书后台配置）。
        encrypt_key = os.getenv("FEISHU_ENCRYPT_KEY", "")
        verify_token = os.getenv("FEISHU_VERIFY_TOKEN", "")

        def on_message_receive(event: P2ImMessageReceiveV1) -> None:
            """收到用户消息时的回调函数（闭包，可直接访问外层配置）。

            触发时机：事件编号 im.message.receive_v1（机器人收到用户/其他机器人消息）。

            参数 event 是 SDK 封装好的 v2.0 消息事件对象，对应事件体三层结构：
              event.header  事件头（event_id / event_type / create_time / token 等）；
              event.event   业务数据层，本条消息的具体信息，常用字段：
                  event.event.message.content      消息正文（JSON 字符串，形如 {"text":"..."}）
                  event.event.message.chat_id      消息所属会话 ID，回消息必须发回这里
                  event.event.message.message_type 消息类型（text / post / image ...）
                  event.event.message.sender        发送人信息（open_id / user_id / sender_type 等）
            """
            try:
                msg = event.event.message
                chat_id = msg.chat_id
                msg_type = msg.message_type
                raw_content = msg.content or ""

                # 入口第一行就打日志：用于判断 receive 事件到底有没有进到本处理器。
                # 若重启后发消息仍看不到这行，说明事件根本没推过来（后台订阅/权限问题），
                # 而不是 Agent 跑崩了。
                log.info("[Feishu] 收到消息 会话=%s 类型=%s 原始内容=%s",
                         chat_id, msg_type, raw_content)

                # 只处理纯文本消息；图片、富文本(post)、表情等先记录并跳过，
                # 避免按 {"text":"..."} 结构硬解析导致异常。
                if msg_type != "text":
                    log.warning("[Feishu] 暂不支持的消息类型 %s，已跳过该条消息", msg_type)
                    return

                # 用 json.loads 解析正文，比手动剥前缀/后缀更稳，能正确处理转义字符。
                try:
                    content_str = json.loads(raw_content).get("text", "")
                except Exception as e:
                    log.error("[Feishu] 文本消息内容解析失败: %s；原始内容=%s", e, raw_content)
                    return

                if not content_str.strip():
                    log.warning("[Feishu] 消息正文为空，已跳过")
                    return

                # 必须在后台线程运行 Agent：
                # 飞书事件回调有超时限制，若在回调线程里同步跑完整个 Agent
                # （可能涉及多轮模型请求和工具执行，耗时很长），飞书会判定投递失败并重推，
                # 导致同一条消息被重复处理。daemon=True 表示该线程为守护线程，
                # 主进程退出时不会被它阻塞。
                threading.Thread(
                    target=self.handle_agent_run,
                    args=(chat_id, content_str),
                    daemon=True,
                ).start()
            except Exception:
                # 兜底：把完整堆栈打出来。否则回调里抛的异常会被 SDK 静默吞掉，
                # 控制台只看到模糊的 handle message failed，无法定位原因。
                log.exception("[Feishu] on_message_receive 处理消息时发生异常")

        def on_p2p_chat_entered(event: P2ImChatAccessEventBotP2pChatEnteredV1) -> None:
            """用户进入与机器人的单聊会话时触发。

            事件编号：im.chat.access_event.bot_p2p_chat_entered_v1。

            为什么要注册这个处理器：
            后台订阅了该事件后，用户一打开和机器人的单聊，飞书就会推送它；
            如果分发器里没有为它登记处理器，SDK 找不到 processor 就会报
            "processor not found"。这里先登记一个处理器消除该报错，仅记录日志；
            若需要「进会话自动发欢迎语」，可在此取 event.event.chat_id 调用发消息逻辑。

            事件对象常用字段：
              event.event.chat_id      会话 ID
              event.event.operator_id  进入会话的用户标识（open_id / union_id / user_id）
            """
            chat_id = event.event.chat_id if event.event else None
            log.info("[Feishu] 用户进入机器人单聊会话: %s", chat_id)

        # 构建事件分发器并注册事件处理器，build 后交给 SDK 在收到 webhook 时分发。
        # # 飞书事件是怎么送到你代码里的
        #
        # 整个流程分 4 步：
        #
        # 1. 用户在飞书里给机器人发了一句话；
        # 2. 飞书服务器把这条消息打包，通过 webhook（或长连接）**推送**给你的程序；
        # 3. SDK 收到包，看里面的 `event_type`（事件编号），查一下「这个编号绑定了哪个函数」；
        # 4. 找到后调用那个函数，把消息内容作为参数传进去 —— 这就是你代码里的 `on_message_receive(event)`。
        #
        # >
        # > 没绑定的事件，SDK 收到也不会调用任何函数，等于你不关心这件事。
        #
        # 方法名逐段拆解（register_p2_im_message_receive_v1）：
        #   register  注册（把事件编号和处理函数绑定在一起）；
        #   p2        事件版本为 v2.0（飞书事件分 v1.0 / v2.0 两代，v1.0 用
        #             register_p1_customized_event("事件编号", 函数) 手动传字符串）；
        #   im        业务域：即时消息（instant messaging）；
        #   message   消息；
        #   receive   接收；
        #   v1        该事件自身的版本号。
        #
        # 它对应的真实事件类型编号为 im.message.receive_v1：
        # SDK 方法名用下划线，事件编号用点，写法不同但指同一个事件。
        # 注册后：SDK 一旦收到该事件，就自动调用上面的 on_message_receive(event)。
        # # 飞书到底有哪些事件
        # 事件先按**业务域**分大类，每个大类下面再分具体事件。你可以理解成飞书把不同业务做成了一个个「抽屉」。
        # ## 抽屉一：消息与群组（`im`，机器人最常用）
        # | 事件编号 | 通俗解释：什么时候触发 |
        # | --- | --- |
        # | `im.message.receive_v1` | **有人给机器人发了消息**（你代码现在只注册了这一个） |
        # | `im.message.message_read_v1` | 用户已经读了机器人发出的单聊消息（可用于「已读回执」） |
        # | `im.message.recalled_v1` | 有人撤回了一条消息 |
        # | `im.message.reaction.created_v1` | 有人给某条消息加了一个表情回应（如点👍） |
        # | `im.message.reaction.deleted_v1` | 有人把刚才的表情回应取消了 |
        # | `im.chat.member.bot.added_v1` | 机器人被拉进了一个群 |
        # | `im.chat.member.bot.deleted_v1` | 机器人被移出了一个群 |
        # | `im.chat.member.user.added_v1` | 有普通用户加入群聊 |
        # | `im.chat.member.user.deleted_v1` | 有普通用户离开群聊 |
        # ## 抽屉二：通讯录（`contact`）
        # 员工入职、离职、改姓名 / 部门、岗位变动等人事变更时触发。
        # ## 抽屉三：视频会议（`vc`）
        # 会议开始、结束、被邀请入会、会议结束有人离会等。
        # ## 抽屉四：日历（`calendar`）
        # 日程被创建、修改、取消。
        # ## 抽屉五：审批（`approval`）
        # 请假 / 报销等审批被通过、驳回、撤销。
        # ## 抽屉六：云文档（`drive`/`sheet`/`doc`）
        # 文件被分享、评论、编辑。
        # >
        # > 真实开发时，**以飞书开放平台文档里的事件清单为准**，不用死记；不同应用能收到哪些事件，还取决于你申请了哪些权限。
        handler = (
            lark.EventDispatcherHandler.builder(encrypt_key, verify_token)
            .register_p2_im_message_receive_v1(on_message_receive)
            # 注册「用户进入机器人单聊会话」处理器，消除 processor not found 报错。
            .register_p2_im_chat_access_event_bot_p2p_chat_entered_v1(on_p2p_chat_entered)
            .build()
        )
        return handler

    def build_ws_client(self) -> lark.ws.Client:
        """构建长连接（WebSocket）客户端，对应飞书后台「使用长连接接收事件」模式。

        两种接收事件方式的区别：
        - Webhook（HTTP 回调）：需要一个公网可达的回调地址，由飞书服务器主动 POST
          过来；本机开发必须配内网穿透，且要通过 url_verification 挑战校验。
        - 长连接（WebSocket）：由本程序主动连接飞书服务器并保持一条长连接，
          事件沿连接下发；不需要公网地址、不需要配置回调 URL，也不触发挑战校验，
          本地开发直接可用（飞书后台默认推荐此方式）。

        事件回调注册完全复用 get_event_dispatcher()：连接方式从 webhook 换成
        长连接，「收到 im.message.receive_v1 调用 on_message_receive」的绑定关系不变。

        :return: 已绑定事件分发器的长连接客户端，调用其 start() 后阻塞运行。
        """
        dispatcher = self.get_event_dispatcher()
        return lark.ws.Client(
            app_id=self.app_id,
            app_secret=self.app_secret,
            # event_handler：事件分发器，内部登记了「哪个事件 → 哪个回调函数」。
            event_handler=dispatcher,
            # auto_reconnect=True：连接断线后 SDK 自动重连（默认即为 True）。
            auto_reconnect=True,
        )

    def handle_agent_run(self, chat_id: str, prompt: str):
        """在后台线程中执行一次完整的 Agent 运行。

        每次运行都新建一个 FeishuReporter：它绑定当前 chat_id，
        确保引擎事件回发到触发本次运行的那个会话，避免多会话串消息。

        串行规则：进入本方法后先抢引擎串行锁，只有拿到锁的线程才能跑 engine.run；
        拿不到锁的线程在此阻塞排队，从而保证同一时刻只有一个 Agent 在运行。
        """
        reporter = FeishuReporter(client=self.client, chat_id=chat_id)
        # 抢锁前先记一条日志：能区分"线程在排队等锁"和"已经进入引擎"两种状态。
        log.info("[Engine] 会话 %s 正在等待运行锁...", chat_id)
        # with 语句等价于：进入前 self._engine_lock.acquire()，退出时（含异常）自动 release()。
        # 临界区 = 一整段 engine.run（可能多轮思考 + 工具调用，耗时较长），
        # 锁的粒度是"一次完整的 Agent 运行"，而不是单次工具调用。
        with self._engine_lock:
            log.info("[Engine] 已取得运行锁，开始处理会话 %s", chat_id)
            try:
                # 把 reporter 注入引擎，引擎在关键节点回调它的 on_xxx 方法。
                self.engine.run(prompt, reporter)
            except Exception as e:
                # 兜底捕获：任何未预期的异常都要通知用户，
                # 否则后台线程静默崩溃，飞书侧只会看到机器人「没反应」，无法排查。
                reporter.send_msg(f"❌ Agent 运行崩溃: {e}")
                # 同时把完整堆栈打到控制台，便于定位根因。
                log.exception("[Engine] 会话 %s 运行异常", chat_id)
            finally:
                log.info("[Engine] 会话 %s 运行结束，释放运行锁", chat_id)


class FeishuReporter(Reporter.Reporter):
    """把引擎的关键事件转发到飞书群聊（实现 engine.Reporter 接口）。

    这就是观察者模式的「具体观察者」：引擎只认识抽象 Reporter，
    而这里决定每个事件具体发什么内容、用什么格式发到飞书。
    """

    def __init__(self, client: lark.Client, chat_id: str):
        self.client = client  # 复用机器人的飞书客户端，避免重复构建和重复鉴权。
        self.chat_id = chat_id  # 绑定目标会话，保证消息发回正确的聊天窗口。

    def send_msg(self, text: str):
        """最底层的发消息方法，所有 on_xxx 回调最终都复用它。

        抽成公共方法的原因：飞书发文本消息的请求结构固定，
        统一封装后各事件方法只需关心「发什么文字」，不用重复写请求构建代码。
        """
        # 飞书要求文本消息 content 是 JSON 字符串：{"text": "正文"}。
        # ensure_ascii=False 保证中文直接以 UTF-8 输出，而不是转成 \uXXXX 转义序列，
        # 否则虽然飞书也能解析，但可读性差且可能增加体积。
        text_content = {"text": text}
        content_str = json.dumps(text_content, ensure_ascii=False)

        # 构建发送消息请求：
        # - receive_id_type：说明下面 receive_id 的 ID 类型，决定 ID 按哪种口径解释。
        #   常见取值：
        #     chat_id  —— 会话 ID（oc_ 开头），消息发到指定群聊/单聊窗口，本代码用这个；
        #     open_id  —— 用户在本应用下的身份标识（ou_ 开头），用于给某个用户发私聊；
        #                 它是「应用维度」的：同一个人在不同应用下 open_id 不同，起隐私隔离作用；
        #     union_id —— 跨应用标识（on_ 开头），同一企业下同一开发者的多个应用可据此识别同一人；
        #     user_id  —— 企业内部用户 ID，管理员体系内标识用户，需额外权限；
        #     email    —— 按用户邮箱发消息。
        # - receive_id：目标 ID，具体填什么由上面的类型决定；
        # - msg_type("text")：消息类型为纯文本；
        # - content：上面序列化好的消息体。
        msg_req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(self.chat_id)
                .msg_type("text")
                .content(content_str)
                .build()
            )
            .build()
        )
        # 真正发起 HTTP 请求（SDK 内部处理鉴权 token 和重试）。
        self.client.im.v1.message.create(msg_req)

    def on_thinking(self):
        # 思考阶段没有正文，给一个明确的状态提示，避免用户误以为机器人卡死。
        self.send_msg("🤔 模型正在慢思考 (Thinking)...")

    def on_tool_call(self, tool_name: str, args: str):
        # 用 Markdown 风格加粗和反引号突出工具名和参数，
        # 让用户在执行前就能看到 Agent 准备做什么（可审计、可及时发现危险操作）。
        self.send_msg(f"🛠️ **正在执行工具**：`{tool_name}`\n参数：`{args}`")

    def on_tool_result(self, tool_name: str, result: str, is_error: bool):
        if is_error:
            # 失败时把错误输出完整回传，方便用户/开发者直接定位根因。
            self.send_msg(f"⚠️ **执行报错** ({tool_name})：\n{result}")
        else:
            # 成功时不回传全部 result：工具输出可能非常长（如读整个文件），
            # 刷屏会淹没有效信息，最终结论由 on_message 统一给出。
            self.send_msg(f"✅ **执行成功** ({tool_name})")

    def on_message(self, content: str):
        # 模型的最终面向用户回复，原样发送到会话。
        self.send_msg(content)
