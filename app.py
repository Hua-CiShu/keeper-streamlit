# app.py —— Keeper 推理剧本工坊的 Streamlit 界面
from time import monotonic
from urllib.parse import urlencode, urlsplit, urlunsplit

import streamlit as st

import rag
import rooms


def tr(english, chinese):
    # 界面语言切换，默认英文
    return chinese if st.session_state.get("language") == "zh" else english


def room_error(error):
    return tr(str(error), error.zh)


def enter_room(code, token, solo=False):
    st.session_state["seat"] = (code, token)
    if solo:
        st.query_params.pop("room", None)
    else:
        # 房间码写进 url，方便直接分享链接
        st.query_params["room"] = code
    st.rerun()


def return_to_studio():
    st.session_state.pop("seat", None)
    st.session_state.pop("action_error", None)
    st.query_params.pop("room", None)
    st.rerun()


def invite_url(code):
    url = urlsplit(st.context.url or "")
    query = urlencode({"room": code})
    return urlunsplit((url.scheme, url.netloc, url.path, query, ""))


def take_action(action, **kwargs):
    code, token = st.session_state["seat"]
    try:
        rooms.room_action(code, token, action, **kwargs)
    except rooms.RoomError as error:
        st.session_state["action_error"] = (str(error), error.zh)
        return False
    st.session_state.pop("action_error", None)
    return True


def format_time(deadline, server_now):
    seconds = max(0, (deadline - server_now + 999) // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def show_passages(items):
    for item in items:
        st.caption(item["id"])
        st.text(item["text"])


def show_case(case):
    st.subheader(case["title"])
    st.write(case["premise"])
    st.caption(tr(f"Host · {case['hostName']}", f"主持 · {case['hostName']}"))
    role_names = {role["id"]: role["name"] for role in case["roles"]}

    people, phases = st.columns(2)
    with people:
        st.markdown(tr("**Characters**", "**角色**"))
        st.markdown("\n".join(f"- {role['name']} · {role['description']}" for role in case["roles"]))
    with phases:
        st.markdown(tr("**Investigation rounds**", "**调查阶段**"))
        st.markdown("\n".join(f"{number}. {phase['title']}"
                              for number, phase in enumerate(case["phases"], 1)))
    st.markdown(tr("**Voting question**", "**投票问题**"))
    st.write(case["vote"]["question"])

    st.markdown(tr("**RAG evidence index**", "**RAG 检索索引**"))
    groups = [
        ("public", tr("Public materials", "公开资料")),
        ("role", tr("Private role materials · spoilers", "私密角色资料 · 可能剧透")),
        ("author", tr("Story source and author notes · spoilers", "故事原文与作者资料 · 可能剧透")),
        ("reveal", tr("Solution and reveal · spoilers", "答案与揭晓资料 · 剧透")),
    ]
    for audience, label in groups:
        entries = [entry for entry in case["index"] if entry["audience"] == audience]
        with st.expander(f"{label} ({len(entries)})"):
            if audience == "reveal":
                answer = next((option["label"] for option in case["vote"]["options"]
                               if option["id"] == case["vote"]["answerId"]), "")
                st.markdown(tr("**Answer**", "**答案**"))
                st.write(answer)
            if not entries:
                st.caption(tr("No passages in this group.", "这组没有资料。"))
            for entry in entries:
                details = [entry["id"]]
                if entry.get("roleId") in role_names:
                    details.append(role_names[entry["roleId"]])
                if audience in {"public", "role"}:
                    phase = entry["phase"]
                    if phase >= 0:
                        details.append(tr(f"Round {phase + 1}", f"第 {phase + 1} 幕"))
                    else:
                        details.append(tr("Opening", "开场"))
                st.caption(" · ".join(details))
                st.text(entry["text"])


def editor(language):
    # 写故事 + 生成案件 + 开房间，一条龙
    with st.form("story_editor"):
        story = st.text_area(
            tr("Your story", "你的故事"),
            placeholder=tr("Include the characters, what happens, and how it ends.",
                           "贴入故事，写清人物、事情经过和结局。"),
            height=210,
            max_chars=rag.STORY_MAX,
            key="story_draft",
        )
        submitted = st.form_submit_button(tr("Generate case", "生成案件"), type="primary")
    if submitted:
        draft = story.strip()
        if len(draft) < 20:
            st.error(tr("Enter a story of at least 20 characters.", "请粘贴至少 20 个字的故事。"))
        elif st.session_state.get("compiled_input") != (draft, language):
            if monotonic() - st.session_state.get("last_compile", -60) < 10:
                st.warning(tr("Wait a few seconds before generating another case.",
                              "请等几秒再生成新案件。"))
            elif not rooms.reserve_model_call("compile"):
                st.warning(tr("Today's case generation limit has been reached. Try again tomorrow.",
                              "今天的案件生成次数已用完，请明天再试。"))
            else:
                st.session_state["last_compile"] = monotonic()
                st.session_state.pop("compiled_input", None)
                st.session_state.pop("case", None)
                with st.spinner(tr("Generating the case and evidence index…", "正在生成案件和证据索引…")):
                    try:
                        case = rag.compile_story(draft, language=language)
                    except (ValueError, rag.ModelError) as error:
                        st.error(tr("The case could not be generated. Try again or add more detail to the story.",
                                    "暂时无法生成案件。请重试，或补充故事细节。"))
                        # 把底层原因也显示出来，方便定位是 key 没配还是接口报错
                        st.caption(f"Error detail: {error}")
                    else:
                        st.session_state["case"] = case
                        st.session_state["compiled_input"] = (draft, language)

    case = st.session_state.get("case")
    if not case:
        return
    show_case(case)

    st.subheader(tr("Set up a room", "创建房间"))
    with st.form("room_setup"):
        name = st.text_input(tr("Your nickname", "你的昵称"), max_chars=28)
        minutes = st.number_input(
            tr("Total play time (minutes)", "总游玩时长（分钟）"),
            min_value=3,
            max_value=120,
            value=10,
            step=1,
        )
        st.caption(tr("Each round and the vote advance at their deadlines.",
                      "每幕调查和投票到时自动推进。"))
        online, rehearsal = st.columns(2)
        with online:
            multiplayer = st.form_submit_button(tr("Create multiplayer room", "创建联机房"), type="primary")
        with rehearsal:
            solo = st.form_submit_button(tr("Solo rehearsal", "单人彩排"))
    if multiplayer or solo:
        try:
            code, token = rooms.create_room(case, name, minutes, solo=solo)
        except rooms.RoomError as error:
            st.error(room_error(error))
        else:
            enter_room(code, token, solo=solo)


def joiner(invited_code):
    with st.form("join_room"):
        code = st.text_input(tr("Room code", "房间码"), value=invited_code, max_chars=6)
        name = st.text_input(tr("Your nickname", "你的昵称"), max_chars=28, key="join_name")
        submitted = st.form_submit_button(tr("Join room", "加入房间"), type="primary")
    if submitted:
        code = code.strip().upper()
        try:
            token = rooms.join_room(code, name)
        except rooms.RoomError as error:
            st.error(room_error(error))
        else:
            enter_room(code, token)

    # 换浏览器/刷新丢了席位的话，用席位码找回来
    with st.expander(tr("Reconnect to a seat", "找回已有席位")):
        with st.form("reconnect"):
            credential = st.text_input(tr("Your private seat code", "你的私密席位码"), type="password")
            submitted = st.form_submit_button(tr("Reconnect", "重新连接"))
        if submitted:
            code, _, token = credential.strip().partition("-")
            try:
                view = rooms.room_view(code.upper(), token)
            except rooms.RoomError:
                st.error(tr("Could not reconnect. Check your seat code.", "无法重新连接，请检查席位码。"))
            else:
                enter_room(view["code"], token, solo=view["solo"])


def studio(language):
    st.title(tr("Keeper · Mystery Story Studio", "Keeper · 推理剧本工坊"))
    st.write(tr("Turn a story into a mystery you can investigate with friends, guided by an AI host.",
                "把故事变成推理剧本，邀请朋友一起在 AI 主持下调查。"))
    code = st.query_params.get("room", "").strip().upper()[:6]
    create = tr("Create a case", "创作案件")
    join = tr("Join a room", "加入房间")
    labels = [join, create] if code else [create, join]
    tabs = dict(zip(labels, st.tabs(labels)))
    with tabs[create]:
        editor(language)
    with tabs[join]:
        joiner(code)


def room_clock(view):
    timer = view.get("timer")
    if not timer:
        return
    if view["stage"] == "lobby":
        minutes = timer["durationMinutes"]
        st.caption(tr(f"{minutes} minutes · Timer starts with the investigation.",
                      f"{minutes} 分钟 · 开始调查后计时。"))
    elif view["stage"] in {"investigation", "voting"} and timer.get("stageEndsAt") is not None:
        now = timer["serverNow"]
        stage_label = (tr("Voting time left", "投票剩余") if view["stage"] == "voting"
                       else tr("Round time left", "本幕剩余"))
        stage, game = st.columns(2)
        stage.metric(stage_label, format_time(timer["stageEndsAt"], now))
        game.metric(tr("Game time left", "本局剩余"), format_time(timer["endsAt"], now))


def show_roster(view):
    names = {role["id"]: role["name"] for role in view["roles"]}
    with st.expander(tr("Players", "本局玩家"), expanded=view["stage"] == "lobby"):
        for player in view["roster"]:
            person = player["name"]
            if person == view["you"]["name"]:
                person = tr(f"{person} (you)", f"{person}（你）")
            parts = [person, names.get(player["roleId"], "")]
            if player["hasVoted"]:
                parts.append(tr("Voted", "已投票"))
            st.text(" · ".join(part for part in parts if part))


def choose_role(view):
    # 单人彩排时随便切角色看看每个人的剧本
    names = {role["id"]: role["name"] for role in view["roles"]}
    role_ids = list(names)
    current = view["you"]["roleId"]
    with st.form(f"role_form:{current}"):
        st.selectbox(
            tr("Rehearsal role", "彩排角色"),
            role_ids,
            index=role_ids.index(current),
            format_func=names.get,
            key=f"rehearsal_role:{current}",
        )
        st.form_submit_button(
            tr("Switch role", "切换角色"),
            on_click=lambda: take_action("role", role_id=st.session_state[f"rehearsal_role:{current}"]),
        )


def case_materials(view):
    card = view.get("privateCard")
    if card:
        with st.expander(tr("My role card · private", "我的角色卡 · 仅你可见"), expanded=True):
            st.subheader(card["name"])
            st.text(card["description"])
            fields = [
                ("background", tr("Background", "人物背景")),
                ("objective", tr("Your objective", "你的目标")),
                ("actions", tr("What you can do", "可以采取的行动")),
                ("opening", tr("Opening statement", "开场白")),
                ("secret", tr("Your secret", "你的秘密")),
                ("facts", tr("Released facts", "已获知的信息")),
                ("relations", tr("Relationships", "人物关系")),
                ("timeline", tr("Your timeline", "你的时间线")),
            ]
            for key, label in fields:
                value = card.get(key)
                if value:
                    st.markdown(f"**{label}**")
                    if key in {"facts", "relations", "timeline"}:
                        show_passages(value)
                    elif key == "actions":
                        for number, action in enumerate(value, 1):
                            st.text(f"{number}. {action}")
                    else:
                        st.text(value)
    with st.expander(tr("Public clues", "公开线索"), expanded=True):
        show_passages(view["clues"])
    for key, label in [("publicRelations", tr("Public relationships", "公开人物关系")),
                       ("publicTimeline", tr("Public timeline", "公开时间线"))]:
        if view.get(key):
            with st.expander(label):
                show_passages(view[key])


def draft_key(base):
    # fragment 里的表单在发送后清不掉输入框（浏览器会留着旧值），
    # 给 key 加个版本号，发送后换个新 key，浏览器拿到一个全新的空控件
    return f"{base}:{st.session_state.get(f'{base}:n', 0)}"


def send_message(action, base, language):
    if take_action(action, text=st.session_state[draft_key(base)], language=language):
        st.session_state[f"{base}:n"] = st.session_state.get(f"{base}:n", 0) + 1


def show_chat(history, private=False):
    with st.container(height=335):
        if not history:
            st.caption(tr("Ask the DM about your role here.", "在这里向 DM 询问与你的角色相关的信息。")
                       if private else tr("Share what you know or ask the DM a question.",
                                          "可以分享你掌握的信息，也可以向 DM 提问。"))
        for message in history:
            avatar = "assistant" if message["kind"] == "dm" else "user"
            with st.chat_message(avatar):
                st.caption(message["speaker"])
                st.text(message["text"])
                if message.get("refs"):
                    refs = ", ".join(message["refs"])
                    st.caption(tr(f"Sources · {refs}", f"依据 · {refs}"))


def discussion(view, language):
    public, private = st.tabs([tr("Group chat", "公区讨论"), tr("Private DM", "私聊 DM")])
    with public:
        show_chat(view["history"])
        draft = draft_key("public_draft")
        with st.form("public_message"):
            st.text_area(tr("Message to the room", "发给房间的消息"), max_chars=500, height=90,
                         key=draft)
            send, ask = st.columns(2)
            with send:
                st.form_submit_button(tr("Send to room", "发送到公区"), on_click=send_message,
                                      args=("say", "public_draft", language))
            with ask:
                st.form_submit_button(tr("Ask the DM publicly", "公开提问 DM"), on_click=send_message,
                                      args=("ask", "public_draft", language))
        st.button(tr("Ask for a public hint", "请 DM 给公开提示"), on_click=take_action, args=("hint",),
                  kwargs={"scope": "public", "language": language})
    with private:
        st.caption(tr("Visible only to you and the DM.", "仅你和 DM 可见。"))
        show_chat(view["privateHistory"], private=True)
        role_id = view["you"]["roleId"]
        base = f"private_draft:{role_id}"
        with st.form(f"private_message:{role_id}"):
            st.text_area(tr("Private question", "私下提问"), max_chars=500, height=90, key=draft_key(base))
            st.form_submit_button(tr("Send privately", "私下发送"), on_click=send_message,
                                  args=("private-ask", base, language))
        st.button(tr("Ask for a private hint", "请 DM 给私聊提示"), on_click=take_action, args=("hint",),
                  kwargs={"scope": "private", "language": language})


def lobby(view):
    st.subheader(tr("Lobby", "入场"))
    st.write(view["premise"])
    present = len(view["roster"])
    required = 1 if view["solo"] else len(view["roles"])
    st.caption(tr(f"{present} / {required} players joined", f"{present} / {required} 人已加入"))
    if view["solo"]:
        choose_role(view)
    if view["isHost"]:
        st.button(
            tr("Start investigation", "开始调查"),
            type="primary",
            disabled=present < required,
            on_click=take_action,
            args=("start",),
        )
    else:
        st.caption(tr("Waiting for the room host to start.", "等房主开始。"))


def investigation(view, language):
    phase_index = view["phaseIndex"]
    current = phase_index + 1
    total = len(view["phases"])
    st.caption(tr(f"Round {current} / {total}", f"第 {current} / {total} 幕"))
    st.subheader(view["phaseTitle"])
    if view.get("phaseGoal"):
        st.write(view["phaseGoal"])

    ready = view["advanceReady"]
    count, required = ready["count"], ready["required"]
    st.caption(tr(f"{count} / {required} ready. Continue when everyone is ready or time runs out.",
                  f"{count} / {required} 人已准备。全员准备或计时结束后继续。"))
    if ready["youReady"]:
        label = tr("Cancel ready", "取消准备")
    elif current == total:
        label = tr("Ready to vote", "准备投票")
    else:
        label = tr("Ready for the next round", "准备进入下一幕")
    st.button(label, key=f"ready:{phase_index}", on_click=take_action, args=("ready",),
              kwargs={"phase": phase_index, "ready": not ready["youReady"]})

    materials, chat = st.columns([2, 3])
    with materials:
        if view["solo"]:
            choose_role(view)
        case_materials(view)
    with chat:
        discussion(view, language)


def submit_vote():
    option = st.session_state["ballot"]
    if option is None:
        st.session_state["action_error"] = ("Choose a voting option first.", "请先选择一个投票选项。")
    else:
        take_action("vote", option=option)


def voting(view):
    st.subheader(tr("Vote", "投票"))
    vote = view["vote"]
    count, total = vote["count"], len(view["roster"])
    st.caption(tr(f"{count} / {total} votes submitted. Results appear when everyone votes or time runs out.",
                  f"已收 {count} / {total} 票。全员投票或计时结束后揭晓。"))
    st.write(vote["question"])
    if vote["voted"]:
        st.success(tr("Your vote is in.", "你已投票。"))
    else:
        options = {option["id"]: option["label"] for option in vote["options"]}
        with st.form("vote"):
            st.radio(tr("Choose an answer", "请选择一个答案"), list(options), index=None,
                     format_func=options.get, key="ballot")
            st.form_submit_button(tr("Submit vote", "提交投票"), type="primary", on_click=submit_vote)
    case_materials(view)


def reveal(view):
    result = view["result"]
    st.subheader(tr("The answer", "答案揭晓"))
    st.write(result["answerLabel"])
    st.write(result["explanation"])
    st.markdown(tr("**Vote totals**", "**投票结果**"))
    for option in view["vote"]["options"]:
        label, count = option["label"], result["counts"][option["id"]]
        st.markdown(f"- {label} · {count} " + tr("vote(s)", "票"))
    abstentions = result.get("abstentions")
    if abstentions:
        st.caption(tr(f"Did not vote · {abstentions}", f"未投票 · {abstentions} 人"))

    recap = result.get("recap") or {}
    if recap.get("corroboration") or recap.get("earliestClue"):
        st.subheader(tr("Case recap", "案件复盘"))
        notes = recap.get("corroboration")
        if notes:
            st.markdown(tr("**Accounts and clues that corroborate one another**", "**相互印证的证词与线索**"))
            for note in notes:
                if isinstance(note, str):
                    st.text(note)
                else:
                    st.text(note["note"])
                    if note.get("refs"):
                        st.caption(", ".join(note["refs"]))
        clue = recap.get("earliestClue")
        if clue:
            st.markdown(tr("**Earliest clue to the truth**", "**最早提示真相的线索**"))
            show_passages([clue])
    case_materials(view)


@st.fragment(run_every=2)
def room_sidebar():
    # 侧边栏放房间相关的杂项：邀请链接、计时、玩家、席位码
    code, token = st.session_state["seat"]
    try:
        view = rooms.room_view(code, token)
    except rooms.RoomError:
        pass
    else:
        if view["solo"]:
            st.caption(tr("Solo rehearsal", "单人彩排"))
        else:
            st.caption(tr(f"Room code · {code}", f"房间码 · {code}"))
            st.text_input(tr("Invite link", "邀请链接"), value=invite_url(code), disabled=True)
        room_clock(view)
        show_roster(view)
        with st.expander(tr("Your seat code", "你的席位码")):
            st.caption(tr("Save this code to reconnect to your seat. Keep it private.",
                          "保存席位码可在断开连接后找回席位。请勿分享。"))
            st.code(f"{code}-{token}", language=None)
    if st.button(tr("Back to studio", "返回剧本工坊")):
        return_to_studio()


@st.fragment(run_every=2)
def game(language):
    code, token = st.session_state["seat"]
    try:
        view = rooms.room_view(code, token)
    except rooms.RoomError as error:
        st.error(room_error(error))
        return
    st.title(view["title"])
    error = st.session_state.get("action_error")
    if error:
        st.error(tr(*error))
    stage = view["stage"]
    if stage == "lobby":
        lobby(view)
    elif stage == "investigation":
        investigation(view, language)
    elif stage == "voting":
        voting(view)
    elif stage == "reveal":
        reveal(view)


def main():
    st.set_page_config(page_title="Keeper · Mystery Story Studio", layout="wide")
    language = st.sidebar.radio(
        "Interface language · 界面语言",
        ("en", "zh"),
        format_func={"en": "English", "zh": "中文"}.get,
        horizontal=True,
        key="language",
    )
    if "seat" in st.session_state:
        with st.sidebar:
            room_sidebar()
        game(language)
    else:
        studio(language)


main()
