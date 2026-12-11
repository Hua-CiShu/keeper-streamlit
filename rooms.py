# rooms.py —— 房间状态：所有玩家共享，存一份 sqlite（一个部署一份）
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉了容易看混的 I O 0 1
ROOM_LIFETIME_MS = 12 * 60 * 60 * 1000  # 房间留 12 小时


class RoomError(ValueError):
    # 玩家能自己纠正/重试的错误，zh 是给界面显示的中文版本
    def __init__(self, english, chinese):
        super().__init__(english)
        self.zh = chinese


def _now_ms():
    return time.time_ns() // 1_000_000


def _db_path():
    custom = os.environ.get("KEEPER_ROOMS_DB")
    if custom:
        return Path(custom).expanduser()
    return Path(tempfile.gettempdir()) / "keeper-streamlit" / "rooms.sqlite3"


@contextmanager
def _db(*, write=False):
    path = _db_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                code TEXT PRIMARY KEY,
                case_json TEXT NOT NULL,
                state_json TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        if write:
            # 写操作抢写锁，避免两个玩家同时改状态
            connection.execute("BEGIN IMMEDIATE")
        with connection:
            yield connection
    finally:
        connection.close()


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def reserve_model_call(kind):
    # 每天限制模型调用次数，防止 API 额度被刷爆
    limit = {"compile": 48, "guide": 220}[kind]
    day = int(time.time()) // 86_400
    with _db(write=True) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS model_calls (
                day INTEGER, kind TEXT, calls INTEGER, PRIMARY KEY (day, kind)
            )
        """)
        slot = connection.execute("""
            INSERT INTO model_calls VALUES (?, ?, 1)
            ON CONFLICT(day, kind) DO UPDATE SET calls = calls + 1
            WHERE calls < ?
        """, (day, kind, limit))
        return slot.rowcount == 1


def _load(connection, code):
    row = connection.execute(
        "SELECT case_json, state_json FROM rooms WHERE code = ? AND expires_at > ?",
        (code, _now_ms()),
    ).fetchone()
    if row is None:
        raise RoomError("The room could not be found or has expired.", "房间不存在或已经过期。")
    case_json, state_json = row
    return json.loads(case_json), json.loads(state_json)


def _save(connection, code, state):
    connection.execute("UPDATE rooms SET state_json = ? WHERE code = ?", (_json(state), code))


def _code(value):
    value = value.strip().upper() if isinstance(value, str) else ""
    if len(value) != 6 or any(letter not in ALPHABET for letter in value):
        raise RoomError("Enter a valid six-character room code.", "请输入有效的六位房间码。")
    return value


def _field(value, limit, english, chinese):
    value = value.strip() if isinstance(value, str) else ""
    if not value or len(value) > limit or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise RoomError(english, chinese)
    return value


def _token_hash(token):
    # 数据库里只存 hash，泄库也不泄露席位 token
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{48}", token):
        raise RoomError("Join the room first.", "请先加入房间。")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _new_seat(name, role_id):
    token = secrets.token_hex(24)
    return token, {
        "hash": _token_hash(token),
        "name": name,
        "roleId": role_id,
        "ballot": None,
        "readyPhase": None,
        "privateThreads": {},
    }


def _seat(state, credential):
    for seat in state["seats"]:
        if secrets.compare_digest(seat["hash"], credential):
            return seat
    raise RoomError(
        "Open the game in the browser you used to join this seat.",
        "请在加入这个席位时使用的浏览器页面打开游戏。",
    )


def _validate_case(case):
    try:
        roles = case["roles"]
        phases = case["phases"]
        options = case["vote"]["options"]
        role_ids = {role["id"] for role in roles}
        option_ids = {option["id"] for option in options}
        valid = (
            isinstance(roles, list) and 2 <= len(roles) <= 6 and len(role_ids) == len(roles)
            and all(isinstance(role_id, str) and role_id for role_id in role_ids)
            and isinstance(phases, list) and 1 <= len(phases) <= 5
            and isinstance(options, list) and 2 <= len(options) <= 6
            and len(option_ids) == len(options) and case["vote"]["answerId"] in option_ids
        )
        if valid:
            return _json(case)
    except (KeyError, TypeError, ValueError):
        pass
    raise RoomError("Prepare a valid game case before creating a room.", "请先准备有效的案件。")


def create_room(case, name, minutes, solo=False):
    # 返回 (房间码, 房主自己的席位 token)
    name = _field(name, 28, "Enter a nickname of 1 to 28 characters.", "请输入 1 到 28 个字的昵称。")
    case_json = _validate_case(case)
    if type(minutes) is not int or not 3 <= minutes <= 120:
        raise RoomError(
            "Game duration must be a whole number from 3 to 120 minutes.",
            "游戏总时长须为 3 至 120 分钟的整数。",
        )

    token, host = _new_seat(name, case["roles"][0]["id"])
    # 投票占 1/5 的时间，剩下的平摊到各幕，零头分给前几幕
    voting_seconds = minutes * 12
    per_act, extra = divmod(minutes * 60 - voting_seconds, len(case["phases"]))
    state = {
        "stage": "lobby",
        "phaseIndex": -1,
        "solo": solo is True,
        "seats": [host],
        "history": [],
        "asks": 0,
        "timer": {
            "durationMinutes": minutes,
            "actSeconds": [per_act + (index < extra) for index in range(len(case["phases"]))],
            "votingSeconds": voting_seconds,
            "startedAt": None,
        },
    }
    body = _json(state)
    expires = _now_ms() + ROOM_LIFETIME_MS
    with _db(write=True) as connection:
        # 随机码撞了就再试几次，撞 8 次还没中基本可以放弃了
        for _ in range(8):
            code = "".join(secrets.choice(ALPHABET) for _ in range(6))
            result = connection.execute(
                "INSERT OR IGNORE INTO rooms (code, case_json, state_json, expires_at) VALUES (?, ?, ?, ?)",
                (code, case_json, body, expires),
            )
            if result.rowcount == 1:
                return code, token
    raise RoomError("A room code could not be assigned. Try again.", "暂时无法分配房间码，请重试。")


def join_room(code, name):
    # 给新玩家排上第一个没人占的角色，返回他的席位 token
    code, name = _code(code), _field(name, 28, "Enter a nickname of 1 to 28 characters.", "请输入 1 到 28 个字的昵称。")
    with _db(write=True) as connection:
        case, state = _load(connection, code)
        if state["solo"]:
            raise RoomError("This room is for solo rehearsal.", "这是单人彩排房间。")
        if state["stage"] != "lobby":
            raise RoomError("The game in this room has already started.", "这个房间已经开始游戏。")
        seats = state["seats"]
        if len(seats) == len(case["roles"]):
            raise RoomError("The room is full.", "房间已满。")
        if any(seat["name"].casefold() == name.casefold() for seat in seats):
            raise RoomError("Another player is using that nickname.", "房间里已有同名玩家。")
        taken = {seat["roleId"] for seat in seats}
        role_id = next(role["id"] for role in case["roles"] if role["id"] not in taken)
        token, seat = _new_seat(name, role_id)
        seats.append(seat)
        _save(connection, code, state)
        return token


def _record(history, *, limit=64, **entry):
    message_id = uuid4().hex
    history.append({"id": message_id, **entry})
    del history[:-limit]
    return message_id


def _deadline(state):
    timer = state["timer"]
    started = timer["startedAt"]
    if started is None:
        return None
    if state["stage"] == "investigation":
        elapsed = sum(timer["actSeconds"][:state["phaseIndex"] + 1])
        return started + elapsed * 1000
    if state["stage"] == "voting":
        return started + timer["durationMinutes"] * 60_000
    return None


def _due(state, now):
    deadline = _deadline(state)
    return deadline is not None and now >= deadline


def _announce_act(case, state):
    phase = case["phases"][state["phaseIndex"]]
    _record(state["history"], speaker=case["hostName"], kind="dm", text=phase["goal"], refs=[])


def _advance(case, state):
    for seat in state["seats"]:
        seat["readyPhase"] = None
    if state["phaseIndex"] + 1 == len(case["phases"]):
        state["stage"] = "voting"
    else:
        state["phaseIndex"] += 1
        _announce_act(case, state)


def _tick(case, state, now):
    # 到点自动推进，可能一次跳好几幕（玩家长时间没刷新页面时）
    changed = False
    while _due(state, now):
        changed = True
        if state["stage"] == "voting":
            state["stage"] = "reveal"
        else:
            _advance(case, state)
    return changed


def _clues(case, phase):
    return [
        {"id": f"E{phase_index + 1:02d}-{clue_index + 1:02d}", "text": clue}
        for phase_index, act in enumerate(case["phases"][:phase + 1])
        for clue_index, clue in enumerate(act["clues"])
    ]


def _visible_index(case, phase, role_id=None):
    return [
        chunk for chunk in case.get("index", [])
        if type(chunk.get("phase")) is int and chunk["phase"] <= phase
        and (
            chunk.get("audience") == "public"
            or (role_id is not None and chunk.get("audience") == "role" and chunk.get("roleId") == role_id)
        )
    ]


def _topic_view(index, pattern):
    return [
        {"id": chunk["id"], "text": chunk["text"]}
        for chunk in index if re.match(pattern, chunk["id"])
    ]


def _role_view(role):
    return {key: role[key] for key in ("id", "name", "description")}


def _card(case, phase, role):
    index = _visible_index(case, phase, role["id"])
    own = [chunk for chunk in index if chunk["audience"] == "role"]
    return {
        "name": role["name"],
        "description": role["description"],
        "opening": role["opening"],
        "secret": role["secret"],
        "background": role.get("background", ""),
        "objective": role.get("objective", ""),
        "actions": role.get("actions", []),
        "relations": _topic_view(index, r"^L\d+(?:-|$)"),
        "timeline": _topic_view(own, r"^T\d+-"),
        "facts": _topic_view(own, rf"^R-{re.escape(role['id'])}-"),
    }


def _history_view(history, seat):
    return [
        {
            **{key: value for key, value in entry.items() if key != "sender"},
            "isMe": entry.get("sender") == seat["hash"],
        }
        for entry in history
    ]


def _result(case, state, clues):
    ballot = case["vote"]
    seats = state["seats"]
    debrief = case.get("debrief") or {}
    return {
        "answerLabel": next(option["label"] for option in ballot["options"] if option["id"] == ballot["answerId"]),
        "explanation": case["reveal"],
        "counts": {
            option["id"]: sum(seat["ballot"] == option["id"] for seat in seats)
            for option in ballot["options"]
        },
        "abstentions": sum(seat["ballot"] is None for seat in seats),
        "recap": {
            "corroboration": debrief.get("corroboration", []),
            "earliestClue": next((clue for clue in clues if clue["id"] == debrief.get("earliestClueId")), None),
        },
    }


def _view(code, case, state, seat):
    stage, phase = state["stage"], state["phaseIndex"]
    role = next(role for role in case["roles"] if role["id"] == seat["roleId"])
    card = None if stage == "lobby" else _card(case, phase, role)
    thread = seat["privateThreads"].get(role["id"], {}) if card else {}
    act = case["phases"][phase] if phase >= 0 else {}
    clues = _clues(case, phase)
    public_index = _visible_index(case, phase)
    seats = state["seats"]
    started = state["timer"]["startedAt"]
    duration = state["timer"]["durationMinutes"]
    return {
        "code": code,
        "title": case["title"],
        "premise": case["premise"],
        "hostName": case["hostName"],
        "language": case.get("language", "zh"),
        "stage": stage,
        "phaseIndex": phase,
        "phaseTitle": act.get("title", ""),
        "phaseGoal": act.get("goal", ""),
        "phases": [{"id": entry["id"], "title": entry["title"]} for entry in case["phases"]],
        "roles": [_role_view(entry) for entry in case["roles"]],
        "you": {"roleId": role["id"], "name": seat["name"]},
        "isHost": seats[0] is seat,
        "solo": state["solo"],
        "roster": [
            {"name": player["name"], "roleId": player["roleId"], "hasVoted": player["ballot"] is not None}
            for player in seats
        ],
        "clues": clues,
        "publicRelations": _topic_view(public_index, r"^L\d+$"),
        "publicTimeline": _topic_view(public_index, r"^T\d+$"),
        "privateCard": card,
        "history": _history_view(state["history"], seat),
        "privateHistory": _history_view(thread.get("history", []), seat),
        "advanceReady": {
            "count": sum(player["readyPhase"] == phase for player in seats),
            "required": len(seats),
            "youReady": seat["readyPhase"] == phase,
        } if stage == "investigation" else None,
        "timer": {
            "durationMinutes": duration,
            "stageEndsAt": _deadline(state),
            "endsAt": None if started is None else started + duration * 60_000,
            "serverNow": _now_ms(),
            "actSeconds": state["timer"]["actSeconds"],
            "votingSeconds": state["timer"]["votingSeconds"],
        },
        "vote": {
            "question": case["vote"]["question"],
            "options": [
                {"id": option["id"], "label": option["label"]}
                for option in case["vote"]["options"]
            ] if stage in ("voting", "reveal") else [],
            "voted": seat["ballot"] is not None,
            "count": sum(player["ballot"] is not None for player in seats),
        },
        "result": _result(case, state, clues) if stage == "reveal" else None,
    }


def room_view(code, token):
    # 拉当前房间状态 + 这个 token 自己能看到的内容
    code, credential = _code(code), _token_hash(token)
    with _db() as connection:
        case, state = _load(connection, code)
        seat = _seat(state, credential)
    if _due(state, _now_ms()):
        with _db(write=True) as connection:
            case, state = _load(connection, code)
            seat = _seat(state, credential)
            if _tick(case, state, _now_ms()):
                _save(connection, code, state)
    return _view(code, case, state, seat)


def _speaker(case, state, seat):
    if state["solo"]:
        return next(role["name"] for role in case["roles"] if role["id"] == seat["roleId"])
    return seat["name"]


def _add_question(case, state, seat, action, inputs):
    scope = inputs.get("scope", "public") if action == "hint" else (
        "private" if action == "private-ask" else "public"
    )
    if scope not in ("public", "private"):
        raise RoomError("Choose a shared or private hint.", "请选择公开或私聊提示。")
    language = case.get("language", "zh")
    if scope == "private" and inputs.get("language") in ("en", "zh"):
        language = inputs["language"]

    if action == "hint":
        text = "Could we have a hint?" if language == "en" else "可以给一点提示吗？"
    else:
        text = _field(inputs.get("text"), 500, "Enter a message of 1 to 500 characters.", "请输入 1 到 500 个字。")

    role_id = seat["roleId"] if scope == "private" else None
    if role_id:
        thread = seat["privateThreads"].setdefault(role_id, {"history": [], "asks": 0})
        if thread["asks"] >= 8:
            raise RoomError("This role has used all its private questions.", "这个角色的私聊次数已用完。")
        thread["asks"] += 1
        history, limit = thread["history"], 24
    else:
        if state["asks"] >= 10:
            raise RoomError("The room has used all its shared questions.", "本局的公开提问次数已用完。")
        state["asks"] += 1
        history, limit = state["history"], 64
    message_id = _record(
        history, limit=limit, speaker=_speaker(case, state, seat),
        kind="question", text=text, sender=seat["hash"], roleId=seat["roleId"],
    )
    return {
        "message_id": message_id,
        "role_id": role_id,
        "phase": state["phaseIndex"],
        "text": text,
        "language": language,
        "purpose": "hint" if action == "hint" else "ask",
    }


def _apply(case, state, seat, action, inputs, now):
    stage = state["stage"]
    seats = state["seats"]
    if action == "start":
        if seat is not seats[0]:
            raise RoomError("Only the room creator can start the game.", "只有房主可以开始游戏。")
        if stage != "lobby":
            raise RoomError("The game has already started.", "游戏已经开始。")
        if not state["solo"] and len(seats) != len(case["roles"]):
            raise RoomError("Wait for all players to join.", "请等所有玩家到齐后开案。")
        state["stage"] = "investigation"
        state["phaseIndex"] = 0
        state["timer"]["startedAt"] = now
        _announce_act(case, state)
        return None

    if action == "ready":
        if stage != "investigation":
            raise RoomError("You can mark ready during the investigation.", "调查阶段才能标记准备就绪。")
        phase = inputs.get("phase", inputs.get("phaseIndex"))
        if type(phase) is not int or phase != state["phaseIndex"]:
            raise RoomError("The act has changed. Check the current act.", "幕次已经更新，请确认当前幕次。")
        ready = inputs.get("ready", True)
        if type(ready) is not bool:
            raise RoomError("Indicate whether you are ready to continue.", "请选择是否准备好进入下一幕。")
        seat["readyPhase"] = phase if ready else None
        if all(player["readyPhase"] == phase for player in seats):
            _advance(case, state)
        return None

    if action == "role":
        if not state["solo"] or seat is not seats[0]:
            raise RoomError("Role switching is available in solo rehearsal.", "只有单人彩排可以切换角色。")
        if stage not in ("lobby", "investigation"):
            raise RoomError("Role switching closes when voting opens.", "投票开始后无法切换角色。")
        role_id = inputs.get("role_id", inputs.get("roleId"))
        if not any(role["id"] == role_id for role in case["roles"]):
            raise RoomError("Choose a valid role.", "请选择有效角色。")
        seat["roleId"] = role_id
        return None

    if action in ("say", "ask", "private-ask", "hint"):
        if stage != "investigation":
            raise RoomError("Discussion and questions are open during the investigation.", "调查阶段才能讨论和提问。")
        if action != "say":
            return _add_question(case, state, seat, action, inputs)
        _record(
            state["history"], speaker=_speaker(case, state, seat),
            kind="player", text=_field(inputs.get("text"), 500, "Enter a message of 1 to 500 characters.", "请输入 1 到 500 个字。"), roleId=seat["roleId"], sender=seat["hash"],
        )
        return None

    if action == "vote":
        if stage != "voting":
            raise RoomError("Voting is currently closed.", "现在无法投票。")
        if seat["ballot"] is not None:
            raise RoomError("You have already voted.", "你已经投过票了。")
        option = inputs.get("option", inputs.get("optionId"))
        if not any(item["id"] == option for item in case["vote"]["options"]):
            raise RoomError("Choose a valid ballot option.", "请选择有效的投票选项。")
        seat["ballot"] = option
        if all(player["ballot"] is not None for player in seats):
            state["stage"] = "reveal"
        return None

    raise RoomError("This room action is unavailable.", "无法执行这项房间操作。")


def _reply_to_question(case, state, seat, turn):
    # 用到才导入，模块启动不用等 rag 那一堆正则编译
    from rag import guide

    role_id = turn["role_id"]
    phase = turn["phase"]
    visible = _visible_index(case, phase, role_id)
    scoped_case = {
        "title": case["title"],
        "premise": case["premise"],
        "hostName": case["hostName"],
        "language": case.get("language", "zh"),
        "phases": [
            {key: act[key] for key in ("id", "title", "goal", "clues")}
            for act in case["phases"][:phase + 1]
        ],
        "roles": [_role_view(role) for role in case["roles"]],
        "index": visible,
    }
    public = state["history"][-(4 if role_id else 12):]
    private = seat["privateThreads"][role_id]["history"][-8:] if role_id else []
    history = [
        {
            **{key: entry[key] for key in ("speaker", "kind", "text", "roleId", "refs") if key in entry},
            "scope": scope,
        }
        for scope, entries in (("public", public), ("private", private))
        for entry in entries
    ]

    try:
        answer = guide(
            scoped_case, phase, turn["text"], role_id=role_id, history=history,
            purpose=turn["purpose"], language=turn["language"],
        ) if reserve_model_call("guide") else {}
    except Exception:
        answer = {}
    answer = answer if isinstance(answer, dict) else {}
    text, refs, provider = answer.get("text"), answer.get("refs"), answer.get("provider")
    if not isinstance(text, str) or not text.strip():
        if turn["language"] == "en":
            text = "Compare the released clues with what your character witnessed." if role_id else (
                "Compare the released clues and ask the players what they witnessed."
            )
        else:
            text = "把已经公布的线索与你的角色亲眼所见对照。" if role_id else (
                "先对照已经公布的线索，再向其他玩家核实他们看到了什么。"
            )
        refs, provider = [], None
    allowed_refs = {chunk["id"] for chunk in visible}
    refs = refs if isinstance(refs, (list, tuple)) else []
    refs = list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref in allowed_refs))[:3]
    entry = {
        "speaker": case["hostName"],
        "kind": "dm",
        "text": text.strip()[:750],
        "refs": refs,
        "replyTo": turn["message_id"],
    }
    if isinstance(provider, str) and provider:
        entry["provider"] = provider[:100]
    if role_id:
        entry["roleId"] = role_id
    return entry


def room_action(code, token, action, **kwargs):
    # 执行动作，返回动作后的房间视图（DM 回复也在这之后入库）
    code, credential = _code(code), _token_hash(token)
    caught = None
    with _db(write=True) as connection:
        case, state = _load(connection, code)
        seat = _seat(state, credential)
        now = _now_ms()
        advanced = _tick(case, state, now)
        try:
            turn = _apply(case, state, seat, action, kwargs, now)
        except RoomError as error:
            caught = error
        if caught is None or advanced:
            _save(connection, code, state)
    if caught:
        raise caught
    if not turn:
        return _view(code, case, state, seat)

    # DM 回复可能走模型（慢），先提交玩家的操作，再单独存回复
    entry = _reply_to_question(case, state, seat, turn)
    with _db(write=True) as connection:
        case, state = _load(connection, code)
        seat = _seat(state, credential)
        advanced = _tick(case, state, _now_ms())
        if state["stage"] == "investigation" and state["phaseIndex"] == turn["phase"]:
            role_id = turn["role_id"]
            if role_id:
                _record(seat["privateThreads"][role_id]["history"], limit=24, **entry)
            else:
                _record(state["history"], **entry)
            _save(connection, code, state)
        elif advanced:
            _save(connection, code, state)
    return _view(code, case, state, seat)
