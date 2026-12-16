#!/usr/bin/env python3
"""Validate and update CrewFlow's local JSON state."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


VERSION = "2.2.0"
PROJECT_API = 1
TASK_FIELDS = ("project_root", "branch", "phase", "batch", "task", "baseline")
ROLE_NAMES = ("product", "developer", "tester")
RESERVED_STATUSES = {"unbound", "transferring"}
EDITABLE_FIELDS = {
    "project_root",
    "branch",
    "phase",
    "batch",
    "task",
    "baseline",
    "status",
    "allowed_paths",
    "review_snapshot",
    "documents",
}
MESSAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


class StateError(Exception):
    pass


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise StateError(f"缺少文件：{path}") from error
    except json.JSONDecodeError as error:
        raise StateError(f"JSON 格式错误：{path}:{error.lineno}:{error.colno}") from error


def state_digest(state):
    current = {key: value for key, value in state.items() if key != "history"}
    encoded = json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def project_root(argument):
    if argument:
        root = Path(argument).expanduser().resolve()
        if not (root / ".agents").is_dir():
            raise StateError(f"项目没有 .agents 目录：{root}")
        return root
    for candidate in (Path.cwd(), *Path.cwd().parents):
        if (candidate / ".agents" / "state.json").is_file():
            return candidate
    raise StateError("找不到 .agents/state.json；请用 --project-root 指定项目目录")


def bound_sessions(sessions):
    if not isinstance(sessions, dict) or sessions.get("schema") != 1:
        raise StateError("sessions.json 的 schema 必须为 1")
    roles = sessions.get("roles")
    requirements = sessions.get("requirements")
    if not isinstance(roles, dict) or not isinstance(requirements, dict):
        raise StateError("sessions.json 必须包含 roles 和 requirements 对象")
    for role in ROLE_NAMES:
        roles.setdefault(role, None)
    identifiers = []
    for role, session_id in roles.items():
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.strip():
                raise StateError(f"角色 {role} 的会话 ID 必须是非空字符串或 null")
            identifiers.append(session_id)
    for requirement_id, session_id in requirements.items():
        if not isinstance(session_id, str) or not session_id.strip():
            raise StateError(f"子需求 {requirement_id} 的会话 ID 必须是非空字符串")
        identifiers.append(session_id)
    if len(identifiers) != len(set(identifiers)):
        raise StateError("同一个会话 ID 绑定了多个角色或子需求")
    return roles, requirements, set(identifiers)


def validate_paths(paths, field_name, root=None):
    if not isinstance(paths, list) or any(not isinstance(item, str) for item in paths):
        raise StateError(f"{field_name} 必须是相对路径数组")
    for item in paths:
        path = Path(item)
        if path.is_absolute() or ".." in path.parts or not item or any(token in item for token in ("*", "?")):
            raise StateError(f"{field_name} 含有不允许的路径：{item}")
        if root is not None:
            try:
                (root / path).resolve().relative_to(root)
            except ValueError as error:
                raise StateError(f"{field_name} 通过符号链接指向项目外：{item}") from error


def recipient_is_bound(sessions, role, session_id):
    if not session_id:
        return False
    roles, requirements, _ = bound_sessions(sessions)
    if role in roles:
        return roles[role] == session_id
    if role.startswith("requirement:"):
        return requirements.get(role.split(":", 1)[1]) == session_id
    return False


def validate_route(sessions, handoff):
    product = sessions["roles"].get("product")
    sender = handoff["sender_session"]
    recipient = handoff["recipient_session"]
    if not product or sender == recipient or product not in (sender, recipient):
        raise StateError("其他角色只能与主业务交接，禁止自发自收或横向移交")


def validate_state(root, state=None, sessions=None):
    agents = root / ".agents"
    state = state if state is not None else read_json(agents / "state.json")
    sessions = sessions if sessions is not None else read_json(agents / "sessions.json")
    roles, _, identifiers = bound_sessions(sessions)
    if sessions.get("project_root") not in (None, str(root)):
        raise StateError("sessions.json project_root 与当前项目不一致")

    if not isinstance(state, dict) or state.get("schema") != 1:
        raise StateError("state.json 的 schema 必须为 1")
    if state.get("project_root") not in (None, str(root)):
        raise StateError("state.json project_root 与当前项目不一致")
    status = state.get("status")
    if not isinstance(status, str) or not status.strip():
        raise StateError("status 必须是非空字符串")
    revision = state.get("revision")
    if not isinstance(revision, int) or revision < 0:
        raise StateError("revision 必须是非负整数")
    owner = state.get("write_owner")
    if owner is not None and owner not in identifiers:
        raise StateError("write_owner 没有绑定到任何会话")
    validate_paths(state.get("allowed_paths"), "allowed_paths", root)

    history_start = state.get("history_start_revision", 0)
    history = state.get("history", [])
    if not isinstance(history_start, int) or history_start < 0 or not isinstance(history, list):
        raise StateError("历史起点或 history 格式错误")
    if revision == 0 and history_start == 0 and history == []:
        pass
    elif not history:
        raise StateError("缺少 revision 历史；旧状态请先运行 adopt")
    else:
        expected = history_start + 1
        for event in history:
            if not isinstance(event, dict) or event.get("revision") != expected:
                raise StateError(f"revision 历史不连续，预期 revision {expected}")
            if not isinstance(event.get("state_sha256"), str):
                raise StateError(f"revision {expected} 缺少状态指纹")
            expected += 1
        if revision != expected - 1:
            raise StateError("state.json revision 与 history 末尾不一致")
        if history[-1]["state_sha256"] != state_digest(state):
            raise StateError("state.json 内容与最后一次 revision 指纹不一致")

    pending = state.get("pending_transfer")
    if pending is None:
        if state.get("status") == "transferring":
            raise StateError("status 是 transferring，但 pending_transfer 为空")
        if owner is None and state.get("status") != "unbound":
            raise StateError("没有写入权时，状态必须是 unbound 或 transferring")
    else:
        required = {
            "message_id",
            "sender_session",
            "recipient_role",
            "recipient_session",
            "handoff_path",
            "allowed_paths",
            "target_status",
            "revision",
            "handoff_sha256",
        }
        if not isinstance(pending, dict) or not required.issubset(pending):
            raise StateError("pending_transfer 字段不完整")
        if state.get("status") != "transferring" or owner is not None:
            raise StateError("pending_transfer 要求状态为 transferring 且 write_owner 为空")
        if pending["revision"] != revision:
            raise StateError("pending_transfer revision 与 state.json 不一致")
        if pending["sender_session"] not in identifiers:
            raise StateError("pending_transfer 的发送会话未绑定")
        if not recipient_is_bound(sessions, pending["recipient_role"], pending["recipient_session"]):
            raise StateError("pending_transfer 的接收会话与绑定表不一致")
        validate_route(sessions, pending)
        validate_paths(pending["allowed_paths"], "pending_transfer.allowed_paths", root)
        handoff_relative = Path(pending["handoff_path"])
        if handoff_relative.is_absolute() or ".." in handoff_relative.parts:
            raise StateError("handoff_path 必须是项目内相对路径")
        handoff_path = root / handoff_relative
        try:
            handoff_path.resolve().relative_to(root)
        except ValueError as error:
            raise StateError("handoff_path 通过符号链接指向项目外") from error
        handoff = read_json(handoff_path)
        for field in ("message_id", "sender_session", "recipient_role", "recipient_session", "allowed_paths", "target_status", "revision"):
            if handoff.get(field) != pending.get(field):
                raise StateError(f"交接记录与 pending_transfer 的 {field} 不一致")
        handoff_digest = hashlib.sha256(handoff_path.read_bytes()).hexdigest()
        if handoff_digest != pending["handoff_sha256"]:
            raise StateError("交接内容与 pending_transfer 指纹不一致")
        if handoff.get("project_root") != str(root):
            raise StateError("交接记录 project_root 与当前项目不一致")

    if status == "unbound" and owner is not None:
        raise StateError("unbound 状态不能持有写入权")
    return state, sessions


@contextmanager
def state_write_lock(root):
    path = root / ".agents" / "state.lock"
    try:
        path.resolve().relative_to(root)
        stream = path.open("a+b")
    except (OSError, ValueError) as error:
        raise StateError(f"无法打开项目状态锁 {path}：{error}") from error
    with stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as error:
            raise StateError("项目状态锁被占用或访问受限；请等待当前操作结束，重新核对 revision 和写入权") from error
        except (ImportError, OSError) as error:
            raise StateError(f"无法取得项目状态锁，已停止写入：{error}") from error
        yield


def write_json_atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def append_event(state, operation, actor, message_id=None, reason=""):
    state["revision"] += 1
    state.setdefault("history_start_revision", 0)
    state.setdefault("history", [])
    event = {
        "revision": state["revision"],
        "operation": operation,
        "actor_session": actor,
        "message_id": message_id,
        "reason": reason,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    event["state_sha256"] = state_digest(state)
    state["history"].append(event)


def save_state(root, state, sessions):
    validate_state(root, state, sessions)
    write_json_atomic(root / ".agents" / "state.json", state)


def check_revision(state, expected):
    if state["revision"] != expected:
        raise StateError(f"revision 已变化：预期 {expected}，当前 {state['revision']}；请重新核对后再操作")


def check_entry(root):
    entry = root / "AGENTS.md"
    text = entry.read_text(encoding="utf-8") if entry.is_file() else ""
    start, end = "<!-- crewflow:start -->", "<!-- crewflow:end -->"
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
        raise StateError("项目 CrewFlow 入口缺失、重复或不完整，请主业务核对")
    block = text.split(start)[1].split(end)[0]
    versions = re.findall(r"^<!-- crewflow:api=(\d+) -->$", block, re.MULTILINE)
    if not versions:
        raise StateError("旧版项目入口，请由持权主业务先预览迁移；保留原状态与交接")
    if versions != [str(PROJECT_API)]:
        raise StateError(f"入口版本 {versions} 与全局接口 {PROJECT_API} 不兼容，请先确认迁移")


def rules_version():
    skill = Path(__file__).resolve().parents[1]
    files = [skill / "SKILL.md", Path(__file__).resolve(), skill / "assets/messages.md"]
    files.extend(sorted((skill / "references").rglob("*.md")))
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(skill)).encode())
        digest.update(path.read_bytes())
    return f"{VERSION}+{digest.hexdigest()[:12]}"


def command_validate(root):
    state, _ = validate_state(root)
    print(f"CrewFlow 状态有效：revision {state['revision']}，status={state['status']}")
    pending = state.get("pending_transfer")
    if pending:
        print(f"{pending['message_id']} 待 {pending['recipient_role']} 认领；状态文件不能证明已投递。先核对工具回执和接收记录，勿重复 transfer。")


def product_status(root, state, bindings):
    roles = {session: role for role, session in bindings.items() if session}
    event = next((e for e in reversed(state.get("history", []))
                  if e.get("operation") in ("claim", "recover", "transfer")), None)
    if event:
        print(f"最近交接操作 {event['operation']} | revision {event['revision']} | {event.get('at', '时间未知')}")
    pending = state.get("pending_transfer")
    if pending:
        print(f"已冻结，{roles[pending['sender_session']]} → {pending['recipient_role']}，无人持权。")
        return
    owner = state.get("write_owner")
    if not owner:
        print("尚未登记写入权，核对绑定和初始化进度。")
        return
    role = roles[owner]
    print(f"当前持权 {role} | {owner}")
    if event and event["operation"] == "recover":
        print("已恢复接手，先核对恢复原因、未完成工作和授权范围，不沿用旧认领。")
        return
    if event and event["operation"] == "claim":
        message = event.get("message_id")
        if not isinstance(message, str) or not MESSAGE_ID.fullmatch(message):
            raise StateError("认领历史缺少有效消息 ID")
        path = f".agents/handoffs/{message}.json"
        validate_paths([path], "交接记录", root)
        try:
            record = read_json(root / path)
        except (OSError, StateError) as error:
            print(f"无法读取最近认领 {message}，请核对原交接：{error}")
            return
        if (isinstance(record, dict) and record.get("message_id") == message and
                record.get("recipient_session") == owner and
                all(record.get(key) == state.get(key) for key in TASK_FIELDS)):
            source = roles.get(record.get("sender_session"), "原会话")
            print(f"已认领 {message} | {source} → {role}")
            if role == "product" and source == "tester":
                print("已收到测试回报，运行 delivery 核对证据。")
        else:
            print("最近认领与当前任务或绑定不匹配，单独核对当前任务。")
    if role != "product":
        print("尚未交还，先核对执行进度、阻塞和回传记录。会话活动需另查。")
        if role == "developer" and not state.get("review_snapshot"):
            print("尚未登记 Review 快照，核对本次交付是否需要。")


def checkpoint(root, args):
    state, sessions = validate_state(root)
    roles, requirements, _ = bound_sessions(sessions)
    bindings = {**roles, **{f"requirement:{key}": value for key, value in requirements.items()}}
    role = next((key for key, value in bindings.items() if value and value == args.session), None)
    if not role:
        raise StateError("当前会话未绑定，停止执行")
    version = rules_version()
    print(f"CrewFlow {version} | API {PROJECT_API} | {role} | revision {state['revision']} | 任务 {state.get('task')}")
    if args.loaded_version != version:
        print("首次加载或规则已更新：重新读取全局入口、角色和相关流程后再继续。")
        if args.loaded_version or args.finish:
            return 3
    if role == "product":
        product_status(root, state, bindings)
    pending = state.get("pending_transfer")
    if pending:
        print(f"{pending['message_id']} → {pending['recipient_role']} 待认领。仅凭状态无法确认投递，核对工具回执，不重复移交。")
        return 3 if args.finish and args.session in (pending['sender_session'], pending['recipient_session']) else 0
    if role == "product":
        if state.get("write_owner") == args.session:
            print("主业务持权：核对回传、待决事项和下一步人工审批。")
        return 0
    if state.get("write_owner") != args.session:
        print("本会话不持权；核对交接历史与原任务，不重复发送。")
        return 0
    print(f"仍持有写入权，原消息 {state.get('last_message')}。核对原任务及追加工作；达标则正式回传，未达标说明阻塞和下一步。")
    if role == "developer":
        print("核对自检、报告与当前差异的 Review 快照。" if state.get("review_snapshot") else "尚未登记 Review 快照，核对本任务是否需要。")
    return 3 if args.finish else 0


def command_adopt(root, args):
    state = read_json(root / ".agents" / "state.json")
    sessions = read_json(root / ".agents" / "sessions.json")
    _, _, identifiers = bound_sessions(sessions)
    revision = state.get("revision")
    if not isinstance(revision, int) or revision < 0:
        raise StateError("旧状态 revision 无效")
    check_revision(state, args.expected_revision)
    if state.get("pending_transfer") is not None:
        raise StateError("存在未决交接，完成或恢复后再迁移状态历史")
    if state.get("write_owner") is not None and state["write_owner"] != args.actor_session:
        raise StateError("只有当前持权会话可以建立历史起点")
    if args.actor_session is not None and args.actor_session not in identifiers:
        raise StateError("actor_session 尚未绑定")
    if state.get("history"):
        raise StateError("已有状态历史，无需 adopt")
    if state.get("project_root") not in (None, str(root)):
        raise StateError("state.json project_root 与当前项目不一致")
    state["project_root"] = str(root)
    state["history_start_revision"] = revision
    state["history"] = []
    append_event(state, "adopt", args.actor_session, reason=args.reason)
    save_state(root, state, sessions)
    print(f"已建立 revision 历史起点：{state['revision']}")


def command_update(root, args):
    state, sessions = validate_state(root)
    check_revision(state, args.expected_revision)
    if state.get("write_owner") != args.actor_session or state.get("pending_transfer") is not None:
        raise StateError("当前会话没有可用的写入权")
    if not args.reason.strip():
        raise StateError("更新状态必须填写 reason")
    previous_scope = [state.get(key) for key in TASK_FIELDS]
    for assignment in args.set_values:
        if "=" not in assignment:
            raise StateError(f"状态字段须写为 field=JSON：{assignment}")
        field, raw_value = assignment.split("=", 1)
        if field not in EDITABLE_FIELDS:
            raise StateError(f"不能通过 update 修改字段：{field}")
        if field == "allowed_paths" and sessions.get("roles", {}).get("product") != args.actor_session:
            raise StateError("只有当前绑定的主业务会话可以登记初始管理文档写入范围")
        try:
            state[field] = json.loads(raw_value)
        except json.JSONDecodeError as error:
            raise StateError(f"{field} 的值须为合法 JSON：{error.msg}") from error
    if state.get("status") in ("unbound", "transferring"):
        raise StateError("update 不能设置 unbound 或 transferring 状态")
    validate_paths(state.get("allowed_paths"), "allowed_paths", root)
    if previous_scope != [state.get(key) for key in TASK_FIELDS]:
        state.pop("test_checks", None)
    append_event(state, "update", args.actor_session, reason=args.reason.strip())
    save_state(root, state, sessions)
    print(f"状态已更新：revision {state['revision']}")


def file_digest(root, name):
    validate_paths([name], "验收文件", root)
    path = root / name
    if not path.is_file():
        raise StateError(f"缺少验收文件：{name}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def changed_files(root, versions):
    changed = []
    for name, expected in versions.items():
        try:
            if file_digest(root, name) == expected:
                continue
        except (OSError, StateError):
            pass
        changed.append(name)
    return changed


def prepare_checks(root, state, sessions, draft):
    """Freeze only this round's checks. They become current on claim."""
    dispatch = draft["recipient_role"] == "tester"
    returning = draft["sender_session"] == sessions["roles"].get("tester")
    if "test_scope" in draft and not dispatch:
        raise StateError("只有主业务派测可指定 test_scope")
    if "test_results" in draft and not returning:
        raise StateError("只有测试回传可填写 test_results")
    if dispatch:
        if "test_scope" not in draft:
            return {}  # A legacy test round has unknown coverage.
        scope = draft["test_scope"]
        if not state.get("task") or not state.get("baseline") or not isinstance(scope, dict) or not scope:
            raise StateError("结构化派测需要任务、基线和非空 test_scope")
        checks = {}
        for key, paths in scope.items():
            validate_paths(paths, "test_scope", root)
            if not key.strip() or not paths:
                raise StateError("每项须有验收编号和被测文件")
            checks[key] = {"request": draft["message_id"], "files": {p: file_digest(root, p) for p in paths}}
        return checks
    if not returning:
        return None

    request = state.get("last_message")
    current = {k: v for k, v in state.get("test_checks", {}).items() if v["request"] == request}
    results = draft.get("test_results", {})
    if "test_results" in draft and (not current or draft.get("test_request") != request):
        raise StateError("test_request 必须匹配本轮已认领的派测消息")
    if not isinstance(results, dict) or not results.keys() <= current.keys():
        raise StateError("test_results 只能包含本轮派测的验收编号")
    checks = {}
    for key, result in results.items():
        if not isinstance(result, dict) or result.get("status") not in ("passed", "failed", "blocked"):
            raise StateError(f"{key} 缺少有效的测试结果")
        if not isinstance(result.get("observation"), str) or not result["observation"].strip():
            raise StateError(f"{key} 必须说明实测现象或阻塞原因")
        item = dict(current[key], status=result["status"], report=draft["message_id"])
        item["drift"] = changed_files(root, item["files"])
        if "artifact" in result:
            name = result["artifact"]
            item["artifact"] = {name: file_digest(root, name)}
        checks[key] = item
    return checks or None


def command_delivery(root, args):
    state, sessions = validate_state(root)
    if args.session != sessions["roles"].get("product"):
        raise StateError("请由已绑定的主业务核对交付")
    print(f"任务 {state.get('task')} | 基线 {state.get('baseline')} | revision {state['revision']}")
    if state.get("pending_transfer") or state.get("write_owner") != args.session:
        print("交接未完成或执行角色仍持权，先核对当前交接。")
        return 3
    checks = state.get("test_checks")
    if not checks:
        print("当前任务没有可自动核对的派测记录，按冻结验收项人工核对。")
        return 3
    ready = True
    for key, item in checks.items():
        status = item.get("status", "缺少结果")
        changed = changed_files(root, item["files"]) + changed_files(root, item.get("artifact", {}))
        for ref in ("request", "report"):
            if ref in item:
                changed += changed_files(root, {f".agents/handoffs/{item[ref]}.json": item[f"{ref}_sha256"]})
        problems = list(dict.fromkeys(item.get("drift", []) + changed))
        detail = f"，需复核，文件变化或不可读：{', '.join(problems)}" if problems else ""
        print(f"{key} | {item['request']} → {item.get('report', '无回报')} | {status}{detail}")
        if status != "passed" or problems:
            ready = False
    latest, bindings = validate_state(root)
    if latest["revision"] != state["revision"] or sessions != bindings:
        raise StateError("核对期间状态或绑定有变化，本轮结果作废")
    print("已登记项证据一致，请人工核对覆盖范围和业务结论。" if ready else "存在验收缺口，请核对上述项目。")
    return 0 if ready else 3


def command_transfer(root, args):
    state, sessions = validate_state(root)
    check_revision(state, args.expected_revision)
    if state.get("write_owner") != args.actor_session or state.get("pending_transfer") is not None:
        raise StateError("只有当前持权会话可以发起移交")
    draft_path = (root / args.draft).resolve()
    draft_dir = (root / ".agents" / "handoffs" / ".drafts").resolve()
    try:
        draft_dir.relative_to(root)
        draft_path.relative_to(draft_dir)
    except ValueError as error:
        raise StateError("交接草稿必须位于 .agents/handoffs/.drafts/") from error
    draft = read_json(draft_path)
    message_id = draft.get("message_id")
    if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
        raise StateError("message_id 只能包含字母、数字、点、下划线和连字符")
    if (root / ".agents" / "handoffs" / f"{message_id}.json").exists():
        raise StateError("该消息 ID 已存在，禁止重复创建交接")
    required = ("type", "recipient_role", "recipient_session", "phase", "batch", "task", "baseline", "allowed_paths", "target_status", "logic_summary", "instructions")
    if any(field not in draft for field in required):
        raise StateError("交接草稿缺少必需字段")
    if draft.get("sender_session") != args.actor_session:
        raise StateError("交接草稿发送方与当前会话不一致")
    if not recipient_is_bound(sessions, draft["recipient_role"], draft["recipient_session"]):
        raise StateError("接收会话与 sessions.json 绑定不一致")
    validate_route(sessions, draft)
    if args.actor_session == sessions["roles"]["product"] and not args.user_approved:
        raise StateError("主业务外发须逐条获得用户确认后使用 --user-approved")
    for field in TASK_FIELDS:
        expected = str(root) if field == "project_root" else state.get(field)
        if draft.get(field) != expected:
            raise StateError(f"交接草稿 {field} 与当前项目状态不一致")
    if not isinstance(draft["logic_summary"], str) or not draft["logic_summary"].strip():
        raise StateError("交接草稿须包含逻辑概要")
    if not isinstance(draft["instructions"], str) or not draft["instructions"].strip():
        raise StateError("交接草稿须包含执行说明")
    validate_paths(draft["allowed_paths"], "allowed_paths", root)
    if not isinstance(draft["target_status"], str) or not draft["target_status"].strip():
        raise StateError("target_status 必须是非空字符串")
    if draft["target_status"] in RESERVED_STATUSES:
        raise StateError("target_status 不能使用 unbound 或 transferring")

    checks = prepare_checks(root, state, sessions, draft)
    new_revision = state["revision"] + 1
    handoff_relative = f".agents/handoffs/{message_id}.json"
    handoff = dict(draft)
    handoff.update({"schema": 1, "handoff_path": handoff_relative, "revision": new_revision})
    handoff_path = root / handoff_relative
    write_json_atomic(handoff_path, handoff)
    handoff_digest = hashlib.sha256(handoff_path.read_bytes()).hexdigest()
    pending = {
        "message_id": message_id,
        "sender_session": args.actor_session,
        "recipient_role": draft["recipient_role"],
        "recipient_session": draft["recipient_session"],
        "handoff_path": handoff_relative,
        "allowed_paths": draft["allowed_paths"],
        "target_status": draft["target_status"],
        "revision": new_revision,
        "handoff_sha256": handoff_digest,
    }
    if checks is not None:
        pending["test_checks"] = checks
    state["status"] = "transferring"
    state["write_owner"] = None
    state["allowed_paths"] = []
    state["pending_transfer"] = pending
    append_event(state, "transfer", args.actor_session, message_id, f"移交给 {draft['recipient_role']}")
    try:
        save_state(root, state, sessions)
    except Exception:
        handoff_path.unlink(missing_ok=True)
        raise
    print("写入权已冻结，尚未投递。下一步调用 send_message_to_thread，核对工具回执；本会话回复不能唤醒接收方。")
    prompt = (
        f"$crewflow 接收交接 {message_id}，revision {new_revision}，"
        f"{args.actor_session} → {draft['recipient_role']} ({draft['recipient_session']})。"
        f"项目 {root}，分支 {state.get('branch')}。完整口令见 {handoff_relative}，SHA256 {handoff_digest}。"
        "先 validate 并核对身份、交接原文和待认领状态，一致才 claim；重复或不符则停止。"
    )
    print(json.dumps({"threadId": draft["recipient_session"], "prompt": prompt}, ensure_ascii=False))


def command_claim(root, args):
    state, sessions = validate_state(root)
    check_revision(state, args.expected_revision)
    pending = state.get("pending_transfer")
    if not pending or state.get("status") != "transferring":
        raise StateError("当前没有待认领交接")
    if pending["message_id"] != args.message_id or pending["recipient_session"] != args.session:
        raise StateError("消息 ID 或接收会话与待认领交接不符")
    if state["revision"] != pending["revision"]:
        raise StateError("交接 revision 已过期")
    if not recipient_is_bound(sessions, pending["recipient_role"], args.session):
        raise StateError("当前会话不再绑定到目标角色")
    if "test_checks" in pending:
        if not pending["test_checks"]:
            state.pop("test_checks", None)
        for key, item in pending["test_checks"].items():
            ref = "report" if "report" in item else "request"
            item[f"{ref}_sha256"] = pending["handoff_sha256"]
            state.setdefault("test_checks", {})[key] = item
    state["write_owner"] = args.session
    state["allowed_paths"] = pending["allowed_paths"]
    state["status"] = pending["target_status"]
    state["last_message"] = args.message_id
    state["pending_transfer"] = None
    append_event(state, "claim", args.session, args.message_id, "接收会话认领交接")
    save_state(root, state, sessions)
    print(f"交接已认领：revision {state['revision']}，写入权属于 {args.session}")


def command_recover(root, args):
    state, sessions = validate_state(root)
    check_revision(state, args.expected_revision)
    if not args.user_approved:
        raise StateError("恢复写入权前必须在当前会话取得用户明确确认")
    _, _, identifiers = bound_sessions(sessions)
    if args.new_owner_session not in identifiers:
        raise StateError("接手会话尚未绑定")
    known_old = {state.get("write_owner")}
    pending = state.get("pending_transfer")
    if pending:
        known_old.update((pending["sender_session"], pending["recipient_session"]))
    if args.expected_old_session not in known_old:
        raise StateError("expected_old_session 与当前状态不符")
    if not args.reason.strip():
        raise StateError("恢复时必须记录原因")
    if not args.status.strip() or args.status in RESERVED_STATUSES:
        raise StateError("恢复状态必须是非空的一般工作状态")
    validate_paths(args.allowed_path, "allowed_paths", root)
    message_id = pending["message_id"] if pending else None
    state["pending_transfer"] = None
    state.pop("test_checks", None)
    state["write_owner"] = args.new_owner_session
    state["allowed_paths"] = args.allowed_path
    state["status"] = args.status
    append_event(state, "recover", args.new_owner_session, message_id, args.reason.strip())
    save_state(root, state, sessions)
    print(f"写入权已恢复给 {args.new_owner_session}；revision {state['revision']}")


def build_parser():
    parser = argparse.ArgumentParser(description="检查并安全更新 CrewFlow 项目状态")
    parser.add_argument("--project-root", help="项目根目录；默认从当前目录向上查找")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="校验角色绑定、写入权、交接和 revision 历史")
    delivery = commands.add_parser("delivery", help="只读核对当前任务已认领的测试证据")
    delivery.add_argument("--session", required=True)
    check = commands.add_parser("check", help="只读检查规则版本与会话任务责任")
    check.add_argument("--session", required=True)
    check.add_argument("--loaded-version", help="本会话实际加载的完整版本标识")
    check.add_argument("--finish", action="store_true", help="检查结束前仍需处理的交接")

    adopt = commands.add_parser("adopt", help="为已确认的初始或旧版 JSON 状态建立审计起点")
    adopt.add_argument("--expected-revision", required=True, type=int)
    adopt.add_argument("--actor-session")
    adopt.add_argument("--reason", required=True)

    update = commands.add_parser("update", help="更新非权限类任务元数据并递增 revision")
    update.add_argument("--actor-session", required=True)
    update.add_argument("--expected-revision", required=True, type=int)
    update.add_argument("--reason", required=True)
    update.add_argument("--set", dest="set_values", action="append", default=[], metavar="FIELD=JSON")

    transfer = commands.add_parser("transfer", help="登记交接并冻结写入权，不发送会话消息")
    transfer.add_argument("--user-approved", action="store_true", help="仅主业务外发时必须提供，表示本条已获用户批准")
    transfer.add_argument("--actor-session", required=True)
    transfer.add_argument("--expected-revision", required=True, type=int)
    transfer.add_argument("--draft", required=True, help=".agents/handoffs/.drafts/ 下的 JSON 草稿")

    claim = commands.add_parser("claim", help="由目标会话认领唯一匹配的待处理交接")
    claim.add_argument("--session", required=True)
    claim.add_argument("--message-id", required=True)
    claim.add_argument("--expected-revision", required=True, type=int)

    recover = commands.add_parser("recover", help="经用户批准后恢复失联或中断的唯一写入权")
    recover.add_argument("--expected-revision", required=True, type=int)
    recover.add_argument("--expected-old-session", required=True)
    recover.add_argument("--new-owner-session", required=True)
    recover.add_argument("--reason", required=True)
    recover.add_argument("--status", default="active")
    recover.add_argument("--allowed-path", action="append", default=[])
    recover.add_argument("--user-approved", action="store_true")
    return parser


def main():
    args = build_parser().parse_args()
    writers = {
        "adopt": command_adopt,
        "update": command_update,
        "transfer": command_transfer,
        "claim": command_claim,
        "recover": command_recover,
    }
    try:
        root = project_root(args.project_root)
        check_entry(root)
        if args.command == "validate":
            command_validate(root)
        elif args.command == "check":
            return checkpoint(root, args)
        elif args.command == "delivery":
            return command_delivery(root, args)
        else:
            with state_write_lock(root):
                check_entry(root)
                writers[args.command](root, args)
    except (StateError, OSError) as error:
        print(f"CrewFlow 状态错误：{error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
