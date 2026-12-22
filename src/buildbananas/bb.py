"""bb: buildbananas from the shell, through bananad.

Acts on the project of the current folder, or of `-C PATH`. Every write asks the
question the TUI asks, unless `-y` answers it.
"""

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TextIO

from buildbananas.bananad.client import NOT_RUNNING, BananadError, Client
from buildbananas.bananad.protocol import RpcError
from buildbananas.core.models import Comment, split_discussion

# Linear answers a first load within seconds; past this, bb shows what it has.
LOAD_SECONDS = 30.0
CHAT_HELP = """Type a message and press Enter; end a line with \\ to go on to the next.
  /final  ask for the final version, checked before it can be posted
  /post   post the checked final as the stage's handoff
  /stop   stop the reply being written (or Ctrl-C)
  /close  close the chat
  /help   this help
Ctrl-D leaves; the chat stays open in bananad for any front end."""

ReadLine = Callable[[], Awaitable[str | None]]


class Refused(Exception):
    """What bb cannot do, said to the user; exits with 1."""


@dataclass
class Io:
    out: TextIO
    err: TextIO
    # The next line the user typed, without its newline; None at the end of input.
    read_line: ReadLine
    # A person is there to answer questions.
    interactive: bool

    def say(self, text: str = "", end: str = "\n") -> None:
        self.out.write(text + end)
        self.out.flush()

    def warn(self, text: str) -> None:
        self.err.write(text + "\n")
        self.err.flush()

    async def confirm(self, question: str) -> bool:
        self.say(f"{question} [y/N] ", end="")
        answer = await self.read_line()
        return (answer or "").strip().lower() in ("y", "yes")


def parser() -> argparse.ArgumentParser:
    bb = argparse.ArgumentParser(
        prog="bb", description="buildbananas from the shell, through bananad."
    )
    bb.add_argument(
        "-C",
        dest="path",
        default=os.getcwd(),
        help="act on the project of this folder (default: the current one)",
    )
    bb.add_argument(
        "--json", action="store_true", help="print bananad's answer as JSON"
    )
    commands = bb.add_subparsers(dest="command", required=True)
    confirmed = argparse.ArgumentParser(add_help=False)
    confirmed.add_argument(
        "-y", "--yes", action="store_true", help="answer yes to the question"
    )

    status = commands.add_parser("status", help="the board, or one task")
    status.add_argument("task", nargs="?")

    new = commands.add_parser(
        "new", parents=[confirmed], help="create a design task, or talk it through"
    )
    new.add_argument("words", nargs="+", metavar="TITLE")
    new.add_argument("-d", "--description", help="the task's description (markdown)")
    new.add_argument(
        "--clarify",
        action="store_true",
        help="talk the idea through in the console before it creates the task",
    )

    for name, text in (
        ("run", "run the stage agent, or take the steps at the gate"),
        ("approve", "approve a task waiting at the gate"),
        ("stop", "stop the agent running on a task"),
        ("close", "close a task"),
    ):
        command = commands.add_parser(name, parents=[confirmed], help=text)
        command.add_argument("task")
    for name, field, text in (
        ("reject", "NOTE", "send a task at the gate back, with a note"),
        ("comment", "TEXT", "comment on a task"),
    ):
        command = commands.add_parser(name, parents=[confirmed], help=text)
        command.add_argument("task")
        command.add_argument("words", nargs="+", metavar=field)

    chat = commands.add_parser("chat", help="chat on a task, or steer its agent")
    chat.add_argument("task")
    console = commands.add_parser("console", help="chat across all tasks")
    console.add_argument("--new", action="store_true", help="start a fresh console")
    commands.add_parser(
        "waybar",
        help="for a waybar custom module: a JSON line each time what waits for you "
        "changes, across every project",
    )
    return bb


ACTIONS = {
    "run": "run",
    "approve": "approve",
    "reject": "reject",
    "comment": "comment",
    "stop": "cancel",
    "close": "close_task",
}


async def run(args: argparse.Namespace, io: Io, client: Client) -> int:
    if args.command == "waybar":
        return await waybar(io, client)
    snapshot = await client.call("project.open", path=args.path)
    project = snapshot["project"]
    if args.command == "chat":
        return await Chat(io, client, project).task(task_id(args.task))
    if args.command == "console":
        return await Chat(io, client, project).console(args.new)
    if args.command == "new" and args.clarify:
        return await Chat(io, client, project).clarify(" ".join(args.words))
    snapshot = await loaded(io, client, project)
    if args.command == "status":
        if args.task:
            return await show_task(io, client, snapshot, task_id(args.task), args.json)
        if args.json:
            io.say(json.dumps(snapshot, indent=2))
        else:
            show_board(io, snapshot)
        return 0
    if args.command == "new":
        params = {
            "command": "new_task",
            "arg": " ".join(args.words),
            "description": args.description,
        }
    else:
        params = {"command": ACTIONS[args.command], "task": task_id(args.task)}
        if args.command in ("reject", "comment"):
            params["arg"] = " ".join(args.words)
    return await act(io, client, project, params, args.yes, args.json)


def waybar_line(projects: list[dict[str, Any]]) -> str:
    """The module's text is how many tasks wait for you, and empty (so waybar hides
    it) when none do."""
    waiting = failed = 0
    lines = []
    for project in projects:
        counts = project["counts"]
        if not counts or not (counts["waiting"] or counts["failed"]):
            continue
        waiting += counts["waiting"]
        failed += counts["failed"]
        said = [
            f"{counts[name]} {name}" for name in ("waiting", "failed") if counts[name]
        ]
        lines.append(f"{project['name']}: {', '.join(said)}")
    needing = waiting + failed
    return json.dumps(
        {
            "text": str(needing) if needing else "",
            "class": "failed" if failed else "waiting" if waiting else "idle",
            # Waybar breaks a tooltip's lines at a carriage return.
            "tooltip": "\r".join(lines),
        }
    )


async def waybar(io: Io, client: Client) -> int:
    """One line now, then one each time any project's counts change; bananad closing
    ends it, for waybar to start it again."""
    io.say(waybar_line(await client.call("projects.subscribe")))
    while True:
        event = await client.events.get()
        if event["type"] == "projects":
            io.say(waybar_line(event["projects"]))


def task_id(text: str) -> str:
    return text.strip().upper()


async def loaded(io: Io, client: Client, project: str) -> dict[str, Any]:
    """The project with its tasks fresh from Linear: bananad refreshes only after
    actions, so what it holds can be hours old."""
    while not client.events.empty():
        client.events.get_nowait()
    await client.call("subscribe", project=project)
    await client.call("project.refresh", project=project)
    try:
        async with asyncio.timeout(LOAD_SECONDS):
            # A refresh says it started only if none was running; it always ends.
            while True:
                event = await client.events.get()
                if event["type"] == "sync" and not event["refreshing"]:
                    break
    except TimeoutError:
        io.warn("Linear has not answered yet: showing what bananad has")
    snapshot = await client.call("subscribe", project=project)
    await client.call("unsubscribe", project=project)
    if error := snapshot["sync"]["error"]:
        io.warn(f"Could not refresh from Linear: {error}")
    return snapshot


async def act(
    io: Io,
    client: Client,
    project: str,
    params: dict[str, Any],
    yes: bool,
    as_json: bool,
) -> int:
    params = {"project": project, **{k: v for k, v in params.items() if v is not None}}
    check = await client.call("action.check", **params)
    if check["problem"]:
        raise Refused(check["problem"])
    question = check["confirm"]
    if question and not yes:
        if not io.interactive:
            raise Refused(f"{question}\nNo one to ask: pass -y to answer yes")
        if not await io.confirm(question):
            io.say("Cancelled.")
            return 1
    done = await client.call("action.run", **params)
    if as_json:
        io.say(json.dumps(done))
        return 0
    io.say(done["done"])
    if done["warning"]:
        io.warn(done["warning"])
    return 0


def show_board(io: Io, snapshot: dict[str, Any]) -> None:
    workflow = snapshot["workflow"]
    agents: dict[str, str] = snapshot["agents"]
    open_issues = [issue for issue in snapshot["issues"] if not issue["closed"]]
    # What waits for you first, then what is being worked on, then what is next.
    order = [workflow["gate"], workflow["working"], workflow["new"]]
    statuses = order + sorted({i["status"] for i in open_issues} - set(order))
    width = shutil.get_terminal_size().columns
    io.say(f"{os.path.basename(snapshot['project'])} · {workflow['project']}")
    for status in statuses:
        issues = [i for i in open_issues if i["status"] == status]
        if not issues:
            continue
        io.say(f"\n{status} ({len(issues)})")
        for issue in issues:
            agent = agents.get(issue["identifier"])
            suffix = f"  [{agent}]" if agent else ""
            line = f"  {issue['identifier']:<9} {issue['stage']:<7} "
            room = max(width - len(line) - len(suffix), 10)
            title = issue["title"]
            if len(title) > room:
                title = title[: room - 1] + "…"
            io.say(f"{line}{title}{suffix}")
    if not open_issues:
        io.say("\nNo open tasks.")


async def show_task(
    io: Io, client: Client, snapshot: dict[str, Any], identifier: str, as_json: bool
) -> int:
    issue = next((i for i in snapshot["issues"] if i["identifier"] == identifier), None)
    if issue is None:
        raise Refused(f"{identifier} is not on the board")
    comments = await client.call(
        "task.comments", project=snapshot["project"], task=identifier, fresh=True
    )
    if as_json:
        io.say(json.dumps({"task": issue, "comments": comments}, indent=2))
        return 0
    agent = snapshot["agents"].get(identifier)
    io.say(f"{identifier}  {issue['title']}")
    io.say(
        " · ".join(
            part
            for part in (issue["status"], issue["stage"], agent and f"agent {agent}")
            if part
        )
    )
    io.say(issue["url"])
    if issue["description"].strip():
        io.say(f"\n{issue['description'].strip()}")
    handoff, since = split_discussion([Comment(**c) for c in comments])
    if handoff:
        io.say(f"\n── Latest handoff ──\n{handoff.strip()}")
    for comment in since:
        io.say(
            f"\n── {comment.author}, {comment.created_at} ──\n{comment.body.strip()}"
        )
    return 0


class Chat:
    """The project's open chat, line by line in the terminal."""

    def __init__(self, io: Io, client: Client, project: str) -> None:
        self.io = io
        self.client = client
        self.project = project
        self.chat: dict[str, Any] = {}
        # Sent from here: the chat echoes each message to every front end.
        self.sent: list[str] = []
        self.streaming = False
        # A question waiting for the next line typed, and what to do with the answer.
        self.asked: Callable[[bool], Awaitable[None]] | None = None
        self.interrupting: asyncio.Task[Any] | None = None
        # What the chat said before this front end joined it.
        self.earlier: list[dict[str, Any]] = []

    async def task(self, identifier: str) -> int:
        await loaded(self.io, self.client, self.project)
        return await self.open("chat.open", task=identifier)

    async def console(self, fresh: bool) -> int:
        return await self.open("chat.console", fresh=fresh)

    async def clarify(self, idea: str) -> int:
        return await self.open("chat.clarify", idea=idea)

    async def open(self, method: str, **params: Any) -> int:
        snapshot = await self.client.call("subscribe", project=self.project)
        # The events heard before the snapshot are in it.
        while not self.client.events.empty():
            self.client.events.get_nowait()
        self.chat = await self.call(method, **params)
        # The same chat it was: joined, not opened, so show what it said so far.
        if self.chat["generation"] == snapshot["chat"]["generation"]:
            self.earlier = snapshot["transcript"]
        return await self.talk()

    async def call(self, method: str, **params: Any) -> Any:
        return await self.client.call(method, project=self.project, **params)

    async def talk(self) -> int:
        if not self.io.interactive:
            raise Refused("A chat needs a terminal to type in")
        self.title()
        for line in self.earlier:
            self.show(line)
        self.end_stream()
        # A question may have waited since before this front end joined.
        self.answer()
        loop = asyncio.get_running_loop()
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal.SIGINT, self.stop)
        reading: asyncio.Task[str | None] | None = None
        hearing: asyncio.Task[dict[str, Any]] | None = None
        try:
            while True:
                reading = reading or asyncio.create_task(self.read_message())
                hearing = hearing or asyncio.create_task(self.client.events.get())
                done, _ = await asyncio.wait(
                    (reading, hearing), return_when=asyncio.FIRST_COMPLETED
                )
                if hearing in done:
                    event, hearing = hearing.result(), None
                    if await self.heard(event):
                        return 0
                if reading in done:
                    line, reading = reading.result(), None
                    if line is None:
                        self.left()
                        return 0
                    if await self.typed(line):
                        return 0
        finally:
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(signal.SIGINT)
            for task in (reading, hearing):
                if task:
                    task.cancel()

    def title(self) -> None:
        chat = self.chat
        if chat["console"]:
            name = "the console"
        elif chat["steering"]:
            name = f"the {chat['role']} running on {chat['identifier']}"
        else:
            name = f"the {chat['stage']} chat on {chat['identifier']}"
        self.io.say(f"Talking to {name}. /help for commands, Ctrl-D to leave.")

    async def read_message(self) -> str | None:
        """One message: a line ending in a backslash goes on to the next."""
        parts: list[str] = []
        while True:
            line = await self.io.read_line()
            if line is None:
                return "\n".join(parts) if parts else None
            if line.endswith("\\"):
                parts.append(line[:-1])
                continue
            parts.append(line)
            return "\n".join(parts)

    async def typed(self, text: str) -> bool:
        """Act on what the user typed; True when the chat is done with."""
        command = text.strip()
        if self.asked:
            then, self.asked = self.asked, None
            await then(command.lower() in ("y", "yes"))
            return False
        if not command:
            return False
        try:
            match command:
                case "/help":
                    self.io.say(CHAT_HELP)
                case "/stop":
                    self.stop()
                case "/close":
                    await self.call("chat.close")
                    self.io.say("Closed the chat.")
                    return True
                case "/final":
                    self.chat = await self.call("chat.final")
                    if self.chat["final_ready"]:
                        self.io.say("The final is ready: /post to post it.")
                case "/post":
                    await self.post()
                case _ if command.startswith("/"):
                    self.io.say(f"Not a command: {command} (try /help)")
                case _:
                    self.sent.append(text)
                    await self.call("chat.send", text=text)
        except BananadError as error:
            if text in self.sent:
                self.sent.remove(text)
            self.io.warn(error.message)
        return False

    async def post(self) -> None:
        check = await self.call("action.check", command="post")
        if check["problem"]:
            self.io.warn(check["problem"])
            return

        async def answered(yes: bool) -> None:
            if not yes:
                self.io.say("Cancelled.")
                return
            await self.call("chat.post")
            self.io.say("Posting…")

        self.ask(check["confirm"], answered)

    def ask(self, question: str, then: Callable[[bool], Awaitable[None]]) -> None:
        """The next line typed answers `question`."""
        self.end_stream()
        self.io.say(f"{question} [y/N] ", end="")
        self.asked = then

    async def heard(self, event: dict[str, Any]) -> bool:
        """Show what happened; True when the chat is done with."""
        if event["type"] == "notice":
            self.end_stream()
            self.io.say(f"· {event['text']}")
            return False
        if event["type"] != "chat":
            return False
        self.chat = event["chat"]
        return self.show(event["line"])

    def show(self, line: dict[str, Any]) -> bool:
        """Show one line of the chat; True when the chat is done with."""
        kind = line["kind"]
        if kind == "text_chunk":
            self.streaming = True
            self.io.say(line["text"], end="")
            return False
        self.end_stream()
        match kind:
            case "history":
                for item in line["items"]:
                    self.show_history(item)
            case "said":
                if line["text"] in self.sent:
                    self.sent.remove(line["text"])
                else:
                    self.io.say(f"> {line['text']}")
            case "tool_call":
                summary = f" {line['summary']}" if line["summary"] else ""
                self.io.say(f"  · {line['name']}{summary}")
            case "turn_ended":
                if line["stopped"]:
                    self.io.say("(stopped)")
                elif line["error"]:
                    self.io.warn(f"Error: {line['error']}")
            case "notice":
                self.io.say(f"· {line['text']}")
            case "unsent":
                self.io.warn(f"Not sent: {line['text']}")
            case "final_ready":
                self.io.say("· The final passed its check: /post to post it.")
            case "question_asked":
                self.answer()
            case "chat_closed":
                self.io.warn(f"The chat ended: {line['error']}")
                return True
            case "closed":
                self.io.say("The chat was closed.")
                return True
        return False

    def show_history(self, item: dict[str, Any]) -> None:
        match item["kind"]:
            case "said":
                self.io.say(f"> {item['text']}")
            case "text_chunk":
                self.io.say(item["text"])
            case "tool_call":
                summary = f" {item['summary']}" if item["summary"] else ""
                self.io.say(f"  · {item['name']}{summary}")
            case _:
                self.io.say(f"· {item['text']}")

    def answer(self) -> None:
        """The console asks before each write: ask its first question here."""
        questions = self.chat["questions"]
        if not questions or self.asked:
            return
        question = questions[0]

        async def answered(yes: bool) -> None:
            try:
                self.chat = await self.call(
                    "chat.answer", question=question["id"], yes=yes
                )
            except BananadError as error:
                # Another front end answered it first.
                self.io.warn(error.message)
            if not yes:
                self.io.say("Cancelled.")
            self.answer()

        self.ask(f"{question['title']}: {question['text']}", answered)

    def end_stream(self) -> None:
        if self.streaming:
            self.streaming = False
            self.io.say()

    def stop(self) -> None:
        if self.chat.get("status") in ("answering", "stopping"):
            self.interrupting = asyncio.create_task(self.call("chat.interrupt"))
        else:
            self.io.say("\n(Ctrl-D leaves; /close closes the chat)")

    def left(self) -> None:
        self.end_stream()
        where = self.chat.get("identifier") or "the console"
        self.io.say(f"\nLeft {where}; the chat stays open in bananad.")


class StdinLines:
    """Lines from stdin without blocking the loop, so events show while you type."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.buffer = b""
        self.fd = sys.stdin.fileno()
        self.loop = asyncio.get_running_loop()
        try:
            self.loop.add_reader(self.fd, self._readable)
        except PermissionError:
            # A regular file cannot be watched: it is all there already.
            for line in sys.stdin.read().splitlines():
                self.queue.put_nowait(line)
            self.queue.put_nowait(None)

    def _readable(self) -> None:
        data = os.read(self.fd, 65536)
        if not data:
            self.loop.remove_reader(self.fd)
            if self.buffer:
                self.queue.put_nowait(self.buffer.decode(errors="replace"))
            self.queue.put_nowait(None)
            return
        self.buffer += data
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            self.queue.put_nowait(line.decode(errors="replace"))

    async def __call__(self) -> str | None:
        return await self.queue.get()

    def close(self) -> None:
        self.loop.remove_reader(self.fd)


async def connect_and_run(args: argparse.Namespace) -> int:
    try:
        client = await Client.connect()
    except (OSError, RpcError):
        sys.stderr.write(NOT_RUNNING + "\n")
        return 1
    lines = StdinLines()
    io = Io(sys.stdout, sys.stderr, lines, sys.stdin.isatty())
    try:
        return await run(args, io, client)
    except (Refused, BananadError) as error:
        io.warn(str(error))
        return 1
    except ConnectionError:
        io.warn("bananad closed the connection")
        return 1
    finally:
        lines.close()
        await client.close()


def main() -> None:
    args = parser().parse_args()
    args.path = os.path.abspath(args.path)
    try:
        sys.exit(asyncio.run(connect_and_run(args)))
    except KeyboardInterrupt:
        sys.exit(130)
