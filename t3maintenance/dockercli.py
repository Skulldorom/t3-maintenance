"""Read a Docker command line: what it makes, and what it only uses.

Making is read strictly, because it can lead to a removal: an argument counts
only in the place where Docker takes it as a name. Using is read generously,
because it only ever protects. Values of other options are never returned, as
they can hold secrets.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from functools import lru_cache

GLOBAL_VALUES = {
    *("-c", "--config", "--context", "-H", "--host", "-l", "--log-level"),
    *("--tlscacert", "--tlscert", "--tlskey"),
}
COMPOSE_VALUES = {
    *("-f", "--file", "-p", "--project-name", "--profile", "--env-file"),
    *("--project-directory", "--parallel", "--ansi", "--progress"),
}
GROUPS = {"container", "image", "volume", "network", "builder", "buildx"}
# Commands that make or use something. Listing and removing do neither.
ACTIVE = {
    *("run", "create", "start", "restart", "unpause", "exec", "build", "pull"),
    *("tag", "load", "import", "commit", "bake", "cp", "connect", "rename"),
}
COMPOSE_ACTIVE = {
    *("up", "run", "create", "start", "restart", "unpause", "exec", "build"),
    *("pull", "watch", "scale", "cp"),
}
COMPOSE_BUILDS = {"up", "run", "create", "build", "watch"}
# The options of these commands that take no value. All others take one.
SWITCHES = {
    *("detach", "init", "interactive", "no-healthcheck", "oom-kill-disable"),
    *("privileged", "publish-all", "quiet", "read-only", "rm", "sig-proxy"),
    *("tty", "use-api-socket", "help", "disable-content-trust", "all-tags"),
    *("archive", "follow-link", "pause", "attach", "internal", "ingress"),
    *("ipv6", "ipv4", "attachable", "config-only", "internal"),
}
SHORT_SWITCHES = "ditPqaL"
# For these two commands, ``--attach`` and ``-a`` name a stream.
RUN_SWITCHES, RUN_SHORT = SWITCHES - {"attach", "pause", "archive"}, "ditPq"
_SHELLS = {"sh", "bash", "dash", "zsh"}
_PREFIXES = {
    *("sudo", "env", "time", "timeout", "nohup", "exec", "command", "nice"),
    *("stdbuf", "then", "do", "else", "if", "while", "until", "!", "{", "eval"),
}
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL
)


# Words that send Docker commands to another daemon than the usual local one.
# An unusual socket counts too, since it can be a forwarded one. So does every
# mention of these variables that neither reads them nor sets them to a default.
_LOCAL = r"unix://(?:/var)?/run/docker\.sock"
_END = r"(?:[\s;&|)]|$)"
_ELSEWHERE = re.compile(
    rf"(?<![$\w{{])DOCKER_HOST\b(?!=(['\"]?)(?:{_LOCAL})?\1{_END})"
    rf"|(?<![$\w{{])DOCKER_CONTEXT\b(?!=(['\"]?)(?:default)?\2{_END})"
    rf"|(?<![$\w{{])BUILDX_BUILDER\b(?!=(['\"]?)(?:default)?\3{_END})"
    r"|(?<![$\w{])DOCKER_CONFIG\b|\bdocker-machine\b"
    rf"|\b(?:context|buildx)\s+use\s+(?!default{_END})"
    rf"|\bbuildx\s+create\b|\s--builder[=\s]\s*(?!default{_END})"
)


@dataclass
class Command:
    verb: str
    makes: dict[str, set[str]] = field(default_factory=dict)
    uses: set[str] = field(default_factory=set)
    # Images that no Dockerfile or registry can bring back.
    copies: set[str] = field(default_factory=set)
    tags: set[str] = field(default_factory=set)
    builds: bool = False
    compose: bool = False
    project: str | None = None

    def make(self, kind: str, name: str | None) -> None:
        if name:
            self.makes.setdefault(kind, set()).add(name)
            self.uses.add(name)

    def happened_elsewhere(self) -> None:
        """Another daemon ran it, so it shows nothing about who made what here."""
        self.makes, self.tags = {}, set()
        self.builds = self.compose = False
        self.project = None


@lru_cache(maxsize=4096)
def image_name(name: str) -> str:
    """One spelling for the names Docker treats as the same."""
    name = name.partition("@")[0]
    for prefix in ("index.docker.io/", "docker.io/", "library/"):
        name = name.removeprefix(prefix)
    return name if ":" in name.rpartition("/")[2] else f"{name}:latest"


def global_options(
    words: list[str], values: set[str] = GLOBAL_VALUES
) -> tuple[int, list[tuple[str, str]]]:
    """Where the command begins, and the options with a value before it.

    Reads what Docker accepts: ``-H x``, ``-Hx``, ``-H=x``, ``-DHx``, ``--host=x``.
    """
    index, found = 0, []
    while index < len(words) and words[index].startswith("-"):
        word = words[index]
        index += 1
        if word.startswith("--"):
            name, attached, value = word.partition("=")
            if name not in values:
                continue
        else:
            at = next((i for i in range(1, len(word)) if f"-{word[i]}" in values), 0)
            if not at:
                continue
            name, attached = f"-{word[at]}", word[at + 1 :]
            value = attached.removeprefix("=")
        if not attached:
            value = words[index] if index < len(words) else ""
            index += 1
        found.append((name, value))
    return index, found


def skip_globals(words: list[str], values: set[str] = GLOBAL_VALUES) -> int:
    return global_options(words, values)[0]


def _options(
    words: list[str], *, stop: bool, switches=SWITCHES, short=SHORT_SWITCHES
) -> tuple[list, list[str]]:
    """Pairs of option and value, and the other arguments.

    With ``stop``, everything behind the first argument belongs to the program
    that Docker starts, and is left out.
    """
    options, rest, index = [], [], 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            rest += words[index:]
            break
        if not word.startswith("-") or word == "-":
            rest.append(word)
            if stop:
                break
        elif word.startswith("--"):
            name, equals, value = word[2:].partition("=")
            if not equals and name not in switches:
                value = words[index] if index < len(words) else ""
                index += 1
            options.append((name, value))
        else:
            letters = word[1:]
            while letters and letters[0] in short:
                letters = letters[1:]
            if letters:
                value = letters[1:].removeprefix("=")
                if not value:
                    value = words[index] if index < len(words) else ""
                    index += 1
                options.append((letters[0], value))
    return options, rest[:1] if stop else rest


def _volume(name: str, value: str) -> str | None:
    """The volume that ``-v`` or ``--mount`` names, if it is not a path."""
    if name == "mount":
        pairs = dict(part.partition("=")[::2] for part in value.split(","))
        if pairs.get("type", "volume") != "volume":
            return None
        source = pairs.get("source") or pairs.get("src") or ""
    else:
        source, colon, _path = value.partition(":")
        if not colon:
            return None
    return source if re.fullmatch(r"[A-Za-z0-9][\w.-]*", source) else None


def _run(command: Command, words: list[str]) -> None:
    options, rest = _options(words, stop=True, switches=RUN_SWITCHES, short=RUN_SHORT)
    for name, value in options:
        if name == "name":
            command.make("container", value)
        elif name in {"v", "volume", "mount"}:
            command.make("volume", _volume(name, value))
        elif name in {"network", "net"}:
            found = re.search(r"(?:^|,)name=([^,]+)", value)
            command.uses.add(found[1] if found else value.removeprefix("container:"))
        elif name in {"volumes-from", "link"}:
            command.uses.add(value.partition(":")[0])
    for image in rest:
        command.make("image", image)  # Docker pulls it when it is missing.


def _build(command: Command, words: list[str]) -> None:
    command.builds = True
    for index, word in enumerate(words):
        after = words[index + 1] if index + 1 < len(words) else None
        if word == "--tag" or re.fullmatch(r"-q?t", word):
            command.make("image", after)
        elif word.startswith("--tag="):
            command.make("image", word[6:])
        elif re.match(r"-q?t.", word):
            command.make("image", word.partition("t")[2].removeprefix("="))


def parse(words: list[str]) -> Command | None:
    """The arguments behind ``docker``; None when it makes and uses nothing."""
    index = skip_globals(words)
    return _parse(words[index:])


def _is_remote(words: list[str]) -> bool:
    """Whether the options behind ``docker`` select another daemon."""
    for name, value in global_options(words)[1]:
        if name in {"-H", "--host"} and not re.fullmatch(_LOCAL, value):
            return True
        if name in {"-c", "--context"} and value != "default":
            return True
        if name == "--config":  # It may hold another current context.
            return True
    return False


def _parse(words: list[str]) -> Command | None:
    if not words:
        return None
    if words[0] == "compose":
        return _compose(words[1:])
    group = words[0] if words[0] in GROUPS and len(words) > 1 else None
    verb = words[1] if group else words[0]
    if verb not in ACTIVE:
        return None
    command, words = Command(verb), words[2 if group else 1 :]
    if "--help" in words:
        return None
    if verb in {"run", "create"} and group in {None, "container"}:
        _run(command, words)
    elif verb == "create":
        rest = _options(words, stop=False)[1]
        if group in {"volume", "network"}:
            named = [
                value
                for name, value in _options(words, stop=False)[0]
                if name == "name"
            ]
            for name in rest or named:
                command.make(group, name)
    elif verb == "build":
        _build(command, words)
    elif verb == "bake":
        command.builds = True
    elif verb == "exec":
        command.uses.update(_options(words, stop=True)[1])
    else:
        rest = _options(words, stop=False)[1]
        # ``cp`` takes CONTAINER:PATH; an image name keeps its tag.
        # ``import`` and ``load`` read a file or an address, which can hold a login.
        named = rest[1:] if verb in {"import", "load"} else rest
        command.uses.update(
            word.partition(":")[0] if verb == "cp" else word
            for word in named
            if "://" not in word
        )
        if verb == "pull":
            for name in rest:
                command.make("image", name)
        elif verb in {"commit", "import"}:
            command.copies.update(rest[1:2])
        elif verb == "tag":
            command.tags.update(rest[1:2])
    command.uses.discard("")
    return command


def _compose(words: list[str]) -> Command | None:
    index = skip_globals(words, COMPOSE_VALUES)
    if index >= len(words) or words[index] not in COMPOSE_ACTIVE:
        return None
    command = Command(words[index], compose=True)
    command.project = compose_project(words[:index])
    command.builds = command.verb == "build" or (
        command.verb in COMPOSE_BUILDS and "--build" in words[index:]
    )
    return command


def compose_project(options: list[str]) -> str | None:
    for name, value in global_options(options, COMPOSE_VALUES)[1]:
        if name in {"-p", "--project-name"}:
            return value
    return None


def writes_elsewhere(words: list[str]) -> bool:
    """Whether a build exports its result, so that there may be no image id."""
    return any(
        word.startswith("--output") or re.match(r"-[a-zA-Z]*o", word) for word in words
    )


# --- Shell text --------------------------------------------------------------


def _segments(text: str) -> list[list[str]]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";|&()<>\n`")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    found: list[list[str]] = [[]]
    for token in lexer:
        if token and not token.strip(";|&()<>\n`"):
            found.append([])
        else:
            found[-1].append(token)
    return [words for words in found if words]


def commands(text: str) -> list[Command]:
    """The Docker commands a shell text runs. What is unclear is left out."""
    result = _commands(text, 0)
    if _ELSEWHERE.search(text):
        for command in result:
            command.happened_elsewhere()
    return result


def _commands(text: str, depth: int) -> list[Command]:
    if depth > 3 or "docker" not in text:
        return []
    text = _HEREDOC.sub(r"\3\n", text).replace("\\\n", " ")
    try:
        segments = _segments(text)
    except ValueError:
        return []  # Quotes that do not match: no evidence.
    result = []
    for words in segments:
        for index, word in enumerate(words):
            base = word.rpartition("/")[2]
            if base in _SHELLS:
                script = next(
                    (
                        at + 1
                        for at in range(index + 1, len(words) - 1)
                        if re.fullmatch(r"-[a-z]*c", words[at])
                    ),
                    None,
                )
                if script:
                    result += _commands(words[script], depth + 1)
                break
            if base in {"docker", "docker-compose"}:
                rest = words[index + 1 :]
                command = parse(
                    ["compose", *rest] if base == "docker-compose" else rest
                )
                if command:
                    for name in words[:index]:
                        if name.startswith("COMPOSE_PROJECT_NAME="):
                            command.project = command.project or name.partition("=")[2]
                    if _is_remote(rest):
                        command.happened_elsewhere()
                    result.append(command)
                break
            if not (
                word in _PREFIXES
                or _ASSIGNMENT.match(word)
                or word.startswith("-")
                or re.fullmatch(r"\d+[smh]?", word)
            ):
                break
        for word in words:
            if "$(" in word:  # A command inside double quotes.
                result += _commands(
                    word.partition("$(")[2].rpartition(")")[0], depth + 1
                )
    return result
