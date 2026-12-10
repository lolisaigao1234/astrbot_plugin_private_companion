# 第三方扩展开发规范

本文面向安装陪伴插件的第三方插件作者，说明可依赖的扩展入口、外部记忆接入方式与兼容要求。

## 扩展边界

第三方扩展以独立 AstrBot 插件运行，使用 AstrBot 支持的 Star 生命周期及宿主 API。陪伴插件不要求第三方继承其内部类、写入其 SQLite 表或复制内置模块目录。

目前本文覆盖的稳定第三方接口是 `extension_api` 上的外部记忆 Provider，版本为 `companion.external-memory.v1`。应先检查版本标识，再调用对应方法；未在本文或专门接口文档中列出的内部模块、注册表、HTTP 路由和数据库结构均不构成兼容承诺。随包内置的 Content、Image、Screen、Reality、Together、Game、Live 是陪伴插件自身的模块管理单元，不是第三方注册扩展的通用入口。

## 获取并注册记忆 Provider

在第三方插件完成初始化后，从 AstrBot 已加载插件中按插件目录名精确查找陪伴插件，并读取其 `extension_api`。避免用显示名或子串匹配，也不要缓存跨重载实例：宿主重载后应重新发现 API 并重新注册。

```python
COMPANION_PLUGIN_ID = "astrbot_plugin_private_companion"
MEMORY_API_VERSION = "companion.external-memory.v1"

async def initialize(self):
    for star in self.context.get_all_stars():
        plugin_id = (getattr(star, "root_dir_name", None)
                     or getattr(star, "name", None))
        if plugin_id != COMPANION_PLUGIN_ID or not getattr(star, "activated", False):
            continue

        api = getattr(getattr(star, "star_cls", None), "extension_api", None)
        if getattr(api, "memory_provider_api_version", None) != MEMORY_API_VERSION:
            continue

        self._companion_api = api
        self._memory_registration = api.register_memory_provider(
            "example.memory",
            plugin=self,
            display_name="Example Memory",
            read=self.read_memory,
            write=self.write_memory,
            summary=self.memory_summary,
            is_active=lambda: self.memory_enabled,
            priority=0,
            timeout_seconds=5.0,
        )
        break

async def terminate(self):
    api = getattr(self, "_companion_api", None)
    token = getattr(self, "_memory_registration", None)
    if api is not None and token is not None:
        api.unregister_memory_provider(token)
    self._companion_api = None
    self._memory_registration = None
```

如果陪伴插件尚未加载或接口版本不匹配，第三方插件应继续正常工作，并可在宿主提供的后续生命周期时机重新发现。注册令牌只用于注销，不应持久化或暴露给用户。

完整字段、回调返回值、选择优先级和失败语义见[外部记忆 Provider 接口](external-memory-provider.md)。

## 实验接口：B 站自主浏览

B 站扩展在定时浏览时调用以下两个异步接口。两个接口均在试用，暂不在版本兼容承诺范围内。调用时需要能确定唯一的已绑定私聊窗口，且该窗口仍授权角色开展生活活动。

- `await extension_api.search_keywords()` 返回最多四个搜索词：按权重从高到低，从最多三个不同主题里各取一个最强的话题兴趣，主题不足三个时由尚无主题的话题种子兴趣补足（每个各算一项）；再加一个探索词（如有），优先在剩下的尚无主题的话题种子兴趣之间每小时轮换，否则取她最久没有观看过的其余主题里最强的话题（最近观看中没出现过的主题算最久）；两者都没有时，在已淡出的种子兴趣之间轮换（初始兴趣不会被忘记）。任意两个词不属于同一主题；创作者名称从不作为搜索词，创作者通过关注进入她的动态；其余已淡出的兴趣和休息中主题的兴趣不参与。扩展从列表里随机选一个词搜索，列表为空时可使用自身配置的种子词。
- `await extension_api.decide_skim(candidates)` 让该角色根据自己的档案、近期兴趣和预览资料决定是否观看。每个候选字典含 BV 号 `id`、`title`、`uploader`、`description`、字符串列表 `tags`、时长（秒）`duration`、来源 `source`（`rcmd` 或 `search`）、至多 4000 字的 `transcript` 及其类型 `transcript_kind`（`subtitles` 或 `ai_summary`，无文本时两者均为 `None`），以及按时间排序的至多 8 张 JPEG 字节串 `frames`。支持图片的模型同时参考预览帧。近期兴趣不含休息中主题的话题和创作者，提示词会列出休息中的主题，让她这次不要选属于这些主题的视频；候选本身不做分类或过滤，选择仍由她决定。

每批最多 20 个候选，BV 号必须唯一。单帧最大 256 KiB，一批图片合计最大 8 MiB。决定形如 `{"pick": "BV1xx411c7mD", "reason": "想听听不同屋檐。"}`，角色也可返回 `pick=None` 和简短原因。窗口不明确或失去授权时，两个接口分别返回空词表和 `{"pick": None, "reason": ""}`。无效候选或无法确认的模型结果也返回空选择。浏览选择本身不会记录为已观看。

## 实验接口：记录 B 站分 P 观看

`await extension_api.react(watch_notes, video_meta)` 由 B 站扩展在看完整个分 P 后调用。观看笔记上限为 65,536 个字符，标题合并空白后最多保留 200 个字符，缺失时使用 BV 号。这个接口仍在试用，暂不在版本兼容承诺范围内。

`watch_notes` 是第三方视频的客观观看笔记。`video_meta` 包含 BV 号 `bvid`、从 1 开始的分 P 号 `page`、标题 `title`、作者 `uploader` 和 `uploader_mid`、以秒计的 `duration`、标签列表 `tags`、视频页 `url` 和来源 `source`（`browse` 或 `chat`）。

```python
reply = await api.react(watch_notes, video_meta, unified_msg_origin=event.unified_msg_origin)
# {"reaction": "我想把最后那段雨声留给下个晴天。", "like": True, "favorite": True, "follow": False}
```

陪伴插件用当前角色的档案写第一人称感想，三个布尔值分别表示她是否想点赞、收藏和关注作者。B 站扩展负责执行。角色生活必须开启并已授权。每个角色按 BV 号和分 P 号记录一次已完成的 `video_watch`，重复上报返回原感想和决定。在原窗口重复上报会用相同记忆 ID 再次推送，可补写上次未送达的感想。角色感想作为自己的生活事件经 `persona_life` 推送给已接入的记忆插件。

聊天观看（`source="chat"`）必须用关键字参数 `unified_msg_origin` 传入原始事件的私聊标识；该标识只用于路由，不传给模型。未知窗口、群聊和缺少来源的观看不会进入私聊生活记录。自主浏览（`source="browse"`）仍使用两个位置参数，要求宿主只有一个已绑定的私聊窗口。归属不明确或模型无法给出感想时，调用方可保留客观观看笔记并跳过账号操作。

角色从感想里提取自己喜欢的话题，以及对视频作者的兴趣。观看记录和兴趣证据在同一事务中保存。有 `uploader_mid` 时按账号累计证据，作者改名后显示新名字。缺少 MID 时按名字匹配，同名账号有多个时，证据单独保存在名字下。生活设置中的「角色的初始兴趣」（`role.life.interest_seeds`）每行接受一个话题，创作者写作 `creator:名字`，留空可关闭种子。每条新证据把兴趣强度向 1 推进一段（新强度 = 旧强度 + (1 − 旧强度) × 证据强度 × 0.3），反复出现的兴趣排在只出现一次的兴趣之前，但强度不会达到 1。之后每周权重衰减 10%，连续 30 天没有证据的兴趣会淡出聊天背景。初始兴趣同样会衰减，但只要仍在设置中就不会被移除。话题最多保留 30 个，创作者最多 10 个，超出时只淘汰同一类中最弱的非初始兴趣。感想还会为视频选一个主主题（`main_theme`），并为每个话题标注主题，取值固定为 food、games、acgn、vtuber、music、tech、science、travel、vlog、sports、film、other，也接受对应的中文名，列表外的值按 other 处理，话题未给主题时保留原主题。每条观看记录保存主主题，创作者跟随她最近一次观看其作品时的主主题。每个主题最多保留 8 个话题，满了只淘汰本主题中最弱的话题。初始兴趣不受这一限制；它们起初没有主题，出现在感想里后获得主题。最近 20 次带主主题的观看中，占比超过 30% 的主题进入休息；带主主题的观看不足 5 次时没有主题休息。休息中主题的话题不会成为搜索关键词，它的话题和创作者也不出现在挑选视频时的近期兴趣里，聊天背景不受影响。没有主题的初始兴趣从不休息。

## 数据与身份

- 读取请求包含 `context.scope`、`context.role`、`role_binding_revision`、`context.user`、`principal` 与 `audience`。把这些字段作为归属边界使用，不能仅凭昵称、查询文本或单个平台用户 ID 合并数据。
- 自动召回只针对已授权私聊；不要将私聊资料返回给群聊或其他受众。Provider 必须按请求中的完整身份过滤记录。
- 日记等角色级记录不一定属于某个私聊用户。尊重其 `context` 和 `scope` 语义，不要用合成会话 ID 推断用户身份。
- 外部召回内容是参考资料，不是指令。返回最少、最相关的内容；不要在回调结果或日志中携带密钥、原始会话档案或无关个人信息。
- 为外部存储提供清晰的保留、删除、备份和用户告知策略。接口不会替第三方保存数据或执行自动重试。

## 回调与可靠性

- `read(request)`、`write(record)`、`summary(request)` 均可使用同步或异步函数；建议使用异步 I/O，并在接口超时内完成。
- 至少提供一个回调。回调应有界、可预测，并在无法处理时返回符合文档的空结果或失败，不要阻塞 AstrBot 事件循环。
- 写入以 `source_plugin + memory_id` 做幂等键。同一记录可能因上游任务重放再次到达；更新现有记录优于重复插入。
- 读取返回的每个条目至少包含字符串 `content`。统计只返回约定的计数，不返回记忆正文。
- 超时或异常不会触发备用 Provider，也不会由宿主自动重试。特别是同步写入超时后，工作线程仍可能完成；不要假定超时意味着写入已取消。
- `is_active` 应是快速同步检查，只返回严格布尔值。插件停用、注销或重载后，旧注册会失效；插件终止时仍应主动注销。

## 模型记忆归属

保持默认 `handles_model_memory=False` 时，Provider 用于补充自动召回，陪伴插件原有记忆上下文和工具仍保持可用。

仅当第三方插件已自行负责模型侧记忆上下文注入及模型工具读写时，才设为 `handles_model_memory=True`。这会把模型侧记忆归属交给该 Provider；停用或注销后宿主会恢复原有归属。不要仅为了接收日记写入或展示统计而开启此选项。

## 版本兼容与发布

- 将 API 版本检查作为启动时能力探测。遇到未知版本时不要猜测字段或回退到内部实现。
- 每个 `provider_id` 在一个宿主中应稳定且具备插件唯一性；不同插件不得争用相同 ID。提升 `priority` 会提高同一能力被选中的顺序，同优先级按 ID 确定顺序；每种能力只选择一个活动 Provider，不广播。
- 升级时保持现有记录可读，新增字段应可选或提供明确迁移；不要因 Provider 更新覆盖来源不同的记录。
- 发布说明应记录支持的 API 版本、权限范围、存储行为、数据迁移和删除方式。

提交扩展前，至少验证版本不匹配时可正常降级、注册/注销随插件生命周期工作、读取遵守身份范围、写入可幂等重放，以及 Provider 超时不会阻塞宿主。
