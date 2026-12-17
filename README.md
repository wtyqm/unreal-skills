# 通用 Unreal Engine 分析技能

在 `skills/<名称>/` 下维护技能源码。Codex 通过下表列出的 Windows 目录联接（Junction）使用同一份文件。

| 技能 | 本机入口 |
| --- | --- |
| utrace-performance-analysis | `~/.codex/skills/utrace-performance-analysis` |

请保留技能目录结构，提交前检查 `git diff --cached`，排除凭据、运行记录和本地缓存。目录联接直接指向工作区，未提交的改动也会影响本机使用。
