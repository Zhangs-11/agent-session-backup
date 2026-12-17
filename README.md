# agent-session-backup

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](pyproject.toml)

Local, zero-dependency, content-addressed incremental snapshots, diffs, integrity verification, and safe restore for **Codex** and **Claude Code** `.jsonl` sessions.

面向 **Codex** 与 **Claude Code** 的本地零依赖 `.jsonl` 会话增量快照工具：支持基于 SHA-256 的内容去重备份、快照列表、版本差异对比、完整性校验与安全恢复。

## Why / 为什么需要它

- **Prevent silent history loss / 防止会话过期清理**：部分 AI 编程客户端会按保留周期（如 30 天）自动清理旧的本地 `.jsonl` 会话记录。定期执行一次 `save` 即可在本地安全留档。
- **Machine migration & cleanup / 换机迁移与整理前兜底**：在重装系统、更换电脑或手动清理会话目录前，按原有相对路径完整保留历史版本。
- **Incremental deduplication / 增量去重与多版本并存**：按文件 SHA-256 去重，未变化的会话零重复存储，发生更新的会话同时保留新旧版本，可随时 `diff` 对比或按任意历史清单恢复。
- **Zero dependencies & offline / 零第三方依赖、纯离线运行**：仅使用 Python 3.11+ 标准库，不联网、不上传、不修改源目录。

> [!WARNING]
> **Sensitive Data / 数据高度敏感**
>
> Session `.jsonl` files often contain source code, conversation history, file paths, and occasionally API keys or credentials. **Backups are NOT encrypted.**
> - Always store backups on a trusted, full-disk-encrypted local drive inside a private directory (`0700` on macOS/Linux).
> - Never upload backup stores to public repositories or untrusted cloud storage.
> - On POSIX systems (macOS/Linux), `agent-session-backup` enforces `0700` owner-only permissions on the backup store and creates restored directories as `0700` and restored `.jsonl` files as `0600`.
> - 会话文件可能包含源代码、对话上下文与密钥，本工具**不提供加密**，请务必保存在本机已开启磁盘加密的私有目录中，切勿上传或提交到 Git 仓库。

## Installation / 安装

Requires **Python 3.11+** on macOS, Linux, or Windows (on a filesystem that supports hard links, such as APFS, ext4, or NTFS).

```sh
# Using pipx (recommended / 推荐)
pipx install git+https://github.com/Zhangs-11/agent-session-backup.git

# Using uv tool
uv tool install git+https://github.com/Zhangs-11/agent-session-backup.git

# Using pip (from a local clone)
pip install .

# Or run directly with Python 3.11+ (no install required)
python3 agent_session_backup.py --help
```

## Quick Start / 快速上手

### 1. Save an incremental snapshot / 创建增量快照 (`save`)

```sh
# Codex sessions
agent-session-backup save ~/.codex/sessions ~/private-codex-backup

# Claude Code sessions
agent-session-backup save ~/.claude/projects ~/private-claude-backup

# Skip files actively being written instead of aborting
agent-session-backup save ~/.codex/sessions ~/private-codex-backup --skip-changing
```

Example output (verified against synthetic `.jsonl` fixtures):

```text
Manifest: ~/private-codex-backup/20261217T141901Z-936ce8a22a3b4a5093fe62bd8ddea83d.json
Files:    2 (2 new, 0 deduplicated)
Size:     216 B total (216 B new)
```

Running `save` again after modifying one file and adding another reuses unchanged blobs automatically:

```text
Manifest: ~/private-codex-backup/20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json
Files:    3 (2 new, 1 deduplicated)
Size:     316 B total (209 B new)
```

### 2. List snapshots / 查看快照列表 (`list`)

```sh
agent-session-backup list ~/private-codex-backup
# Show newest first
agent-session-backup list ~/private-codex-backup --reverse
```

Example output:

```text
2026-12-17T14:19:01Z  20261217T141901Z-936ce8a22a3b4a5093fe62bd8ddea83d.json  2 files  2 objects  216 B
2026-12-17T14:19:01Z  20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json  3 files  3 objects  316 B
Total: 2 snapshots, 4 unique objects in store (425 B)
```

### 3. Compare two snapshots / 对比两次快照变化 (`diff`)

```sh
agent-session-backup diff OLD_MANIFEST NEW_MANIFEST
```

Example output:

```text
Old: 20261217T141901Z-936ce8a22a3b4a5093fe62bd8ddea83d.json (2 files)
New: 20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json (3 files)
Summary: +1 added, ~1 modified, -0 removed, 1 unchanged
+ 2026/12/session-03.jsonl
~ 2026/12/session-01.jsonl
```

### 4. Verify integrity / 校验备份完整性 (`verify`)

`verify` accepts either a specific manifest file or a backup store directory (which verifies the latest snapshot by default, or every snapshot with `--all`):

```sh
# Verify a specific manifest
agent-session-backup verify ~/private-codex-backup/20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json

# Verify the latest snapshot in a store
agent-session-backup verify ~/private-codex-backup

# Verify every snapshot in a store
agent-session-backup verify ~/private-codex-backup --all
```

Example output:

```text
Verified 3 files (3 unique objects, 316 B) [manifest: 20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json]
```

```text
Verified 2 snapshots (5 entries, 4 unique objects)
```

### 5. Restore safely / 安全恢复到新目录 (`restore`)

`restore` accepts either an exact manifest file or a backup store directory (latest snapshot). The destination **must not exist** — `restore` refuses to overwrite existing files and automatically cleans up any partial directory if an error occurs mid-copy.

```sh
agent-session-backup restore ~/private-codex-backup ~/recovered-sessions
# Or restore a specific older snapshot
agent-session-backup restore OLD_MANIFEST ~/recovered-sessions-old
```

Example output:

```text
Restored 3 files (316 B) to ~/recovered-sessions [manifest: 20261217T141901Z-ce4f3cc7efe943e08752b133332715c0.json]
```

### 6. Machine-readable output & version / JSON 输出与版本

Every subcommand (`save`, `list`, `diff`, `verify`, `restore`) supports `--json` for scripting and automation:

```sh
agent-session-backup --version
agent-session-backup save ~/.codex/sessions ~/private-codex-backup --json
```

```json
{
  "command": "save",
  "manifest": "~/private-codex-backup/20261217T141901Z-25ce7d7d2a6f418182e6ee7a6361ee8b.json",
  "files": 3,
  "new_objects": 0,
  "reused_objects": 3,
  "total_bytes": 316,
  "new_bytes": 0,
  "skipped": []
}
```

## Storage Format / 存储结构

```text
~/private-codex-backup/
├── objects/
│   └── <sha256>                         # Immutable deduplicated .jsonl content (0600 on POSIX)
├── 20261217T141901Z-<uuid>.json         # Flat JSON manifest: { "rel/path.jsonl": "<sha256>" }
└── 20261217T142500Z-<uuid>.json
```

Manifests stay strictly flat (`{ "<relative/posix/path.jsonl>": "<sha256>" }`) and remain backwards-compatible with v0.1.0.

## Honest Limitations / 已知局限

- **No built-in encryption / 无内置加密**：Relies on OS full-disk encryption (FileVault, LUKS, BitLocker) and private directory permissions.
- **Per-file stability, not cross-file atomic snapshots / 单文件一致性**：Each `.jsonl` is checked for mid-read modification (with one brief retry; pass `--skip-changing` to skip actively written files), but multiple files are not frozen at the exact same instant. Pause active sessions for a clean point-in-time backup.
- **Manifest authenticity / 清单防篡改边界**：`verify` checks that all objects match the SHA-256 digests recorded in the manifest, which catches storage corruption, but cannot prove the manifest file itself was not intentionally rewritten.
- **Hard-link filesystem required / 需要支持硬链接的文件系统**：Atomic publishing uses `os.link`; filesystems without hard links (e.g., FAT32/exFAT) are not supported.
- **Scope / 备份范围**：Only backs up regular `.jsonl` files. Does not back up SQLite databases, binary attachments, or symlinks, does not prune old snapshots, and does not auto-import restored sessions into clients.
- **Interrupted runs / 异常中断残留**：An interrupted `save` may leave unreferenced blobs in `objects/`.

## Development & Testing / 开发与测试

All tests run against synthetic temporary `.jsonl` fixtures and never touch real `~/.codex` or `~/.claude` directories:

```sh
python3 -m unittest discover -v
```

Before opening an issue, please strip any local usernames, file paths, hostnames, or session contents from your report.

## License / 许可证

[MIT](LICENSE)

---

**Search Keywords / 搜索关键词**
`codex session backup` · `claude code session backup` · `jsonl backup cli` · `ai coding agent history backup` · `prevent claude code 30 day cleanup` · `incremental sha256 snapshot` · `Codex 会话备份` · `Claude Code 会话备份` · `AI 编程助手聊天记录迁移` · `JSONL 增量去重备份`
