# ai-dev-backup — 极省空间、可秒级回滚的 AI 时代轻量备份套件

> 专为 **一人公司 / 独立开发者 / AI 玩家** 设计的零废话备份工具箱 + 标准 AI Skill。
> 解决三大痛点：**代码怕丢、备份怕爆盘、出事要秒级回滚**。

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![AI Agent Skill](https://img.shields.io/badge/AI%20Agent-SKILL.md%20Ready-purple.svg)](SKILL.md)

---

## 一、为什么需要这套方案？（大白话 4 条铁律）

很多人做备份会踩两个极端：要么**从来不备**，电脑一坏直接归零；要么**整文件夹复制粘贴**，几天就把几百 GB 固态硬盘塞爆。

`ai-dev-backup` 用 4 条简单到一眼能懂的工程铁律彻底解决这个问题：

1. **代码只走 Git 增量 + 私库，绝不整目录复制**
   - 只推送已经 `git commit` 的干净提交，绝不自动提交草稿、绝不强制覆盖（`--force`）。
   - 推送前自动扫描新增提交里的密钥/Token，发现疑似泄露立刻拦停。
   - 支持给需要脱敏的仓库配置独立的「已审脱敏备份分支」，彻底避免把内部历史误推上网。
2. **数据库/重要导出用「7 日 + 4 周 + 12 月」封顶留存（GFS）**
   - 保留最近 7 天每日一份 + 最近 4 周每周一份 + 最近 12 个月每月一份。
   - 无论跑 1 年还是 10 年，历史备份**永远封顶在 ~22 份**，兼顾精细回滚与永不爆盘。
3. **大目录、照片、文档走 Restic 加密 + 块级去重**
   - 同一个文件块只存一份，叠加压缩通常节省 **30%–80%** 空间。
   - 每次备份后自动跑抽样校验，支持一键抽样还原并比对 SHA-256，确保「备得进去、一定能还原出来」。
4. **本地双保险 + 满 30 天已核冷备自动瘦身**
   - 同时支持 **本机另一块盘 / 移动硬盘**、**家里第二台电脑 / NAS（SMB / SFTP / REST）** 以及 **GitHub 私库**。
   - 本地临时归档满 30 天后：**只有当加密冷备回执明确证明异地已有完整副本时才自动清理**；没确认进冷备的一律只提醒不删除。

---

## 二、3 分钟快速上手

### 环境要求
- Python `3.10+`（全部脚本**零第三方依赖**，开箱即跑）
- Git（用于安全私库同步）
- [Restic](https://restic.net/)（用于加密去重冷备，单文件免安装）

### 第 1 步：运行大白话配置向导
```bash
python scripts/wizard.py
```
向导会问你 5 个简单问题（要备哪些目录、备到移动硬盘还是第二台电脑/NAS、是否开启 GitHub 私库同步、留存天数等），自动在当前目录生成 `backup.config.json`（已被 `.gitignore` 忽略，不会误提交）。

### 第 2 步：先干跑预览（不删不改任何文件）
```bash
python scripts/run_backup.py --config backup.config.json --dry-run
```

### 第 3 步：正式执行一键备份与校验
```bash
python scripts/run_backup.py --config backup.config.json --verify-restore
```

### 按需单独调用各模块
```bash
# 1) 单独执行 GFS 7日/4周/12月留存瘦身（默认干跑预览，加 --apply 才真正删旧）
python scripts/gfs_prune.py --dir /path/to/db-dumps --pattern "backup-*.sql.gz"
python scripts/gfs_prune.py --dir /path/to/db-dumps --pattern "backup-*.sql.gz" --apply

# 2) 单独执行 Restic 加密去重备份 + GFS 剪枝 + 5% 完整性校验
python scripts/restic_backup.py --config backup.config.json --verify-restore

# 3) 单独执行安全 Git 私库快进同步（含密钥扫描门禁）
python scripts/git_safe_sync.py --config backup.config.json

# 4) 单独巡检 30 天过期归档（仅清理已确认进冷备的条目）
python scripts/archive_expiry.py --config backup.config.json --auto-prune-verified-cold --dry-run
```

---

## 三、给你的 AI 助手装上标准 Skill

仓库根目录自带标准 [`SKILL.md`](SKILL.md)，兼容 **Codex / Claude Code / Antigravity / Cursor** 等主流 AI 编程助手：

1. 将本仓库放入你的 AI 助手技能目录（例如 `~/.agents/skills/ai-dev-backup` 或项目 `skills/ai-dev-backup`）。
2. 直接对 AI 说：
   - *“帮我用 ai-dev-backup 向导配置一下电脑的自动备份，代码推 GitHub 私库，文档和照片备到我的移动硬盘。”*
   - *“帮我检查一下最近一次备份的完整性，抽样还原一个文件核对 SHA-256。”*
   - *“帮我看看本地哪些归档满 30 天了，没进冷备的别删，只给我列清单。”*

---

## 四、配套姐妹项目

- **[`ai-dev-setup`](https://github.com/YUYUYA1998/ai-dev-setup)** — AI 开发环境一键配置工具（先把开发环境配清爽，再用 `ai-dev-backup` 守住代码和数据底线，形成「开箱配置 + 省空间防丢备份」完整闭环）。

---

## 五、安全设计边界

- **绝不把密码写进配置或脚本**：Restic 仓库口令通过独立限权密码文件（`password_file`）或环境变量提供。
- **绝不自动 `git add / commit / push --force`**：未提交草稿只报告不动，历史分叉只提醒不强推。
- **绝不跟随软链接/连接点删除文件**：所有扫描与清理严格启用 `followlinks=False` 与重解析点拦截。
- **绝不删未核冷备数据**：30 天自动瘦身强绑定新鲜（<=48 小时）且 `check_ok=true` 的 Restic 回执与文件数核验。

---

## 六、运行本地自动化测试

```bash
python -m unittest discover -s tests -v
```

测试完全离线运行，覆盖 420 天 GFS 留存计算、Git 密钥拦截与防强推、脱敏分支清单强校验、30 天冷备证明门禁、软链接逃逸拦截及脱敏零泄露自检。

## License

[MIT](LICENSE)
