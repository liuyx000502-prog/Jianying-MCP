# local-jianying-mcp

Windows 本地剪映专业版 MCP 服务（版本 **3.7.0**）。通过本地 MCP 工具在后台操作剪映时间线、素材、字幕与预览，提供 **85 个工具**。非官方项目，与剪映 / ByteDance 无关。

**[下载 Windows x64 完整包](https://github.com/liuyx000502-prog/Jianying-MCP/releases) · [查看更新记录](CHANGELOG.md)**

3.7.0 增加批量剪辑重试保护，修复重新打开已同步工程报错、导出任务记录未写入、代理变帧率时长偏差和延迟混音问题。安装请选带版本号的 Windows 压缩包，GitHub 自动生成的 Source code 不含运行时和完整性清单。

## 主要能力

- 帧级精确剪辑：有理数帧率、VFR 实测 PTS、锁帧、源入点与帧级微调
- 三方同步保护：`preview_draft_sync` 先预览手改/基线/Agent 改动，`commit_draft_sync` 按 revision 与草稿哈希锁提交
- 明文草稿：`merge` 保留未知轨道和自定义字段，冲突时停止；`new_branch` 从当前明文草稿另存
- 加密原生草稿：`native_pull` 回填已识别手改，`native_text` 后台写入一条唯一单行单样式普通字幕，不写原稿以外的内容
- 素材指纹：同步基线记录音视频文件完整 SHA-256；同路径替换、修改或缺失都会停止
- 写入一致性：写前校验、发布后回读、条件回滚；异常留下 `.sync-pending` 阻止重复写入
- 其他：素材库分析、字幕样式与断句、闪避与响度、调色测量、多版本方案、审片问题清单与离线原生渲染抽帧

## 安装与使用

完整运行时（Python、FFmpeg、依赖）不在本仓库，位于 Releases 的 Windows x64 完整包：

1. 下载 `Jianying-MCP-3.7.0-Windows-x64.zip`，解压到新的可写目录。升级前备份旧工作目录、草稿和素材，不要覆盖旧版。
2. 在含 `Connect.cmd` 的目录运行 `.\check.cmd --quick`，再运行 `.\Connect.cmd --offline` 测试连接并生成配置片段。此步骤不注册服务。
3. 将片段中的服务条目合并到宿主配置，不要覆盖其他服务。重启宿主，调用 `get_environment_state` 确认版本为 `3.7.0`，并检查草稿目录及原生能力。

完整包 SHA-256：`644635833c9497d7961c189c8e4906d34bb98316b61ad4338a4f940bfffc467a`

环境要求：Windows x64；剪映专业版（原生渲染/读写需要本机剪映 12.x）。在线选材、会员素材与账号相关功能需要本机剪映登录与网络，不随包提供账号或会员。

## 同步安全模型

推荐流程：

1. 在剪映中改完并保存，**关闭目标草稿**。
2. 调用 `preview_draft_sync`（或 `sync_to_jianying` 查看预览），检查 `sync_mode`、`user_changes`、`agent_changes`、`conflicts`、`changed_sources`、`missing_source_baselines`。
3. 用预览返回的 `project_revision` 与 `expected_draft_hash` 调 `commit_draft_sync(..., commit=true)`：
   - `three_way_plain_json` / `can_auto_merge=true` → `strategy="merge"`
   - 冲突或无法唯一映射 → 先停止写入并核对；仅在预览允许时选择 `strategy="new_branch"`
   - 旧基线缺素材哈希 → 人工核对后 `strategy="confirm_sources"`，传 `expected_source_digest=预览的source_digest`
   - 加密草稿 → 仅 `native_pull` 或 `native_text`，按预览建议执行
4. 出现 `recovery_required` 或 `.sync-pending` 时，人工核对工程、基线、草稿和同步历史快照后再处理；不要直接删标记或盲目重试。

字段支持范围、回退语义和边界见完整包内的 `说明.txt`。

## 已知边界

- 原生读取可能无法给出轨道名；纯轨道改名不能全部识别，名称缺失会列入 `unverified_track_names`
- `native_text` 仅支持一条唯一、单行、单样式普通字幕，不处理模板、多行或重复字幕
- `native_pull` 只回填原生读取可确认的字段；蒙版、关键帧、特效、曲线变速、复杂文字样式、增删片段/轨道等不保证识别或参与冲突判断
- `.sync-pending` 是停止保护，不是自动恢复；跨剪映草稿/托管工程/基线不是文件系统级事务
- `new_branch` 从当前明文草稿生成，不复制外部媒体依赖，不适用于加密草稿
- 完整离线回归以 Release 包内 `check.cmd` 为准（21 组隔离测试）；本仓库不含 runtime，不能直接双击运行

## 隐私

- 所有工程、草稿、媒体路径、缓存默认留在本机；仓库不包含任何本机工程或缓存
- 在线资源搜索只发送简短风格关键词，不发送作品、路径、文件名或私人信息
- 本服务不包含遥测；会员、登录与在线能力由本机剪映客户端提供

## 目录结构

- `src/local_jianying_mcp/`：MCP 服务与剪辑、同步、素材、质检模块
- `test_*.py`、`check_isolated.py`：隔离回归测试
- `scripts/`：测试素材生成与原生验收脚本
- `Connect.cmd`、`connect.py`、`start-mcp*.cmd`：本地宿主接入与启动入口
- `说明.txt`、`AGENTS.md`：详细同步语义、限制与 Agent 接入说明

## 许可

源码以 MIT License 发布（见 `LICENSE`）。Release 完整包内 `runtime/` 包含 Python、FFmpeg 等第三方组件，各组件遵循其自身许可；源码树不包含这些二进制。剪映为字节跳动旗下产品，本项目与官方无关。
