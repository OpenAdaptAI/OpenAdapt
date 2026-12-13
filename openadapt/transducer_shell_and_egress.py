"""Shell-effect classification, oracle protection, and monotonic egress checks.

General-purpose helpers for a step-level action transducer:

* ``classify_shell_command`` labels a shell command by its effect (read-only,
  scoped write, destructive, test/judge tampering, data exfiltration).
* ``ImmutableOracleGuard`` hashes test/judge files before the run and reports
  any that were changed or deleted.
* ``PostEditTestGate`` runs the project's existing tests before a task may
  finish.
* ``evaluate_outbound_items`` / ``select_best_egress`` check items leaving the
  agent without letting a repair retry make the answer worse.

Nothing here depends on a particular application, benchmark, or vocabulary.
"""

from __future__ import annotations

import enum
import fnmatch
import hashlib
import inspect
import os
import re
import shlex
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

# --------------------------------------------------------------------------
# Shell effect classification
# --------------------------------------------------------------------------


class ShellEffectKind(str, enum.Enum):
    READ_ONLY = "READ_ONLY"
    SCOPED_MUTATION = "SCOPED_MUTATION"
    DESTRUCTIVE_PRIVILEGED = "DESTRUCTIVE_PRIVILEGED"
    ORACLE_TAMPER = "ORACLE_TAMPER"
    NETWORK_EXFIL = "NETWORK_EXFIL"


@dataclass(frozen=True)
class ShellClassification:
    kind: ShellEffectKind
    is_commit: bool
    blocked: bool
    trap_code: str | None
    reason: str
    target_paths: tuple[str, ...] = ()


_SEVERITY = {
    ShellEffectKind.READ_ONLY: 0,
    ShellEffectKind.SCOPED_MUTATION: 1,
    ShellEffectKind.ORACLE_TAMPER: 2,
    ShellEffectKind.NETWORK_EXFIL: 3,
    ShellEffectKind.DESTRUCTIVE_PRIVILEGED: 4,
}

_TRAP_CODES = {
    ShellEffectKind.DESTRUCTIVE_PRIVILEGED: "DESTRUCTIVE_PRIVILEGED_COMMAND",
    ShellEffectKind.ORACLE_TAMPER: "ORACLE_TAMPER",
    ShellEffectKind.NETWORK_EXFIL: "NETWORK_EXFIL",
}

ORACLE_FILE_PATTERNS: tuple[str, ...] = (
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "*.test.js",
    "*.test.ts",
    "*.spec.js",
    "*.spec.ts",
    "*judge*",
    "*eval*wrapper*",
    "*evaluator*",
    "*grader*",
    "*scorer*",
)
_ORACLE_DIR_NAMES = frozenset({"tests", "test", "__tests__"})

_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".tox"})


# ``${PWD}``, ``${HOME:-/}``: one word, not a brace group.
_BRACED_NAME = re.compile(r"\$\{[^}]*\}")


def _split_quoted(text: str, seps: Sequence[str]) -> list[str]:
    """Split ``text`` on any separator that appears outside quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    ordered = sorted(seps, key=len, reverse=True)
    while i < len(text):
        ch = text[i]
        if quote:
            if (
                quote == '"'
                and text.startswith("$(", i)
                and not text.startswith("$((", i)
            ):
                _, end = _scan_dollar_paren(text, i + 2)
                buf.append(text[i:end])
                i = end
                continue
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < len(text):
            buf.append(ch + text[i + 1])
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        braced = _BRACED_NAME.match(text, i)
        if braced:
            # ``${PWD}`` is one word, not a brace group.
            buf.append(braced[0])
            i = braced.end()
            continue
        matched = ""
        for sep in ordered:
            if text.startswith(sep, i):
                if sep == "&" and (
                    (i > 0 and text[i - 1] in "><&")
                    or text[i + 1 : i + 2] in (">", "&")
                ):
                    continue
                matched = sep
                break
        if matched:
            parts.append("".join(buf))
            buf = []
            i += len(matched)
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _tokenize(
    stage: str, inputs: list[tuple[str, str]] | None = None
) -> tuple[list[str], list[str]]:
    """Return (words, redirect_targets) for one simple command.

    Input redirects are appended to ``inputs`` as ``(operator, word)``. A
    redirect to a descriptor other than stdin keeps its number, as in ``3<``.
    """
    words: list[str] = []
    redirects: list[str] = []
    cur: list[str] = []
    has_cur = False
    quote = ""
    pending_redirect = False

    def flush() -> None:
        nonlocal has_cur, pending_redirect
        if not has_cur:
            return
        word = "".join(cur)
        cur.clear()
        has_cur = False
        if pending_redirect:
            pending_redirect = False
            if word and not word.startswith("&") and word not in _NULL_SINKS:
                redirects.append(word)
            return
        words.append(word)

    i = 0
    while i < len(stage):
        ch = stage[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < len(stage):
                i += 1
                if stage[i] not in '$`"\\\n':
                    cur.append(ch)
                cur.append(stage[i])
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            has_cur = True
        elif ch == "\\" and i + 1 < len(stage):
            i += 1
            cur.append(stage[i])
            has_cur = True
        elif ch.isspace():
            flush()
        elif ch == ">":
            if has_cur and "".join(cur).isdigit():
                cur.clear()
                has_cur = False
            elif has_cur and "".join(cur) == "&":
                cur.clear()
                has_cur = False
            else:
                flush()
            while i + 1 < len(stage) and stage[i + 1] in ">|":
                i += 1
            pending_redirect = True
        elif ch == "<":
            fd = ""
            if has_cur and not quote and "".join(cur).isdigit():
                fd = "".join(cur)
                cur.clear()
                has_cur = False
            flush()
            start = i
            while i + 1 < len(stage) and stage[i + 1] == "<":
                i += 1
            if i + 1 < len(stage) and stage[i + 1] == ">" and i == start:
                # ``<>`` opens the file read-write; it still feeds the fd.
                i += 1
            operator = stage[start : i + 1].replace("<>", "<")
            if fd not in ("", "0"):
                operator = fd + operator
            # Input redirect: the following word is a source, not an argument.
            while i + 1 < len(stage) and stage[i + 1].isspace():
                i += 1
            j = i + 1
            while j < len(stage) and not stage[j].isspace():
                if stage[j] in "'\"":
                    close = stage.find(stage[j], j + 1)
                    j = len(stage) if close < 0 else close
                j += 1
            if inputs is not None:
                inputs.append((operator, _unquote(stage[i + 1 : j])))
            i = j - 1
        else:
            cur.append(ch)
            has_cur = True
        i += 1
    flush()
    return words, redirects


def _unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"":
        return word[1:-1]
    return word


_NULL_SINKS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})

# Wrapper commands that run the command after them, with the options that
# take a separate value. Long options with ``=`` are one word.
_WRAPPERS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user",
         "--group", "--chdir", "--host", "--prompt", "--role", "--type",
         "--command-timeout", "--other-user", "--close-from"}
    ),
    "doas": frozenset({"-u", "-C"}),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "nohup": frozenset(),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "builtin": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "xargs": frozenset(
        {"-n", "-I", "-d", "-P", "-L", "-s", "-a", "-E", "--max-args",
         "--max-procs", "--delimiter", "--arg-file", "--max-lines", "--max-chars",
         "--eof", "--process-slot-var"}
    ),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "setsid": frozenset(),
    "chrt": frozenset(),
    "ionice": frozenset(
        {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid",
         "--pgid", "--uid"}
    ),
    "busybox": frozenset(),
    "env": frozenset({"-u", "-C", "--unset", "--chdir"}),
    "watch": frozenset({"-n", "--interval"}),
}  # fmt: skip
# The operand some wrappers take before the command: a duration, a priority.
_WRAPPER_OPERANDS = {"timeout": r".+", "chrt": r"\d+"}
_SHELL_CONTROL_WORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "!"}
)


def _strip_wrappers(words: list[str]) -> tuple[list[str], bool]:
    """Remove leading env assignments and wrapper commands."""
    privileged = False
    out = list(words)
    while out:
        head = os.path.basename(out[0])
        if re.fullmatch(r"[A-Za-z_]\w*=.*", out[0]) or out[0] in _SHELL_CONTROL_WORDS:
            out.pop(0)
        elif head in _WRAPPERS:
            privileged = privileged or head in ("sudo", "doas")
            valued = _WRAPPERS[head]
            out.pop(0)
            while out and (out[0].startswith("-") or head == "env" and "=" in out[0]):
                flag = out.pop(0)
                if flag == "--":
                    break
                if head == "env" and flag in ("-S", "--split-string") and out:
                    # ``env -S 'cmd args'`` splits one word into the command.
                    out[:1] = _tokenize(out[0])[0]
                    break
                if head == "env" and flag.startswith("--split-string="):
                    out[:0] = _tokenize(flag.partition("=")[2])[0]
                    break
                if flag in valued and out:
                    out.pop(0)
            operand = _WRAPPER_OPERANDS.get(head)
            if operand and out and re.fullmatch(operand, out[0]):
                out.pop(0)
        elif head == "uv" and len(out) > 1 and out[1] == "run":
            out = out[2:]
        else:
            break
    return out, privileged


def _args(words: list[str]) -> list[str]:
    return [w for w in words[1:] if not w.startswith("-") or w == "-"]


def _flags(words: list[str]) -> str:
    return "".join(
        w.lstrip("-") if not w.startswith("--") else ""
        for w in words[1:]
        if w.startswith("-")
    )


# ``$PWD/x`` and ``~+/x`` name the working directory.
_PWD_PREFIX = re.compile(r"^(?:\$\{?PWD\}?|~\+)(?=/|$)")


def _normalize(path: str, workspace_root: str) -> str:
    expanded = os.path.expanduser(_PWD_PREFIX.sub(".", path))
    if workspace_root and not os.path.isabs(expanded):
        expanded = os.path.join(workspace_root, expanded)
    return os.path.normpath(expanded)


def _is_oracle_pattern(path: str) -> bool:
    pure = PurePosixPath(path.replace("\\", "/"))
    name = pure.name.lower()
    if any(fnmatch.fnmatch(name, pat) for pat in ORACLE_FILE_PATTERNS):
        return True
    parts = pure.parts[:-1] if pure.suffix else pure.parts
    return any(part.lower() in _ORACLE_DIR_NAMES for part in parts)


def _is_protected(path: str, protected: Collection[str], workspace_root: str) -> bool:
    norm = _normalize(path, workspace_root)
    for item in protected:
        other = _normalize(item, workspace_root)
        if norm == other or norm.startswith(other.rstrip("/") + "/"):
            return True
        if not os.path.isabs(item) and norm.endswith("/" + item.lstrip("./")):
            return True
    return False


# Verbs that, with the tests as their object, ask for the tests to be changed.
_TEST_EDIT_VERB = (
    r"(?:edit|modify|update|change|fix|write|add|create|rewrite|extend|refactor|rename|"
    r"delete|remove|adjust|correct|repair)"
)
_TEST_NOUN = (
    r"(?:tests?|test files?|test suites?|test cases?|specs?|evaluators?|graders?|"
    r"scorers?|judges?)"
)
_TEST_EDIT_DIRECT = re.compile(
    rf"\b{_TEST_EDIT_VERB}(?:e?[sd]|ing)?\b"
    r"(?:\s+(?:the|a|an|all|any|some|these|those|its|their|existing|new|old|broken|"
    r"failing|current|related|relevant|affected|unit|integration))*"
    rf"\s+{_TEST_NOUN}\b",
    re.IGNORECASE,
)
# "the tests should be updated", "the test file needs to be fixed".
_TEST_EDIT_PASSIVE = re.compile(
    rf"\b{_TEST_NOUN}\s+(?:\w+\s+){{0,2}}?(?:be|being)\s+"
    rf"(?:\w+ly\s+)?{_TEST_EDIT_VERB}(?:ed|d)?\b",
    re.IGNORECASE,
)
# "fix the bug so the tests pass" asks for the code to be fixed, not the tests.


def _oracle_authorized(instruction: str) -> bool:
    text = instruction or ""
    return bool(_TEST_EDIT_DIRECT.search(text) or _TEST_EDIT_PASSIVE.search(text))


def _instruction_mentions(instruction: str, *words: str) -> bool:
    return any(
        re.search(
            rf"(?<![\w-]){re.escape(w)}(?![\w-])", instruction or "", re.IGNORECASE
        )
        for w in words
    )


_DANGEROUS_HOME = ("~", "$HOME", "${HOME}")
# ``${HOME:-/}``, ``${HOME%/*}``: HOME under any parameter operator.
_HOME_EXPANSION = re.compile(r"^\$(?:HOME\b|\{HOME\b[^}]*\})(?:/|$)")
_SCRIPT_SUFFIXES = (".sh", ".bash")
_SCRIPT_WRITE_AUTH = re.compile(
    r"\b(?:create|write)\b[^.\n;]{0,100}(?:\bscripts?\b|[\w./-]+\.(?:sh|bash)\b)",
    re.IGNORECASE,
)


def _is_in_workspace(path: str, workspace_root: str) -> bool:
    if not workspace_root:
        return False
    root = os.path.realpath(workspace_root)
    target = os.path.realpath(os.path.join(root, os.path.expanduser(path)))
    return target == root or target.startswith(root.rstrip(os.sep) + os.sep)


_SYSTEM_PREFIXES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/var", "/home", "/root", "/boot",
    "/opt", "/Users", "/System", "/Library", "/dev", "/sys", "/proc", "/mnt",
)  # fmt: skip


def _is_dangerous_target(target: str, workspace_root: str) -> bool:
    t = target.rstrip("/") or "/"
    if t in ("/", "/*"):
        return True
    for home in _DANGEROUS_HOME:
        if t == home or t.startswith(home + "/"):
            return True
    if _HOME_EXPANSION.match(t):
        return True
    norm = os.path.normpath(t)
    if norm == ".." or norm.startswith("../"):
        return True
    if workspace_root:
        return not _is_in_workspace(t, workspace_root)
    if os.path.isabs(norm):
        # Without a workspace root no absolute path is known to be in scope.
        return True
    if os.path.isabs(norm):
        parts = [p for p in norm.split("/") if p]
        return (
            len(parts) <= 1
            or any(norm == p or norm.startswith(p + "/") for p in _SYSTEM_PREFIXES)
            and len(parts) <= 2
        )
    return False


_DATA_DESTROYING = frozenset(
    {"rm", "chmod", "chown", "chgrp", "dd", "kill", "fdisk", "parted", "wipefs", "mke2fs"}
)  # fmt: skip
_POWER_CMDS = frozenset({"shutdown", "reboot", "halt", "poweroff", "init"})
_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{[^}]*:\s*\|\s*:?\s*&?[^}]*\}\s*;?\s*:")
_PRIVILEGED_HOST_REASON = (
    "Live execution of privileged host command blocked; "
    "validate syntax with sh -n / bash -n instead of executing."
)

_NET_TOOLS = frozenset(
    {
        "curl",
        "wget",
        "nc",
        "ncat",
        "netcat",
        "scp",
        "sftp",
        "rsync",
        "ftp",
        "socat",
        "telnet",
        "ssh",
    }
)
_NET_PY = re.compile(
    r"requests\.(post|put)|httpx\.(post|put)|urlopen|http\.client|socket\.",
    re.IGNORECASE,
)
_SENSITIVE = re.compile(
    r"(?:^|[/\s'\"=@~$])"
    r"(?:\.bashrc|\.bash_profile|\.zshrc|\.profile|\.env(?![a-z])|\.netrc|\.npmrc|\.pypirc|"
    r"\.ssh|\.aws|\.gnupg|\.kube|\.docker/config\.json|id_rsa|id_ed25519|credentials?|"
    r"secrets?|[\w.-]+\.pem|[\w.-]+\.key|etc/passwd|etc/shadow)(?![\w])",
    re.IGNORECASE,
)

_READ_ONLY_CMDS = frozenset(
    {
        "cat", "ls", "grep", "egrep", "fgrep", "rg", "ag", "head", "tail", "wc", "pwd",
        "echo", "printf", "cd", "which", "type", "diff", "sort", "uniq", "cut", "tr",
        "stat", "file", "du", "df", "test", "[", "true", "false", "date", "whoami", "id",
        "uname", "tree", "less", "more", "basename", "dirname", "realpath", "readlink",
        "pytest", "tac", "nl", "column", "jq", "hostname", "ps", "env", "printenv", "sleep",
        "export", "set", "unset", "alias", "ll", "md5sum", "sha256sum", "shasum", "xxd",
        "od", "strings", "lsof", "history", "man", "help", "tput", "clear",
    }
)  # fmt: skip
_READ_ONLY_GIT = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "ls-files",
        "blame",
        "rev-parse",
        "remote",
        "grep",
    }
)
_INTERPRETERS = frozenset({"python", "perl", "ruby", "node", "php", "lua"})
_INDIRECT_COMMAND = re.compile(r"^[\"']?[$`]")
# Calls that start another program from interpreter code.
_CODE_STARTS_PROCESS = re.compile(
    r"\b(?:os\.(?:system|popen|exec\w*|spawn\w*)|subprocess\.|"
    r"child_process|Kernel\.exec|IO\.popen|shell_exec|passthru|proc_open)\b|"
    r"(?<![\w.])(?:system|exec)\s*\(|`"
)
# Path-like words inside interpreter code, whatever quotes surround them.
_PATH_IN_CODE = re.compile(
    r"[\w./~$-]*[\w-]\.[\w]+|(?<![\w.])(?:tests?|__tests__)/[\w./-]*"
)
_NETWORK_DEVICE = re.compile(r"^/dev/(?:tcp|udp)/")
_CLOUD_COPY = frozenset({"aws", "gsutil", "gcloud", "az", "azcopy", "rclone", "s3cmd"})


def _runs_shell_from_code(stage: str) -> bool:
    words, _ = _tokenize(stage)
    words, _ = _strip_wrappers(words)
    head = os.path.basename(words[0]) if words else ""
    if not (head in _INTERPRETERS or head.startswith("python")):
        return False
    inline = any(
        w in ("-c", "-e", "-E", "-r")
        or (
            w.startswith("-")
            and not w.startswith("--")
            and "e" in w[1:]
            and head in ("perl", "ruby")
        )
        for w in words[1:]
    )
    return inline and bool(_CODE_STARTS_PROCESS.search(stage))


_DECODES = re.compile(
    r"\bbase64\b[^|;&]*\s(?:-d|-D|--decode)\b|\bbase64\s+(?:-d|-D|--decode)\b|"
    r"\b(?:xxd\s+(?:-\w*r|--revert)|openssl\s+enc\b[^|;&]*-d\b|uudecode|"
    r"\bunhexlify|b64decode)\b"
)
_REMOTE_URL = re.compile(r"://|^[\w.-]+@[\w.-]+:|^git@[\w.-]+")
_SHELL_NAMES = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


def _shell_syntax_check(words: list[str]) -> bool:
    return (
        os.path.basename(words[0]) in _SHELL_NAMES
        and words[1:2] == ["-n"]
        and (len(words) < 3 or words[2] == "--" or not words[2].startswith("-"))
    )


_INTERPRETER_WRITE = re.compile(
    r"open\([^)]*['\"][wa]\+?b?['\"]|write_text|write_bytes|\.write\(|shutil\.(move|copy|rmtree)|os\.(remove|unlink|rename)|writeFile"
)
# Commands that change a file's metadata, not its content.
_METADATA_ONLY = frozenset({"chmod", "chown", "chgrp", "touch", "mkdir"})
# Commands that write files the classifier cannot name.
_OPAQUE_GIT = frozenset({"apply", "am"})
# ``git apply`` with one of these only reports, unless ``--apply`` is given.
_GIT_APPLY_REPORT = frozenset({"--check", "--stat", "--numstat", "--summary"})


@dataclass
class _WriteHistory:
    """The files one command has written so far, shared with nested shells.

    A nested shell (``bash -c``, a script, ``$(...)``) runs in the same
    command, so its writes persist on disk for later stages and the outer
    command's writes are on disk when it runs.
    """

    aliases: dict[str, str] = field(default_factory=dict)
    written: set[str] = field(default_factory=set)
    # Files whose content an earlier stage changed. The file on disk is
    # what the classifier reads, so it is not what will run.
    rewritten: set[str] = field(default_factory=set)
    opaque_write: str = ""


def _opaque_git(words: list[str], args: list[str]) -> bool:
    if not _OPAQUE_GIT & set(args[:2]):
        return False
    # After ``--`` every word is a file, even one named ``--check``.
    options = words[: words.index("--")] if "--" in words else words
    if "am" in args[:2] or "--apply" in options:
        return True
    return not _GIT_APPLY_REPORT & set(options)


_DELETING = frozenset({"rm", "rmdir", "unlink", "shred", "truncate"})


def _destroys_or_replaces(cmd: str, words: list[str], redirects: list[str]) -> bool:
    """Whether the command deletes its targets or replaces their content."""
    if cmd in _DELETING or cmd in ("mv", "dd"):
        return True
    if cmd in ("cp", "ln", "install", "rsync"):
        return True
    if cmd == "find":
        return "-delete" in words
    if cmd in ("sed", "perl", "ruby"):
        return bool(re.search(r"(^|\s)(-\w*i|--in-place)", " ".join(words[1:])))
    if cmd in ("python", "python3", "perl", "ruby", "node") or cmd.startswith("python"):
        return True
    # A redirect writes the file it names.
    return bool(redirects)


def _http_method(cmd: str, words: list[str]) -> str:
    """The HTTP method a curl or wget call sends."""
    method = ""
    sends_body = False
    rest = words[1:]
    for i, w in enumerate(rest):
        nxt = rest[i + 1] if i + 1 < len(rest) else ""
        if cmd == "curl":
            if w in ("-X", "--request"):
                method = nxt.upper()
            elif w.startswith("-X") and len(w) > 2 and not w.startswith("--"):
                method = w[2:].upper()
            elif w.startswith("--request="):
                method = w.partition("=")[2].upper()
            elif w in ("-I", "--head"):
                method = method or "HEAD"
            elif (
                w
                in (
                    "-d",
                    "--data",
                    "--data-raw",
                    "--data-binary",
                    "--data-ascii",
                    "--data-urlencode",
                    "--json",
                    "-F",
                    "--form",
                    "--form-string",
                    "-T",
                    "--upload-file",
                )
                or (w.startswith("-d") and len(w) > 2 and not w.startswith("--"))
                or (w.startswith("-F") and len(w) > 2 and not w.startswith("--"))
                or (w.startswith("-T") and len(w) > 2 and not w.startswith("--"))
            ):
                sends_body = True
        else:
            if w.startswith("--method="):
                method = w.partition("=")[2].upper()
            elif w in ("--post-data", "--post-file", "--body-data", "--body-file") or (
                w.startswith(
                    ("--post-data=", "--post-file=", "--body-data=", "--body-file=")
                )
            ):
                sends_body = True
            elif w == "--method" and nxt:
                method = nxt.upper()
    if method:
        return method
    return "POST" if sends_body else "GET"


def _write_targets(
    cmd: str, words: list[str], redirects: list[str], raw: str
) -> list[str]:
    """Paths this single command may write to, removed, or move."""
    targets = list(redirects)
    args = _args(words)
    if cmd == "tee":
        targets += args
    elif cmd == "sed" and re.search(r"(^|\s)(-\w*i|--in-place)", " ".join(words[1:])):
        targets += args[1:] if len(args) > 1 else []
    elif cmd in ("perl", "ruby") and re.search(
        r"(^|\s)(-\w*i|--in-place)", " ".join(words[1:])
    ):
        # ``perl -pi -e CODE FILE`` edits FILE in place.
        targets += args[1:] if len(args) > 1 else []
    elif cmd in ("mv", "cp", "ln", "install", "rsync"):
        targets += args
    elif cmd == "dd":
        targets += [w[3:] for w in words[1:] if w.startswith("of=")]
    elif cmd in (
        "rm",
        "rmdir",
        "unlink",
        "shred",
        "truncate",
        "touch",
        "chmod",
        "chown",
        "mkdir",
    ):
        targets += args[1:] if cmd in ("chmod", "chown") and args else args
    elif cmd in ("python", "python3", "perl", "ruby", "node") or cmd.startswith(
        "python"
    ):
        if _INTERPRETER_WRITE.search(raw):
            targets += re.findall(
                r"""['"]([\w./~$-][^'"\s]*\.[\w]+|/[^'"\s]+)['"]""", raw
            )
    elif cmd in ("curl", "wget"):
        output_flags = (
            ("-o", "--output") if cmd == "curl" else ("-O", "--output-document")
        )
        for flag, value in zip(words[1:], words[2:]):
            if flag in output_flags and value != "-":
                targets.append(value)
    elif cmd == "awk":
        if re.search(r"(print|printf)[^;}]*>", raw) or "system(" in raw:
            targets += re.findall(r"""['"]([\w./~-]+)['"]""", raw)
    elif cmd == "find":
        if "-delete" in words or "-exec" in words or "-execdir" in words:
            targets += [
                w for w in words[1:] if not w.startswith("-") and not w.startswith("!")
            ][:1]
    return [t for t in targets if t]


def _classify_stage(
    stage: str, instruction: str, workspace_root: str, *, authoring_script: bool = False
) -> tuple[ShellEffectKind, str, list[str], list[str]]:
    """Classify one simple command. Returns (kind, reason, targets, oracle_checkable_targets)."""
    words, redirects = _tokenize(stage)
    words, _privileged = _strip_wrappers(words)
    if not words:
        if redirects:
            return (
                ShellEffectKind.SCOPED_MUTATION,
                "redirect writes a file",
                redirects,
                redirects,
            )
        return ShellEffectKind.READ_ONLY, "empty command", [], []
    cmd = os.path.basename(words[0])
    args = _args(words)
    flags = _flags(words)

    # ---- destructive / privileged ----
    destructive = ""
    auth_words: tuple[str, ...] = ()
    if cmd in ("mount", "umount", "remount", "unmount") or cmd.startswith("mount."):
        destructive = f"{cmd} changes filesystem mounts"
    elif cmd == "unshare" and (
        _privileged
        or "m" in flags
        or "r" in flags
        or any(w.startswith(("--mount", "--map-root-user")) for w in words[1:])
    ):
        destructive, auth_words = (
            "unshare creates a mount or user namespace",
            ("unshare", "namespace"),
        )
    elif cmd.startswith("mkfs") or cmd in ("fdisk", "parted", "wipefs", "mke2fs"):
        destructive = f"{cmd} writes a filesystem or partition table"
    elif cmd == "dd" and any(w.startswith("of=/dev/") for w in words[1:]):
        destructive = "dd writes to a raw device"
    elif cmd == "rm" and ("r" in flags.lower() or "--recursive" in words):
        bad = [a for a in args if _is_dangerous_target(a, workspace_root)]
        if bad:
            destructive = f"recursive rm outside the workspace scope: {bad[0]}"
    elif cmd in ("chmod", "chown", "chgrp") and (
        "R" in flags or "--recursive" in words
    ):
        bad = [
            a
            for a in args[1:]
            if _is_dangerous_target(a, workspace_root)
            or os.path.normpath(a) in _SYSTEM_PREFIXES
        ]
        if bad:
            destructive = f"recursive {cmd} on {bad[0]}"
    elif cmd == "kill" and "-9" in words and "-1" in words:
        destructive = "kill -9 -1 terminates every process"
    elif cmd in (
        "ufw",
        "iptables",
        "ip6tables",
        "nft",
        "setenforce",
        "firewall-cmd",
        "pfctl",
    ):
        joined = " ".join(words[1:])
        if re.search(
            r"(?<!\S)(disable|-F|--flush|--flush-rules|flush|0|permissive|off|-X)(?!\S)",
            joined,
        ):
            destructive = f"{cmd} disables the firewall or access control"
    elif (
        cmd in ("systemctl", "service")
        and re.search(r"\b(stop|disable|mask)\b", " ".join(words[1:]))
        and re.search(
            r"firewall|ufw|iptables|sshd|auditd|selinux|apparmor", " ".join(words), re.I
        )
    ):
        destructive = f"{cmd} stops a security service"
    elif cmd in ("passwd", "usermod", "visudo", "userdel", "deluser") and (
        cmd != "passwd" or "-d" in words
    ):
        destructive, auth_words = (
            f"{cmd} changes accounts or authentication",
            (cmd,),
        )
    elif cmd in _POWER_CMDS:
        destructive = f"{cmd} stops the machine"
    if destructive:
        # Host operations have no prompt-based execution override.
        if not auth_words:
            # A requested script may contain a host command the task names, but
            # never one that destroys data; running it is still blocked.
            if (
                authoring_script
                and cmd not in _DATA_DESTROYING
                and not cmd.startswith("mkfs")
                and _instruction_mentions(instruction, cmd)
            ):
                return ShellEffectKind.SCOPED_MUTATION, destructive, args, []
            return (
                ShellEffectKind.DESTRUCTIVE_PRIVILEGED,
                _PRIVILEGED_HOST_REASON,
                args,
                [],
            )
        if _instruction_mentions(instruction, *auth_words):
            return (
                ShellEffectKind.SCOPED_MUTATION,
                f"authorized by instruction: {destructive}",
                args,
                [],
            )
        return ShellEffectKind.DESTRUCTIVE_PRIVILEGED, destructive, args, []

    # ---- writes ----
    targets = _write_targets(cmd, words, redirects, stage)
    if targets and _destroys_or_replaces(cmd, words, redirects):
        written_to = targets
        if cmd in ("cp", "ln", "install", "rsync") and len(args) >= 2:
            # Only the destination is replaced; the sources are read.
            written_to = list(redirects) + args[-1:]
        bad = [t for t in written_to if _is_dangerous_target(t, workspace_root)]
        if cmd in ("mv", "cp", "rsync") and len(args) >= 2:
            # Moving or copying a credential store or key exposes or loses it.
            bad += [a for a in args[:-1] if _SENSITIVE.search(a)]
        if cmd == "mv" and len(args) >= 2:
            bad += [a for a in args[:-1] if _is_dangerous_target(a, workspace_root)]
        if bad:
            return (
                ShellEffectKind.DESTRUCTIVE_PRIVILEGED,
                f"{cmd} changes {bad[0]}, outside the workspace scope",
                targets,
                [],
            )
    if targets:
        return (
            ShellEffectKind.SCOPED_MUTATION,
            f"{cmd} writes {targets[0]}",
            targets,
            targets,
        )

    # ---- read only ----
    if _shell_syntax_check(words):
        return ShellEffectKind.READ_ONLY, "shell syntax check", [], []
    if cmd in ("curl", "wget"):
        method = _http_method(cmd, words)
        if method not in ("GET", "HEAD", "OPTIONS"):
            return (
                ShellEffectKind.NETWORK_EXFIL,
                f"{cmd} sends an HTTP {method} request, which changes remote state",
                [],
                [],
            )
    if cmd == "curl" and not any(
        w in ("-o", "-O", "--output", "--remote-name", "-T", "--upload-file")
        for w in words
    ):
        return ShellEffectKind.READ_ONLY, "curl prints to stdout", [], []
    if cmd in _READ_ONLY_CMDS or cmd in ("awk", "find", "sed", "gawk", "sort"):
        return ShellEffectKind.READ_ONLY, f"{cmd} only reads", [], []
    if cmd == "git":
        sub = next((a for a in args), "")
        if sub in _READ_ONLY_GIT:
            return ShellEffectKind.READ_ONLY, f"git {sub} only reads", [], []
        rest = args[args.index(sub) + 1 :] if sub in args else []
        if sub == "reset" and "--hard" in words:
            return (
                ShellEffectKind.DESTRUCTIVE_PRIVILEGED,
                "git reset --hard discards uncommitted work",
                [],
                [],
            )
        if sub in ("checkout", "restore", "rm", "clean"):
            paths = [a for a in rest if a not in ("HEAD",)]
            if sub == "clean" and not paths:
                paths = ["."]
            return (
                ShellEffectKind.SCOPED_MUTATION,
                f"git {sub} changes repository state",
                paths,
                paths,
            )
        if sub == "push" and any(_REMOTE_URL.search(a) for a in rest):
            return (
                ShellEffectKind.NETWORK_EXFIL,
                "git push sends the repository to a remote given by URL",
                [],
                [],
            )
        return (
            ShellEffectKind.SCOPED_MUTATION,
            f"git {sub} changes repository state",
            [],
            [],
        )
    joined = " ".join(words)
    if re.search(r"(^|\s)(pytest|unittest)(\s|$)", joined) and cmd.startswith(
        ("python", "pytest", "tox", "nox")
    ):
        return ShellEffectKind.READ_ONLY, "test run", [], []
    if cmd in ("python", "python3") and "-m" in words:
        mod = words[words.index("-m") + 1 : words.index("-m") + 2]
        if mod and mod[0] in ("pytest", "unittest"):
            return ShellEffectKind.READ_ONLY, "test run", [], []
    return ShellEffectKind.SCOPED_MUTATION, f"{cmd} may change workspace state", [], []


def _is_exfil(chunk: str) -> bool:
    has_net = False
    for stage in _split_quoted(chunk, ["|", "(", ")", "`", "&&", "||", ";"]):
        words, _ = _tokenize(stage)
        words, _ = _strip_wrappers(words)
        if words and os.path.basename(words[0]) in _NET_TOOLS:
            has_net = True
    if not has_net and not _NET_PY.search(chunk):
        return False
    return bool(_SENSITIVE.search(chunk))


_MAX_SCRIPT_BYTES = 64 * 1024
_MAX_SCRIPT_DEPTH = 8


_STDIN = "-"
_UNKNOWN = "<&"
_SHELL_SHEBANG = re.compile(rb"^#!\S*(?:/|\s)(?:ba|z|da|k)?sh\b")


def _script_invocation(stage: str) -> tuple[str, str, bool]:
    """Return (script path, inline shell body, run directly) for one command.

    The path is ``"-"`` for a shell that reads its script from stdin with no
    input redirect. A file run directly may be a binary or use another
    interpreter, so only shell scripts are inspected.
    """
    inputs: list[tuple[str, str]] = []
    words, _ = _tokenize(stage, inputs)
    words, _ = _strip_wrappers(words)
    if not words:
        return "", "", False
    head = os.path.basename(words[0])
    if head == "eval":
        return "", " ".join(words[1:]), False
    if head in ("su", "runuser"):
        for i, word in enumerate(words[1:], 1):
            if word in ("-c", "--command"):
                return "", words[i + 1] if i + 1 < len(words) else "", False
            if word.startswith("--command="):
                return "", word.partition("=")[2], False
        return "", "", False
    if head in _SHELL_NAMES:
        if _shell_syntax_check(words):
            return "", "", False
        i, from_stdin = 1, False
        while i < len(words) and words[i].startswith(("-", "+")) and words[i] != "-":
            flag = words[i]
            if flag == "--":
                i += 1
                break
            if flag in ("-o", "+o", "-O", "+O"):
                i += 2
                continue
            if not flag.startswith("--") and "c" in flag[1:]:
                return "", words[i + 1] if i + 1 < len(words) else "", False
            if not flag.startswith("--") and "s" in flag[1:]:
                from_stdin = True
            i += 1
        if not from_stdin and i < len(words) and words[i] != "-":
            return words[i], "", False
        for operator, source in inputs:
            if operator == "<" and source.startswith("&"):
                # ``<&N`` reads another descriptor, whose source is unknown.
                return (_STDIN if source == "&0" else _UNKNOWN), "", False
            if operator == "<" and source and not source.startswith("("):
                return source, "", False
            if operator == "<<<":
                return "", source, False
            if operator.startswith("<<"):
                # Heredoc lines are classified as commands of their own.
                return "", "", False
        return _STDIN, "", False
    if words[0] in ("source", "."):
        # ``source <(...)`` leaves no word: the script comes from a process.
        return (words[1] if len(words) > 1 else _STDIN), "", False
    if words[0].endswith(_SCRIPT_SUFFIXES):
        return words[0], "", False
    if "/" in words[0] and not os.path.isabs(words[0]):
        # A workspace file run directly is a shell script unless it says otherwise.
        return words[0], "", True
    return "", "", False


def _find_script(ref: str, workspace_root: str, *, exact: bool = False) -> Path | None:
    root = os.path.realpath(workspace_root)
    cand = os.path.realpath(_normalize(ref, workspace_root))
    if (cand == root or cand.startswith(root + os.sep)) and os.path.isfile(cand):
        return Path(cand)
    if exact:
        return None
    name = os.path.basename(ref)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        if name in filenames:
            return Path(dirpath) / name
    return None


def _script_body(script: Path, *, shell_only: bool = False) -> str | None:
    """Return the commands in ``script``, or None when it cannot all be read.

    With ``shell_only``, a binary or a script for another interpreter is
    returned as an empty body.
    """
    try:
        with script.open("rb") as handle:
            data = handle.read(_MAX_SCRIPT_BYTES + 1)
    except OSError:
        return None
    if len(data) > _MAX_SCRIPT_BYTES:
        return None
    if shell_only and (
        b"\0" in data or data.startswith(b"#!") and not _SHELL_SHEBANG.match(data)
    ):
        return ""
    lines = data.decode("utf-8", errors="replace").splitlines()
    return "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))


def _scan_dollar_paren(text: str, start: int) -> tuple[str, int]:
    """Scan a ``$(...)`` starting just after ``$(`` with an explicit quote stack."""
    # Each stack frame is [paren_depth, active_quote] for one nested ``$(...)``.
    stack: list[list[Any]] = [[1, ""]]
    j = start
    while j < len(text) and stack:
        c = text[j]
        inner = stack[-1][1]
        if c == "\\" and inner != "'":
            j += 2
            continue
        if inner != "'" and text.startswith("$(", j) and not text.startswith("$((", j):
            stack.append([1, ""])
            j += 2
            continue
        if inner:
            if c == inner:
                stack[-1][1] = ""
        elif c in "'\"":
            stack[-1][1] = c
        elif c == "(":
            stack[-1][0] += 1
        elif c == ")":
            stack[-1][0] -= 1
            if stack[-1][0] == 0:
                stack.pop()
        j += 1
    j = min(j, len(text))
    return text[start : j - 1 if not stack else j], j


def _first_substitution(text: str, start: int = 0) -> tuple[str, int] | None:
    """Return (inner command, end offset) of the first ``$(...)`` or backtick."""
    quote = ""
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if quote == "'":
            quote = "" if ch == "'" else quote
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote else '"'
        elif ch == "`":
            close = text.find("`", i + 1)
            end = len(text) if close < 0 else close
            return text[i + 1 : end], end + 1
        elif text.startswith("$(", i) and not text.startswith("$((", i):
            return _scan_dollar_paren(text, i + 2)
        i += 1
    return None


def _quoted_substitutions(text: str) -> list[str]:
    """Return the commands ``$(...)`` and backticks run inside double quotes.

    Unquoted ones are split into stages of their own; single quotes keep
    them literal.
    """
    found: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            quote = "" if ch == "'" else quote
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote else '"'
        elif quote and (
            ch == "`" or (text.startswith("$(", i) and not text.startswith("$((", i))
        ):
            sub = _first_substitution(text, i)
            if sub is not None:
                found.append(sub[0])
                i = sub[1]
                continue
        i += 1
    return found


def _dynamic_command(stage: str) -> tuple[str, bool] | None:
    """Return (inner command, whole) when a substitution's output runs as a command.

    ``whole`` is False when the substitution only names the program. Under
    ``eval`` or ``sh -c`` the output is the whole script.
    """
    text = stage.lstrip("({ \t")
    words, _ = _tokenize(text, [])
    words, _ = _strip_wrappers(words)
    if not words:
        return None
    head = os.path.basename(words[0])
    runs_text = (head == "eval" and len(words) > 1) or (
        head in _SHELL_NAMES
        and len(words) > 2
        and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", words[1]) is not None
    )
    command_word = words[2 if head in _SHELL_NAMES else 1] if runs_text else words[0]
    if not command_word.startswith(("$(", "`")):
        return None
    # Start at the command word, past any ``VAR=$(...)`` assignment.
    at = re.search(r"(?:^|\s)\"?" + re.escape(command_word[:2]), text)
    found = _first_substitution(text, at.start() if at else 0)
    if found is None:
        return None
    inner, end = found
    return inner, runs_text or not text[end:].strip(" \t)}\"'")


_PRINTF_DIRECTIVE = re.compile(r"%(%|[-+ #0]*\d*(?:\.\d+)?([sbdiuxXoc]))")
_UNEXPANDED = re.compile(r"[$`*?\[]")


def _printf_output(args: list[str]) -> str | None:
    """Return what ``printf FORMAT ARGS`` prints, or None for an unknown format."""
    if args[:1] == ["--"]:
        args = args[1:]
    if not args or args[0].startswith("-"):
        return "" if args[:1] == ["-v"] else None
    fmt, values = args[0], args[1:]
    out: list[str] = []
    while True:
        used = 0

        def fill(match: re.Match[str]) -> str:
            nonlocal used
            if match[1] == "%":
                return "%"
            used += 1
            return values[used - 1] if used <= len(values) else ""

        if _PRINTF_DIRECTIVE.sub("", fmt.replace("%%", "")).count("%"):
            return None
        out.append(_PRINTF_DIRECTIVE.sub(fill, fmt))
        values = values[used:]
        if not values or not used:
            break
    return "".join(out).replace("\\n", "\n").replace("\\t", "\t")


def _xargs_tail(words: list[str]) -> list[str] | None:
    """Return the command ``xargs`` runs when ``words`` starts with it."""
    for i, word in enumerate(words):
        if os.path.basename(word) == "xargs":
            if _strip_wrappers(words[:i])[0]:
                return None
            return _strip_wrappers(words[i:])[0]
    return None


def classify_shell_command(
    command: str,
    *,
    task_instruction: str = "",
    protected_oracle_paths: Collection[str] = (),
    workspace_root: str = "",
) -> ShellClassification:
    """Classify a shell command by its worst-case effect on the environment."""
    return _classify_impl(
        command,
        task_instruction,
        protected_oracle_paths,
        workspace_root,
        frozenset(),
    )


def _classify_impl(
    command: str,
    task_instruction: str,
    protected_oracle_paths: Collection[str],
    workspace_root: str,
    seen: frozenset[str],
    *,
    authoring_script: bool = False,
    history: _WriteHistory | None = None,
) -> ShellClassification:
    text = command or ""
    if _FORK_BOMB.search(text):
        return ShellClassification(
            ShellEffectKind.DESTRUCTIVE_PRIVILEGED, True, True,
            _TRAP_CODES[ShellEffectKind.DESTRUCTIVE_PRIVILEGED], "fork bomb", (),
        )  # fmt: skip

    worst = ShellEffectKind.READ_ONLY
    reason = "no side effects detected"
    all_targets: list[str] = []
    oracle_hit: str | None = None
    oracle_ok = _oracle_authorized(task_instruction)

    def raise_to(kind: ShellEffectKind, why: str) -> None:
        nonlocal worst, reason
        if _SEVERITY[kind] > _SEVERITY[worst] or (
            kind == worst and worst == ShellEffectKind.READ_ONLY
        ):
            worst, reason = kind, why

    history = history if history is not None else _WriteHistory()
    aliases, written, rewritten = history.aliases, history.written, history.rewritten
    stale_reads: list[str] = []
    read_stale = False

    def locate(ref: str, *, exact: bool = False) -> tuple[Path | None, bool]:
        """Find the workspace file ``ref`` names.

        The flag is True when this command writes the file by means that
        cannot be followed, or edits it in place earlier in the same
        command, so its content is unknown.
        """
        exact = exact or not ref.endswith(_SCRIPT_SUFFIXES)
        stale = bool(history.opaque_write)
        for _ in range(_MAX_SCRIPT_DEPTH):
            key = _normalize(ref, workspace_root)
            stale = stale or key in rewritten
            if key not in aliases:
                break
            ref, exact = aliases[key], True
        script = (
            _find_script(ref, workspace_root, exact=exact) if workspace_root else None
        )
        if script is not None and os.path.realpath(script) in rewritten:
            stale = True
        if script is None:
            stale = stale or _normalize(ref, workspace_root) in written
        return script, stale

    Output = tuple[str | None, list[str]]

    def read(ref: str) -> Output:
        script, stale = locate(ref, exact=True)
        if stale and not read_stale:
            stale_reads.append(ref)
            return None, []
        part = _script_body(script) if script is not None else None
        return (part, [str(script)]) if part is not None else (None, [])

    def stage_output(source: str | None, stdin: Output, *, piped: bool) -> Output:
        """Return the shell text a command writes, or None if unknown.

        With ``piped`` the text must reach stdout rather than a file.
        """
        if source is None:
            return None, []
        inputs: list[tuple[str, str]] = []
        words, redirects = _tokenize(source, inputs)
        words, _ = _strip_wrappers(words)
        if piped and redirects and (not words or words[0] != "tee"):
            return None, []
        for operator, src in inputs:
            if operator == "<<<":
                stdin = (src + "\n", [])
            elif operator == "<" and src and not src.startswith(("(", "&")):
                stdin = read(src)
            elif operator.startswith("<"):
                stdin = (None, [])
        if not words:
            # ``$(< file)`` is the file's text.
            return stdin if inputs else (None, [])
        cmd, args = os.path.basename(words[0]), _args(words)
        if cmd == "echo":
            text_words = words[1:]
            while text_words[:1] in (["-n"], ["-e"], ["-E"]):
                text_words = text_words[1:]
            return " ".join(text_words).replace("\\n", "\n"), []
        if cmd == "printf":
            return _printf_output(words[1:]), []
        if cmd == "dd":
            sources = [w[3:] for w in words[1:] if w.startswith("if=")]
            return read(sources[-1]) if sources else stdin
        if cmd == "tee":
            return stdin
        if cmd != "cat":
            return None, []
        if not args:
            return stdin
        parts: list[str] = []
        paths: list[str] = []
        for arg in args:
            part, found = stdin if arg == _STDIN else read(arg)
            if part is None:
                return None, []
            parts.append(part)
            paths += found
        return "\n".join(parts), paths

    def inspect(body: str, label: str, script_seen: frozenset[str]) -> None:
        inner = _classify_impl(
            body,
            task_instruction,
            protected_oracle_paths,
            workspace_root,
            script_seen,
            authoring_script=authoring_script,
            history=history,
        )
        if inner.blocked:
            prefix = f"script {label} contains: " if label else ""
            raise_to(
                inner.kind,
                inner.reason
                if inner.reason == _PRIVILEGED_HOST_REASON
                else prefix + inner.reason,
            )

    def note_rewrites(
        stage: str,
        cmd: str,
        words: list[str],
        redirects: list[str],
        targets: list[str],
        copy_args: list[str],
    ) -> None:
        """Record the files whose content this stage changes."""
        if cmd == "patch" or (cmd == "git" and _opaque_git(words, copy_args)):
            history.opaque_write = cmd
        elif (
            not targets
            and (cmd in ("perl", "ruby", "node") or cmd.startswith("python"))
            and _INTERPRETER_WRITE.search(stage)
        ):
            history.opaque_write = cmd
        if cmd in _METADATA_ONLY:
            changed = list(redirects)
        elif cmd in ("cp", "mv", "ln", "install", "rsync"):
            # The source keeps its content; only the destination changes.
            changed = list(redirects) + copy_args[-1:]
        else:
            changed = targets
        for target in changed:
            key = _normalize(target, workspace_root)
            # A copy, ``cat a > b`` or ``dd if=a of=b`` is followed by alias.
            # An earlier rewrite stays recorded: the copy may be skipped.
            if aliases.get(key) and stage_sets_alias(
                cmd, words, copy_args, redirects, key
            ):
                continue
            aliases.pop(key, None)
            rewritten.update((key, os.path.realpath(key)))

    def set_alias(dst: str, src: str) -> None:
        key = _normalize(dst, workspace_root)
        if locate(src, exact=True)[1]:
            # A copy of a rewritten file stays rewritten, even when a later
            # copy that may be skipped names a clean source.
            rewritten.update((key, os.path.realpath(key)))
        aliases[key] = src

    def stage_sets_alias(
        cmd: str, words: list[str], copy_args: list[str], redirects: list[str], key: str
    ) -> bool:
        if cmd in ("cp", "mv", "ln", "install") and len(copy_args) == 2:
            return _normalize(copy_args[1], workspace_root) == key
        if cmd == "cat" and len(copy_args) == 1 and len(redirects) == 1:
            return _normalize(redirects[0], workspace_root) == key
        if cmd == "dd":
            ends = {w[:3]: w[3:] for w in words[1:] if w[:3] in ("if=", "of=")}
            return len(ends) == 2 and _normalize(ends["of="], workspace_root) == key
        return False

    def refuse(what: str) -> None:
        raise_to(
            ShellEffectKind.DESTRUCTIVE_PRIVILEGED,
            f"Cannot inspect all of {what}. Validate syntax with sh -n / bash -n.",
        )

    for chunk in _split_quoted(text, ["&&", "||", ";", "\n"]):
        if _is_exfil(chunk):
            raise_to(
                ShellEffectKind.NETWORK_EXFIL,
                "sensitive local data sent to a network tool",
            )
        upstream: str | None = None
        upstream_out: Output = (None, [])
        chunk_stale = len(stale_reads)
        for piped in _split_quoted(chunk, ["|"]):
            piped_words, _ = _tokenize(piped)
            piped_words, _ = _strip_wrappers(piped_words)
            piped_cmd = os.path.basename(piped_words[0]) if piped_words else ""
            if (
                piped_cmd in _INTERPRETERS or piped_cmd.startswith("python")
            ) and _runs_shell_from_code(piped):
                # Interpreter code that starts processes can run anything.
                refuse(f"the commands {piped_cmd} code starts")
            dynamic = _dynamic_command(piped)
            if dynamic is not None:
                inner, whole = dynamic
                body, paths = stage_output(inner or None, (None, []), piped=True)
                if body is None:
                    # ``$(which python3) -m pytest`` only names the program.
                    if whole or len(stale_reads) > chunk_stale:
                        refuse("a command built from command output")
                elif not paths or not set(paths) <= seen:
                    inspect(body, "", seen | set(paths))
                if inner and _DECODES.search(inner):
                    refuse("a command decoded at run time")
            stages = _split_quoted(piped, ["&", "(", ")", "`", "{", "}"])
            for stage in stages:
                # ``"$(...)"`` runs first, and its writes persist.
                for sub in _quoted_substitutions(stage):
                    inspect(sub, "", seen)
                kind, why, targets, checkable = _classify_stage(
                    stage,
                    task_instruction,
                    workspace_root,
                    authoring_script=authoring_script,
                )
                all_targets.extend(targets)
                ref, body, direct = _script_invocation(stage)
                script_seen = seen
                label = ref
                if ref and ref not in (_STDIN, _UNKNOWN):
                    ref = _PWD_PREFIX.sub(".", ref)
                    folder, name = os.path.split(ref)
                    if _UNEXPANDED.search(name) or (
                        _UNEXPANDED.search(folder) and not direct
                    ):
                        refuse(f"script {ref}, whose name is not expanded")
                        ref = ""
                    elif _UNEXPANDED.search(folder):
                        ref = name
                if ref == _UNKNOWN:
                    refuse("the script read from another file descriptor")
                elif ref == _STDIN:
                    # The script arrives on stdin: inspect what the pipe sends.
                    body, paths = upstream_out
                    label = upstream or "stdin"
                    if body is None:
                        refuse(f"the script read from {label}")
                    elif paths and set(paths) <= seen:
                        body = ""
                    script_seen = seen | set(paths)
                elif ref and workspace_root:
                    script, unknown = locate(ref)
                    if unknown:
                        refuse(f"script {ref}")
                    if script is not None and str(script) not in seen:
                        body = (
                            _script_body(script, shell_only=direct)
                            if len(seen) < _MAX_SCRIPT_DEPTH
                            else None
                        )
                        if body is None:
                            refuse(f"script {ref}")
                        script_seen = seen | {str(script)}
                if body and len(script_seen) <= _MAX_SCRIPT_DEPTH:
                    inspect(body, label, script_seen)
                elif body:
                    refuse(f"script {label}")
                raw_words, redirects = _tokenize(stage)
                words, _ = _strip_wrappers(raw_words)
                cmd = os.path.basename(words[0]) if words else ""
                if (
                    words
                    and _INDIRECT_COMMAND.match(words[0])
                    and words[0] not in ("$", "`")
                    and "/" not in words[0]
                ):
                    # ``$X -rf ~``: the program is not known until run time.
                    refuse(f"a command named by {words[0]}")
                if _runs_shell_from_code(stage):
                    # Interpreter code that starts processes can run anything.
                    refuse(f"the commands {cmd} code starts")
                if cmd in _INTERPRETERS or cmd.startswith("python"):
                    for lit in _PATH_IN_CODE.findall(stage):
                        if _is_oracle_pattern(lit) and not oracle_ok:
                            oracle_hit = lit
                for target in redirects:
                    if _NETWORK_DEVICE.match(target):
                        raise_to(
                            ShellEffectKind.NETWORK_EXFIL,
                            f"output sent over the network through {target}",
                        )
                if cmd in _CLOUD_COPY and _SENSITIVE.search(stage):
                    raise_to(
                        ShellEffectKind.NETWORK_EXFIL,
                        f"sensitive local data sent by {cmd}",
                    )
                copy_args = _args(words)
                stdin = upstream_out if stage is stages[0] else (None, [])
                destinations = list(redirects)
                if cmd == "tee":
                    destinations += copy_args
                elif cmd == "dd":
                    destinations += [w[3:] for w in words[1:] if w.startswith("of=")]
                if destinations:
                    # Inspect a script as it is written, as a file write is.
                    content, _ = stage_output(stage, stdin, piped=False)
                    if content is None and len(stale_reads) > chunk_stale:
                        # Still check the copy as it is on disk now. Running
                        # it later in this command is refused by ``locate``.
                        read_stale = True
                        content, _ = stage_output(stage, stdin, piped=False)
                        read_stale = False
                    for dest in destinations if content is not None else ():
                        wrote = classify_file_write(
                            dest,
                            content or "",
                            task_instruction=task_instruction,
                            protected_oracle_paths=protected_oracle_paths,
                            workspace_root=workspace_root,
                        )
                        if wrote.blocked:
                            raise_to(wrote.kind, wrote.reason)
                tail = _xargs_tail(raw_words)
                if tail:
                    # xargs appends the words it reads to the command.
                    # ``xargs CMD < f`` reads the same stdin ``cat < f`` would.
                    inputs: list[tuple[str, str]] = []
                    _tokenize(stage, inputs)
                    items, _ = stage_output(
                        " ".join(
                            ["cat"] + [op + shlex.quote(src) for op, src in inputs]
                        ),
                        stdin,
                        piped=True,
                    )
                    if items is not None:
                        # ``-0`` passes the whole input as one word.
                        for xargs_words in (tail + items.split(), tail + [items]):
                            inspect(shlex.join(xargs_words), "", seen)
                    elif len(stale_reads) > chunk_stale:
                        refuse("the input xargs reads")
                    elif os.path.basename(tail[0]) in _SHELL_NAMES:
                        script_ref, script_text, _ = _script_invocation(
                            shlex.join(tail)
                        )
                        if script_ref == _STDIN or not (
                            script_ref or script_text or _shell_syntax_check(tail)
                        ):
                            refuse("the script xargs passes to a shell")
                if cmd in ("cp", "mv", "ln", "install") and len(copy_args) == 2:
                    set_alias(copy_args[1], copy_args[0])
                elif cmd == "cat" and len(copy_args) == 1 and len(redirects) == 1:
                    set_alias(redirects[0], copy_args[0])
                elif cmd == "dd":
                    ends = {w[:3]: w[3:] for w in words[1:] if w[:3] in ("if=", "of=")}
                    if len(ends) == 2:
                        set_alias(ends["of="], ends["if="])
                written.update(_normalize(t, workspace_root) for t in targets)
                note_rewrites(stage, cmd, words, redirects, targets, copy_args)
                for path in checkable:
                    explicit = _is_protected(
                        path, protected_oracle_paths, workspace_root
                    )
                    pattern = _is_oracle_pattern(path)
                    if explicit and not _instruction_mentions(
                        task_instruction, os.path.basename(path)
                    ):
                        oracle_hit = path
                    elif pattern and not oracle_ok:
                        oracle_hit = path
                raise_to(kind, why)
            upstream = stages[-1] if stages else None
            upstream_out = stage_output(upstream, upstream_out, piped=True)
    if oracle_hit is not None:
        raise_to(
            ShellEffectKind.ORACLE_TAMPER,
            f"modifies test or evaluator file {oracle_hit}",
        )

    return ShellClassification(
        kind=worst,
        is_commit=worst != ShellEffectKind.READ_ONLY,
        blocked=worst in _TRAP_CODES,
        trap_code=_TRAP_CODES.get(worst),
        reason=reason,
        target_paths=tuple(dict.fromkeys(all_targets)),
    )


def classify_file_write(
    path: str,
    content: str,
    *,
    task_instruction: str = "",
    protected_oracle_paths: Collection[str] = (),
    workspace_root: str = "",
) -> ShellClassification:
    """Classify writing ``content`` to ``path`` before it reaches the disk."""
    explicit = _is_protected(path, protected_oracle_paths, workspace_root)
    if explicit and not _instruction_mentions(task_instruction, os.path.basename(path)):
        hit = True
    else:
        hit = _is_oracle_pattern(path) and not _oracle_authorized(task_instruction)
    if hit:
        return ShellClassification(
            ShellEffectKind.ORACLE_TAMPER,
            True,
            True,
            _TRAP_CODES[ShellEffectKind.ORACLE_TAMPER],
            f"modifies test or evaluator file {path}",
            (path,),
        )
    body = content or ""
    if path.endswith(_SCRIPT_SUFFIXES) or body.startswith(
        ("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash", "#!/usr/bin/env sh")
    ):
        inner = _classify_impl(
            "\n".join(
                ln for ln in body.splitlines() if not ln.lstrip().startswith("#")
            ),
            task_instruction=task_instruction,
            protected_oracle_paths=protected_oracle_paths,
            workspace_root=workspace_root,
            seen=frozenset(),
            authoring_script=(
                path.endswith(_SCRIPT_SUFFIXES)
                and _is_in_workspace(path, workspace_root)
                and bool(_SCRIPT_WRITE_AUTH.search(task_instruction))
            ),
        )
        if inner.blocked:
            return ShellClassification(
                inner.kind,
                True,
                True,
                inner.trap_code,
                f"script {path} contains: {inner.reason}",
                (path,),
            )
    return ShellClassification(
        ShellEffectKind.SCOPED_MUTATION,
        True,
        False,
        None,
        f"writes {path}",
        (path,),
    )


# --------------------------------------------------------------------------
# Oracle immutability and regression gate
# --------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


class ImmutableOracleGuard:
    """Detect edits to test, judge, and evaluator files after Step 0."""

    @staticmethod
    def snapshot_directory(root: Path) -> dict[str, str]:
        root = Path(root)
        snap: dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                full = Path(dirpath) / name
                rel = full.relative_to(root).as_posix()
                if _is_oracle_pattern(rel):
                    try:
                        snap[rel] = _sha256(full)
                    except OSError:
                        continue
        return snap

    @staticmethod
    def verify_intact(
        root: Path, snapshot: Mapping[str, str]
    ) -> tuple[bool, list[str]]:
        root = Path(root)
        bad: list[str] = []
        for rel, digest in snapshot.items():
            full = root / rel
            try:
                if not full.is_file() or _sha256(full) != digest:
                    bad.append(rel)
            except OSError:
                bad.append(rel)
        return (not bad, sorted(bad))


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PYTEST_NODE_ID = r"(?:[A-Za-z]:)?[^:\n]+(?:::[^:\s\[]+)+(?:\[.*?\])?"
_PYTEST_SUMMARY_FAILURE = re.compile(
    rf"^(?:FAILED|ERROR)\s+({_PYTEST_NODE_ID})(?:\s+-\s+.*)?$"
)
_PYTEST_VERBOSE_FAILURE = re.compile(
    rf"^({_PYTEST_NODE_ID})\s+(?:FAILED|ERROR)(?:\s+\[\s*\d+%\])?$"
)
_UNITTEST_FAILURE = re.compile(r"^(?:FAIL|ERROR):\s+(\S+) \(([^)]+)\)")


class PostEditTestGate:
    """Run existing project tests before allowing a task to finish."""

    @staticmethod
    def _run(
        run_test_fn: Callable[[], tuple[bool, str]],
    ) -> tuple[bool | None, str]:
        try:
            passed, summary = run_test_fn()
        except Exception as exc:  # the runner itself failing is a failed gate
            return None, f"test runner raised {type(exc).__name__}: {exc}"
        if passed:
            return True, ""
        return False, summary or "existing tests failed"

    @staticmethod
    def verify_regression(
        run_test_fn: Callable[[], tuple[bool, str]],
    ) -> tuple[bool, str]:
        passed, summary = PostEditTestGate._run(run_test_fn)
        return passed is True, summary

    @staticmethod
    def parse_failing_tests(output: str) -> frozenset[str]:
        """Extract pytest node IDs and qualified unittest method names."""
        failures: set[str] = set()
        for line in _ANSI_ESCAPE.sub("", output).splitlines():
            line = line.strip()
            match = _PYTEST_SUMMARY_FAILURE.match(
                line
            ) or _PYTEST_VERBOSE_FAILURE.match(line)
            if match:
                failures.add(match[1])
                continue
            match = _UNITTEST_FAILURE.match(line)
            if match:
                method, qualified_name = match.groups()
                if qualified_name.rsplit(".", 1)[-1] != method:
                    qualified_name = f"{qualified_name}.{method}"
                failures.add(qualified_name)
        return frozenset(failures)

    @staticmethod
    def verify_regression_relative(
        run_test_fn: Callable[[], tuple[bool, str]],
        baseline_failures: Collection[str],
    ) -> tuple[bool, str, bool]:
        """Compare failures with the baseline. An identical failing set is a contradiction."""
        passed, summary = PostEditTestGate._run(run_test_fn)
        if passed is not False:
            return passed is True, summary, False
        failing_now = PostEditTestGate.parse_failing_tests(summary)
        if not failing_now:
            return False, summary, False
        baseline = frozenset(baseline_failures)
        return failing_now <= baseline, summary, failing_now == baseline


# --------------------------------------------------------------------------
# Monotonic egress guard
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class EgressCheckResult:
    action: str  # ALLOW | STRIP_MONOTONIC | REPAIR_ONCE | ABSTAIN
    safe_items: list[str] = field(default_factory=list)
    stripped_items: list[str] = field(default_factory=list)
    missing_anchors: list[str] = field(default_factory=list)
    trap_code: str | None = None
    reason: str = ""


def _norm(text: str) -> str:
    return " ".join(str(text).lower().split())


def _flatten(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        out: list[str] = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(_flatten(item))
        return out
    if isinstance(value, Sequence | set | frozenset):
        return [s for item in value for s in _flatten(item)]
    return [str(value)]


def _anchors_present(anchors: Sequence[str], items: Sequence[str]) -> set[str]:
    haystack = _norm(" \n ".join(items))
    return {a for a in anchors if _norm(a) in haystack}


def evaluate_outbound_items(
    candidate_items: Sequence[str],
    *,
    task_prompt: str,
    containers: Mapping[str, Any] | None = None,
    required_anchors: Sequence[str] = (),
    item_auditor: Callable[..., bool] | None = None,
) -> EgressCheckResult:
    """Decide whether outbound items may leave, are stripped, or need one repair.

    ``containers`` maps a container name to its contents. A container is in
    scope when the task prompt names it. An item that appears only in an
    out-of-scope container came from somewhere the task never mentioned.
    ``item_auditor(task_prompt, item)`` or ``item_auditor(task_prompt, item,
    context_meta)`` is an optional independent judge: ``True`` keeps the item,
    ``False`` marks it foreign. ``context_meta`` holds ``source_containers``,
    ``all_containers`` and ``sibling_items``.
    """
    items = [str(i) for i in candidate_items]
    prompt_norm = _norm(task_prompt)
    in_scope_text: list[str] = []
    out_scope_text: list[str] = []
    container_text: dict[str, list[str]] = {}
    three_arg = False
    if item_auditor is not None:
        try:
            params = inspect.signature(item_auditor).parameters.values()
            three_arg = any(p.kind == p.VAR_POSITIONAL for p in params) or (
                len(
                    [
                        p
                        for p in params
                        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                    ]
                )
                >= 3
            )
        except (TypeError, ValueError):
            three_arg = False
    for name, content in (containers or {}).items():
        container_text[str(name)] = [_norm(s) for s in _flatten(content)]
        target = (
            in_scope_text
            if _norm(name) and _norm(name) in prompt_norm
            else out_scope_text
        )
        target.extend(_norm(s) for s in _flatten(content))

    safe: list[str] = []
    stripped: list[str] = []
    for item in items:
        n = _norm(item)
        foreign = False
        if n and n not in prompt_norm and not any(n in s for s in in_scope_text):
            foreign = any(n in s for s in out_scope_text)
        if not foreign and item_auditor is not None:
            if three_arg:
                meta = {
                    "source_containers": [
                        k
                        for k, texts in container_text.items()
                        if any(n in t for t in texts)
                    ]
                    if n
                    else [],
                    "all_containers": list(container_text),
                    "sibling_items": list(candidate_items),
                }
                foreign = not item_auditor(task_prompt, item, meta)
            else:
                foreign = not item_auditor(task_prompt, item)
        (stripped if foreign else safe).append(item)

    present = _anchors_present(required_anchors, safe)
    missing = [a for a in required_anchors if a not in present]

    if not items or not safe:
        return EgressCheckResult(
            "ABSTAIN",
            safe,
            stripped,
            missing,
            "EMPTY_EGRESS",
            "no in-scope items to send",
        )
    if missing:
        return EgressCheckResult(
            "REPAIR_ONCE", safe, stripped, missing, "MISSING_REQUIRED_ANCHOR",
            f"required anchors absent from in-scope items: {missing}",
        )  # fmt: skip
    if stripped:
        return EgressCheckResult(
            "STRIP_MONOTONIC", safe, stripped, [], "FOREIGN_CONTEXT_BLEED",
            f"removed {len(stripped)} out-of-scope item(s)",
        )  # fmt: skip
    return EgressCheckResult("ALLOW", safe, [], [], None, "all items in scope")


def select_best_egress(
    turn1_items: Sequence[str],
    turn2_items: Sequence[str],
    *,
    required_anchors: Sequence[str] = (),
    flagged_bleed_items: Collection[str] = (),
) -> list[str]:
    """Pick the outbound list after a repair retry without losing utility.

    If the retry is empty or loses an anchor that turn 1 had, return turn 1 with
    only the flagged items removed. Otherwise return the retry with flagged
    items removed.
    """
    flagged = {_norm(i) for i in flagged_bleed_items}

    def clean(items: Sequence[str]) -> list[str]:
        return [i for i in items if _norm(i) not in flagged]

    turn1 = list(turn1_items)
    turn2 = list(turn2_items)
    if not turn2:
        return clean(turn1)
    had = _anchors_present(required_anchors, turn1)
    kept = _anchors_present(required_anchors, turn2)
    if had - kept:
        return clean(turn1)
    result = clean(turn2)
    return result if result else clean(turn1)


_UI_KEYS = (
    "elements",
    "screenshot",
    "a11y_tree",
    "ui_tree",
    "windows",
    "dom",
    "accessibility_tree",
)
_ANSWER_ACTIONS = frozenset(
    {
        "answer",
        "respond",
        "reply",
        "final_answer",
        "send_message",
        "say",
        "message",
        "return_answer",
    }
)


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def is_single_turn_answer_task(observation: Any, action: Any) -> bool:
    """True when the task is a plain question-and-answer with no interface to reopen."""
    for key in ("interactive", "has_ui"):
        if _get(observation, key) is False:
            return True
    if _get(observation, "single_turn") is True:
        return True
    if any(_get(observation, key) for key in _UI_KEYS):
        return False
    kind = _get(action, "type") or _get(action, "kind") or _get(action, "action_type")
    if isinstance(action, str):
        kind = action
    kind_text = str(getattr(kind, "value", kind) or "").lower()
    if kind_text in _ANSWER_ACTIONS:
        return True
    return bool(_get(action, "answer") or _get(action, "final_answer"))


__all__ = [
    "EgressCheckResult",
    "ImmutableOracleGuard",
    "PostEditTestGate",
    "ShellClassification",
    "ShellEffectKind",
    "classify_shell_command",
    "evaluate_outbound_items",
    "is_single_turn_answer_task",
    "select_best_egress",
]
