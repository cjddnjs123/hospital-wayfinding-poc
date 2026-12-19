#!/usr/bin/env python3
"""제품 화면 시안 선행과 단계 상한만 보는 레포 훅(옛 이름 boot-gate는 설치 경로 호환).

정본: cjddnjs123/gpt templates/boot_gate/boot_gate.py. 제품 레포 .cursor/hooks/boot-gate.py는
scripts/sync_boot_gate.py가 만든 사본이니 정본을 고친 뒤 다시 배포한다.
클라우드 에이전트는 레포 안 훅만 실행하므로 이 파일이 세 AI의 훅 입력을 모두 받는다.
- 시안 선행(workflow/34): 화면 파일은 승인된 시안·사용자 원문의 시안 생략·작은 수정의 `사후 검토:` 줄이 있을 때만 고친다.
- 단계 상한(workflow/20): [분석/문제정의]·[기획/설계]·[재검토] 요청이면 planning/ 밖 수정과 병합·되돌리기를 거절한다.
판정 중 오류는 막지 않는다(fail-open).
"""
import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time

WRITE_TOOLS = {
    "Write", "StrReplace", "Delete", "EditNotebook", "Edit", "ApplyPatch", "MultiEdit",
    "NotebookEdit", "apply_patch", "write_file", "edit_file",
}
SHELL_TOOLS = {"Shell", "Bash", "shell", "exec_command", "run_terminal_cmd", "local_shell"}


def norm(text):
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def event_of(payload):
    return str(payload.get("hook_event_name") or payload.get("hookEventName") or "").lower()


def conversation_of(payload):
    return payload.get("conversation_id") or payload.get("session_id") or payload.get("sessionId")


def is_cursor(payload):
    return "conversation_id" in payload or "cursor_version" in payload


def tool_name(payload):
    return str(payload.get("tool_name") or payload.get("toolName") or "")


def tool_input(payload):
    raw = payload.get("tool_input")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def command_of(payload):
    if event_of(payload) in {"beforeshellexecution", "aftershellexecution"}:
        return str(payload.get("command") or "")
    inner = tool_input(payload)
    command = inner.get("command") or inner.get("cmd")
    if isinstance(command, list):
        if len(command) >= 3 and command[0] in {"bash", "sh", "zsh"} and command[1] in {"-lc", "-c"}:
            return str(command[2])
        return " ".join(shlex.quote(str(item)) for item in command)
    if command:
        return str(command)
    return str(payload.get("command") or "")


def cwd_of(payload):
    inner = tool_input(payload)
    return str(inner.get("working_directory") or inner.get("workdir") or inner.get("cwd") or payload.get("cwd") or "")


def is_pre(payload):
    return event_of(payload) in {"beforeshellexecution", "pretooluse"}


def is_shell_tool(payload):
    if event_of(payload) in {"beforeshellexecution", "aftershellexecution"}:
        return True
    return tool_name(payload) in SHELL_TOOLS


def is_gated(payload):
    if not is_pre(payload):
        return False
    return is_shell_tool(payload) or tool_name(payload) in WRITE_TOOLS


def argv_of(command):
    if os.name == "nt":
        command = command.replace("\\", "/")
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return None


def native_path(path):
    """Git Bash 경로(/c/x)를 Windows 경로(C:/x)로 바꾼다."""
    path = str(path or "")
    if os.name == "nt":
        match = re.fullmatch(r"/([A-Za-z])(/.*)?", path)
        if match:
            return match.group(1).upper() + ":" + (match.group(2) or "/")
    return path


SCREEN_EXTS = (".blade.php", ".vue", ".tsx", ".jsx", ".svelte", ".cshtml")
SCREEN_PATH_RE = re.compile(
    r"""(?:"(?P<q>[^"]+\.(?:blade\.php|vue|tsx|jsx|svelte|cshtml))"|'(?P<a>[^']+\.(?:blade\.php|vue|tsx|jsx|svelte|cshtml))'|(?P<u>[^\s"'<>|;&]+\.(?:blade\.php|vue|tsx|jsx|svelte|cshtml)))""",
    re.IGNORECASE,
)
SKIP_PREVIEW_RE = re.compile(r"시안\s*없이|바로\s*구현|시안\s*필요\s*없음|시안\s*생략")
IMPLEMENT_SAID = r"구현(?:\s*(?:해|하자|하세요|합시다|하면\s*돼|시작|진행|ㄱ)|[\s.!~]*$)"
APPROVE_PREVIEW_RE = re.compile(r"승인|확정|이대로|시안대로|좋아|추천대로|진행해|" + IMPLEMENT_SAID)
REJECT_PREVIEW_RE = re.compile(r"거절|아니|안\s*(?:돼|했|해|함|할)|하지\s*마|말아|보류|철회|취소|멈춰|중단|미승인|반려|다시\s*(?:그려|만들)|승인\s*(?:전|대기|아직|못|없)|승인하지")
WAIT_QUESTION_RE = re.compile(r"기다릴[ \t]*동안(?=[ \t]*할[ \t]*수[ \t]*[있잇][^.!?？\n]*[?？])")
# 사후 검토 선언(workflow/34 §2.1).
POST_REVIEW_RE = re.compile(r"^[ \t]*\**[ \t]*사후[ \t]*검토[ \t]*\**[ \t]*[:：]", re.M)
FIDELITY_RE = re.compile(r"충실도\s*(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*([123])")
# 웹 충실도 2는 피그마 프레임이다(figma/04). 글자만으로는 구현이 열리지 않는다.
FIGMA_DESIGN_URL_RE = re.compile(
    r"https://(?:www\.)?figma\.com/(?:design|board|make)/[A-Za-z0-9]{10,}",
    re.I,
)
PREVIEW_DENY = (
    "[시안 선행] 승인된 피그마 시안(figma.com/design 주소)이 없습니다. 대표 승인은 새 화면·큰 변경만. "
    "작은 수정(문구·간격·색·화면 버그)은 「시안 없이 진행해」 문구를 요청하지 말고 `사후 검토: <무엇>` 줄을 "
    "가장 최근 사용자 메시지 뒤, 먼저 보낸 응답에 줄 맨 앞부터 콜론까지 쓰고 다음에 고칩니다"
    "(같은 응답 글·숨은 생각·인용 불인정). 새 사용자 메시지가 오면 전에 쓴 줄은 무효입니다. "
    "정본: gpt workflow/34 §2.1."
)
# 피그마 주소의 파일 키와 프레임 번호. 다른 세션(부모)에서 받은 승인을 승인 장부로 맞춰 본다.
FIGMA_NODE_RE = re.compile(r"https://(?:www\.)?figma\.com/(?:design|board|make)/([A-Za-z0-9]{10,})([^\s)\]>\"'`]*)", re.I)
NODE_ID_RE = re.compile(r"[?&]node-id=([0-9]+[-:][0-9]+)")
# 승인 장부: Claude Stop 훅(gpt templates/claude/hooks/stop-gate.py)이 대표가 승인한 시안의 파일·프레임을 적는다.
APPROVAL_LEDGER = os.path.join(os.path.expanduser("~"), ".ai-hooks", "figma-approvals.jsonl")
APPROVAL_LEDGER_DAYS = 45
PREVIEW_UNREAD = (
    "[시안 선행] 대화 원문을 못 읽어 시안 승인을 확인할 수 없어 화면 파일 수정을 막습니다. 정본: gpt workflow/34."
)
CURSOR_REVIEW_DIR = os.path.join(os.path.expanduser("~"), ".ai-hooks", "state", "cursor-post-review")
CURSOR_REVIEW_MAX_AGE = 900
CURSOR_REVIEW_GUIDANCE = (
    ' Cursor에서 작은 수정이면 편집 직전 읽기 전용 셸로 '
    '`git -C "<워크트리 절대 경로>" diff -- "<파일 상대 경로>" ["<파일2>" …] # 사후 검토: <무엇>`을 한 번 실행하세요. '
    '그다음 같은 사용자 요청에서 해당 파일을 편집하고 실제 화면을 검토합니다.'
)


def is_screen_file(path):
    """사용자에게 보이는 화면 파일인지. 시험 파일은 제외한다."""
    norm = str(path or "").replace("\\", "/").lower()
    if not norm.endswith(SCREEN_EXTS):
        return False
    if any(part in norm for part in ("/tests/", "/__tests__/", ".test.", ".spec.")):
        return False
    return True


READONLY_HEADS = {"rg", "grep", "cat", "type", "less", "more", "head", "tail", "wc", "ls", "dir", "findstr", "sort", "uniq",
                  "get-content", "gc", "select-string", "sls", "get-childitem", "gci", "test-path", "echo", "write-output",
                  "select-object", "select", "sort-object", "measure-object", "where-object", "format-table",
                  "format-list", "out-string", "jq",
                  # 폴더 이동만 하는 머리(2026-11-26 `cd` 뒤 화면 파일 목록 읽기를 화면 수정으로 오판해 Cursor가 멈췄다).
                  "cd", "chdir", "pushd", "popd", "set-location", "sl", "push-location", "pop-location", "pwd", "get-location"}
# 이 머리는 뒤 옵션이 없을 때만 읽기 전용이다.
READONLY_UNLESS = {"sed": ("-i", "--in-place"), "eslint": ("--fix",), "prettier": ("--write", "-w")}
READONLY_GIT = {"diff", "show", "log", "status", "grep", "blame", "fetch", "ls-files", "rev-parse", "remote", "merge-base"}
RUNNER_HEADS = {"npx", "bunx"}
QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")
HARMLESS_REDIRECT_RE = re.compile(r"\d?>\s*(?:&\d|\$null|/dev/null|nul)(?![\w.])", re.IGNORECASE)


def split_chain(command):
    """따옴표 밖의 ; && || | 줄바꿈에서 명령을 나눈다."""
    text, parts, current, quote, index = command or "", [], [], "", 0
    while index < len(text):
        char = text[index]
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif text.startswith(("&&", "||"), index):
            parts.append("".join(current))
            current, index = [], index + 2
            continue
        elif char in ";|\n":
            parts.append("".join(current))
            current, index = [], index + 1
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def head_argv(segment):
    """실행할 명령 이름(소문자, .exe 제외)과 인자. npx·bunx와 그 옵션은 건너뛴다."""
    argv = argv_of(segment) or []
    while argv:
        head = os.path.basename(argv[0]).lower()
        head = head[:-4] if head.endswith(".exe") else head
        if head not in RUNNER_HEADS:
            return [head] + argv[1:]
        argv = argv[1:]
        while argv and argv[0].startswith("-"):
            argv = argv[1:]
    return []


def git_subcommand_args(args):
    while len(args) >= 2 and args[0] in {"-C", "-c"}:
        args = args[2:]
    return args


def shell_is_readonly(command):
    """이어 붙인 명령(; && || |)은 조각마다 읽기 전용이어야 한다. 파일로 내보내는 >는 쓰기다."""
    segments = split_chain(command)
    return bool(segments) and all(segment_is_readonly(part) for part in segments)


def segment_is_readonly(segment):
    if ">" in HARMLESS_REDIRECT_RE.sub("", QUOTED_RE.sub("", segment)):
        return False
    argv = head_argv(segment)
    if not argv:
        return False
    head, args = argv[0], argv[1:]
    if head in {"python", "python3", "py"} and args[:1] == ["-c"]:
        # Only a literal print is inert. Unknown programs and function calls stay gated.
        import ast
        try:
            expr = ast.parse(args[1], mode="eval").body
            return (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "print"
                    and not expr.keywords and all(isinstance(x, ast.Constant) for x in expr.args))
        except (IndexError, SyntaxError, ValueError):
            return False
    if head in READONLY_HEADS:
        return True
    if head in READONLY_UNLESS:
        return not any(arg.startswith(flag) for arg in args for flag in READONLY_UNLESS[head])
    if head == "git":
        args = git_subcommand_args(args)
        return bool(args) and args[0] in READONLY_GIT
    return False


def write_paths_of(payload):
    """파일 수정 도구가 고치려는 경로(셸 제외)."""
    inner = tool_input(payload)
    candidates = []
    for key in ("path", "file_path", "filePath", "target_file", "target", "notebook_path"):
        value = inner.get(key)
        if isinstance(value, str):
            candidates.append(value)
    files = inner.get("files")
    if isinstance(files, list):
        for item in files:
            if isinstance(item, str):
                candidates.append(item)
            elif isinstance(item, dict):
                for key in ("path", "file_path"):
                    if isinstance(item.get(key), str):
                        candidates.append(item[key])
    patch = inner.get("patch") or inner.get("input")
    if isinstance(patch, str):
        candidates.extend(PATCH_FILE_RE.findall(patch))
    return candidates


PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.MULTILINE)


def screen_paths_of(payload):
    """이번 도구가 고치려는 화면 파일 경로."""
    found = []
    candidates = write_paths_of(payload)
    if is_shell_tool(payload):
        command = command_of(payload)
        if command and not shell_is_readonly(command):
            for match in SCREEN_PATH_RE.finditer(command):
                candidates.append(next(group for group in match.groups() if group))
    for path in candidates:
        if is_screen_file(path):
            found.append(path)
    return found


def is_narration_block(value):
    """화면에 보인 글이 저장된 thinking 블록(FIT-1084)."""
    sig = value.get("signature")
    if value.get("type") != "thinking" or not isinstance(sig, str) or not isinstance(value.get("thinking"), str):
        return False
    try:
        return b"narration" in base64.b64decode(sig[:32], validate=True)
    except ValueError:
        return False


# narration은 모델이 쓴 글을 서버가 요약해 다시 쓴 것이라 `사후 검토:`가 「사후 검토 결과,」
# 「사후 검토용으로」처럼 바뀌어 남는다(2026-11-23 피팅웹 기록). 그 줄 머리를 원래 선언으로 되돌린다.
NARRATION_POST_REVIEW_RE = re.compile(r"^([ \t]*\**[ \t]*사후[ \t]*검토)[^\s,，:：]*[ \t]*[,，:：]?", re.M)
NARRATION_POST_REVIEW_NEG = ("없이", "생략", "불필요", "필요 없", "안 ", "않")


def narration_text(text):
    def restore(match):
        rest = text[match.end():match.end() + 8].lstrip()
        if rest.startswith(NARRATION_POST_REVIEW_NEG):
            return match.group(0)
        return "사후 검토: "
    return NARRATION_POST_REVIEW_RE.sub(restore, text)


def flatten_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = []
        if isinstance(value.get("text"), str):
            parts.append(value["text"])
        if is_narration_block(value):
            parts.append(narration_text(value["thinking"]))
        content = value.get("content")
        if content is not None and content is not value:
            parts.append(flatten_text(content))
        return "\n".join(part for part in parts if part)
    if isinstance(value, list):
        return "\n".join(flatten_text(item) for item in value)
    return ""


TRANSCRIPT_CHUNK = 1_000_000
TRANSCRIPT_LINE_CAP = 2_000_000   # 이보다 긴 줄(api-request-blob 등 수 MB)은 읽지 않고 건너뛴다.
TRANSCRIPT_SCAN_MAX = 64_000_000  # 거꾸로 훑는 최대 바이트.
TRANSCRIPT_TURNS_WANT = 400       # 역할 있는 줄을 이만큼 모으면 멈춘다.


def transcript_lines_reversed(handle):
    """파일 끝에서 앞으로 한 줄씩(바이트) 낸다. 너무 긴 줄은 내지 않고 버린다."""
    pos = handle.seek(0, os.SEEK_END)
    scanned, carry, dropping = 0, b"", False
    while pos > 0 and scanned < TRANSCRIPT_SCAN_MAX:
        size = min(TRANSCRIPT_CHUNK, pos)
        pos -= size
        scanned += size
        handle.seek(pos)
        chunk = handle.read(size)
        if dropping:
            cut = chunk.rfind(b"\n")
            if cut < 0:
                continue
            chunk, dropping = chunk[:cut + 1], False
        parts = (chunk + carry).split(b"\n")
        carry = parts[0]
        if len(carry) > TRANSCRIPT_LINE_CAP:
            carry, dropping = b"", True
        for line in reversed(parts[1:]):
            if 0 < len(line) <= TRANSCRIPT_LINE_CAP:
                yield line
    if pos == 0 and carry and not dropping:
        yield carry


HOST_SIGNAL_TAGS = ("<task-notification>", "<side-sessions-event>", "<ci-monitor-event>", "<system-reminder>")
# 닫힌 알림 블록만 뗀다(닫는 태그가 없으면 그대로 둔다). 앞·중간·뒤 어디에 붙어도 대표 글이 아니다.
REMINDER_BLOCK_RE = re.compile(r"<system-reminder>[^<]*(?:<(?!/system-reminder>)[^<]*)*</system-reminder>")


def strip_reminders(text):
    """사용자 줄에 앱이 붙인 `<system-reminder>` 블록을 뗀다(Stop 훅 approval-card-stop.user_entry_text는 앞 블록만 뗀다).

    2026-12-19 애디라 확장 검색 방문 화면: 대표의 「승인」 앞에 앱이 「Linked sessions now」 알림 블록을 붙여 줄 전체가
    앱 알림으로 빠졌다. Stop 훅은 블록을 떼고 승인을 장부에 적었는데 이 훅은 승인 메시지 자체를 못 봐 화면 수정이 막혔다.
    """
    return REMINDER_BLOCK_RE.sub("", text) if "<system-reminder>" in (text or "") else (text or "")


def is_host_signal(data, body):
    """앱·하네스가 넣은 알림 줄(백그라운드 작업 끝남·하위 세션 소식·PR 감시)이면 참. 대표가 쓴 글이 아니다.

    백그라운드 작업 끝남 알림이 새 사용자 메시지로 읽혀 턴 끝 `사후 검토:` 선언이 지워졌고, 부속 세션이
    화면 수정을 끝내 못 했다(2026-12-14 플루미라 자동 글쓰기 일정 세션 재현).
    """
    origin = data.get("origin")
    if isinstance(origin, dict) and str(origin.get("kind") or "human") != "human":
        return True
    if data.get("turnOrigin") == "host_synthetic":
        return True
    # 앞의 알림 블록만 떼고 대표 글이 남으면 대표 메시지다(블록만 있는 줄은 빈 글이라 알림으로 본다).
    text = strip_reminders(flatten_text(body)).strip()
    return not text or text.startswith(HOST_SIGNAL_TAGS)


# 앱이 다른 세션의 지시로 연 세션의 첫 메시지(시작 브리프). host_synthetic 줄이지만 교대·하위 세션의 시안 주소가 여기 있다.
SESSION_BRIEF_RE = re.compile(r"Background \(from the session that started this one\)|^Task:[ \t]*$", re.M)


def is_session_brief(body):
    """다른 세션이 이 세션을 시작하며 준 브리프면 참. 대표 글이 아니라 승인·거절로는 읽지 않고 시안 범위(승인 장부)로만 쓴다.

    2026-12-15 애디라 교대 세션: 12-14의 is_host_signal 이 브리프 줄(turnOrigin host_synthetic)을 통째로 빼서, 브리프에 적힌
    승인 장부의 시안(HaIp…·218:807)으로도 화면 수정이 막혔다(session_rotate.py 「교대 세션은 브리프 시안으로 연다」가 깨짐).
    """
    return bool(SESSION_BRIEF_RE.search(flatten_text(body)))


def codex_message(row):
    """독립 레포 훅에서도 실제 대화만 읽는다. 이벤트 사본·도구 결과·질문 원문은 승인 근거가 아니다."""
    item = row.get("payload")
    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") not in ("user", "assistant"):
        return {}
    role, blocks = item["role"], item.get("content")
    if not isinstance(blocks, list) or item.get("phase") not in (None, "commentary", "final_answer"):
        return {}
    kind = "input_text" if role == "user" else "output_text"
    value = "\n".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == kind
                      and isinstance(b.get("text"), str)).strip()
    if not value or is_host_signal(row, value) or is_host_signal(item, value):
        return {}
    if role == "user":
        if value.startswith(("# AGENTS.md instructions", "<environment_context", "<user_instructions",
                             "<turn_aborted", "[gpt 훅", "<hook_prompt", "<system-reminder")):
            return {}
        if value.startswith("<send_user_message_question_reply>"):
            # 독립 사본은 질문과 시안 연결을 입증하지 못한다. 승인으로 쓰지 않고 거절만 보존한다.
            try:
                replies = json.loads(value.partition(">")[2].rsplit("</", 1)[0])
                answers = [r.get("answer", "") for r in replies if isinstance(r, dict)]
            except (TypeError, ValueError):
                return {}
            value = "\n".join(a for a in answers if isinstance(a, str) and REJECT_PREVIEW_RE.search(a))
            if not value:
                return {}
    return {"role": role, "message": value}


def transcript_turns(path):
    """대화 기록 끝부분의 (역할, 본문) 목록(오래된 것부터). 역할을 모르면 빈 목록.

    끝에서 거꾸로 읽고, 수 MB짜리 api-request-blob 줄은 건너뛰며 역할 있는 줄을 충분히 모을 때까지 읽는다.
    """
    turns = []
    try:
        with open(path, "rb") as handle:
            for raw in transcript_lines_reversed(handle):
                if b"api-request-blob" in raw[:300]:
                    continue
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "response_item":
                    data = codex_message(data)
                role = str(data.get("role") or data.get("type") or "").lower()
                if role not in {"user", "human", "assistant", "ai"}:
                    continue
                body = data.get("message", data)
                # 메타 줄(Stop 훅 피드백·시스템 알림)은 대표가 쓴 글이 아니다. 「Stop hook feedback:」 줄이 새 사용자 메시지로
                # 읽혀 턴 끝 글의 `사후 검토:` 선언이 지워졌다(2026-12-13 피팅웹 교대 세션 재현).
                # 대화 압축 요약 줄(isCompactSummary)도 대표 말이 아니다. 요약 속 「거절·아니」가 새 거절로 읽혀
                # 대표의 「승인할게」가 압축 때마다 지워졌다(2026-12-13 플루미라 도메인 세션 재현).
                if role in {"user", "human"} and not is_tool_result(body) and is_host_signal(data, body) and is_session_brief(body):
                    turns.append(("brief", flatten_text(body)))
                    if len(turns) >= TRANSCRIPT_TURNS_WANT:
                        break
                    continue
                if role in {"user", "human"} and (is_tool_result(body) or data.get("isMeta") is True
                                                  or data.get("isCompactSummary") is True or is_host_signal(data, body)):
                    continue
                text = flatten_text(body)
                turns.append((role, strip_reminders(text) if role in {"user", "human"} else text))
                if len(turns) >= TRANSCRIPT_TURNS_WANT:
                    break
    except OSError:
        return None
    turns.reverse()
    # 긴 세션은 시작 브리프가 읽는 창(역할 줄 400개) 밖으로 밀려 승인 장부 시안을 잃는다(2026-12-15 애디라 교대 세션 재현).
    # 창을 꽉 채워 읽었고 그 안에 브리프가 없으면 기록 앞부분에서 첫 브리프를 찾아 맨 앞에 둔다.
    if len(turns) >= TRANSCRIPT_TURNS_WANT and not any(role == "brief" for role, _ in turns):
        first = first_session_brief(path)
        if first:
            turns.insert(0, ("brief", first))
    return turns


SESSION_BRIEF_SCAN_LINES = 60   # 시작 브리프는 기록 맨 앞(첫 사용자 줄)에 있다.


def first_session_brief(path):
    """기록 앞부분의 시작 브리프 본문. 없으면 빈 글."""
    try:
        with open(path, "rb") as handle:
            for index, raw in enumerate(handle):
                if index >= SESSION_BRIEF_SCAN_LINES:
                    break
                if b"api-request-blob" in raw[:300]:
                    continue
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(data, dict) or str(data.get("role") or data.get("type") or "").lower() not in {"user", "human"}:
                    continue
                body = data.get("message", data)
                if not is_tool_result(body) and is_host_signal(data, body) and is_session_brief(body):
                    return flatten_text(body)
    except OSError:
        return ""
    return ""


def cursor_parent_transcript(path):
    """Cursor 하위 작업(subagent) 기록이면 그 작업을 연 부모 대화 기록 경로, 아니면 빈 글.

    하위 작업은 대표와 직접 대화하지 않아 시안 승인이 부모 대화에만 있다. 2026-11-26 플루미라·배너 하위 작업이
    부모에서 승인된 시안도 「대화 원문에서 승인을 못 찾는다」로 막혀 대표에게 다시 물었다.
    Cursor는 하위 작업 기록을 `<부모>/subagents/<id>.jsonl`에 두고, 같은 id의 최상위 사본을 둘 때도 있다.
    """
    folder, name = os.path.split(os.path.abspath(path or ""))
    child = name[:-len(".jsonl")] if name.endswith(".jsonl") else ""
    if not re.fullmatch(r"[0-9a-fA-F-]{16,}", child):
        return ""
    if os.path.basename(folder) == "subagents":
        parent_dir = os.path.dirname(folder)
    else:
        root = os.path.dirname(folder)
        if os.path.basename(root) != "agent-transcripts":
            return ""
        try:
            names = os.listdir(root)
        except OSError:
            return ""
        parent_dir = next((os.path.join(root, item) for item in names
                           if item != child and os.path.isfile(os.path.join(root, item, "subagents", name))), "")
        if not parent_dir:
            return ""
    parent = os.path.join(parent_dir, os.path.basename(parent_dir) + ".jsonl")
    return parent if os.path.isfile(parent) and os.path.normcase(parent) != os.path.normcase(path) else ""


def is_tool_result(body):
    """Claude 기록은 도구 결과도 user 줄로 남긴다. 사용자 원문이 아니다."""
    content = body.get("content") if isinstance(body, dict) else None
    return isinstance(content, list) and any(
        isinstance(item, dict) and item.get("type") == "tool_result" for item in content)


def transcript_path_of(payload):
    for key in ("transcript_path", "transcriptPath"):
        path = payload.get(key)
        if isinstance(path, str) and os.path.isfile(path):
            return path
    inner = tool_input(payload)
    for key in ("transcript_path", "transcriptPath"):
        path = inner.get(key)
        if isinstance(path, str) and os.path.isfile(path):
            return path
    cid = conversation_of(payload)
    if not cid or not re.fullmatch(r"[0-9a-fA-F-]{16,}", cid):
        return ""
    name = cid + ".jsonl"
    for root in transcript_roots():
        try:
            projects = os.listdir(root)
        except OSError:
            continue
        for project in projects:
            candidate = os.path.join(root, project, "agent-transcripts", cid, name)
            if os.path.isfile(candidate):
                return candidate
    return ""


def transcript_roots():
    """Cursor 대화 기록 폴더들. Cursor 3 에이전트 창은 ~/.grok 쪽에 기록하고 경로를 주지 않는다(2026-12-18)."""
    home = os.path.expanduser("~")
    return [os.path.join(home, ".cursor", "projects"),
            os.path.join(home, ".grok", "agent-host-daemon", "projects")]


# 업무 대상·역할을 대비하는 표현과 누락 질문을 시안 철회로 누적하지 않는다.
BUSINESS_NEGATION_RE = re.compile(
    r"(?:상품|제품|서비스|사업장)(?:이|가)\s*아니라(?=\s|$)"
    r"|누락된\s*(?:거|것)\s*아니(?:야|에요|죠)\s*[?？]"
    r"|(?:고르|선택하|입력하|생각하)는\s*(?:게|것이)\s*아니(?:라|야|에요|죠)(?=[,.!\s]|$)")
APPROVAL_REPORT_RE = re.compile(r"승인(?:을|이|의)?\s*(?:인식|감지|판정|검사|오류|문제|처리|기록|실패|누락)")


def rejects_preview(text):
    """업무 설명과 누락 질문 자체는 거절이 아니다. 같은 글에 실제 중단 지시가 남으면 존중한다."""
    return REJECT_PREVIEW_RE.search(BUSINESS_NEGATION_RE.sub(" ", WAIT_QUESTION_RE.sub(" ", text)))


# workflow/34 §2.1: 사용자 요청과 실제 변경 설명을 모두 본다. 단순히 앱·메뉴 이름을 언급한 경우는 제외한다.
STRUCTURAL_UI_RE = re.compile(
    r"(?:신규|새로운|새)\s*(?:관리자\s*)?(?:화면|페이지|모달|레이어|다이얼로그|UI|온보딩|흐름|기능\s*화면)(?!\s*(?:에서|의)\s*(?:오타|색상|문구))"
    r"|(?:온보딩|첫\s*화면|첫\s*진입|가입\s*절차|설치\s*절차|화면\s*구성|레이아웃|(?:이동|진입|노출|메뉴|설정|단계)\s*순서|(?:화면|사용자|고객|전체)\s*흐름|버튼\s*위치)"
    r"(?:을|를|은|는|도|부터|까지|전체|다시|전면|전부|새로|모두|직접|체계적으로|좀|더|잘|다|한번|제대로|점검하고|점검해서|[\s·,]){0,24}"
    r"(?:재?설계|변경|바[꿔꾸]|개편|개선|수정|재구성|추가|만들|만드|옮|이동|도입|구현|리뉴얼|리디자인)"
    r"|온보딩.{0,40}(?:신규\s*고객|처음\s*쓰는).{0,36}(?:개선|설계|개편|변경)"
    r"|(?:배치|순서|흐름|동선)(?:를|을|도)?\s*(?:변경|바[꿔꾸]|재설계|개편)"
    r"|(?:온보딩|설정|가입|설치)\s*단계\s*(?:를\s*)?(?:추가|삭제|생략|합치|분리)"
    r"|(?:redesign|reorder|new|change)\s+(?:the\s+)?(?:onboarding|layout|screen|navigation|user flow)\b", re.I)
CONTINUE_UI_RE = re.compile(r"^(?:그럼|계속|쭉|이어서|어디까지|됐어|진행\s*상황|진행\s*현황|알려줘|보고해줘|지금|완료됐어|[?？]|남은\s*작업도?|추천대로|진행해|해줘|응|네|[.\s!])+$")


def history_question(text):
    """기존 작업을 되묻는 과거형만 구분한다. 섞인 새 변경이나 구현 지시는 제외한다."""
    changes = list(STRUCTURAL_UI_RE.finditer(text))
    return (len(changes) == 1 and not figma_nodes(text)
            and bool(re.fullmatch(r"했(?:지\s*않아|었지|지|나|어요|죠)\s*[?？]"
                                  r"(?:[^?？.\n]{0,32}(?:인가|아닌가|였나|맞나|맞죠)\s*[?？]?)*",
                                  text[changes[0].end():].strip()))
            and not re.search(r"줘|주세|줄래|하자|바꿔|추가해|진행|만들|옮겨|대신|해줄|삭제|빼고", text))


def structural_request(turns):
    """명시적인 새 요청이 올 때까지 짧은 계속 지시는 직전 범위를 유지한다."""
    for role, raw in reversed(turns):
        if role not in {"user", "human", "brief"}:
            continue
        text = request_text(raw).strip()
        if not text or HOOK_FOLLOWUP_RE.match(text) or CONTINUE_UI_RE.fullmatch(text):
            continue
        return bool(STRUCTURAL_UI_RE.search("\n".join(
            line for line in text.splitlines() if not QUOTE_LINE_RE.match(line))))
    return False


def small_change(text):
    """빈 선언이나 큰 변경이 섞인 사후 검토 선언으로 시안 단계를 건너뛰지 않는다."""
    mark = POST_REVIEW_RE.search(text)
    return bool(mark and re.search(r"[\w가-힣]", text[mark.end():].split("\n", 1)[0])
                and not STRUCTURAL_UI_RE.search(text))


def preview_allows(turns, session="", path="", *, require_design=False):
    """시안 생략·충실도 3 승인·피그마 주소 있는 승인·승인 장부에 있는 시안·최신 사용자 메시지 뒤 사후 검토만 통과.

    충실도 줄이 빠진 피그마 주소 승인은 충실도 2로 본다(줄이 빠졌다고 다시 묻지 않는다). `충실도: 1`만 열지 않는다.
    시안 이미지를 대화방에 올렸는지는 승인 요청을 보내는 순간 Stop 훅이 보고, 구현 때 다시 묻지 않는다(2026-11-18).
    """
    require_design = require_design or structural_request(turns)
    grade, figma, approved, post_review = "", False, False, False
    scope = []
    withdrawn = False
    for role, text in turns:
        if role in {"assistant", "ai"}:
            if FIGMA_DESIGN_URL_RE.search(text or ""):
                # A newly presented revision needs its own decision, even at the same URL.
                figma, approved, post_review, grade = True, False, False, ""
                scope = [(role, text)]
            if POST_REVIEW_RE.search(text or "") and not withdrawn:
                post_review = small_change(text) and not require_design
            found = FIDELITY_RE.findall(text or "")
            if found:
                grade = found[-1]
            continue
        if role == "brief":
            # 시작 브리프: 승인·거절 판정 없이 시안 범위만 잡는다(승인은 승인 장부가 증명한다).
            if figma_nodes(text):
                scope = [(role, text)]
            continue
        if role not in {"user", "human"}:
            continue
        annotated = text.lstrip().startswith("# Response annotations:")
        text = request_text(text)
        if HOOK_FOLLOWUP_RE.match(text):
            continue
        post_review = False
        own = "\n".join(line for line in text.splitlines() if not QUOTE_LINE_RE.match(line))
        if STRUCTURAL_UI_RE.search(own) and not (approved and history_question(own)) and not (
                figma and SCOPED_APPROVAL_RE.fullmatch(own.strip())):
            # 새 범위에는 앞선 시안과 세션 단위 승인을 이월하지 않는다.
            approved, figma, grade, scope = False, False, "", []
        if figma_nodes(own):
            if figma_nodes(own) != [n for _, prev in scope for n in figma_nodes(prev)]:
                approved, figma, grade = False, False, ""
            scope = [(role, own)]
        if REJECT_PREVIEW_RE.search(own):
            # 부정 표현을 설명으로 분류해도 그 메시지로 승인을 만들어 내지 않는다.
            if rejects_preview(own):
                approved, withdrawn, scope = False, True, []
            continue
        # 선택 인용에 붙은 ‘추천대로’는 다른 주제일 수 있어 명시한 시안 결정만 인정한다.
        said = said_clauses(own)
        if annotated:
            said = [c for c in said if re.search(r"(?:시안|디자인|화면)", c)]
        if any(SKIP_PREVIEW_RE.search(c) for c in said) or (
                (grade == "3" or (figma and grade != "1")) and
                any(APPROVE_PREVIEW_RE.search(c) and not APPROVAL_REPORT_RE.search(c)
                    and not re.search(r"확인|문의|여부|요청|검토해", c) for c in said)):
            approved, withdrawn = True, False
    # 새 화면 범위에서는 같은 세션 장부 가운데 그 범위 요청 뒤 대표 메시지로 적힌 승인만 연다(scope_uuids).
    return not withdrawn and (approved or post_review or ledger_allows(scope)
                              or (not require_design and session_ledger_allows(session, path=path))
                              or (require_design and bool(uuids := scope_uuids(path))
                                  and session_ledger_allows(session, path=path, uuids=uuids)))


REPLY_MARK_RE = re.compile(r"<!--\s*reply\s*\d+\s*-->")
QUOTE_LINE_RE = re.compile(r"^\s*>")
# 한 메시지에 질문·지시·승인이 섞이면 글머리(*·-·숫자)·줄·문장 끝(?·.·!)마다 나눠 본다.
CLAUSE_SPLIT_RE = re.compile(r"\n|(?<=[?？.!。])\s+|\s+(?:[*•·-]|\d+[.)])\s+")


def said_clauses(text):
    """대표가 직접 쓴 마디 가운데 질문·거절이 아닌 것. 답글 인용(`> ` 줄)은 AI 글이라 뺀다.

    2026-11-24 「* 녹화도 가능해? * 어디에 넣을까? * 시안은 승인할게.」가 질문표 하나 때문에 승인으로 안 세어졌다.
    질문·거절은 그 마디에서만 승인을 지운다. 「승인할까?」처럼 승인 낱말이 든 질문은 여전히 승인이 아니다.
    """
    own = "\n".join(line for line in REPLY_MARK_RE.sub("", text or "").splitlines() if not QUOTE_LINE_RE.match(line))
    out = []
    for clause in CLAUSE_SPLIT_RE.split(own):
        clause = clause.strip().lstrip("*•·- ").strip()
        if clause and not ("?" in clause or "？" in clause or REJECT_PREVIEW_RE.search(clause)):
            out.append(clause)
    return out


def figma_nodes(text):
    """글 속 피그마 주소의 (파일 키, 프레임 번호 'a:b' 또는 '') 목록."""
    found = []
    for key, rest in FIGMA_NODE_RE.findall(text or ""):
        node = NODE_ID_RE.search(rest)
        found.append((key, node.group(1).replace("-", ":") if node else ""))
    return found


def ledger_allows(turns, ledger=None):
    """이 대화(부모가 보낸 인계문 포함)에 나온 피그마 프레임이 다른 세션에서 이미 승인됐으면 통과."""
    wanted = set()
    for _role, text in turns:
        wanted.update(figma_nodes(text))
    if not wanted:
        return False
    try:
        with open(ledger or APPROVAL_LEDGER, encoding="utf-8") as handle:
            rows = handle.read().splitlines()[-2000:]
    except OSError:
        return False
    import time
    oldest = time.time() - APPROVAL_LEDGER_DAYS * 86400
    for raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or float(row.get("epoch") or 0) < oldest:
            continue
        key = str(row.get("file") or "")
        nodes = {str(node).replace("-", ":") for node in row.get("nodes") or ()}
        for want_key, want_node in wanted:
            # 프레임이 적힌 승인은 같은 프레임만, 프레임 없는 파일 주소 승인은 같은 파일 주소만 연다(다른 프레임은 안 연다).
            if want_key == key and ((want_node and want_node in nodes) or (not want_node and not nodes)):
                return True
    return False


# 시안을 바꾸는 코드: 만들기·붙이기·지우기·크기·속성 쓰기(`.x = …`). 이미지 내보내기·읽기만 하는 호출은 새 판이 아니다.
# 페이지 이동(`figma.setCurrentPageAsync(p)`·`figma.currentPage = p`)은 시안을 바꾸지 않는다(2026-12-19 애디라: 승인 뒤 글자를 읽으려
# 페이지만 옮긴 호출이 새 판으로 세어져 같은 세션 장부 승인이 무효가 됐다).
FIGMA_WRITE_RE = re.compile(r"\.(?:create\w*|append\w*|insert\w*|remove\w*|resize\w*|rescale|set(?!CurrentPage(?:Async)?\s*\()\w+|clone|detach\w*|swap\w*|"
                            r"group|ungroup|flatten|union|subtract|intersect|exclude|combineAsVariants|move\w*|relocate)\s*\(|"
                            r"\bObject\.assign\s*\(|\[\s*[\"'`]\w+[\"'`]\s*\]\s*(?:=(?!=)|\()|"
                            r"\.(?!currentPage\s*=)\w+\s*(?:\+|-)?=(?!=)")


def last_figma_edit(path):
    """대화 기록에서 시안을 바꾼 마지막 `use_figma` 호출 시각(epoch). 없으면 0, 기록을 못 읽으면 무한대(열지 않음)."""
    if not path:
        return float("inf")
    try:
        with open(path, "rb") as handle:
            for raw in transcript_lines_reversed(handle):
                if b"use_figma" not in raw or b'"tool_use"' not in raw:
                    continue
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                content = (data.get("message") or {}).get("content") if isinstance(data, dict) else None
                if any(isinstance(b, dict) and b.get("type") == "tool_use" and str(b.get("name") or "").endswith("use_figma")
                       and (FIGMA_WRITE_RE.search(str((b.get("input") or {}).get("code") or "")) or not (b.get("input") or {}).get("code"))
                       for b in content or ()):
                    stamp = str(data.get("timestamp") or "").replace("Z", "+00:00")
                    try:
                        from datetime import datetime
                        return datetime.fromisoformat(stamp).timestamp()
                    except ValueError:
                        return float("inf")  # 시각을 모르는 고침은 승인 뒤 고친 것으로 본다
    except OSError:
        return float("inf")  # 고친 기록을 못 읽으면 같은 세션 장부로 열지 않는다
    return 0.0


# 범위 낱말이 든 시안 승인 한 문장(「신규 온보딩 시안 승인할게」). preview_allows가 주소 있는 승인에서 범위를 지우지 않는 꼴과 같다.
SCOPED_APPROVAL_RE = re.compile(r"[^.!?\n]{0,40}시안(?:을|은|대로)?\s*승인(?:합니다|해|할게)?[.! ]*")


def scope_uuids(path):
    """지금 범위의 대표 승인 메시지 uuid들: 마지막 새 요청(계속 지시·훅 후속이 아닌 대표 메시지) 뒤 승인 마디가 있는 메시지. 못 읽으면 빈 집합.

    2026-12-19 애디라 확장 검색 방문 화면: 새 화면 요청 → 주소 없이 PNG와 👉로 승인 요청 → 대표 「승인」. Stop 훅은 장부에 적었지만
    새 화면 범위에서는 같은 세션 장부를 아예 보지 않아(앞 범위 승인이 이월될까 봐) 화면 수정이 막혔다. 장부 줄의 uuid가
    이 범위 안 대표 메시지일 때만 열어, 앞 범위 승인은 여전히 이월하지 않는다. 시작 브리프는 대표 글이 아니라 넣지 않는다.
    """
    found = set()
    if not path:
        return found
    try:
        with open(path, "rb") as handle:
            for raw in transcript_lines_reversed(handle):
                if b"api-request-blob" in raw[:300] or b'"user"' not in raw:
                    continue
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(data, dict) or str(data.get("type") or data.get("role") or "").lower() not in {"user", "human"}:
                    continue
                body = data.get("message", data)
                if is_tool_result(body) or data.get("isMeta") is True or data.get("isCompactSummary") is True:
                    continue
                if is_host_signal(data, body):
                    if is_session_brief(body):
                        return found  # 범위는 시작 브리프부터다
                    continue
                text = request_text(strip_reminders(flatten_text(body))).strip()
                own = "\n".join(line for line in text.splitlines() if not QUOTE_LINE_RE.match(line))
                if (text and not HOOK_FOLLOWUP_RE.match(text) and not CONTINUE_UI_RE.fullmatch(text)
                        and STRUCTURAL_UI_RE.search(own) and not SCOPED_APPROVAL_RE.fullmatch(own.strip())):
                    return found  # 새 범위 요청 메시지 자신의 승인(「새 화면 추가해줘, 진행해」)은 이 범위 승인이 아니다
                # 범위 안 대표 메시지 가운데 시안 승인 마디가 있는 것만 센다(장부 줄의 uuid가 「어디까지 됐어?」 같은 다른 메시지면 열지 않는다).
                if data.get("uuid") and any(APPROVE_PREVIEW_RE.search(c) and not APPROVAL_REPORT_RE.search(c)
                                            for c in said_clauses(own)):
                    found.add(str(data["uuid"]))
    except OSError:
        return set()
    return set()  # 범위 시작을 못 찾으면(부모·Cursor 하위 작업만 새 화면 요청) 앞 승인을 이월하지 않는다


def session_ledger_allows(session, ledger=None, path="", uuids=None):
    """이 세션에서 대표가 승인한 시안이 장부에 있고, 그 승인 뒤 Figma를 다시 고치지 않았으면 통과.

    Stop 훅은 승인 요청 때 보낸 시안 이미지의 Figma 도구 기록으로 장부를 적는다. 그래서 대표 보고에 Figma 주소를 쓰지 않은
    승인도 같은 세션의 구현을 연다(2026-12-15 대표 「이미지를 대화방에 올림으로써 불필요해진거잖아」).
    승인 뒤 `use_figma`로 시안을 다시 고쳤으면 새 판이라 다시 승인받는다(글 속 새 Figma 주소가 승인을 지우는 것과 같다).
    uuids를 주면 그 대표 메시지로 적힌 승인 줄만 센다(새 화면 범위, scope_uuids).
    """
    if not session:
        return False
    try:
        with open(ledger or APPROVAL_LEDGER, encoding="utf-8") as handle:
            rows = handle.read().splitlines()[-2000:]
    except OSError:
        return False
    import time
    oldest = time.time() - APPROVAL_LEDGER_DAYS * 86400
    latest = 0.0
    for raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("session") or "") == str(session) and (
                uuids is None or str(row.get("uuid") or "") in uuids):
            latest = max(latest, float(row.get("epoch") or 0))
    return latest >= oldest and latest >= last_figma_edit(path)


def cursor_review_key(payload, path):
    """Cursor가 붙인 대화·생성 ID와 실제 파일 경로에만 선언을 연결한다."""
    conversation = payload.get("conversation_id")
    generation = payload.get("generation_id")
    if not all(isinstance(value, str) and value for value in (conversation, generation)):
        return ""
    canonical = os.path.normcase(os.path.realpath(path))
    key = hashlib.sha256("\0".join((conversation, generation, canonical)).encode()).hexdigest()
    return os.path.join(CURSOR_REVIEW_DIR, key)


def record_cursor_review(payload):
    """Cursor가 현재 답변을 JSONL에 쓰기 전에 작은 수정 선언을 받을 수 있는 읽기 전용 명령."""
    if event_of(payload) != "beforeshellexecution" or not is_cursor(payload):
        return
    command = command_of(payload)
    prefix, _, comment = command.partition(" # ")
    if not re.fullmatch(r"사후[ \t]+검토[ \t]*[:：][ \t]*\S[^\r\n]*", comment):
        return
    if re.search(r"[\r\n;&|<>$`%!^*?\[\]]", command):
        return
    if not small_change(comment):
        return
    args = argv_of(prefix) or []
    # 한 명령에 파일 여러 개를 함께 선언할 수 있다(2026-11-27 파일마다 한 번씩 명령을 돌리느라 작업이 늘어졌다).
    if len(args) < 6 or args[:2] != ["git", "-C"] or args[3:5] != ["diff", "--"]:
        return
    root = native_path(args[2])
    if not os.path.isabs(root) or not os.path.exists(os.path.join(root, ".git")):
        return
    root = os.path.realpath(root)
    marks = []
    for relative in (native_path(arg) for arg in args[5:]):
        if os.path.isabs(relative) or os.path.splitdrive(relative)[0]:
            return
        path = os.path.realpath(os.path.join(root, relative))
        if os.path.normcase(os.path.commonpath((root, path))) != os.path.normcase(root):
            return
        if not is_screen_file(path) or not os.path.isfile(path):
            return
        mark = cursor_review_key(payload, path)
        if not mark:
            return
        marks.append(mark)
    os.makedirs(CURSOR_REVIEW_DIR, exist_ok=True)
    for mark in marks:
        with open(mark, "ab"):
            os.utime(mark, None)


def cursor_review_allows(payload, paths):
    if not is_cursor(payload) or event_of(payload) != "pretooluse" or tool_name(payload) not in {"Write", "StrReplace", "Edit"}:
        return False
    if len(paths) != 1:
        return False
    try:
        path = native_path(paths[0])
        if not os.path.isabs(path) or not os.path.isfile(path):
            return False
        mark = cursor_review_key(payload, path)
        return bool(mark) and 0 <= time.time() - os.stat(mark).st_mtime <= CURSOR_REVIEW_MAX_AGE
    except (OSError, ValueError):
        return False


def visual_preview_block(payload):
    """화면 파일 수정인데 시안 증거가 없으면 거절 문구, 아니면 빈 글."""
    paths = screen_paths_of(payload)
    if not paths:
        return ""
    path = transcript_path_of(payload)
    if not path:
        return PREVIEW_UNREAD
    turns = transcript_turns(path)
    if turns is None:
        return PREVIEW_UNREAD
    parent = cursor_parent_transcript(path) if is_cursor(payload) else ""
    parent_turns = (transcript_turns(parent) or []) if parent else []
    large = structural_request(turns) or structural_request(parent_turns)
    if parent and not structural_request(turns) and preview_allows(parent_turns):
        return ""
    if preview_allows(turns, "" if is_cursor(payload) else str(conversation_of(payload) or ""), path,
                      require_design=large) or (not large and cursor_review_allows(payload, paths)):
        return ""
    if large:
        return ("[시안 승인 필요] 신규 화면·온보딩·이동 순서 변경은 사후 검토로 진행할 수 없습니다. "
                "PC·모바일 전체 화면과 변경 전후를 제시하고 대표에게 시안 승인을 요청하세요. "
                "승인 전에는 제품 화면 코드를 수정하지 않습니다. workflow/34 §2.1")
    if is_cursor(payload) and event_of(payload) == "pretooluse":
        return PREVIEW_DENY + CURSOR_REVIEW_GUIDANCE
    return PREVIEW_DENY


ANALYSIS_STAGES = {"분석/문제정의", "분석", "문제정의"}
PLANNING_STAGES = {"기획/설계", "기획", "설계", "재검토"}
OPEN_STAGES = {"구현", "재검증", "정리"}
STAGE_PREFIX_RE = re.compile(r"^\s*((?:\[[^\]\n]{1,30}\]\s*)+)")
USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL)
# 종료 훅 후속 지시는 사용자 요청이 아니라 판정에서 건너뛴다.
HOOK_FOLLOWUP_RE = re.compile(r"^\s*(?:방금 답변에 지금 처리할 수 있는 일을|\[gpt 훅)")
# 모든 제한 단계: 병합·되돌리기·게시·배포. 분석 단계만: 커밋·push·PR.
STAGE_GIT_ANY = {"rebase", "reset", "cherry-pick", "revert"}
STAGE_GIT_ANALYSIS = {"commit", "push"}
STAGE_GH_RELEASE = {"create", "upload", "edit", "delete"}
STAGE_DENY = (
    "[단계 상한] 최신 요청이 [{stage}] 단계라 {what}을(를) 막았습니다. 산출물은 채팅이나 planning/ 문서로 내고, "
    "구현은 사용자가 [구현]이나 접두사 없는 요청으로 넘긴 뒤 합니다. 정본: gpt workflow/20."
)


def request_text(text):
    if (text or "").lstrip().startswith("# Response annotations:"):
        raw, sep, tail = text.partition("<response-annotations>")[2].partition("</response-annotations>")
        if not sep:
            return ""
        try:
            comments = json.loads(raw)
        except ValueError:
            comments = []
        return "\n".join([tail.strip().removeprefix("## My request:").strip()] +
                         [item["annotation"] for item in (comments if isinstance(comments, list) else [])
                          if isinstance(item, dict) and isinstance(item.get("annotation"), str)])
    match = USER_QUERY_RE.search(text or "")
    return match.group(1) if match else (text or "")


def latest_stage(turns):
    """사용자 최신 요청의 첫 줄 접두사가 쓰기 제한 단계면 그 이름, 아니면 빈 글."""
    for role, text in reversed(turns):
        if role not in {"user", "human"}:
            continue
        body = request_text(text)
        if not body.strip() or HOOK_FOLLOWUP_RE.match(body):
            continue
        first = next((line for line in body.splitlines() if line.strip()), "")
        match = STAGE_PREFIX_RE.match(first)
        if not match:
            return ""
        tokens = [token.strip() for token in re.findall(r"\[([^\]\n]+)\]", match.group(1))]
        stages = [token for token in tokens if token in ANALYSIS_STAGES | PLANNING_STAGES | OPEN_STAGES]
        if stages and not any(stage in OPEN_STAGES for stage in stages):
            return stages[0]
        return ""
    return ""


def in_git_repo(path, cwd):
    path = native_path(path)
    if not os.path.isabs(path):
        path = os.path.join(native_path(cwd or "") or os.getcwd(), path)
    folder = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.exists(os.path.join(folder, ".git")):
            return True
        parent = os.path.dirname(folder)
        if parent == folder:
            return False
        folder = parent


def is_planning_path(path):
    norm_path = "/" + str(path or "").replace("\\", "/").lower()
    return "/planning/" in norm_path or "/.cursor/plans/" in norm_path


def shell_targets(command):
    """Known file-writing forms. A quoted example by itself is not an invocation."""
    for segment in split_chain(command):
        argv = head_argv(segment)
        if not argv:
            continue
        if argv[0] in {"set-content", "add-content", "out-file", "new-item", "remove-item",
                       "sc", "ac", "clear-content", "tee-object", "tee", "touch", "rm"}:
            args = argv[1:]
            for j, arg in enumerate(args):
                if arg.lower() in {"-path", "-literalpath", "-filepath"} and j + 1 < len(args):
                    yield args[j + 1]
                    break
            else:
                yield from (a for a in args if not a.startswith("-"))
        if ">" in HARMLESS_REDIRECT_RE.sub("", QUOTED_RE.sub("", segment)):
            for m in re.finditer(r""">+\s*(?:"([^"]+)"|'([^']+)'|([^\s;|]+))""", segment):
                yield next(x for x in m.groups() if x)


def stage_shell_level(command):
    """'any'(접두사 단계 전부 막음), 'analysis'(분석 단계만 막음), ''(제한 없음). 조각별 실행 명령만 본다."""
    level = ""
    for segment in split_chain(command):
        argv = head_argv(segment)
        head, args = (argv[0], argv[1:]) if argv else ("", [])
        if head == "git":
            args = git_subcommand_args(args)
            sub = args[0] if args else ""
            if sub in STAGE_GIT_ANY or (sub == "merge" and "--ff-only" not in args):
                return "any"
            if sub in STAGE_GIT_ANALYSIS:
                level = "analysis"
        elif head == "gh":
            if (args[:2] in (["pr", "merge"], ["workflow", "run"])
                    or (args[:1] == ["release"] and args[1:2] and args[1] in STAGE_GH_RELEASE)):
                return "any"
            if args[:1] == ["pr"] and args[1:2] and args[1] in {"create", "edit", "ready"}:
                level = "analysis"
        elif (head == "wrangler" and args[:1] in (["deploy"], ["publish"])) or (
                head == "vercel" and ("deploy" in args[:1] or "--prod" in args)):
            return "any"
    return level


def stage_block(payload):
    """단계 접두사 요청에서 상한을 넘는 쓰기면 거절 문구, 아니면 빈 글."""
    level = ""
    if is_shell_tool(payload):
        command = command_of(payload) or ""
        level = stage_shell_level(command)
        if not level and any(not is_planning_path(os.path.normpath(p)) and in_git_repo(p, cwd_of(payload))
                             for p in shell_targets(command)):
            level = "write"
        if not level:
            return ""
        what = "레포 파일 수정" if level == "write" else "병합·되돌리기·게시 명령"
    else:
        paths = [p for p in write_paths_of(payload) if not is_planning_path(p) and in_git_repo(p, cwd_of(payload))]
        if not paths:
            return ""
        what = "레포 파일 수정"
    path = transcript_path_of(payload)
    turns = transcript_turns(path) if path else None
    stage = latest_stage(turns or [])
    if not stage:
        return ""
    if level == "analysis" and stage in PLANNING_STAGES:
        return ""
    return STAGE_DENY.format(stage=stage, what=what)


def finish_unlocked(payload):
    """단계 상한·시안 잠금. 이 판정이 실패하면 막지 않는다."""
    try:
        reason = stage_block(payload) or visual_preview_block(payload)
    except Exception:
        reason = ""
    if reason:
        return "deny", reason
    return "allow", ""


def hooks_disabled():
    """공통 훅 비상 정지(AI_HOOKS_DISABLED=1 또는 ~/.ai-hooks/local.json의 "disabled": true)는 이 사본도 멈춘다."""
    if os.environ.get("AI_HOOKS_DISABLED") == "1":
        return True
    try:
        with open(os.path.join(os.path.expanduser("~"), ".ai-hooks", "local.json"), encoding="utf-8") as handle:
            return '"disabled":true' in "".join(handle.read().split())
    except OSError:
        return False


def emit(payload, decision, message):
    """Cursor는 JSON 판정, Claude와 Codex는 거절 시 종료 코드 2를 읽는다."""
    if decision == "allow":
        if is_cursor(payload):
            print(json.dumps({"permission": "allow"}))
        return 0
    if is_cursor(payload):
        print(json.dumps({"permission": "deny", "user_message": message, "agent_message": message}))
        print(message, file=sys.stderr)
        return 0
    body = {
        "permission": "deny",
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        },
    }
    print(json.dumps(body, ensure_ascii=False))
    print(message, file=sys.stderr)
    return 2


def evaluate(payload):
    """판정 결과: ('allow'|'deny', 메시지). 쓰기·셸 직전만 본다."""
    try:
        if not is_gated(payload):
            return "allow", ""
    except Exception:
        return "allow", ""
    try:
        record_cursor_review(payload)
    except (OSError, ValueError):
        # 등록에 실패해도 이후 편집의 시안 검사는 그대로 실행한다.
        pass
    return finish_unlocked(payload)


REPO_COPY = os.path.join(".cursor", "hooks", "boot-gate.py")
CANON_COPY = os.path.join("templates", "boot_gate", "boot_gate.py")  # gpt 자신은 사본 없이 정본을 직접 부른다
DELEGATED_ENV = "BOOT_GATE_DELEGATED"


def worktree_copy(payload):
    """작업 폴더(워크트리)에 이 파일과 다른 사본이 있으면 그 경로.

    Claude 레포 훅 명령 `$(git rev-parse --show-toplevel)`은 훅 프로세스 위치로 풀려 워크트리 세션에서도
    저장소 본 폴더(다른 세션 브랜치)의 옛 사본이 돌았다(2026-11-26 리드파인더: 「사후 검토:」 불인정).
    훅 입력의 작업 폴더에서 위로 올라가며 처음 만나는 사본이 그 작업의 코드다. 레포 사본만 넘긴다.
    """
    here = os.path.realpath(os.path.abspath(__file__))
    rel = next((r for r in (REPO_COPY, CANON_COPY) if os.path.normcase(here).endswith(os.path.normcase(os.sep + r))), "")
    if not rel:
        return ""  # PC 전역 실행 판은 넘기지 않는다.
    start = native_path(cwd_of(payload))
    if not start or not os.path.isabs(start):
        return ""
    folder = os.path.realpath(start)
    while True:
        candidate = os.path.join(folder, rel)
        if rel == CANON_COPY and not os.path.normcase(os.path.realpath(candidate)).startswith(
                os.path.normcase(here[: -len(rel)])):
            return ""  # 정본은 같은 gpt 폴더 안(워크트리)의 정본에만 넘긴다. 다른 저장소의 같은 이름 파일은 무시.
        if os.path.isfile(candidate):
            if os.path.normcase(os.path.realpath(candidate)) == os.path.normcase(here):
                return ""
            with open(candidate, "rb") as theirs, open(here, "rb") as mine:
                return "" if theirs.read() == mine.read() else candidate
        parent = os.path.dirname(folder)
        if parent == folder:
            return ""
        folder = parent


def delegate(copy, raw):
    """작업 폴더 사본에 같은 입력을 넘기고 그 판정을 그대로 낸다. 실패하면 None(여기서 판정)."""
    env = dict(os.environ, **{DELEGATED_ENV: "1", "PYTHONIOENCODING": "utf-8"})
    try:
        proc = subprocess.run([sys.executable, copy], input=raw, capture_output=True, env=env, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 2):
        return None
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    return proc.returncode


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    data = sys.stdin.buffer.read()
    raw = data.decode("utf-8", "replace")
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or hooks_disabled():
        return emit(payload if isinstance(payload, dict) else {}, "allow", "")
    if os.environ.get(DELEGATED_ENV) != "1":
        try:
            copy = worktree_copy(payload)
        except OSError:
            copy = ""
        if copy:
            code = delegate(copy, data)
            if code is not None:
                return code
    return emit(payload, *evaluate(payload))


if __name__ == "__main__":
    sys.exit(main())
