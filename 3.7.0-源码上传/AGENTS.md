# 自建剪映 MCP 3.7.0 · 给接手的 Agent

用户指定的 Agent 负责选材和剪辑。本包仅连接本机剪映，不依赖官方 MCP。不要修改、代替或删除其他 MCP。默认后台、stdio，不抢键鼠。不能因为发现包就自行制作或发布作品。

1. 在解压目录运行 Connect.cmd（只生成本地配置片段、检测剪映和会员、在临时目录做 stdio 合成素材自检；--offline 跳过账号查询）。必要条件：Windows x64、可写短路径。在线选材与原生渲染需要有相关命令的剪映专业版和网络；缺失时提示安装或登录，不声称已连接。
2. 若已获准接入本机 Codex 且有 Codex CLI，可执行 Connect.cmd --register-codex，先自检再并行注册，拒绝覆盖不同路径的同名服务。其他情况按宿主选择 mcpServers.generated.json、servers.generated.json 或 codex.generated.toml。仅将 local-jianying 条目合并进已授权的宿主配置；保留其他条目，冲突先备份，不能覆盖旧服务。换目录重跑 Connect.cmd。需要重新加载时说明。MCP 服务不是双击后自动被所有宿主发现。优先使用本版的 85 工具，核对 get_environment_state 和版本 3.7.0。纯命令行可用 runtime\python.exe -B -X utf8 server.py --list-tools 或 --call 工具名 --args-file 参数.json --save-image 预览.png。
3. 先确认作品素材、目标与约束。用 scan_media_library / inspect_media 检查源，以 create_project 新建，按角色独立分轨，不复合或打组。粗剪用 apply_edit_plan、review_timeline；建议提供 request_id、expected_revision，超时用原参数与原编号，saved_sync_failed 只处理同步，禁止重复添加。精剪用 find_nodes、nudge_clip_frames、preview_timeline_clip、analyze_cut_continuity。不要把代理预览当原生成片。
4. 设计包装时主动用 explore_online_resources，按镜头意图而不是等用户报素材名。参数例 {"asset_type":"anim_text","keyword":"轻快 弹跳","limit":4}。支持 font、anim_text、anim_video、filter、effect、sticker。每行编号对应 items.index；静图看样式，动图从左到右看节奏。只向剪映发送简短选材关键词，不发送作品。无图不猜，未下载也可选，不能全库预取。封面永远不能放进作品。
5. 只选当前需要的一项，按 asset_type + resource_id 调 probe_online_resource。binding 是旧库提示，空值仍能按 ID 绑定。slots 为当前可选角色，多个按剪辑意图选 slot；无角色时仅在试样里尝试 slot_options 的匹配项。broadened=true 表示放宽检索词，须重新审图。字幕动画 text_caption 独占文字动效；有字时序用原文绝对秒数，无则按字均分，不承诺对口型。换机重新检测会员，缺失则说明并换免费候选。会员标记不证明 SVIP、单项可导出或商用；遇拒绝、版本变化、额外权益、支付或积分立即停止，不重试。
6. review_online_probe(probe_draft_name) 看四组原生对照，分清样式与压缩噪声；inconclusive 不能算成功。只有 visual_review_required 才签发 review_token，30 分钟内看图通过后，提交时必须同时传 review_token 和 visual_approved=true（贴纸同样）。下载超时恢复后可重调一次，不得重试付费/权限错误。视觉通过后 find_nodes 取 revision。apply_online_resource(project_id,node_id,expected_revision,asset_type,resource_id,slot,commit=false)，确认 patch 后同版本 commit=true。切勿把标题或数字 ID 当作本地库中的同名枚举。贴纸用 add_selected_sticker 同样先预演后提交，保持独立轨。换设备不搬账号或会员包，按本机授权重新取得。工程引用单项包，使用中不可移动安装目录或删除 selected。
7. sync_to_jianying 默认新建，禁止 allow_replace。preview_timeline_visual 用草稿名和 compare_without（text-style、text-animation、animation、filter、effect、sticker），rows 取偶数，时间点覆盖起效、变化和结束。查看返回的原生图片，不以 JSON ID 或缓存代替视觉验收。未进剪映索引先等待，不能静默转代理冒充成功。
8. 后续先 preview_draft_sync；按新 revision 和 hash 预演 commit_draft_sync，再提交。手改、未知字段、加密或冲突保留原件，分支另存，不在用户编辑时写回。new_branch 从当前明文草稿按字段分支；can_fork_managed=true 时可用 create_project_variant 从托管时间线另存，不能当成原稿克隆。restore_draft_sync 也先预演。交付前 production_preflight；原生导出使用唯一 request_id，回执不明时先 query_native_export_status，不重提。实际导出后 inspect_delivery 与 effect_evidence。权限、视觉或导出不确定则标明未通过。
9. 验收：check.cmd 跑 21 组隔离测试，check.cmd --quick 跑 3 组快速测试；runtime\python.exe -B -X utf8 wire.py --online 追加实时选材与 MCP 图片测试（会发六个通用词，不下载资源包）。只分发原始干净 ZIP，使用后的目录可能已有工程、生成配置和素材，不得转发。

3.4.3：先按实际授权状态过滤候选，再决定是否放宽关键词；查看 matched_term 和 excluded_reasons。旧试样须重新 probe_online_resource，复用已授权资源，禁止改动试样。原片段缺失、重复或换素材时停止同步，先与用户核对，不能用旧托管工程自动恢复。仅支持部分手改字段回读，不把新分支视为无损复制。

3.4.3：禁止将路径、文件名、网址或私人信息送入在线搜索，只传短风格词。合并共享文字时为目标分离素材；回读可精确表达的时间与源入点，锁帧冲突及不支持的变速停下。新分支不写主工程和主基线，冲突采用托管值，不能代替原稿。先预演，核对变更与冲突再提交。

兼容旧版三方同步：预览手改并拦截冲突、写入回读校验与回滚、.sync-pending 中断保护、完整素材 SHA-256、轨道身份检测、原生预览可回填性校验。先看 preview_draft_sync，再按 revision/hash 锁 commit_draft_sync；具体字段与边界见 说明.txt。
