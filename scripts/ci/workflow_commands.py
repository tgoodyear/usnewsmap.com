"""What the workflows' `run:` scripts execute, for the guards that ask whether CI runs a file.

A guard that searches a workflow's text for a file's name is satisfied by a comment, a step
name or an `echo` that mentions it. These functions give the commands instead: each `run:`
script of a workflow or composite action, split into its simple commands, with the repository
directory each one runs in.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

KEY = re.compile(r"^(\s*)(- )?([\w-]+):(?:\s+(.*))?$")
BLOCK = re.compile(r"^[|>][+-]?\d*$")


def run_steps(text):
    """(working directory, script) of every `run:` in one workflow or composite action.

    Only scripts count as running anything: comments, step names and other keys never reach the
    caller. The CI interpreter has no YAML parser, so this reads by indentation: a step is a list
    item whose keys sit two columns in, `run` is a plain or block scalar, and a job's
    `defaults.run.working-directory` holds until a key further out begins the next job.
    """
    lines = text.splitlines()
    steps, item, job_dir, job_indent = [], None, ".", -1
    i = 0

    def close(item):
        if item:
            steps.extend((item["dir"] or job_dir, script) for script in item["runs"])

    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if item and indent < item["indent"] and not line.lstrip().startswith("- "):
            close(item)
            item = None
        if indent < job_indent:
            job_dir, job_indent = ".", -1
        m = KEY.match(line)
        if not m:
            continue
        if m.group(2):
            close(item)
            item = {"indent": indent + 2, "dir": None, "runs": []}
            indent += 2
        key, value = m.group(3), (m.group(4) or "").strip()
        body = []
        style = value.split(" #")[0].strip()
        if BLOCK.match(style):
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                body.append(lines[i])
                i += 1
            # A folded scalar (>) is one line to the shell; a literal one (|) keeps its lines.
            value = " ".join(b.strip() for b in body) if style.startswith(">") else "\n".join(body)
        else:
            value = value.strip("'\"")
        if key == "defaults":
            for j in range(i, len(lines)):
                later = lines[j]
                if later.strip() and len(later) - len(later.lstrip()) <= indent:
                    break
                found = re.match(r"\s*working-directory:\s*(\S+)", later)
                if found:
                    job_dir, job_indent = found.group(1).strip("'\""), indent
        elif item and indent == item["indent"]:
            if key == "run":
                item["runs"].append(value)
            elif key == "working-directory":
                item["dir"] = value
    close(item)
    return steps


def ci_steps(root=ROOT):
    """(working directory, script) of every `run:` in the repository's workflows and actions."""
    paths = sorted((root / ".github/workflows").glob("*.yml")) + sorted((root / ".github/actions").glob("*/action.yml"))
    return [step for p in paths for step in run_steps(p.read_text())]


def join(base, rel):
    """`rel` under `base` as a repository path, or None when either is not a fixed path in it."""
    if base is None or "$" in rel or rel.startswith(("/", "~")):
        return None
    parts = []
    for part in (base + "/" + rel).split("/"):
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts) or "."


def inside(path, directory):
    """Whether the repository path is in the directory or below it."""
    return directory == "." or path == directory or path.startswith(directory + "/")


OPERATORS = ("&&", "||", ";;", ";", "|", "&", "(", ")", "\n")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2\s*$", re.S | re.M)


def lex(script):
    """A script's simple commands, each a list of words, with "(" and ")" where a subshell or a
    command substitution opens and closes. A quoted string is one word, whatever it holds, and
    comments and here-document bodies are left out."""
    script = HEREDOC.sub(lambda m: m.group(3), re.sub(r"\\\n[ \t]*", " ", script))
    words, word, i = [], None, 0
    while i < len(script):
        c = script[i]
        if c == "'":
            end = script.find("'", i + 1)
            end = len(script) if end < 0 else end
            word = (word or "") + script[i + 1:end]
            i = end + 1
        elif c == '"':
            end = i + 1
            while end < len(script) and script[end] != '"':
                end += 2 if script[end] == "\\" else 1
            word = (word or "") + script[i + 1:end]
            i = end + 1
        elif c == "\\" and i + 1 < len(script):
            word = (word or "") + script[i + 1]
            i += 2
        elif c == "#" and word is None:
            end = script.find("\n", i)
            i = len(script) if end < 0 else end
        elif c in " \t":
            if word is not None:
                words.append(word)
            word = None
            i += 1
        else:
            substitution = script.startswith("$(", i)
            operator = "(" if substitution else next((o for o in OPERATORS if script.startswith(o, i)), None)
            if operator is None:
                word = (word or "") + c
                i += 1
                continue
            if word is not None:
                words.append(word)
            if words:
                yield words
            words, word = [], None
            if operator in "()":
                yield operator
            i += 2 if substitution else len(operator)
    if word is not None:
        words.append(word)
    if words:
        yield words


LEADING = {"do", "then", "else", "if", "elif", "while", "until", "!", "{", "time", "exec", "sudo", "env", "nice"}


def command_words(words):
    """The words from the command's name on: shell keywords, wrappers and `NAME=value` settings
    before it are dropped."""
    at = 0
    while at < len(words):
        word = words[at]
        if word in LEADING or re.fullmatch(r"\w+=.*", word, re.S):
            at += 1
        elif word == "timeout":
            at += 1
            while at < len(words) and re.fullmatch(r"-.*|\d+[smhd]?", words[at]):
                at += 1
        else:
            break
    return words[at:]


def commands(directory, script):
    """(directories, words) for each simple command of a step's script.

    The directories are the repository directories the command runs in: the step's working
    directory after any `cd`, one for each value when the `cd` uses a `for` loop's variable, and
    None where it cannot be known (a variable, a path outside the checkout). A `cd` inside
    parentheses ends with them.
    """
    here = [None if "$" in directory else join(".", directory)]
    stack, loops = [], {}
    for part in lex(script):
        if part == "(":
            stack.append(here)
            continue
        if part == ")":
            here = stack.pop() if stack else here
            continue
        words = command_words(part)
        if not words:
            continue
        if words[0] == "for" and len(words) > 3 and words[2] == "in":
            loops[words[1]] = words[3:]
        elif words[0] == "done":
            loops.clear()
        elif words[0] in ("cd", "pushd") and len(words) > 1:
            target = words[1]
            var = re.search(r"\$\{?(\w+)\}?", target)
            if var and var.group(1) in loops:
                here = [join(d, target.replace(var.group(0), value)) for d in here for value in loops[var.group(1)]]
            else:
                here = [join(d, target) for d in here]
        else:
            yield here, words


def program(words):
    """The name of the program a command runs."""
    return words[0].rsplit("/", 1)[-1]
