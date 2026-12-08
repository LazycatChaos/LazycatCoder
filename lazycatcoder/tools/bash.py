"""Shell command execution with safety checks.

Claude Code's BashTool is 1,143 lines. This is the distilled version:
- Output capture with truncation (head+tail preserved)
- Timeout support
- Dangerous command detection
- Working directory tracking (cd awareness)
"""

import base64
import json
import locale
import os
import re
import subprocess
import shutil
import threading
import time
from pathlib import Path
from typing import Optional, Literal, Callable
from .base import Tool, ToolResult, ValidationResult

# 跨命令跟踪当前工作目录（0.4: 已改为 BashTool 实例属性 _cwd，此全局仅作历史兼容占位）
_cwd: Optional[str] = None

# 2.2: shell 探测结果缓存（进程内不变）
_SHELL_CACHE: Optional[tuple[str, Optional[str]]] = None

# 危险命令模式
_DANGEROUS_PATTERNS = [
    # Linux / Bash
    (r"\brm\s+(-\w*)?-rf\s", "force recursive delete (rm -rf)"),
    (r"\brm\s+-r\s", "recursive delete (rm -r)"),
    (r"\brm\s+(-\w*)?-r\w*\s+(/|~|\$HOME)", "recursive delete on home/root"),
    (r"\bmkfs\b", "format filesystem"),
    (r"\bdd\s+.*of=/dev/", "raw disk write"),
    (r">\s*/dev/sd[a-z]", "overwrite block device"),
    (r"\bchmod\s+(-R\s+)?777\s+/", "chmod 777 on root"),
    (r":\(\)\s*\{.*:\|:.*\}", "fork bomb"),

    # Windows / PowerShell
    (r"(?i)\bRemove-Item\s+.*-Recurse", "recursive delete (Remove-Item -Recurse)"),
    (r"(?i)\brm\s+.*-Recurse", "recursive delete (rm -Recurse)"),
    (r"(?i)\brm\s+-\w*f\w*r\w*\s", "force recursive delete (rm -fr)"),
    (r"(?i)\brmdir\s+/s", "recursive delete (rmdir /s)"),
    (r"(?i)\bdel\s+/s", "recursive delete (del /s)"),
    (r"(?i)\bdel\s+/q\s+/s", "recursive delete (del /q /s)"),
    (r"(?i)\bformat\s+[A-Z]:", "format drive"),
    (r"(?i)\bClear-Disk\b", "wipe disk"),
    (r"(?i)\bInitialize-Disk\b", "initialize disk"),
]

# 用于精准捕获实际工作目录的隐形标记（0.4: 实例化后由 BashTool._marker 生成，此全局仅作历史兼容占位）
_CWD_MARKER = f"__CWD_MARKER_{os.getpid()}__"

# 1.4: 策略路由表（类级共享，子 agent 克隆时天然继承）。
# 只拦"单条简单调用"：无管道、无 ;、无 &&、无子表达式、无重定向，首 token 命中才标记。
# 本阶段 log-only，不拦截。
_POLICY_ROUTES = {
    # PowerShell 命令/别名 → 路由目标
    "get-content": "read_file", "cat": "read_file", "type": "read_file", "gc": "read_file",
    "select-string": "grep", "sls": "grep",
    "get-childitem": "glob", "gci": "glob",
    "remove-item": "delete_file", "ri": "delete_file", "erase": "delete_file",
    "set-content": "write_file", "add-content": "edit_file", "ac": "edit_file",
    # POSIX 侧（Git usr/bin 共存，双表并集）
    "head": "read_file", "tail": "read_file", "less": "read_file",
    "grep": "grep", "rg": "grep", "ag": "grep", "ack": "grep",
    "find": "glob",
    "sed": "edit_file", "perl": "edit_file",
}
# 永不标记的歧义/定位动作：
# - ls/dir：模型的定位动作，只拦 -R//s 递归形态（在 _policy_check 里特判）
# - sc：与 sc.exe 服务控制器歧义，永久 log-only 不拦
# - echo/write：Write-Output 非写文件
# - del/rm：裸调用误判来源多，Phase 2 再决定是否升级
_POLICY_NEVER = {"ls", "dir", "sc", "echo", "write", "del", "rm"}
_POLICY_LOG_FILE = os.path.join(
    os.path.expanduser("~"), ".lazycatcoder", "policy_hits.log"
)
# 2.1: 拦截事件日志（与 1.4 的 log-only 命中分开，便于统计拦截效果）
_POLICY_BLOCK_LOG_FILE = os.path.join(
    os.path.expanduser("~"), ".lazycatcoder", "policy_blocks.log"
)


class BashTool(Tool):
    name = "bash"
    # 1.3: 描述按实际 shell 动态生成（模板槽位 {shell_name}/{chain_op}），
    # 2.2 落地 Git Bash 探测后零返工填充
    _SHELL_TEMPLATE = (
        "Execute a {shell_name} command. Returns stdout, stderr, and exit code. "
        "Use this for running tests, installing packages, git operations, etc. "
        "Output is automatically truncated (head + tail preserved) for large outputs.\n\n"
        "Principle: if a dedicated tool can express the operation, use it. "
        "Bash is only for executing programs and composing what dedicated tools "
        "cannot express.\n\n"
        "Routing (do NOT use bash for these):\n"
        "{routing}\n\n"
        "{shell_notes}"
    )
    # 2.2: 路由清单按 shell 分支——列出当前 shell 里不存在的命令只会误导模型
    # （Git Bash 下 Get-Content 是 command not found）
    _ROUTING_POSIX = (
        "- cat/head/tail → read_file\n"
        "- grep/rg → grep tool (filtering AFTER a pipe, e.g. "
        "'pytest | grep FAIL', is fine)\n"
        "- find/ls → glob\n"
        "- sed -i → edit_file"
    )
    _ROUTING_PS = (
        "- Get-Content/cat/type → read_file\n"
        "- Select-String/sls → grep tool (filtering AFTER a pipe, e.g. "
        "'pytest | Select-String FAIL', is fine)\n"
        "- Get-ChildItem/ls/dir → glob\n"
        "- (Get-Content x) -replace → edit_file"
    )
    _ROUTING_BY_SHELL = {
        "gitbash": _ROUTING_POSIX,
        "bash": _ROUTING_POSIX,
        "pwsh": _ROUTING_PS,
        "powershell": _ROUTING_PS,
        "cmd": (
            "- type → read_file\n"
            "- findstr → grep tool\n"
            "- dir → glob"
        ),
    }
    # 2.2: 按 shell 类型填充的尾部说明（链式操作符 + 该 shell 的坑）
    _SHELL_NOTES = {
        "gitbash": (
            "On Windows, Git Bash is used: use '&&' to chain commands. "
            "IMPORTANT: write Windows paths with forward slashes (D:/foo, not D:\\foo) — "
            "backslashes are consumed as escape characters by bash. "
            "Use the same D:/foo form everywhere (bash, read_file, grep, glob) — "
            "POSIX forms like /d/foo or /mnt/d/foo are NOT accepted by other tools."
        ),
        "bash": "On Linux/macOS, bash is used: use '&&' to chain commands.",
        "pwsh": (
            "On Windows, PowerShell 7 is used: use '&&' to chain commands. "
            "Avoid `python -c` with multi-line code or nested quotes — write the code "
            "to a temp `.py` file with write_file, then run `python file.py`."
        ),
        "powershell": (
            "On Windows, PowerShell 5.1 is used: use ';' to chain commands "
            "('&&' is NOT supported). Avoid `python -c` with multi-line code or "
            "nested quotes — write the code to a temp `.py` file with write_file, "
            "then run `python file.py`."
        ),
        "cmd": "On Windows, cmd is used: use '&&' to chain commands.",
    }
    _shell_name = "PowerShell"
    _chain_op = ";"
    _shell_kind = "powershell"

    @classmethod
    def _build_description(cls) -> str:
        return cls._SHELL_TEMPLATE.format(
            shell_name=cls._shell_name,
            chain_op=cls._chain_op,
            routing=cls._ROUTING_BY_SHELL.get(cls._shell_kind, cls._ROUTING_PS),
            shell_notes=cls._SHELL_NOTES.get(cls._shell_kind, cls._SHELL_NOTES["powershell"]),
        )

    # 类属性默认值（PowerShell）；2.2 探测后调用 refresh_description() 重算
    description = _SHELL_TEMPLATE.format(
        shell_name="PowerShell",
        chain_op=";",
        routing=_ROUTING_PS,
        shell_notes=_SHELL_NOTES["powershell"],
    )

    prompt_snippet = "Execute shell commands (tests, git, installs)."
    # 2.2: 路由清单按 shell 分支（同 description，避免推荐当前 shell 不存在的命令）
    _GUIDELINE_ROUTING = {
        "gitbash": (
            "Principle: if a dedicated tool can express the operation, use it. "
            "Bash is only for executing programs and composing what dedicated tools "
            "cannot express. cat/head/tail → read_file; grep/rg → grep tool "
            "(pipe-stage filtering like 'pytest | grep FAIL' is fine); "
            "find/ls → glob; sed -i → edit_file."
        ),
        "bash": (
            "Principle: if a dedicated tool can express the operation, use it. "
            "Bash is only for executing programs and composing what dedicated tools "
            "cannot express. cat/head/tail → read_file; grep/rg → grep tool "
            "(pipe-stage filtering like 'pytest | grep FAIL' is fine); "
            "find/ls → glob; sed -i → edit_file."
        ),
        "pwsh": (
            "Principle: if a dedicated tool can express the operation, use it. "
            "Bash is only for executing programs and composing what dedicated tools "
            "cannot express. Get-Content/cat/type → read_file; Select-String/sls → "
            "grep tool (pipe-stage filtering like 'pytest | Select-String FAIL' is "
            "fine); Get-ChildItem/ls/dir → glob."
        ),
        "powershell": (
            "Principle: if a dedicated tool can express the operation, use it. "
            "Bash is only for executing programs and composing what dedicated tools "
            "cannot express. Get-Content/cat/type → read_file; Select-String/sls → "
            "grep tool (pipe-stage filtering like 'pytest | Select-String FAIL' is "
            "fine); Get-ChildItem/ls/dir → glob."
        ),
        "cmd": (
            "Principle: if a dedicated tool can express the operation, use it. "
            "Bash is only for executing programs and composing what dedicated tools "
            "cannot express. type → read_file; findstr → grep tool; dir → glob."
        ),
    }
    # Single string, not a tuple: this is spliced into prompt_guidelines, and a
    # tuple element would render as its repr ("...",) in the system prompt.
    _GUIDELINE_COMMON = (
        "Before each command, know what specific question it answers. "
        "Independent questions (different files, different facts) belong in ONE "
        "script — each tool call costs a full round trip. If you are about to run "
        "a command similar to one that already returned results, STOP: either "
        "change strategy (different tool, different arguments, different approach) "
        "or answer from the information you already have. Tool results are "
        "trustworthy — synthesize them instead of re-querying for 'completeness'."
    )
    prompt_guidelines = [
        _GUIDELINE_ROUTING["powershell"],
        _GUIDELINE_COMMON,
    ]
    # 2.2: 按 shell 类型追加的坑位提示（PowerShell 引号 / Git Bash 反斜杠）
    _GUIDELINE_BY_SHELL = {
        "gitbash": (
            "On Windows/Git Bash, write Windows paths with forward slashes "
            "(D:/foo, not D:\\foo) — backslashes are consumed as escape characters "
            "by bash. Use the same D:/foo form for all tools; POSIX forms like "
            "/d/foo or /mnt/d/foo are NOT accepted by read_file/grep/glob. "
            "For multi-line Python, use the `python` tool instead of `python -c`."
        ),
        "bash": None,
        "pwsh": (
            "On Windows/PowerShell, avoid `python -c` with multi-line code or nested "
            "quotes — PowerShell quoting rules differ from bash and will break. "
            "Use the `python` tool instead. Reserve `python -c` for single-line, "
            "quote-free snippets."
        ),
        "powershell": (
            "On Windows/PowerShell, avoid `python -c` with multi-line code or nested "
            "quotes — PowerShell quoting rules differ from bash and will break. "
            "Use the `python` tool instead. Reserve `python -c` for single-line, "
            "quote-free snippets."
        ),
        "cmd": None,
    }

    @classmethod
    def refresh_description(cls) -> str:
        """2.2: 按实际探测到的 shell 重算描述（进程启动时调用一次）。"""
        kind, _ = _detect_shell()
        cls._shell_kind = kind
        cls._shell_name, cls._chain_op = _shell_display(kind)
        cls.description = cls._build_description()
        extra = cls._GUIDELINE_BY_SHELL.get(kind)
        routing = cls._GUIDELINE_ROUTING.get(kind, cls._GUIDELINE_ROUTING["powershell"])
        cls.prompt_guidelines = [routing, cls._GUIDELINE_COMMON]
        if extra:
            cls.prompt_guidelines.append(extra)
        return cls.description

    search_hint = "run shell commands"

    # Outer guard is 30s longer than the default inner subprocess timeout (120s)
    # so the inner timeout fires first (it kills the process gracefully).
    timeout = 180

    workdir: Optional[str] = None
    venv_path: Optional[str] = None
    session_id: Optional[str] = None  # 1.2: spill 目录按 session 隔离
    _is_cancelled: Optional[Callable[[], bool]] = None

    def __init__(self):
        # 0.4: cd 跟踪与 marker 实例化——子 agent 并行编排下全局值会互相踩踏。
        # marker 加 id(self) 防同进程多实例碰撞。
        self._cwd: Optional[str] = None
        self._marker: str = f"__CWD_MARKER_{os.getpid()}_{id(self)}__"

    def clone(self) -> "BashTool":
        """0.4: 供子 agent 获取独立实例（cwd 跟踪隔离，workdir/venv 继承）。

        策略路由表是类级共享的（Phase 2），不在此克隆。
        """
        new = BashTool()
        new.workdir = self.workdir
        new.venv_path = self.venv_path
        new.session_id = self.session_id
        new._is_cancelled = self._is_cancelled
        return new

    @property
    def is_read_only(self) -> bool:
        return False

    @property
    def is_concurrency_safe(self) -> bool:
        return False

    parameters = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell/PowerShell command to run",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds (default 120)",
            },
        },
        "required": ["command"],
    }

    def validate_input(self, command: str, **kwargs) -> ValidationResult:
        if not command or not command.strip():
            return ValidationResult(valid=False, message="Error: Command cannot be empty", error_code=1)

        warning = _check_dangerous(command)
        if warning:
            return ValidationResult(
                valid=False,
                message=f"Blocked: {warning}\nCommand: {command}\nIf intentional, modify the command to be more specific.",
                error_code=2
            )
        return ValidationResult(valid=True)

    def execute(self, command: str, timeout: int = 120) -> ToolResult:
        validation = self.validate_input(command)
        if not validation.valid:
            return ToolResult(success=False, content=validation.message, error_code=validation.error_code)

        # 1.4: log-only 策略分类器（零风险灰度，只记日志不拦截）
        self._policy_check(command)

        # 2.1: 默认路径引导——单文件原地写形态拦下，引导到 edit_file
        policy_msg = self._policy_guard(command)
        if policy_msg:
            return ToolResult(success=False, content=policy_msg, error_code=4)

        # 2.4: timeout 钳制——模型可传任意值，钳到 [1, 600] 防 0/负数/超大值
        timeout = max(1, min(int(timeout), 600))

        # cd 跟踪值优先，workdir 只作初始值（0.4）
        cwd = self._cwd or self.workdir or os.getcwd()

        interactive_warning = self._check_interactive(command)
        if interactive_warning:
            return ToolResult(
                success=False,
                content=(
                    f"Error: 检测到交互式命令，不适合在无头工具中运行。\n"
                    f"命令: {command}\n"
                    f"原因: {interactive_warning}\n"
                    f"建议: 使用 -c 参数传递代码或添加 non-interactive 标志。"
                ),
                error_code=3,
            )

        # 1. 注入虚拟环境激活
        command = self._prepend_venv_activation(command, cwd)

        # 2. 判断环境并注入 CWD 跟踪标记 + 退出码传播 (0.1/0.3)
        # 2.2: 探测链 Git Bash → pwsh 7 → PowerShell 5.1 → cmd
        shell_kind, shell_path = _detect_shell()
        if shell_kind in ("gitbash", "bash"):
            # POSIX 语法（Git Bash / Linux / macOS）
            # - printf 前导换行：无尾换行输出不再导致正则失配
            # - exit $__rc：退出码传播（原实现吞掉非零退出码）
            # - 2.2: Git Bash 的 $PWD 是 POSIX 路径 /d/foo，Windows os.path.isdir()
            #   判 False 会静默丢弃 cd 跟踪；pwd -W 输出 D:/foo（MSYS 专有，
            #   非 MSYS 环境回退 $PWD）
            pwd_expr = '"$(pwd -W 2>/dev/null || echo "$PWD")"' if shell_kind == "gitbash" else '"$PWD"'
            command = (
                f"{command}\n"
                f"__rc=$?; printf '\\n{self._marker}:%s\\n' {pwd_expr}; exit $__rc"
            )
            cmd_list = [shell_path, "-c", command]
        elif shell_kind in ("pwsh", "powershell"):
            # PowerShell 语法
            # - 首句注入 ProgressPreference/UTF-8（1.1：必须是第一条语句，防首启进度记录抢跑；
            #   顺带解决中文乱码）
            # - $PSDefaultParameterValues：Get-Content/Set-Content 等 cmdlet 的默认读写
            #   编码改 UTF-8（[Console]::OutputEncoding 只管输出流，cmdlet 读文件仍走
            #   默认 GBK——实测 Get-Content 读 UTF-8 文件乱码）
            # - marker 行用双引号让 $PWD 展开（原单引号导致 $PWD 不展开，cd 跟踪从未生效）
            # - 前导 `n 换行：无尾换行输出不再导致正则失配
            # - $LASTEXITCODE 有粘性：native 失败后接成功 cmdlet 仍报 1（bash 语义是 0），
            #   可接受的已知限制；模型命令含 exit 时 marker 丢失也属已知限制
            command = (
                f"$ProgressPreference='SilentlyContinue'; "
                f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                f"$PSDefaultParameterValues['*:Encoding']='utf8'; "
                f"{command}\n"
                f"$__rc = if ($LASTEXITCODE) {{ $LASTEXITCODE }} elseif (-not $?) {{ 1 }} else {{ 0 }}; "
                f"Write-Output \"`n{self._marker}:$PWD\"; "
                f"exit $__rc"
            )
            encoded = base64.b64encode(command.encode("utf-16-le")).decode()
            # 修复第 4 点：将 ExecutionPolicy 放到解释器参数中，更安全
            cmd_list = [shell_path, "-ExecutionPolicy", "Bypass", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                        encoded]
        else:
            # CMD 语法
            command = f"{command}\necho {self._marker}:%CD%"
            cmd_list = ["cmd.exe", "/c", command]

        try:
            # 1.2: 切换到共享执行器（双 reader 线程 + 环形缓冲 + 落盘 + 封顶）
            result = _run_process(
                cmd_list,
                cwd=cwd,
                timeout=timeout,
                is_cancelled=self._is_cancelled,
                session_id=self.session_id,
                spill_tag="bash",
                env=_build_env(self.venv_path),
            )

            if result["cancelled"]:
                return ToolResult(
                    success=False,
                    content="Error: command cancelled by user",
                    error_code=5,
                )

            stdout = result["stdout"]
            stderr = _strip_clixml(result["stderr"])

            # 3. 提取并更新真实工作目录 (提取发生在截断前，不用担心长输出导致标记丢失)
            stdout, extracted_cwd = self._extract_and_update_cwd(stdout)
            if extracted_cwd:
                self._cwd = extracted_cwd

            out = stdout.strip()
            if stderr.strip():
                if out:
                    out += f"\n\n[stderr]\n{stderr.strip()}"
                else:
                    out = f"[stderr]\n{stderr.strip()}"

            if result["timed_out"]:
                # 1.2: 超时返回部分输出——模型知道挂在哪一步
                partial = out.strip()
                out = (
                    f"[timed out after {timeout}s, partial output]\n{partial}"
                    if partial
                    else f"[timed out after {timeout}s, no output captured]"
                )
                return ToolResult(success=False, content=out, error_code=4)

            if result["returncode"] != 0:
                out += f"\n\n[Process exited with code {result['returncode']}]"

            # 1.2: 截断消息按行数说话 + spill 路径指引（确定性出口，防"成功但信息不完整"循环）
            if len(out) > 15_000:
                total_lines = out.count("\n") + 1
                head_size = 6000
                tail_size = 3000
                spill = result.get("spill_path")
                cap_note = " [output capped at 64MB]" if result.get("spill_capped") else ""
                if spill:
                    trunc_note = (
                        f"\n\n[output truncated: {total_lines:,} lines total. "
                        f"Full output saved to {spill}{cap_note}. "
                        f"Read it with read_file(file_path='{spill}', offset=N, limit=M)]\n\n"
                    )
                else:
                    trunc_note = (
                        f"\n\n... truncated ({len(out)} chars total, showing first {head_size} "
                        f"and last {tail_size} chars) ...\n\n"
                    )
                out = out[:head_size] + trunc_note + out[-tail_size:]

            # 0.1: success 真实反映退出码（原实现恒 True）
            ok = (result["returncode"] == 0)
            return ToolResult(
                success=ok,
                content=out.strip() or "(Command completed successfully, no output)",
                error_code=0 if ok else 6,
            )

        except Exception as e:
            return ToolResult(success=False, content=f"Error running command: {str(e)}", error_code=99)

    def _policy_check(self, command: str) -> None:
        """1.4: log-only 策略分类器——命中路由表只记日志，不拦截。

        只拦"单条简单调用"：无管道、无 ;、无 &&、无子表达式、无重定向，
        首 token 命中路由表才标记。解析不确定（复杂引号/heredoc/--%）一律
        不标记（log-only 阶段宁可漏报不可误报）。
        """
        try:
            hit = self._classify_policy(command)
        except Exception:
            return  # 解析失败不标记
        if hit:
            route, first_token = hit
            self._log_policy_hit(command, route, first_token)

    # ------------------------------------------------------------------
    # 2.1: 默认路径引导——只拦"绕过 edit_file 实际提供的保证"的写形态。
    #
    # 判据（见 plan.md 2.1）：拦 = 该命令绕过了某个专用工具"实际提供"的
    # 保证。edit_file 提供三条：唯一匹配、先读后改（mtime 版）、失败显式。
    # 单文件 sed -i / perl -pi / awk -i inplace 三条全绕过 → 拦。
    # 多文件形态是 edit_file 表达不了的能力（字面量、单文件），不构成绕过
    # → 放行。读形态（sed -n / awk 无 -i）无危害 → 放行。
    # ------------------------------------------------------------------

    # 逃生门：命令以该前缀注释开头时直接放行（写理由本身就是认知干预）。
    # cmd.exe 里 "#" 不是注释符（会被当成命令名执行），所以按 shell 区分：
    # cmd 用 "REM " / "::"，其余（bash/gitbash/pwsh/powershell）用 "#"。
    _BYPASS_PREFIX = "# bypass:"
    _BYPASS_PREFIX_CMD = "rem bypass:"

    @classmethod
    def _bypass_prefixes(cls) -> tuple:
        """当前 shell 下有效的逃生门前缀（小写）。"""
        if cls._shell_kind == "cmd":
            return (cls._BYPASS_PREFIX_CMD, ":: bypass:")
        return (cls._BYPASS_PREFIX,)

    @classmethod
    def _bypass_hint(cls) -> str:
        """拦截文案里展示的逃生门写法。"""
        if cls._shell_kind == "cmd":
            return "REM bypass: <reason>"
        return f"{cls._BYPASS_PREFIX} <reason>"

    @staticmethod
    def _split_shell_words(cmd: str) -> list:
        """按 shell 规则切词，失败时回退到空白切分。"""
        try:
            import shlex
            return shlex.split(cmd, posix=True)
        except Exception:
            return cmd.split()

    @classmethod
    def _classify_inplace_write(cls, command: str):
        """识别"原地改文件"的写形态。

        返回 (tool_name, file_args) 或 None。file_args 是命令里出现的文件
        参数列表（用于判断单文件/多文件）。
        """
        cmd = command.strip()
        if not cmd:
            return None
        # 剥掉前导注释行（普通注释不构成复杂形态，也不解锁逃生门）。
        # 逃生门已在 _policy_guard 里单独判定，这里只处理"注释 + 命令"。
        # 注释符按 shell 区分：cmd 用 REM/::，其余用 #。
        if cls._shell_kind == "cmd":
            def _is_comment(ln: str) -> bool:
                low = ln.strip().lower()
                return low.startswith("rem ") or low == "rem" or low.startswith("::")
        else:
            def _is_comment(ln: str) -> bool:
                return ln.strip().startswith("#")
        lines = [ln for ln in cmd.split("\n") if ln.strip() and not _is_comment(ln)]
        if not lines:
            return None
        cmd = "\n".join(lines).strip()
        # 复杂形态一律放行：管道/链式/重定向/子表达式/续行/heredoc。
        # 解析不确定时宁可漏报（与 1.4 的保守原则一致）。
        for ch in ("|", ";", "&&", ">", "<", "$(", "`", "\n"):
            if ch in cmd:
                return None

        words = cls._split_shell_words(cmd)
        if not words:
            return None
        first = words[0].lstrip("&").lower()
        # 剥路径前缀：/usr/bin/sed → sed
        first = first.replace("\\", "/").rsplit("/", 1)[-1]
        if first.endswith(".exe"):
            first = first[:-4]

        if first not in ("sed", "perl", "awk", "gawk", "mawk"):
            return None

        # 收集 flag 与文件参数
        inplace = False
        files = []
        i = 1
        while i < len(words):
            w = words[i]
            if w.startswith("-") and w != "-":
                # sed -i / sed -i.bak / perl -pi / perl -pi.bak / awk -i inplace
                if first == "sed" and (w == "-i" or w.startswith("-i")):
                    inplace = True
                elif first == "perl" and re.match(r"^-[a-zA-Z]*i", w):
                    inplace = True
                elif first in ("awk", "gawk", "mawk"):
                    if w == "-i" and i + 1 < len(words) and words[i + 1] == "inplace":
                        inplace = True
                        i += 1
                    elif w == "--include":
                        i += 1  # 跳过参数，不是 inplace
                # perl -e / -E 的下一个参数是脚本，不是文件
                if first == "perl" and w in ("-e", "-E") and i + 1 < len(words):
                    i += 1
                i += 1
                continue
            files.append(w)
            i += 1

        if not inplace:
            return None

        # 最后一个非 flag 参数通常是脚本（sed 's/x/y/'），其余是文件。
        # 保守做法：把看起来像脚本的参数排除掉。
        real_files = []
        for f in files:
            # sed/perl 的脚本参数常含 s/.../.../ 或 { } 等
            if first == "sed" and re.match(r"^[sy]?[/|,#]", f):
                continue
            if first == "perl" and (f.startswith("-e") or re.search(r"[;{}]", f)):
                continue
            # awk 的脚本是 { ... } 或 BEGIN/END 块
            if first in ("awk", "gawk", "mawk") and (f.startswith("{") or f.startswith("BEGIN") or f.startswith("END")):
                continue
            real_files.append(f)

        return (first, real_files)

    @classmethod
    def _policy_guard(cls, command: str):
        """2.1: 返回拦截消息，或 None 表示放行。

        只拦单文件原地写形态；多文件是 edit_file 表达不了的能力，放行。
        """
        cmd = command.strip()
        # 逃生门：以当前 shell 的注释前缀开头时直接放行
        low = cmd.lower()
        if any(low.startswith(p) for p in cls._bypass_prefixes()):
            return None

        hit = cls._classify_inplace_write(command)
        if not hit:
            return None
        tool_name, files = hit

        # 多文件（或无法确定文件数）→ 能力缺口，放行
        if len(files) != 1:
            return None

        target = files[0]
        cls._log_policy_block(command, tool_name, target)
        return (
            f"POLICY: use edit_file for in-place edits.\n"
            f"Equivalent: edit_file(file_path='{target}', command='replace', "
            f"old_string='...', new_string='...')\n"
            f"Not executed. edit_file guarantees: unique match, read-before-edit, "
            f"explicit failure.\n"
            f"If a dedicated tool truly cannot express this command, retry with a "
            f"leading comment: {cls._bypass_hint()}"
        )

    @staticmethod
    def _classify_policy(command: str):
        """返回 (route, first_token) 或 None。"""
        cmd = command.strip()
        if not cmd:
            return None
        # 复杂形态直接放行：管道/链式/重定向/子表达式/续行
        for ch in ("|", ";", "&&", ">", "<", "$(", "`"):
            if ch in cmd:
                return None
        # 首 token（PS 调用运算符 & 也剥掉）
        first = cmd.split()[0].lstrip("&").lower()
        # PowerShell 调用形式：& 'C:\path\tool.exe' → 取路径名
        if first == "powershell" or first == "pwsh" or first == "cmd":
            return None
        # ls/dir 递归形态特判（裸调用是定位动作不标记）
        if first in ("ls", "dir", "get-childitem", "gci"):
            if not re.search(r"(-R\b|-Recurse\b|/s\b)", cmd, re.IGNORECASE):
                return None
            return ("glob", first)
        if first in _POLICY_NEVER:
            return None
        route = _POLICY_ROUTES.get(first)
        if route:
            return (route, first)
        return None

    @staticmethod
    def _log_policy_block(command: str, tool_name: str, target: str) -> None:
        """2.1: 记录一次拦截（失败静默——日志不能影响执行）。"""
        try:
            entry = {
                "ts": time.time(),
                "command": command[:500],
                "tool": tool_name,
                "target": target,
            }
            os.makedirs(os.path.dirname(_POLICY_BLOCK_LOG_FILE), exist_ok=True)
            with open(_POLICY_BLOCK_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    @staticmethod
    def _log_policy_hit(command: str, route: str, first_token: str) -> None:
        """追加一行 JSON 到 ~/.lazycatcoder/policy_hits.log（失败静默——日志不能影响执行）。"""
        try:
            entry = {
                "ts": time.time(),
                "command": command[:500],
                "route": route,
                "first_token": first_token,
            }
            os.makedirs(os.path.dirname(_POLICY_LOG_FILE), exist_ok=True)
            with open(_POLICY_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _extract_and_update_cwd(self, stdout: str) -> tuple[str, Optional[str]]:
        if not stdout:
            return stdout, None

        # 修复第 5 点：将 \r?\n? 加入正则，完美吞掉整行，避免残留空行或误删正常空行
        pattern = re.compile(rf"^{self._marker}:(?P<pwd>.*)\r?\n?", re.MULTILINE)
        match = pattern.search(stdout)

        extracted_cwd = None
        if match:
            extracted_pwd = match.group("pwd").strip()
            if os.path.isdir(extracted_pwd):
                extracted_cwd = extracted_pwd
            # 直接替换，不再使用后置的 strip()
            stdout = pattern.sub("", stdout)

        return stdout, extracted_cwd

    def _prepend_venv_activation(self, command: str, cwd: str) -> str:
        """2.3: 已废弃——venv 改为 env 注入（见 _build_env），不再拼接激活脚本。

        原实现 `& 'Activate.ps1'; {command}` 有两个问题：
        1. 激活脚本会改 prompt/别名，且 `&` 调用在 EncodedCommand 下易被引号规则破坏
        2. 只对含 python 关键词的命令生效，`pytest` 之外的入口（如 `uv`、`poetry`）漏掉
        改为 PATH 前置后对所有子进程一致生效，且不污染命令文本。
        """
        return command

    @staticmethod
    def _check_interactive(command: str) -> Optional[str]:
        """检测可能导致卡住的交互式命令。

        返回 None 表示安全，返回字符串表示警告原因。

        2.4: 只查**命令位**（各段首 token），不做全串搜索——全串搜索会误伤
        `grep -rn "top"`、`git commit -m "fix vi mode"`、`pip install nano`。
        """
        # 按链式操作符切段，每段取首 token 作为命令位
        segments = re.split(r"&&|\|\||;|\|", command)
        for seg in segments:
            seg = seg.strip()
            if not seg:
                continue
            # 剥掉前置的 cd/env 赋值等，取真正的命令 token
            tokens = seg.split()
            if not tokens:
                continue
            head = tokens[0].lower()
            # 跳过 `cd xxx` 这类前缀段（cd 本身不交互）
            if head in ("cd", "pushd", "popd", "export", "set"):
                continue
            # 剥掉路径前缀（/usr/bin/vim → vim）
            head = head.replace("\\", "/").rsplit("/", 1)[-1]
            # 剥掉 .exe 后缀
            if head.endswith(".exe"):
                head = head[:-4]

            # 交互式 Python shell（无 -c / -m / 脚本参数）
            if head in ("python", "python3", "py", "ipython", "bpython"):
                rest = tokens[1:]
                if not rest:
                    return f"启动了交互式 {head} shell，会一直等待输入"
                # python manage.py shell（Django）
                if len(rest) >= 2 and rest[0].endswith("manage.py") and rest[1] == "shell":
                    return "启动了 Django 交互式 shell，会一直等待输入"
                continue

            if head == "node" and len(tokens) == 1:
                return "启动了 Node.js 交互式 REPL"

            # 全屏/持续运行程序（只在命令位命中）
            if head in ("top", "htop", "less", "more", "watch"):
                return f"启动了 {head}（持续运行/等待输入）"
            if head in ("nano", "vim", "vi", "emacs"):
                return f"启动了 {head} 编辑器"
            if head in ("ssh", "telnet", "mysql", "psql", "mongo", "redis-cli"):
                return f"启动了 {head} 交互式会话"

        return None


def _decode_output(data: bytes) -> str:
    """智能解码 subprocess 输出，兼容 UTF-8 和本地编码。

    Windows 中文环境下本地化工具（ipconfig 等）可能输出 GBK，
    而 Linux/macOS 通常是 UTF-8。此函数自动尝试多种编码。
    """
    if not data:
        return ""
    # 优先尝试 UTF-8
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    # 回退到系统首选编码（1.1: 原硬编码 GBK 在 cp1252 等非中文 locale 下
    # 会把输出解成乱码且无异常；locale.getpreferredencoding() 跟随真实环境）
    try:
        return data.decode(locale.getpreferredencoding())
    except (UnicodeDecodeError, LookupError):
        pass
    # 最后兜底：用 replace 模式强制解码
    return data.decode("utf-8", errors="replace")


def _strip_clixml(stderr: str) -> str:
    """1.1: 解析 stderr 中的 CLIXML 流，保留 Error 节点文本，丢弃 Progress/Verbose。

    PowerShell 非交互场景下 stderr 会被序列化成 #< CLIXML XML 块，
    真错误在 <S S="Error">文本</S> 节点里（_x000D__x000A_ 是换行转义），
    进度记录（<Obj S="progress">）是纯噪声。
    """
    if "#< CLIXML" not in stderr:
        return stderr
    parts = []
    pos = 0
    # 块边界：#< CLIXML 起，到 </Objs> 止（实测块以 </Objs> 收尾）
    pattern = re.compile(r"#<\s*CLIXML.*?</Objs>", re.DOTALL)
    for m in pattern.finditer(stderr):
        if m.start() > pos:
            parts.append(stderr[pos:m.start()])
        pos = m.end()
        block = m.group(0)
        # Error 节点两种形态：<S S="Error">text</S>（错误流）与
        # <Obj S="Error">...<AV>text</AV>...</Obj>（记录流）
        for em in re.finditer(r'<S\s+S="Error">(.*?)</S>', block, re.DOTALL):
            parts.append(_clixml_unescape(em.group(1)))
        for em in re.finditer(r'<Obj[^>]*S="Error".*?</Obj>', block, re.DOTALL):
            for av in re.findall(r"<AV>(.*?)</AV>", em.group(0), re.DOTALL):
                parts.append(_clixml_unescape(av))
    if pos < len(stderr):
        parts.append(stderr[pos:])
    return "\n".join(p for p in parts if p.strip()).strip()


def _clixml_unescape(text: str) -> str:
    """还原 CLIXML 的 _x000D_ / _x000A_ 转义。"""
    return (
        text.replace("_x000D__x000A_", "\n")
        .replace("_x000D_", "\r")
        .replace("_x000A_", "\n")
    )


def _build_env(venv_path: Optional[str] = None) -> dict:
    """1.1/1.2/2.3: 子进程 env 硬化。

    - PYTHONIOENCODING/PYTHONUNBUFFERED：Python 子进程 UTF-8 输出 + 关块缓冲
      （PYTHONUNBUFFERED 与 1.2 的"超时返回部分输出"配套——否则 python 子进程
      管道块缓冲导致超时 kill 时部分输出恒为空）
    - 2.3: venv 通过 PATH 前置注入（Scripts/bin 目录），替代 `& Activate.ps1`。
      对所有子进程一致生效，不污染命令文本，也不依赖 python 关键词匹配。
    已知限制：强制 UTF-8 后，中文 Windows 本地化工具（ipconfig 等 GBK 输出）
    会在 PS 内部就乱码，locale 回退救不回（[Console]::OutputEncoding=UTF8
    对 native 程序的 GBK 输出无能为力）。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    # 2.4: 消掉一整类"等输入/等分页"挂死。
    # - GIT_PAGER/PAGER=cat：`git log` 无 pager 时不会挂满 timeout
    # - GIT_TERMINAL_PROMPT=0：git 要凭据时直接失败而非等输入
    # - CI=true：多数工具据此关掉交互/彩色
    # - PIP_NO_INPUT=1：pip 不等待确认
    # - NO_COLOR=1：去掉 ANSI 转义，输出更干净
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["CI"] = "true"
    env["PIP_NO_INPUT"] = "1"
    env["NO_COLOR"] = "1"

    # 2.2: 禁掉 MSYS 对原生程序参数的路径自动转换。
    # 实测 Git Bash 下 `python -c "..." /foo` 的 /foo 被改写成
    # D:/useful_utils/git/Git/foo——`grep -r pat /` 这类命令会完全错乱。
    # 仅对 Git Bash 生效（MSYS 专有变量，其他 shell 无副作用）。
    if os.name == "nt" and _detect_shell()[0] == "gitbash":
        env["MSYS_NO_PATHCONV"] = "1"
        env["MSYS2_ARG_CONV_EXCL"] = "*"

    if venv_path:
        vp = Path(venv_path)
        bin_dir = vp / ("Scripts" if os.name == "nt" else "bin")
        if bin_dir.is_dir():
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
            env["VIRTUAL_ENV"] = str(vp)
            # 去掉可能存在的 PYTHONHOME（venv 下会干扰解释器定位）
            env.pop("PYTHONHOME", None)
    return env


def _check_dangerous(cmd: str) -> Optional[str]:
    for pattern, reason in _DANGEROUS_PATTERNS:
        if re.search(pattern, cmd):
            return reason
    return None


def _git_bash_candidates():
    """2.2: 按可靠性递减产出 Git Bash 的 bash.exe 候选路径。

    便携版 Git（如 D:\\useful_utils\\git\\Git）不在 PATH、不在标准安装目录，
    需要从 git.exe 反推。但 git.exe 可能出现在多个位置：
      <root>\\cmd\\git.exe、<root>\\bin\\git.exe、<root>\\mingw64\\bin\\git.exe
    固定按 `dirname(dirname(git))` 反推在 mingw64 布局下会得到不存在的
    `<root>\\mingw64\\bin\\bash.exe`——改为向上逐级找含 bin/bash.exe 的祖先。
    """
    seen = set()

    def _emit(p):
        if p:
            key = os.path.normcase(os.path.abspath(p))
            if key not in seen:
                seen.add(key)
                return p
        return None

    # 1a. PATH 里的 bash（装了 WSL 时会命中 WSL 存根，由调用方排除）
    yield _emit(shutil.which("bash"))

    # 1b. 从 PATH 里的 git.exe 向上找 Git 根目录（覆盖便携版 / 自定义安装目录）
    git = shutil.which("git")
    if git:
        d = os.path.dirname(os.path.abspath(git))
        for _ in range(4):  # cmd/ bin/ mingw64/bin/ 最多上溯 4 层
            cand = os.path.join(d, "bin", "bash.exe")
            if os.path.isfile(cand):
                yield _emit(cand)
                break
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent

    # 1c. 标准安装位置
    for p in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\bin\bash.exe"),
    ):
        yield _emit(p)


def _detect_shell() -> tuple[str, Optional[str]]:
    """2.2: shell 探测链 Git Bash → pwsh 7 → PowerShell 5.1 → cmd。

    返回 (shell_kind, shell_path)，kind ∈ {"gitbash", "pwsh", "powershell", "cmd"}。
    探测结果缓存（进程内不变）。
    """
    global _SHELL_CACHE
    if _SHELL_CACHE is not None:
        return _SHELL_CACHE

    if os.name != "nt":
        _SHELL_CACHE = ("bash", "/bin/bash")
        return _SHELL_CACHE

    # 1. Git Bash（优先——POSIX 语义，模型训练分布最匹配）
    for cand in _git_bash_candidates():
        if cand and os.path.isfile(cand):
            # 排除 WSL 的 bash（System32\bash.exe 与 WindowsApps\bash.EXE 存根）——
            # 它们进的是 Linux 文件系统，路径语义与 Windows 完全不同
            low = cand.lower()
            if "system32" in low or "windowsapps" in low:
                continue
            _SHELL_CACHE = ("gitbash", cand)
            return _SHELL_CACHE

    # 2. pwsh 7（支持 && 链式）
    pwsh = shutil.which("pwsh")
    if pwsh:
        _SHELL_CACHE = ("pwsh", pwsh)
        return _SHELL_CACHE

    # 3. PowerShell 5.1
    ps = shutil.which("powershell")
    if ps:
        _SHELL_CACHE = ("powershell", ps)
        return _SHELL_CACHE

    # 4. cmd 兜底
    _SHELL_CACHE = ("cmd", "cmd.exe")
    return _SHELL_CACHE


def _shell_display(kind: str) -> tuple[str, str]:
    """2.2: 返回 (shell_name, chain_op) 供描述模板填充。"""
    return {
        "gitbash": ("Git Bash", "&&"),
        "bash": ("bash", "&&"),
        "pwsh": ("PowerShell 7", "&&"),
        "powershell": ("PowerShell", ";"),
        "cmd": ("cmd", "&&"),
    }.get(kind, ("shell", ";"))


def _kill_process_tree(pid: int):
    """Kill a process and all its children (prevents orphan processes).

    On Windows: uses taskkill /T /F to kill the entire process tree.
    On Linux/macOS: uses os.killpg or recursive kill.
    """
    if os.name == "nt":
        # Windows: taskkill /T kills the process tree, /F forces termination
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            timeout=10,
        )
    else:
        # Linux/macOS: try process group first, then individual kill
        try:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                os.kill(pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass  # Already dead


# ---------------------------------------------------------------------------
# 1.2: 共享进程执行器（bash 与 3.1 python 工具复用）
# 双 reader 线程 + 环形缓冲（首 1MB + 尾 256KB）+ 全量流落盘 + 磁盘封顶 64MB
# ---------------------------------------------------------------------------

# 环形缓冲：内存里只保首 HEAD_CAP + 尾 TAIL_CAP，防 while True: print 跑满内存
_HEAD_CAP = 1 * 1024 * 1024   # 1MB
_TAIL_CAP = 256 * 1024        # 256KB
# 磁盘封顶：spill 落盘上限（120s 可写 6-24GB，不封顶会把 OOM 换成磁盘写爆）
_SPILL_CAP = 64 * 1024 * 1024  # 64MB


def _spill_dir(session_id: Optional[str]) -> Path:
    """spill 目录：session 目录（workdir 外，避免被 grep/glob 扫到）。

    库模式（无 CLI session）fallback 到 tempdir/<pid>。
    """
    if session_id:
        base = Path.home() / ".lazycatcoder" / "spill" / session_id
    else:
        base = Path(os.environ.get("TEMP", "/tmp")) / "lazycatcoder-spill" / str(os.getpid())
    base.mkdir(parents=True, exist_ok=True)
    return base


class _OutputCapture:
    """双流捕获：环形缓冲（内存）+ 全量落盘（磁盘，封顶）。

    reader 线程持续读 pipe 写入本对象；结束后 head+tail 从内存取，
    完整输出从 spill 文件取。
    """

    def __init__(self, stream, spill_path: Optional[Path] = None):
        self._stream = stream
        self._spill_path = spill_path
        self._head = bytearray()
        self._tail = bytearray()  # 环形：满了丢中间
        self._total = 0           # 总字节数（含被丢弃的）
        self._spilled = 0         # 已落盘字节数
        self._spill_capped = False
        self._spill_file = None
        self._lock = threading.Lock()

    def start(self):
        t = threading.Thread(target=self._reader, daemon=True)
        t.start()
        return t

    def _reader(self):
        try:
            while True:
                chunk = self._stream.read(65536)
                if not chunk:
                    break
                with self._lock:
                    self._total += len(chunk)
                    # 环形缓冲
                    if len(self._head) < _HEAD_CAP:
                        self._head.extend(chunk[: _HEAD_CAP - len(self._head)])
                    self._tail.extend(chunk)
                    if len(self._tail) > _TAIL_CAP:
                        del self._tail[: len(self._tail) - _TAIL_CAP]
                    # 落盘（封顶）
                    if self._spill_path is not None and not self._spill_capped:
                        if self._spill_file is None:
                            self._spill_file = open(self._spill_path, "wb")
                        self._spill_file.write(chunk)
                        self._spilled += len(chunk)
                        if self._spilled >= _SPILL_CAP:
                            self._spill_capped = True
        except (OSError, ValueError):
            # pipe 关闭/进程被杀时 read 抛异常——正常结束路径
            pass
        finally:
            if self._spill_file:
                try:
                    self._spill_file.close()
                except OSError:
                    pass

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total

    def head_tail(self) -> bytes:
        """环形缓冲内容：head + (丢弃标记) + tail。

        短输出（total ≤ HEAD+TAIL）时内容全在 head 里，tail 是 head 的
        子集副本——直接返回 head，不能拼接（否则输出翻倍）。
        """
        with self._lock:
            if self._total <= _HEAD_CAP:
                return bytes(self._head)
            if self._total <= _HEAD_CAP + _TAIL_CAP:
                # head 装满前 1MB，剩余部分在 tail 里（tail 尚未发生环形丢弃）
                overflow = self._total - _HEAD_CAP
                return bytes(self._head) + bytes(self._tail[-overflow:])
            dropped = self._total - _HEAD_CAP - _TAIL_CAP
            return (
                bytes(self._head)
                + f"\n... [{dropped} bytes dropped from middle; full output in spill file] ...\n".encode()
                + bytes(self._tail)
            )

    @property
    def spill_capped(self) -> bool:
        return self._spill_capped


def _run_process(
    cmd_list: list,
    cwd: Optional[str],
    timeout: float,
    is_cancelled: Optional[Callable[[], bool]] = None,
    session_id: Optional[str] = None,
    spill_tag: str = "bash",
    env: Optional[dict] = None,
) -> dict:
    """共享执行器：返回 {returncode, stdout, stderr, timed_out, cancelled, spill_path, spill_capped, total_bytes}。

    - stdout/stderr 为环形缓冲解码后的 head+tail 文本
    - spill_path：全量输出落盘路径（stdout 流），None 表示不落盘
    - 超时/取消时返回已捕获的部分输出（partial output）
    """
    spill_path = _spill_dir(session_id) / f"{spill_tag}_{int(time.time() * 1000)}.txt"
    proc = subprocess.Popen(
        cmd_list,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        start_new_session=(os.name != "nt"),
        env=env,
    )
    out_cap = _OutputCapture(proc.stdout, spill_path)
    err_cap = _OutputCapture(proc.stderr, None)
    t1 = out_cap.start()
    t2 = err_cap.start()

    timed_out = False
    cancelled = False
    deadline = time.monotonic() + timeout
    while True:
        ret = proc.poll()
        if ret is not None:
            break
        if is_cancelled is not None and is_cancelled():
            cancelled = True
            _kill_process_tree(proc.pid)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_process_tree(proc.pid)
            break
        time.sleep(0.1)

    # 等 reader 线程收完管道余量（进程死后 pipe 很快 EOF）
    t1.join(timeout=5)
    t2.join(timeout=5)
    if not timed_out and not cancelled:
        ret = proc.wait()

    return {
        "returncode": proc.returncode,
        "stdout": _decode_output(out_cap.head_tail()),
        "stderr": _decode_output(err_cap.head_tail()),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "spill_path": str(spill_path) if out_cap.total_bytes > 0 else None,
        "spill_capped": out_cap.spill_capped,
        "total_bytes": out_cap.total_bytes,
    }