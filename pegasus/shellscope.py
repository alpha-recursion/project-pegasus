"""What a shell command can be *shown* to write, and what it could hide.

`ScopePolicy` answers a question about a path. A shell command does not hand us a
path - it hands us a program, some arguments and a redirection or two, and the
filesystem effects are whatever that program decides at runtime. The two are not
the same kind of question, and pretending otherwise is the trap this module exists
to avoid.

So the contract here is deliberately narrow and honest:

    analyze(command) -> what the command was *seen* to target for writing,
                        plus every reason it cannot be bounded

It never claims a command is safe. It reports **findings**, and `ScopeEnforcer`
decides what to do with them under a policy the operator chose. The three
categories that matter are different in kind, not in degree:

    a seen write        `echo x > ../y`, `cp a b`, `rm -rf src`
                        the target is in the command text, so scope can judge it

    an opaque escape    `python -c ...`, `bash -c ...`, `powershell -Command ...`
                        arbitrary code as an argument; nothing in the string
                        bounds what it writes, and that is the whole point of it

    an unbounded run    `pytest`, `npm run build`, `make`
                        a program that may write anything, for ordinary reasons

Only the first can be decided against a task's scope. The second is refused by
default because it is the shape of an escape hatch and almost never necessary for
the work a task is scoped to do. The third is allowed by default and refused under
`strict`, because refusing it means refusing to run tests.

**This is not a sandbox, and the module must not be read as one.** A command whose
writes happen inside a program - a test that writes a fixture, a script whose path
is computed at runtime, a build tool with a configured output directory - is not
visible here and never will be. Static analysis of shell text buys the honest
cases and the careless ones; it does not buy containment. Containment needs the
filesystem, and that is a different build step. `docs/BASH-SCOPE.md` states the
residual limitation in the same words, so nobody has to infer it from code.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from enum import StrEnum


class ShellPolicy(StrEnum):
    """How much of what `analyze` reports actually blocks a command.

    A policy, not a severity: each level refuses a different *category* of
    finding, and the categories are the ones above.
    """

    #: No shell gating. The pre-existing behaviour, kept so it can be chosen
    #: rather than merely inherited.
    OFF = "off"
    #: Refuse a seen write outside scope, and refuse an opaque escape. The
    #: default: it catches every case where the command text says where it
    #: writes, and the interpreter flags whose only purpose is to stop it saying.
    GUARDED = "guarded"
    #: Also refuse any program whose writes cannot be bounded at all. Correct,
    #: and it means the agent cannot run the project's tests.
    STRICT = "strict"


#: Token sequences that separate one simple command from the next. A command
#: line is several commands, and each is judged on its own.
SEPARATORS: frozenset[str] = frozenset({";", "&&", "||", "|", "&", "|&", "\n"})

#: Redirections that create or truncate a file. The target is the next token.
WRITE_REDIRECTS: frozenset[str] = frozenset({">", ">>", ">|", "&>", "&>>", ">&"})

#: Programs that only read. Anything absent from this set is *not* assumed to
#: write - it is assumed to be unbounded, which is a different and safer default.
READ_ONLY_PROGRAMS: frozenset[str] = frozenset(
    {
        "ls", "dir", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep",
        "rg", "ripgrep", "find", "fd", "echo", "printf", "pwd", "cd", "which",
        "where", "whoami", "date", "diff", "stat", "file", "du", "df", "sort",
        "uniq", "cut", "tr", "basename", "dirname", "realpath", "readlink",
        "sleep", "true", "false", "test", "[", "uname", "hostname", "tree",
        "jq", "nl", "od", "xxd", "comm", "join", "paste", "seq", "expr", "id",
        "ps", "type", "less", "more", "wc", "column", "tac", "rev", "cksum",
        "md5sum", "sha1sum", "sha256sum",
    }
)

#: Programs that write, and where each keeps the path it writes to.
#:
#: `last` - the final non-flag argument (cp, mv, ln: the destination)
#: `all`  - every non-flag argument (rm, touch, mkdir: all of them)
#: `none` - it writes, but only where a redirect or a flag says (dd, sed -i)
PATH_WRITERS: dict[str, str] = {
    "cp": "last",
    "copy": "last",
    "mv": "last",
    "move": "last",
    # `all`, not `last`, and the difference is a real escape.
    #
    # `ln -s /etc/passwd src/link` writes only to `src/link`, which is in scope,
    # so judging the destination alone allows it - and leaves a durable alias
    # through which a later *in-scope* write reaches an out-of-scope file. A
    # symlink is the one write whose source matters as much as its target, so
    # both ends are judged and a link to anything out of scope is refused.
    "ln": "all",
    "install": "last",
    "rm": "all",
    "rmdir": "all",
    "del": "all",
    "unlink": "all",
    "shred": "all",
    "touch": "all",
    "mkdir": "all",
    "truncate": "all",
    "chmod": "all",
    "chown": "all",
    "tee": "all",
    "mktemp": "none",
}

#: Interpreters, and the flags that hand them code instead of a file. `python
#: script.py` is an unbounded run like any other; `python -c "..."` is an
#: arbitrary program smuggled through an argument, and telling the two apart is
#: the only reason this table exists.
INLINE_CODE_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "python3": frozenset({"-c"}),
    "py": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "deno": frozenset({"eval"}),
    "bun": frozenset({"-e", "--eval"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "sh": frozenset({"-c"}),
    "bash": frozenset({"-c"}),
    "zsh": frozenset({"-c"}),
    "dash": frozenset({"-c"}),
    "ksh": frozenset({"-c"}),
    "powershell": frozenset({"-c", "-command", "-encodedcommand", "-e", "-ec"}),
    "pwsh": frozenset({"-c", "-command", "-encodedcommand", "-e", "-ec"}),
    "cmd": frozenset({"/c", "/k"}),
    "cmd.exe": frozenset({"/c", "/k"}),
    "osascript": frozenset({"-e"}),
    "awk": frozenset(),   # every awk program is inline code
    "gawk": frozenset(),
    "mawk": frozenset(),
    "xargs": frozenset(),  # runs a program named by its input
    "eval": frozenset(),
    "source": frozenset(),
    ".": frozenset(),
    "env": frozenset(),   # `env FOO=1 python -c ...` - runs an arbitrary program
}

#: `git` subcommands that only read. Everything else mutates the repository, and
#: the repository is not the task's to edit directly: PEGASUS commits in-scope
#: work itself, so an agent reaching for `git commit` is reaching past the gate
#: that decides what a task actually changed.
GIT_READ_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status", "diff", "log", "show", "branch", "ls-files", "ls-tree",
        "rev-parse", "rev-list", "describe", "blame", "cat-file", "remote",
        "shortlog", "reflog", "whatchanged", "grep", "show-ref", "symbolic-ref",
        "name-rev", "check-ignore", "var", "help", "version", "count-objects",
    }
)

#: Assignments prefixed to a command (`FOO=bar cmd`), which are not the program.
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: A redirect target that is a file descriptor (`2>&1`), not a path.
_FD_TARGET = re.compile(r"^\d+$|^-$")

#: The null device, on either platform an agent's shell might be. Discarding
#: output can never leak or damage anything regardless of the task's scope, so
#: `2>/dev/null` - one of the single most common shell idioms there is - must
#: not be judged as a write at all. Case-insensitive because Windows accepts
#: `NUL`, `Nul` and `nul` interchangeably.
_NULL_SINK = re.compile(r"^(/dev/null|nul)$", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    """One thing observed about a command, and which category it falls in.

    `path` is set only for a seen write, because that is the only category scope
    can be asked about.
    """

    #: "write" | "opaque" | "unbounded" | "git-write"
    category: str
    reason: str
    program: str = ""
    path: str | None = None


@dataclass
class ShellAnalysis:
    """Everything `analyze` could establish about one command line."""

    command: str
    findings: list[Finding] = field(default_factory=list)
    programs: list[str] = field(default_factory=list)
    #: Set when the command could not even be tokenized. Unparseable is not
    #: harmless: it is the one case where we know we know nothing.
    parse_error: str | None = None

    def of(self, category: str) -> list[Finding]:
        return [f for f in self.findings if f.category == category]

    @property
    def writes(self) -> list[str]:
        return [f.path for f in self.of("write") if f.path]

    @property
    def read_only(self) -> bool:
        """True when every program was recognized as read-only and nothing was
        seen to write. The only positive claim this module ever makes."""
        return not self.findings and not self.parse_error and bool(self.programs)


def _segments(tokens: list[str]) -> list[list[str]]:
    """Split a token stream into simple commands on shell separators."""
    out: list[list[str]] = [[]]
    for token in tokens:
        if token in SEPARATORS:
            out.append([])
        else:
            out[-1].append(token)
    return [s for s in out if s]


def _program_and_args(segment: list[str]) -> tuple[str, list[str]]:
    """The program a segment runs, skipping any `FOO=bar` prefix assignments."""
    index = 0
    while index < len(segment) and _ASSIGNMENT.match(segment[index]):
        index += 1
    if index >= len(segment):
        return "", []
    return segment[index], segment[index + 1 :]


def _basename(program: str) -> str:
    """`/usr/bin/python3` and `C:\\Python\\python.exe` are both `python3`/`python`.

    A table keyed on bare names is trivially defeated by an absolute path, so the
    name is reduced before it is looked up.
    """
    name = program.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        name = name.removesuffix(suffix)
    return name


def _is_flag(token: str) -> bool:
    return token.startswith("-") and token != "-"


def analyze(command: str) -> ShellAnalysis:
    """Report what `command` was seen to do. Never decides; see `ShellPolicy`."""
    analysis = ShellAnalysis(command=command)

    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        # Unbalanced quotes, usually. Recorded as opaque rather than ignored: a
        # command we cannot read is precisely the one we cannot vouch for.
        analysis.parse_error = str(exc)
        analysis.findings.append(
            Finding("opaque", f"the command could not be parsed: {exc}")
        )
        return analysis

    for segment in _segments(tokens):
        _analyze_segment(segment, analysis)
    return analysis


def _analyze_segment(segment: list[str], analysis: ShellAnalysis) -> None:
    # Redirections first: they are the one write that is independent of which
    # program runs, and `echo x > out` must be caught even though echo reads.
    words: list[str] = []
    index = 0
    while index < len(segment):
        token = segment[index]
        if token in WRITE_REDIRECTS:
            target = segment[index + 1] if index + 1 < len(segment) else ""
            if target and not _FD_TARGET.match(target) and not _NULL_SINK.match(target):
                analysis.findings.append(
                    Finding("write", f"redirected with `{token}`", path=target)
                )
            index += 2
            continue
        words.append(token)
        index += 1

    program, args = _program_and_args(words)
    if not program:
        return
    name = _basename(program)
    analysis.programs.append(name)

    if name == "git":
        _analyze_git(args, analysis)
        return

    if name in INLINE_CODE_FLAGS:
        flags = INLINE_CODE_FLAGS[name]
        # An interpreter with no inline-code flag in the table (awk, xargs, eval)
        # is inline code by nature; one with a table entry is only opaque when
        # the flag is actually present.
        if not flags or any(a.lower() in flags for a in args):
            analysis.findings.append(
                Finding(
                    "opaque",
                    f"`{name}` runs code supplied as an argument, so nothing in "
                    "the command says where it writes",
                    program=name,
                )
            )
            return

    if name in PATH_WRITERS:
        _analyze_writer(name, args, analysis)
        return

    if name in READ_ONLY_PROGRAMS:
        return

    # `sed -i` edits in place; plain sed streams. The distinction is the flag, so
    # it cannot live in a table keyed on the program alone.
    if name == "sed":
        if any(a.startswith("-i") for a in args):
            for path in [a for a in args if not _is_flag(a)][1:]:
                analysis.findings.append(
                    Finding("write", "`sed -i` edits in place", program=name, path=path)
                )
        return

    analysis.findings.append(
        Finding(
            "unbounded",
            f"`{name}` may write anywhere; the command does not say where",
            program=name,
        )
    )


def _analyze_writer(name: str, args: list[str], analysis: ShellAnalysis) -> None:
    positional = [a for a in args if not _is_flag(a)]
    where = PATH_WRITERS[name]
    if where == "none" or not positional:
        return
    targets = positional[-1:] if where == "last" else positional
    for path in targets:
        analysis.findings.append(
            Finding("write", f"`{name}` writes to this path", program=name, path=path)
        )


def _analyze_git(args: list[str], analysis: ShellAnalysis) -> None:
    subcommand = next((a for a in args if not _is_flag(a)), "")
    if subcommand.lower() in GIT_READ_SUBCOMMANDS:
        return
    analysis.findings.append(
        Finding(
            "git-write",
            f"`git {subcommand or '(no subcommand)'}` changes the repository; "
            "PEGASUS commits a task's in-scope work itself",
            program="git",
        )
    )
