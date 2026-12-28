# 架构与 API 约定

## 模块与数据流

```text
QQ WebSocket → 有界队列 / 去重 → 群权限与命令 → A2S / 外部接口
                                            ↓
                                    原版正文 / 统一脱敏
                                            ↓
                                 原生 Markdown + keyboard / PNG

浏览器 → 密码请求头 → config API → 校验 / 版本冲突检查 / 原子保存
                                            ↓
                                 新业务配置与客户端即时替换
```

- `config.py`：Pydantic 配置与环境变量；QQ 凭据和页面密码只在 Settings。
- `config_store.py`：SHA-256 文件 revision、串行保存、同目录临时文件、fsync / os.replace。
- `web.py`、`static/`：独立配置页与受保护 API，移除 AstrBot Page Bridge。
- `app.py`：事件过滤、去重、队列、配置快照、指令编排和回复。
- `services/query.py`：DNS 固定、私网策略、异步 A2S INFO / PLAYER。
- `services/queries.py`：单服、总览、临时地址和 CLI 共用地图 / 语音编排。
- `integrations/`：地图、黑盒、面板与 Source RCON。
- `services/management.py`：管理员权限、RCON 直接执行、重启确认与闪传会话、去重后的操作及审计。
- `cards/`：领域结果转原版正文；Markdown / PNG 均使用相同正文和脱敏。原生排版只修饰现有正文，保留标题、字段、分区和原有文字；在转义前按渲染字节预算分页，避免截断转义符或样式。
- `qq/`：Token、OpenAPI、WS 状态机、被动回复序号、平台拒绝回退。
- `runtime.py`：QQ 与外部 HTTP 会话、配置页、worker、网关及关闭流程。

## QQ 官方协议

保持 `GROUP_AND_C2C_EVENT = 1 << 25`，同时处理 `GROUP_AT_MESSAGE_CREATE` 与 `GROUP_MESSAGE_CREATE`。后者要求 QQ 端开启“接收所有消息”。普通聊天在入队前过滤；会话等待期间仅将同群同成员的后续输入交给该会话。群 OpenID、成员 OpenID 均为字符串，不能用群号 / QQ 号替代。

未配置群只允许“获取群ID”这一个引导指令。配置群按配置列表隔离；不能跨群使用管理员身份或服务器。相同群与消息 ID 跨事件去重 10 分钟，缓存最多 4096 项；队列默认 100 项、2 个 worker。队列满时让网关恢复补发，业务不阻塞心跳。

“获取用户ID”无参数时返回发送者的 member_openid，追加单个 @ 成员时返回目标 OpenID。保留群消息 mentions 中的成员标识和名称，以 member_openid、user_openid、id 的顺序兼容读取；通过消息中的完整 `<@openid>` / `<@!openid>` 或 `<qqbot-at-user id="openid" />` 标记匹配，有结构化信息时优先使用对应成员 OpenID。显示为 `@昵称` 时仅匹配本条事件的 mentions，不按昵称跨消息查人。多目标、同名歧义、已标记的机器人 / 全体成员或无法识别的参数只回复用法提示，不回退到发送者 ID。没有 mentions 的旧事件兼容读取单个完整标记。两种群事件均支持，未配置群仍不执行；返回的 ID 不会自动加入管理员列表。

Token 接口 `POST https://api.bot.qq.com/app/getAppAccessToken` 使用 appId / clientSecret；REST 使用 `Authorization: QQBot {access_token}`，`GET /gateway` 获取网关。保留 Hello、Identify、Heartbeat / ACK、READY、Resume、Reconnect、Invalid Session、退避重连。

查询结果、服务器列表和帮助默认使用 `msg_type=2`，由现有正文生成原生 Markdown 标题、字段和分区。ID、未配置、错误及管理操作提示使用 `msg_type=0` 普通文本，不加标题或加粗；离线单服在 Markdown 模式下使用简短卡片及查询按钮。有按钮时，`markdown.content` 和 `keyboard.content` 在同一次 `POST /v2/groups/{group_openid}/messages` 中发送，分页时按钮仅附在最后一页。游戏连接按钮统一由 connect_base_url/address 生成，不支持单服 URL 覆盖，不依赖共享“当前服务器”。

连接按钮每行最多 2 个，每张卡片最多 5 行、10 个。服务器列表超过 10 台时按配置顺序分卡片发送；指定页码仍每页 6 台。

单服在线查询标题只显示真实服务器名，不加 Emoji 或“服务器:”前缀；已保存服务器和临时查询都将游戏连接地址放在顶部，与地图、人数、延迟使用同一个引用块。在线、离线、PNG 与普通文字回退共用 server_text 的地址行，地址来自 ServerStatus.address，保留原游戏域名 / IP 与端口，不使用解析后的内部 IP、管理接口或跳转网页 URL；缺少地址时省略该行。离线 Markdown 卡片也保留顶部地址引用。游戏按钮使用“🎮 进入服务器”，缺少链接时使用“🎮 连接指令”。Emoji 属于按钮文字；QQ 公开接口未提供替换客户端自带链接图标的字段，客户端可能仍显示链接标记。

在线玩家在 Markdown 格式层转换为连续引用，条目间仅换行，保留脱敏昵称和在线时长；长名单分页后继承引用上下文。玩家文本仍完整转义，无人和名单不可用提示也使用引用并区别含义；连接指令和链接不归入玩家引用。PNG 和普通文字继续使用原正文。

语音查询的在线成员使用紧凑无序列表，分页后继续使用列表样式。仅保留名单原文的列表标记，昵称继续转义、清理控制字符并显示原名；人数、无人在线和昵称获取失败提示沿用原样，PNG 和普通文字使用原正文。

群配置的 `show_overview_header` 默认为 `true`，旧配置无需迁移。综合查询默认显示标题，服务器在线数量与总人数放在同一个引用块中。关闭后，统一正文省略这三行，Markdown、PNG 和普通文字回退直接从第一台服务器开始。每台在线服务器下的人数（含可用的语音人数）与地图名称使用同一个紧凑无序列表，服务器名保留加粗分区标题。分页后保留列表上下文，离线服务器仅保留状态提示，转义规则沿用。

群配置的 `show_overview_server_label` 默认也为 `true`，与顶部概览开关相互独立。关闭时，`overview_text` 只在 A2S INFO 成功且清理后有可显示名称时省略配置快捷名的方括号前缀。离线、超时和无名称的条目保留标识。Markdown 在分页前根据缩进的人数行定位上一行的服务器标题，即使标题和人数分在两页也能保留加粗。PNG 和文字回退共用同一正文，查询按钮仍从原群配置生成。

群配置的 `compact_overview` 默认关闭，与上述两个开关独立。开启后，在线服用加粗标题和一行详情，离线服只有标题。每次按全部在线服计算游戏人数列宽，以 U+2007 补齐数字，随后直接显示分隔点和地图，省略语音列。紧凑模式地图宽度为 28，普通模式为 40，服名宽度均为 20，超长追加 `...`。

地图接口返回纯文本，没有独立的战役和章节字段。两种综合查询都只取首个 `|` 前的内容，保留自定义标题中的中点、冒号等标点。紧凑模式遇到不可显示的名称时回退到地图代码，两者都不可用时显示“未知地图”。单服查询继续使用完整地图文本。

紧凑正文生成时同步记录标题和详情所在行。Markdown 根据原始行号保留加粗和单换行，跨页时沿用已计算的列宽。普通文字回退使用对应页原文。PNG 使用相同的详情字段按字体像素宽度定位，单独绘制游戏人数图标，避免系统字体缺字。字节预算、末页键盘、查询和去重逻辑沿用原流程。

ServerConfig 的可选 voice_connect_url 保存该服语音邀请链接，仅接受不含账号密码、空白或控制字符的 HTTP(S) URL，保留查询参数与片段，最多 512 字节。单服视图将其转换为 CardLink“🎧 进入语音”，应用层合并游戏连接按钮与语音链接按钮，在同一张卡片底部发送，按钮使用不同 ID。地址匹配到本群配置的 connect 查询沿用该服链接；未配置目标不使用其他服务器的链接。关闭按钮或平台明确拒绝时以链接文字补充；PNG 与离线普通文本也保留该入口。

PNG 通过 files 接口上传获得 file_info，再以 `msg_type=7` 被动发送，补充文字使用普通文本。原消息 ID 为 d.id，每次发送递增 msg_seq，最多 5 次；原生正文按转义和排版后的 UTF-8 字节分页，普通文本直接按 UTF-8 字节分页。平台明确拒绝按钮或 Markdown 才降级，普通文本降级使用保留的原正文并说明原因；降级不再尝试卡片，不重新执行业务。网络结果不确定时不盲目重发。

正文采用上游字段、标点和时长；外部名称清理控制字符并转义 Markdown。圆括号保留，方括号使用实体，不生成 QQ 公式分隔符。去掉产品说明、快捷名说明及统计页脚；保留真实故障提示。详见 [原版对照](parity.md)。

## 配置与热更新

`GET /api/config` 返回 config 和 revision；`POST /api/config` 提交相同结构。两个接口均要求 `X-Config-Password`，服务器使用环境变量 `L4D2_WEB_PASSWORD` 直接比较。浏览器只在 localStorage 保存原密码；退出删除它，不生成 JWT、Cookie 或服务端会话。无密码时不开放 API，静态登录页不含配置数据。

所有 `/api/` 路径共享按连接来源 IP 分桶的错误密码限流。每桶初始及最大容量为 5，每 60 秒恢复 1 个令牌；错误或缺失密码扣 1 个，正确密码不扣，也不清空错误记录。桶空时先返回 429，不继续比较密码或执行配置读写，避免仍能通过响应识别正确猜测；响应携带向上取整的 `Retry-After` 秒数和中文提示，拒绝请求不延长等待。静态资源不计入额度。前端显示服务端等待提示，429 不删除此前保存的密码。

令牌桶使用进程内单调时钟，无后台计时任务；检查和扣减之间无 await，并发请求共享同一额度。缓存最多 4096 个来源，闲置 300 秒后清理；缓存满时暂时拒绝新来源，保留已有来源的限额。服务重启会清空记录，多实例不共享额度。仅使用连接对端 IP，不信任 `Forwarded` / `X-Forwarded-For` / `X-Real-IP`；代理后的客户端会共享代理 IP 的桶。

QQ AppID / AppSecret 不进入 AppConfig、磁盘业务配置或 Web API。黑盒凭据、每服 RCON 密码、面板凭据由配置页管理；RCON 与面板只读取直接配置的 rcon_password / panel_token，已删除环境变量引用字段及解析逻辑。单服 connect_url 字段及覆盖逻辑也已删除。读取旧文件时仅丢弃这三项废弃字段，保存后不再写出它们。API 使用 no-store，错误不输出敏感输入，访问日志不记录请求头或正文。

保存先完成 Pydantic 校验，再检查文件 revision；冲突返回 409。临时文件以 0600 创建，在同目录原子替换，Docker 必须挂载可写目录，不能使用只读的单文件 bind mount。

群配置的 `overview_aliases` 默认为 `[]`。配置文件和 API 均接受字符串数组或中英文逗号分隔的字符串。保存时去掉首尾空白和空项，忽略大小写去重，按首次出现的顺序和写法存为数组。固定指令“综合查询”不重复存储。校验复用内置指令解析器，并保留管理会话使用的“确认”“全部”和数字序号。以“查询”开头的别名只有在目标不匹配本群服务器名或别名时才可用。

群消息过滤、路由、查询去重和执行都按当前群解析别名。去掉原有的机器人提及、前导斜杠及首尾空白后整条匹配，命中即按 `CommandKind.OVERVIEW` 处理，与“综合查询”共用冷却和按钮。待确认的管理会话仍优先处理后续输入。

群配置的 `direct_server_query` 默认关闭，旧文件缺少该字段时行为不变。开启后，`parse_command` 在内置指令和综合查询别名均未命中时，才将清理后的整条消息交给 `match_server`。只匹配本群配置的 `name` 或 `aliases`，忽略大小写和全部空白，要求恰好命中一台服务器。匹配后直接生成 `CommandKind.QUERY`，不把服名重新解析成指令。未知目标的“设置”“重启”等指令仍走原有过滤逻辑。

直接查询和显式查询共用事件队列、单服地址冷却、卡片和刷新按钮。管理会话仍按群和成员隔离，等待重启确认或闪传选择时，即使“确认”、序号或“全部”恰好也是服名，回复也由会话处理，不受查询冷却影响。

每群通过 admin_openids 配置管理员权限，admin_remarks 按成员 OpenID 保存可选备注，最多 80 个字符。备注仅保留管理员列表内的非空项，旧配置缺少该字段时默认为空。配置页逐行编辑 ID 对应的备注，删除管理员时同步清理备注；权限判断仍使用 admin_openids。

运行时替换 ApplicationResources。每条命令持有自己的配置 / 客户端快照，在途查询完成后再关闭旧缓存；新命令立即使用新配置。地图 API 或黑盒凭据改变后创建新客户端，缓存不会跨接口混用。配置变化清除待确认管理会话。

## 查询与外部 API

所有网络操作有超时。外部 API 使用独立于 QQ 的共享 aiohttp 会话，有并发上限和 1 MiB 响应上限，拒绝重定向，不输出响应体或凭据。缓存有 TTL、容量上限、并发合并和显式关闭。

A2S 区分 INFO 失败、PLAYER 失败和真正空名单。players=None 为未知；空 tuple 为已确认的空名单。人数以 INFO 为准，不使用名单长度替代。临时地址在 DNS 解析后检查所有结果并固定实际 IP，默认仅公网；配置服为维护者信任的地址，可访问私网。

地图统一使用 `GET {map_name_url}/{map_code}`，2 秒超时，UTF-8 文本，成功缓存 3600 秒；失败不缓存并返回原代码。同客户端服务所有群、单服、总览和临时 connect；CLI 也使用相同 QueryCoordinator / MapNameClient。

黑盒沿用上游频道、房间 API 和 token 请求头。频道人数实时查询；昵称缓存 600 秒、每页 100、最多 20 页。语音昵称不参与 safe_mode 脱敏，Markdown 与 PNG 均显示原名，仅清理控制字符和限制长度；safe_mode 只作用于游戏玩家名。成功响应的 result 对象中 user_ids 缺失或为 null 时，按上游空频道语义处理；错误状态、非对象 result 和其他非法名单类型仍报错，不伪装成零人。昵称失败仍保留真实人数。

语音查询支持“语音XX”“查询XX语音”“XX语音”，XX 按本群服务器名或别名精确匹配，忽略空白和大小写。“查询XX语音”优先识别为语音查询；未匹配服务器的消息不入队、不回复。

面板沿用 `POST /download/link/parse`（JSON url）与 `POST /download/add`（表单 url / filename / referer），使用该服 `Authorization: Bearer {token}`。解析与添加分别 60 / 30 秒，无自动重试。只接受面板标记支持且扩展名为 .vpk/.zip/.rar/.7z 的文件，文件名去路径、清理控制字符。

Source RCON 使用 TCP，认证后才发送指令，检查包大小、请求 ID 和结束标记，合并分包结果并限制响应量，总超时 15 秒。_restart 在成功写入后返回原版发送文案，不把发送失败报告成重启成功。

RCON 回复先合并全部协议包，再遮蔽服务器密码，按完整脱敏回复的 Unicode 字符数（Python `len`，中文每字计 1，含结果前缀、空格和换行）选择呈现：不超过 200 个字符只发一条普通文字，超过时将完整结果编码为 UTF-8 TXT，只发一个 `msg_type=7` 文件卡片。RCON 独立使用 200 字符阈值；普通文字仍按原有 3500 个 UTF-8 字节分段，普通查询或 Markdown 分页不变。空结果沿用无文本响应提示。

TXT 固定使用安全文件名 `rcon-result.txt`，通过官方 `POST /v2/groups/{group_openid}/files` 的 `file_type=4`、`file_name`、Base64 `file_data` 在内存直接上传；`srv_send_msg=false`，取得 `file_info` 后再使用原被动回复的 `msg_id` 与递增 `msg_seq` 发送。应用额外限制 TXT 为 1 MiB，低于官方直接上传的 5M 限制；现有 RCON 正文上限仍为 256 KiB。不落盘、不上传公开 URL、不记录正文或凭据。文件失败只记录阶段及异常类型并尝试一条简短通知，发送超时时明确状态未确认，不回退成多条正文，不重新执行或重放 RCON。接口依据：[官方群文件上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_files.post.html)（2026-10-09 更新）。

## 管理会话

会话键为 group_openid + member_openid，最多 64 个、30 秒过期。等待期间其他输入取消操作；新的管理请求替换本成员会话。超时通知复用原被动回复上下文，关闭时取消定时器和任务。

RCON / 重启要求本群 admin_openids 与完整精确服务器名 / 别名。“设置”指令通过权限、目标、指令格式和凭据校验后直接执行，不创建确认会话；“重启”仍需明确确认。两条路径共用执行、审计与密码回显遮蔽逻辑，并在剩余处理预算不足时取消执行。闪传先选本群有面板凭据的服务器，解析后列出文件，选择序号 / 多选 / 全部即确认提交。会话后续操作执行前重新核对权限和配置，配置变化停止尚未提交的任务。

任务提交受命令剩余处理预算限制，保留回复时间；已提交、失败、未提交分别如实汇总，状态不明确的 POST 不自动重试。审计记录动作和摘要标识，不记录命令正文、凭据或完整 OpenID。

## 协议依据

- [上游源码与归属](../NOTICE.md)
- [QQ 访问凭证](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)
- [QQ 群消息事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)
- [QQ 官方 Node.js SDK 群消息 mentions 字段](https://github.com/tencent-connect/qqbot-nodejs/blob/429a0f1b798f3b0fcef3679e207dbc0469a1df2d/src/protocol/types.ts#L269-L293)（2026-10-22 核对）
- [QQ 官方 @ 文本格式](https://github.com/tencent-connect/bot-docs/blob/645787a/docs/develop/api-v2/server-inter/message/trans/text-chain.md)
- [QQ 群消息发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)
- [QQ Markdown 格式与自定义正文](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/type/markdown.html)
- [QQ Markdown / 按钮](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/msg-btn.html)

## 查询刷新指令按钮

综合卡每服人数行增加 👥，保留地图无序列表，顶部汇总按群设置显示。单服在线玩家、无玩家和名单不可用提示使用视觉 Markdown 引用，续页继续引用并保留清理、转义、脱敏和时长；不是 message_reference 消息引用。离线单服在 Markdown 模式下也发送简短卡片，其他错误/提示仍为普通文字。

综合卡末页附有人服务器快捷查询按钮和独立一行“再次查询”（综合查询）；单服末页追加“🌐 综合查询”（综合查询）和“🔍 再次查询”（该服查询选择器）。按钮为 action.type=2、enter=true、reply=false、permission.type=2，data 不包含显示 emoji 或前导 /。名称/别名必须经过现有解析器与原 ServerConfig 的往返校验；没有可用查询选择器时使用该地址的既有 connect 指令。每张卡片独立构造目标，不使用共享当前服务器。旧卡片按点击时的当前群配置解析普通指令，不承诺跨配置更名或名称重用仍绑定旧实体。

沿用连接按钮开关、每行 2 个/最多 10 个及仅末页附键盘的规则；平台明确拒绝后保留可复制指令，不重新查询。QQ 群接口对 enter 的字段描述与示例矛盾，群聊自动发送效果尚未真实验证，本实现不改用回调事件。

重复保护放在现有群消息 worker：同群、同成员、同类查询和规范化目标，查询进行中或完成后 2 秒内直接略过重复请求，不重复查询或回复。最近记录最多 4096 个，过期惰性清理；不同目标、成员、群不互相抑制，管理会话及其他命令沿用原路径。按钮消息与手输相同，二者使用同一保护。

综合卡的快捷目标从原配置与对应查询结果配对筛选，只包含 INFO 查询成功且报告人数大于 0 的服务器，保留配置顺序；不把数组序号当成服号，不用截断后的 A2S 名称选服。查询按钮每行 2 个，末行仅“再次查询”，最多 8 台加 1 个刷新按钮（5 行）。超过 8 台时保留全部正文并明确提示快捷按钮仅显示前 8 台，其余请手动发送查询命令；长正文仍按现有字节预算分页，全部按钮只附最后一页。长按钮标签显示省略号，data 保留完整选择器。
