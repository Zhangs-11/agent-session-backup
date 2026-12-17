# agent-session-backup

Back up Codex and Claude Code sessions locally. 在迁移电脑或整理会话前，把 JSONL 会话按相对路径保存到本地专用目录。支持 macOS 和 Linux，需要支持硬链接的文件系统。

```sh
python3 agent_session_backup.py save ~/.codex/sessions ~/private-codex-backup
python3 agent_session_backup.py save ~/.claude/projects ~/private-claude-backup
```

每次输出独立清单路径。将下面的 MANIFEST 换成实际路径。恢复位置必须是尚不存在的新目录。

```sh
python3 agent_session_backup.py verify MANIFEST
python3 agent_session_backup.py restore MANIFEST ~/recovered-sessions
```

按整个文件的 SHA-256 去重，内容变化会保留新旧版本。校验以清单为准，不能证明清单本身未被篡改。备份时请暂停会话写入，单文件校验不能保证所有文件处于同一时刻。失败可能留下未被清单引用的对象。

**数据敏感**。文件可能包含代码、对话和密钥，备份没有加密。请使用本机可信加密磁盘和专用私有目录，不要上传或提交。工具不会联网。不备份数据库、附件、软链接，也不自动导入客户端。

## 运行与检查

在安装了 Python 3.11+ 和 pipx 的机器上，可直接从 GitHub 安装。

```sh
pipx install git+https://github.com/Zhangs-11/agent-session-backup.git
agent-session-backup --help
```

恢复测试默认跳过。设置 SESSION_TEST_FILE 指向允许在本机临时目录复制的 JSONL 文件后运行测试，可检查去重、恢复、校验和防覆盖。

需要 Python 3.11 或更新版本。下载源码并进入目录后，可直接运行以下命令。

```sh
python3 agent_session_backup.py --help
python3 -m unittest -v
```

也可以用 `pipx install .` 安装命令 `agent-session-backup`。提交问题前请去掉报告中的本机路径、主机名和个人信息。
