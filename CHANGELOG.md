# Changelog

## 3.5.0 - 2026-12-30

- 公开版版本号与包元数据统一为 3.5.0（含 bundled runtime metadata）。
- 汇总整合三方同步加固：
  - 三方差异预览、手改保护、冲突拦截与安全分支
  - 写入前后哈希/版本/路径/追踪对象校验、条件回滚与 `.sync-pending` 中断保护
  - 素材完整 SHA-256 指纹与旧基线 `confirm_sources` 显式确认
  - 明文/原生轨道身份检测与未知轨道保留
  - 原生预览可回填性校验（`native_blocked` 提前于提交）
  - `native_pull` 回填写入托管工程时刷新 `updated_at`

## 3.4.3+syncfix.1 to syncfix.6

- 详见 `说明.txt` 与发布记录；对应全部 17 套隔离回归测试。
