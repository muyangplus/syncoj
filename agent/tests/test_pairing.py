"""三态凭据、配对码展示、以及"哪些错误该重新注册"。

配对模型是这一轮改动最大的地方。机器注册上来**没有归属**：它是一个"还没有配对
到人"的东西，看起来像注册失败了 —— 而这是整条链路上最容易做错的一段：

* 服务端回了 200，但 ``claimed`` 是 false
* 它不能扫代码（不知道准考证号，``scan.roots`` 里的 ``{player_no}`` 展开不出来）
* 它不知道要等多久

做错的表现是：Agent 把"还没有归属"当成"凭据坏了"，于是反复重新注册 —— 每注册
一次服务端就换一个新配对码，教师刚在机器上读到的那个立刻失效，而且日志里刷满
注册记录，真正的状态反而看不见。

``claimed`` 与 ``bound`` 组合出三种状态，三者"看起来都像注册成功了"：

===================  ============================  ============================
``claimed=False``    还没配对到人                    写配对码.txt，不扫描，等 tick
``bound=False``      配对好了但这场没这个人            写等待场次.txt，不扫描，等 tick
``bound=True``       正常                            扫代码、收下发
===================  ============================  ============================
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from syncoj_agent.client import (
    AuthError,
    BootstrapKeyError,
    RateLimited,
    UnboundError,
)
from syncoj_agent.config import WAITING_FILE_NAME, AgentConfig
from syncoj_agent.main import Agent, state_from_payload
from syncoj_agent.state import (
    STATE_READY,
    STATE_UNCLAIMED,
    STATE_WAITING,
    Credential,
    load_credential,
    save_credential,
)


# --------------------------------------------------------------------------- #
# 假服务端
# --------------------------------------------------------------------------- #


class FakeServer:
    """记录调用、按测试设定回响应的假服务端。

    只实现 Agent 在"不能干活"时真的会碰的那几个接口。剩下的（上传、下载）
    一旦被调用就断言失败 —— "这台机器在没有归属的时候居然去传代码了"是要当场
    炸出来的错误，不是记一条日志就过去的事。
    """

    def __init__(self) -> None:
        self.enroll_calls: List[Dict[str, object]] = []
        self.tick_calls: List[Dict[str, object]] = []
        self.event_batches: List[List[dict]] = []
        self.upload_calls: List[str] = []
        self.download_calls: List[int] = []
        self.token: Optional[str] = None
        self.closed = False
        self.last_retry_after = 0

        self.enroll_response: Dict[str, object] = {
            "token": "tok-1",
            "agent_id": 7,
            "claimed": False,
            "bound": False,
            "pair_code": "482913",
            "reason": "这台机器还没有配对到人，请把配对码告诉老师",
            "config": {},
        }
        self.tick_response: Dict[str, object] = {
            "server_time": 1767225600,
            "next_tick_seconds": 7,
            "need_upload": [],
            "deploy_jobs": [],
            "cancel_assets": [],
            "upgrade": None,
            "config": {},
            "claimed": False,
            "bound": False,
            "pair_code": "482913",
            "reason": "这台机器还没有配对到人，请把配对码告诉老师",
            "player_no": "",
            "contest_slug": "",
        }
        self.enroll_error: Optional[BaseException] = None
        self.tick_error: Optional[BaseException] = None
        #: 错误抛几次；-1 = 每次都抛。默认"每次都抛"，因为绝大多数测试关心的是
        #: "这个错误一直存在时会怎样"；要测"错一次之后恢复了"就把它设成 1。
        self.enroll_error_times = -1
        self.tick_error_times = -1
        self.enroll_errors_raised = 0
        self.tick_errors_raised = 0

    @staticmethod
    def _within(raised: int, limit: int) -> bool:
        return limit < 0 or raised < limit

    # -- 接口 ------------------------------------------------------------ #

    def enroll(self, **kwargs) -> dict:
        self.enroll_calls.append(kwargs)
        if self.enroll_error is not None and self._within(
            self.enroll_errors_raised, self.enroll_error_times
        ):
            self.enroll_errors_raised += 1
            raise self.enroll_error
        return dict(self.enroll_response)

    def tick(self, payload: dict) -> dict:
        self.tick_calls.append(payload)
        if self.tick_error is not None and self._within(
            self.tick_errors_raised, self.tick_error_times
        ):
            self.tick_errors_raised += 1
            raise self.tick_error
        return dict(self.tick_response)

    def report_events(self, events) -> dict:
        self.event_batches.append(list(events))
        return {}

    def set_token(self, token: Optional[str]) -> None:
        self.token = token

    def close(self) -> None:
        self.closed = True

    def upload_file(self, rel_path, *args) -> dict:
        self.upload_calls.append(rel_path)
        raise AssertionError("这台机器还没有归属，不该上传任何代码")

    def open_download(self, asset_id, *args):
        self.download_calls.append(asset_id)
        raise AssertionError("这台机器还没有归属，不该收到任何下发")

    def drop_transfer_connection(self) -> None:
        pass


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@pytest.fixture()
def agent_config(workdir: Path) -> AgentConfig:
    config = AgentConfig.load(None)
    config.state_dir = workdir / "state"
    config.deploy_root = workdir / "桌面"
    config.scan_roots = [workdir / "code"]
    config.bootstrap_key_file = workdir / "bootstrap.key"
    config.server_url = "https://127.0.0.1:8000"
    return config


def make_agent(config: AgentConfig) -> Agent:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.deploy_root.mkdir(parents=True, exist_ok=True)
    config.scan_roots[0].mkdir(parents=True, exist_ok=True)
    # 密钥文件必须存在，否则 _enroll 会在读密钥那一步就抛 ConfigError
    (config.bootstrap_key_file).write_text("SECRET-BOOTSTRAP-KEY\n", encoding="utf-8")
    return Agent(config)


def attach(agent: Agent, server: FakeServer) -> FakeServer:
    agent.client.close()
    agent.client = server  # type: ignore[assignment]
    return server


def run_rounds(agent: Agent, rounds: int = 1) -> List[float]:
    """跑 ``rounds`` 轮主循环后停下，返回每轮之间请求的等待秒数。

    必须走 ``run_forever``：401/429 那几种"整轮停下来"的处理逻辑只存在于它的
    ``except`` 分支里，直接调 ``cycle()`` 覆盖不到 —— 而那正是最容易写错的地方。
    """
    delays: List[float] = []

    def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        if len(delays) >= rounds:
            agent.request_stop()

    agent._sleep = fake_sleep  # type: ignore[assignment]
    agent.run_forever()
    return delays


def provision(config: AgentConfig, server: FakeServer) -> Agent:
    """模拟装机时 **root 的注册单元**：``--provision``。

    这是**唯一**会注册的地方（见 ``Agent.ensure_credential`` 的 docstring）：
    统一密钥是 root 只读的，常驻服务以选手身份跑、读不到它、也不该去撞它。
    所以凡是"这台机器已经有凭据"的用例，都要先像真机那样注册一次。
    """
    agent = make_agent(config)
    attach(agent, server)
    agent.ensure_credential(allow_enroll=True)
    agent.client.close()
    return agent


def service(config: AgentConfig, server: FakeServer) -> Agent:
    """常驻服务那条路：只读磁盘上的凭据，**绝不自己注册**。"""
    agent = make_agent(config)
    attach(agent, server)
    return agent


class ProvisionArgs:
    """``_run_provision`` 需要的命令行参数（只有 ``--chown-to``）。"""

    chown_to = None

def pair_code_file(config: AgentConfig) -> Path:
    return config.deploy_root / config.pairing_file_name


def waiting_file(config: AgentConfig) -> Path:
    return config.deploy_root / WAITING_FILE_NAME


# --------------------------------------------------------------------------- #
# 三态本身
# --------------------------------------------------------------------------- #


def test_unclaimed_credential_is_still_usable() -> None:
    """**这是整件事的关键。**

    老判据是 ``token and agent_id > 0``。未配对的机器可能压根没有 agent_id，
    按老判据会被当成"没有凭据"，于是反复重新注册，把配对码刷成新的 ——
    教师刚读到的那个立刻失效，而且日志里只看得到注册记录。
    """
    credential = Credential(token="tok", claimed=False, pair_code="482913")
    assert credential.is_usable() is True
    assert credential.state == STATE_UNCLAIMED


def test_the_three_states_are_distinguished() -> None:
    assert Credential(token="t", claimed=False, bound=False).state == STATE_UNCLAIMED
    assert Credential(token="t", claimed=True, bound=False).state == STATE_WAITING
    assert Credential(token="t", claimed=True, bound=True).state == STATE_READY


def test_unclaimed_wins_over_a_contradictory_bound_flag() -> None:
    """``claimed=False, bound=True`` 是自相矛盾的文件（没人认领却已经能干活）。

    必须按"没配对"处理：相信那个 ``bound`` 会让 Agent 去扫一个用准考证号
    展开不出来的目录，每一轮都失败，而日志里只看得到路径错误。
    """
    credential = Credential.from_dict(
        {"token": "t", "claimed": False, "bound": True, "player_no": "S001"}
    )
    assert credential.state == STATE_UNCLAIMED


def test_old_credential_files_mean_ready(workdir: Path) -> None:
    """升级前的凭据文件里没有 claimed/bound 字段，默认必须是"能干活"。

    默认成"未配对"的话，所有老机器升级后都会突然开始等配对 ——
    而它们其实早就配好了。
    """
    path = workdir / "credential.json"
    path.write_text(
        json.dumps({"token": "tok", "agent_id": 3, "player_no": "S001"}),
        encoding="utf-8",
    )
    credential = load_credential(path)
    assert credential is not None
    assert credential.state == STATE_READY
    assert credential.token == "tok"


def test_state_round_trips_through_the_credential_file(workdir: Path) -> None:
    path = workdir / "credential.json"
    save_credential(
        path, Credential(token="tok", claimed=True, bound=False, player_no="S001")
    )
    loaded = load_credential(path)
    assert loaded is not None
    assert loaded.state == STATE_WAITING


def test_state_from_payload_defaults_to_ready() -> None:
    """缺字段时按"能干活"处理 —— 这个函数只用来**发现变化**，不是判权限。"""
    assert state_from_payload({}) == STATE_READY
    assert state_from_payload({"claimed": True}) == STATE_READY
    assert state_from_payload({"claimed": False, "bound": True}) == STATE_UNCLAIMED
    assert state_from_payload({"claimed": True, "bound": False}) == STATE_WAITING


# --------------------------------------------------------------------------- #
# 状态一：还没配对到人
# --------------------------------------------------------------------------- #


def test_unclaimed_machine_shows_the_pair_code(agent_config: AgentConfig) -> None:
    """配对码的价值在于**被人在机器前读到**。

    日志要 journalctl 才看得到，而教师是走到机器前看屏幕的 ——
    桌面上一个「配对码.txt」是他最可能看见的东西。
    """
    server = FakeServer()
    provision(agent_config, server)  # 装机时 root 的注册单元做的那一次
    agent = service(agent_config, server)

    run_rounds(agent, 1)

    path = pair_code_file(agent_config)
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "482913" in text
    assert "配对" in text
    assert server.enroll_calls, "装机时应该注册过一次"


def test_unclaimed_machine_never_scans(agent_config: AgentConfig) -> None:
    """没有准考证号，``scan.roots`` 里的 ``{player_no}`` 展开不出来。

    收上去的相对路径没法归属到任何人，只会污染台账。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 2)

    assert len(server.tick_calls) == 2
    for payload in server.tick_calls:
        assert payload["scan"] == []
        # 而且必须老实说"这次没扫"，不能说"扫完了，一个文件都没有" ——
        # 后者与"选手把文件全删了"在报文里长得一模一样
        assert payload["scan_complete"] is False


def test_unclaimed_machine_does_not_re_enroll_every_round(
    agent_config: AgentConfig,
) -> None:
    """**这是最要紧的一条。**

    反复重新注册会让服务端每次换一个新配对码，教师刚在机器上读到的那个立刻
    失效 —— 表现是"配对码怎么输都不对"，而日志里刷满注册记录。
    新契约下服务**根本不注册**：注册只发生在装机那一次（``--provision``）。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 4)

    assert len(server.enroll_calls) == 1, "注册只该发生在装机那一次"
    assert len(server.tick_calls) == 4
    # 凭据必须留在磁盘上：丢了它就等于下一轮从"没有凭据"重新开始
    credential = load_credential(agent_config.credential_path)
    assert credential is not None
    assert credential.pair_code == "482913"


def test_unclaimed_machine_does_not_re_enroll_after_a_restart(
    agent_config: AgentConfig,
) -> None:
    """**重启之后也必须只注册一次。**

    这才是真实场景：机器还没配对时，恰是最可能被反复重启的时候（教师看到
    "没反应"就重启服务）。每个新进程都从磁盘上的凭据起来 —— 如果它认不出
    "未配对但可用"的凭据，每轮都会重新注册，而服务端每次注册都会换一个新
    配对码，教师手上那个永远对不上。
    """
    server = FakeServer()
    provision(agent_config, server)

    for _ in range(3):
        agent = service(agent_config, server)  # 重启三次
        agent.cycle()

    assert len(server.enroll_calls) == 1, "重启之后重新注册了"
    assert len(server.tick_calls) == 3


def test_unclaimed_machine_follows_the_server_tick_pace(
    agent_config: AgentConfig,
) -> None:
    """节奏由服务端决定，Agent 不得自行决定。"""
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_response["next_tick_seconds"] = 23

    delays = run_rounds(agent, 1)

    assert delays == [23.0]


def test_pair_code_refresh_from_tick_is_written_out(agent_config: AgentConfig) -> None:
    """服务端可能在 tick 里带一个**新的**配对码过来（旧的过期了）。

    不接住它的话，桌面上一直是那个已经作废的码。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_response["pair_code"] = "999000"

    run_rounds(agent, 1)

    assert "999000" in pair_code_file(agent_config).read_text(encoding="utf-8")
    credential = load_credential(agent_config.credential_path)
    assert credential is not None
    assert credential.pair_code == "999000"


def test_missing_pair_code_file_is_not_an_error(agent_config: AgentConfig) -> None:
    """没配对过的机器本来就没有这个文件，不该报错。"""
    agent = make_agent(agent_config)
    agent.clear_pair_code_file()  # 不抛
    agent.clear_waiting_file()


def test_desktop_showing_can_be_turned_off(agent_config: AgentConfig) -> None:
    """考点规定桌面必须干净时，关掉它不该影响别的行为。"""
    agent_config.pairing_show_on_desktop = False
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 1)

    assert not pair_code_file(agent_config).exists()
    assert len(server.tick_calls) == 1


def test_unwritable_desktop_does_not_crash(agent_config: AgentConfig, workdir: Path) -> None:
    """桌面写不进去不算致命：日志里还有一份，教师可以查日志。"""
    agent = make_agent(agent_config)
    # 把 deploy_root 指向一个"文件"，mkdir 一定失败
    blocker = workdir / "blocker"
    blocker.write_text("x", encoding="utf-8")
    agent_config.deploy_root = blocker

    agent._show_pair_code("482913")  # 不抛


# --------------------------------------------------------------------------- #
# 状态二：配对好了，但这场没有这个人
# --------------------------------------------------------------------------- #


#: 故意用一个**与任何兜底文案都不同**的句子。
#:
#: 服务端给的那句话必须原样落到「等待场次.txt」上：只有服务端知道为什么
#: （"这场没有你"还是"名单还没应用"），客户端猜不出来。用兜底文案当测试数据
#: 会让这条断言变成同义反复 —— 实现里把 reason 丢掉了它也照样绿。
SERVER_REASON = "这场（mock-1）的名单里还没有你，请联系监考老师"


def make_waiting_server(reason: str = SERVER_REASON) -> FakeServer:
    server = FakeServer()
    server.enroll_response.update(
        {
            "claimed": True,
            "bound": False,
            "pair_code": None,
            "player_no": "S001",
            "reason": reason,
            "contest_name": "",
        }
    )
    server.tick_response.update(
        {
            "claimed": True,
            "bound": False,
            "pair_code": None,
            "player_no": "S001",
            "reason": reason,
        }
    )
    return server


def test_waiting_machine_writes_the_reason_to_the_desktop(
    agent_config: AgentConfig,
) -> None:
    """说不出来的话，客户端只能猜；而教师看到的是"这台机器就是不收代码"。

    这个中间状态是"机器绑的是人"带来的必然结果：某个场次有没有这个人，
    取决于那份名单有没有被应用到场次里。

    写下去的必须是**服务端给的原话** —— 客户端不知道原因，只有服务端知道。
    """
    server = make_waiting_server()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 2)

    path = waiting_file(agent_config)
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert SERVER_REASON in text, "服务端给的 reason 没有写到桌面上：\n%s" % text
    assert len(server.enroll_calls) == 1
    assert len(server.tick_calls) == 2


def test_waiting_machine_does_not_scan(agent_config: AgentConfig) -> None:
    server = make_waiting_server()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 2)

    for payload in server.tick_calls:
        assert payload["scan"] == []
        assert payload["scan_complete"] is False


def test_waiting_state_is_reported_once_not_every_round(
    agent_config: AgentConfig,
) -> None:
    """事件通道是给"出事了"用的，每轮报一条会把它刷满。"""
    server = make_waiting_server()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 5)

    categories = [event["category"] for batch in server.event_batches for event in batch]
    assert categories.count("pairing_wait") == 1


def test_waiting_machine_clears_a_stale_pair_code_file(
    agent_config: AgentConfig,
) -> None:
    """配对成功后桌面上那个配对码必须消失。

    留着它会让人以为还没配对 —— 下一个人走过来看见就会去问老师，白折腾一轮。
    """
    server = make_waiting_server()
    provision(agent_config, server)
    agent = service(agent_config, server)
    # 先造出"上一轮还是未配对"的现场
    agent.clear_waiting_file()
    pair_code_file(agent_config).parent.mkdir(parents=True, exist_ok=True)
    pair_code_file(agent_config).write_text("老配对码 482913", encoding="utf-8")

    run_rounds(agent, 1)

    assert not pair_code_file(agent_config).exists()
    assert waiting_file(agent_config).is_file()


# --------------------------------------------------------------------------- #
# 状态三：能干活了
# --------------------------------------------------------------------------- #


def make_ready_server() -> FakeServer:
    server = FakeServer()
    ready = {
        "claimed": True,
        "bound": True,
        "pair_code": None,
        "player_no": "S001",
        "contest_id": 1,
        "contest_slug": "mock-1",
        "contest_name": "校内模拟赛",
        "reason": None,
        "need_upload": [],
        "deploy_jobs": [],
        "next_tick_seconds": 60,
    }
    server.enroll_response.update(ready)
    server.tick_response.update(ready)
    return server


def test_ready_machine_clears_both_notice_files(agent_config: AgentConfig) -> None:
    """配对成功、拿到场次之后，桌面上那两个提示文件都必须自动消失。"""
    server = make_ready_server()
    provision(agent_config, server)
    agent = service(agent_config, server)
    pair_code_file(agent_config).write_text("482913", encoding="utf-8")
    waiting_file(agent_config).write_text("等待场次", encoding="utf-8")

    run_rounds(agent, 1)

    assert not pair_code_file(agent_config).exists()
    assert not waiting_file(agent_config).exists()
    credential = load_credential(agent_config.credential_path)
    assert credential is not None
    assert credential.state == STATE_READY
    assert credential.player_no == "S001"
    assert credential.contest_slug == "mock-1"


def test_ready_machine_scans_and_lists_files(agent_config: AgentConfig) -> None:
    """能干活了就该走正常路径：扫描 -> tick。"""
    code = agent_config.scan_roots[0]
    (code / "p1").mkdir(parents=True, exist_ok=True)
    (code / "p1" / "p1.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")

    server = make_ready_server()
    provision(agent_config, server)
    agent = service(agent_config, server)

    run_rounds(agent, 1)

    assert len(server.enroll_calls) == 1
    payload = server.tick_calls[0]
    assert payload["scan_complete"] is True
    # 默认 scan.prefix=none，所以上报路径里不带根目录名
    assert [entry["path"] for entry in payload["scan"]] == ["p1/p1.cpp"]


def test_ready_machine_that_is_unbound_again_falls_back_to_waiting(
    agent_config: AgentConfig,
) -> None:
    """中途被解绑（比如教师在场次里把这个人删了）不是故障，是状态变化。

    它必须退回"安静等待"，而不是先进指数退避、再当成凭据坏了去重新注册。
    """
    server = make_ready_server()
    provision(agent_config, server)
    agent = service(agent_config, server)
    # 第一轮正常，之后服务端改口说"这个人已经不在这场里了"
    server.tick_response.update(
        {"claimed": True, "bound": False, "pair_code": None, "reason": "还没有包含你的场次"}
    )

    run_rounds(agent, 2)

    credential = load_credential(agent_config.credential_path)
    assert credential is not None
    assert credential.state == STATE_WAITING
    assert waiting_file(agent_config).is_file()
    assert len(server.enroll_calls) == 1, "状态变化不该触发重新注册"


# --------------------------------------------------------------------------- #
# 403 与 401 的分工
# --------------------------------------------------------------------------- #


def unbound_error(code: str = "machine_unbound") -> UnboundError:
    return UnboundError(
        "tick 失败（HTTP 403 %s）这台机器还没有配对到人" % code,
        status=403,
        code=code,
        detail="这台机器还没有配对到人",
    )


def test_403_on_tick_does_not_re_enroll(agent_config: AgentConfig) -> None:
    """**403 绝不能清凭据。**

    403 的意思是"凭据有效，但还没有配对/无权访问"。把它当成凭据坏了去重新注册，
    会让服务端每次换一个新配对码 —— 教师刚读到的那个当场失效。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = unbound_error()

    run_rounds(agent, 3)

    assert len(server.enroll_calls) == 1, "403 不该触发重新注册"
    credential = load_credential(agent_config.credential_path)
    assert credential is not None, "403 不该删掉本地凭据"
    assert credential.token == "tok-1"
    assert credential.state == STATE_UNCLAIMED


def test_403_on_tick_keeps_showing_the_pair_code(agent_config: AgentConfig) -> None:
    """403 之后仍然要把配对码摆在桌面上 —— 那正是教师接下来要用的东西。"""
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = unbound_error()

    run_rounds(agent, 2)

    path = pair_code_file(agent_config)
    assert path.is_file()
    assert "482913" in path.read_text(encoding="utf-8")


def test_403_pairing_required_behaves_like_machine_unbound(
    agent_config: AgentConfig,
) -> None:
    """两个 code 都表示"还没配对"，处理必须一样。

    分支判断只能看 ``code``，不能看 ``detail`` —— 否则改一次文案就会静默失效。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = unbound_error("pairing_required")

    run_rounds(agent, 2)

    assert len(server.enroll_calls) == 1
    assert pair_code_file(agent_config).is_file()


def test_unknown_403_code_still_does_not_re_enroll(agent_config: AgentConfig) -> None:
    """403 里出现不认识的 code 时，保守做法仍是"不要重新注册"。

    docs/reference/protocol.md §0.2 是照状态码定性的：403 = 凭据有效。把凭据扔掉去换一个新的，是这里
    唯一会造成实际损失的"猜错"（配对码失效），所以宁可什么都不做。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = UnboundError("403 无权限", status=403, code="forbidden")

    run_rounds(agent, 2)

    assert len(server.enroll_calls) == 1
    credential = load_credential(agent_config.credential_path)
    assert credential is not None and credential.token == "tok-1"


def test_401_clears_the_token_and_waits_for_a_new_registration(
    agent_config: AgentConfig,
) -> None:
    """401 才是"凭据本身无效" —— 必须清掉本地凭据。

    但**服务不会自己重新注册**（统一密钥是 root 只读的，它读不到）：清掉之后
    它进入"等注册"状态，由 root 的注册单元（下次开机，或手工 start）再来一次。
    这一条守的就是真机事故：以前服务会去撞密钥 → 异常 → 退出 → 被 systemd
    反复重启，而注册单元从来没被跑过。
    """
    from syncoj_agent.main import REGISTRATION_POLL_SECONDS

    server = FakeServer()
    provision(agent_config, server)  # 装机时注册过一次
    agent = service(agent_config, server)
    server.tick_error = AuthError(
        "tick 失败（HTTP 401 unauthorized）凭据无效", status=401, code="unauthorized"
    )
    server.tick_error_times = 1

    delays = run_rounds(agent, 2)

    assert delays == [30.0, REGISTRATION_POLL_SECONDS], (
        "401 之后应当进入「等注册」的慢轮询，而不是退出或自己重注册"
    )
    assert len(server.enroll_calls) == 1, "服务不许自己注册"
    assert not agent_config.credential_path.exists(), "失效的凭据必须清掉"


def test_re_enroll_after_401_uses_the_same_machine_uuid(
    agent_config: AgentConfig,
) -> None:
    """重新注册靠 ``machine_uuid`` 认回同一台机器（这是快照还原后的自愈路径）。

    新契约下"重新注册"= 再跑一次注册单元（``--provision``），所以这里手工模拟
    第二次注册 —— 它必须带上和第一次一样的 machine_uuid。
    """
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = AuthError("401", status=401, code="token_expired")
    server.tick_error_times = 1

    run_rounds(agent, 1)
    assert not agent_config.credential_path.exists()

    # 注册单元再来一次（真机上由 systemd 拉起：开机，或手工 start）
    provision(agent_config, server)

    uuids = {call.get("machine_uuid") for call in server.enroll_calls}
    assert len(server.enroll_calls) == 2
    assert len(uuids) == 1 and None not in uuids


def test_enroll_always_carries_the_fingerprint_when_available(
    agent_config: AgentConfig,
) -> None:
    agent = make_agent(agent_config)
    agent.machine_fingerprint = "4c4c4544-0031-3010-8043-b7c04f4d4432"
    server = attach(agent, FakeServer())

    agent.ensure_credential(allow_enroll=True)  # 装机那条路

    assert server.enroll_calls[0]["machine_fingerprint"] == agent.machine_fingerprint
    assert server.enroll_calls[0]["machine_uuid"] == agent.machine_uuid


def test_enroll_never_sends_enroll_code(agent_config: AgentConfig) -> None:
    """每选手注册码那条链路已经被整个删除了 —— 报文里不该再出现它。"""
    agent = make_agent(agent_config)
    server = attach(agent, FakeServer())

    agent.ensure_credential(allow_enroll=True)  # 装机那条路

    assert "enroll_code" not in server.enroll_calls[0]
    assert set(server.enroll_calls[0]) >= {
        "bootstrap_key",
        "machine_id",
        "machine_uuid",
        "hostname",
        "agent_version",
        "os_info",
    }


# --------------------------------------------------------------------------- #
# 密钥错、限速
# --------------------------------------------------------------------------- #
#
# 这些错误现在只可能出现在**注册那条路**（``--provision``）上：常驻服务根本
# 不注册，所以它连密钥都不会去读。有限重试由注册单元自己兜（见
# ``install.render_enroll_unit``），Agent 这边一次只撞一次、把话说清楚就退出。


def test_bootstrap_key_rejection_fails_provision_without_hammering(
    agent_config: AgentConfig, capsys
) -> None:
    """密钥不对是**部署问题**：一次 ``--provision`` 只撞一次。

    以前是在服务循环里指数退避重试 —— 而现在服务压根不注册，重试是注册单元的
    事（有限次 + 打出手工步骤）。这里守住"一次注册只撞一次"，否则注册单元里
    再套一层循环会让退出码与日志都变得没法读。
    """
    from syncoj_agent.main import _run_provision

    agent = make_agent(agent_config)
    server = attach(agent, FakeServer())
    server.enroll_error = BootstrapKeyError(
        "注册失败（HTTP 403 bootstrap_key_revoked）已吊销",
        status=403,
        code="bootstrap_key_revoked",
    )

    code = _run_provision(ProvisionArgs(), agent_config, agent)

    assert code == 1
    assert len(server.enroll_calls) == 1, "一次注册只撞一次，不许自己重试刷屏"
    err = capsys.readouterr().err
    assert "已吊销" in err
    # 失败必须带"下一步怎么办"（现场最贵的成本是"失败了却一个字都没有"）
    assert "systemctl start algogauge-agent-enroll.service" in err


def test_rate_limit_is_reported_by_provision(
    agent_config: AgentConfig, capsys
) -> None:
    """429 的等待时间由服务端决定，但要**如实报出来**，并让它可重试。"""
    from syncoj_agent.main import _run_provision

    agent = make_agent(agent_config)
    server = attach(agent, FakeServer())
    server.enroll_error = RateLimited(
        "注册失败（HTTP 429 rate_limited）太快了",
        status=429,
        code="rate_limited",
        retry_after=17,
    )

    code = _run_provision(ProvisionArgs(), agent_config, agent)

    assert code == 1, "限速不是成功，但也绝不是「装坏了」"
    assert len(server.enroll_calls) == 1
    err = capsys.readouterr().err
    assert "17" in err and "限速" in err


def test_absurd_rate_limit_is_capped_locally(agent_config: AgentConfig, capsys) -> None:
    """服务端写错一个数量级（比如 86400）不该让运维按它的数字去等。"""
    from syncoj_agent.main import MAX_BACKOFF, _run_provision

    agent = make_agent(agent_config)
    server = attach(agent, FakeServer())
    server.enroll_error = RateLimited(
        "429", status=429, code="rate_limited", retry_after=86400
    )

    code = _run_provision(ProvisionArgs(), agent_config, agent)

    assert code == 1
    err = capsys.readouterr().err
    assert "%.0f" % MAX_BACKOFF in err, "报出来的等待时间没有本地封顶：%s" % err
    assert "86400" not in err


# --------------------------------------------------------------------------- #
# 注册时的凭据选择
# --------------------------------------------------------------------------- #


def test_missing_bootstrap_key_gives_an_actionable_error(
    agent_config: AgentConfig, workdir: Path
) -> None:
    """没有密钥时要说清"下一步该做什么"，而不是笼统地"注册失败"。"""
    from syncoj_agent.config import ConfigError
    from syncoj_agent.main import ENROLL_UNIT_NAME

    agent = make_agent(agent_config)
    agent_config.bootstrap_key_file = workdir / "nowhere.key"
    agent = Agent(agent_config)

    with pytest.raises(ConfigError) as excinfo:
        agent.ensure_credential(allow_enroll=True)

    message = str(excinfo.value)
    assert "统一密钥" in message
    assert ENROLL_UNIT_NAME in message
    assert "enroll_code" not in message, "已经不存在这条路了，别再提它"


def test_unreadable_bootstrap_key_explains_root_only(
    agent_config: AgentConfig, workdir: Path
) -> None:
    """密钥文件在但读不出来时，要说清"这是设计如此"。

    否则运维会去改权限 —— 而把那把钥匙开放给选手读，等于把"无限注册"
    的能力交出去。
    """
    agent = make_agent(agent_config)

    # 模拟"文件在但读不到"：read_bootstrap_key 返回空串
    import syncoj_agent.identity as identity_module

    original = identity_module.read_bootstrap_key
    identity_module.read_bootstrap_key = lambda path: ""  # type: ignore[assignment]
    try:
        from syncoj_agent.config import ConfigError

        with pytest.raises(ConfigError) as excinfo:
            agent.ensure_credential(allow_enroll=True)
        assert "root" in str(excinfo.value)
    finally:
        identity_module.read_bootstrap_key = original  # type: ignore[assignment]


def test_credential_from_another_server_is_not_reused(
    agent_config: AgentConfig,
) -> None:
    """换服务端之后旧凭据必须失效 —— 否则会拿着 A 的 token 去问 B。

    新契约下服务**不会自己重新注册**：它退回"等注册"，由注册单元（``--provision``）
    再换一份属于现在这个服务端的凭据。
    """
    from syncoj_agent.main import REGISTRATION_POLL_SECONDS

    save_credential(
        agent_config.credential_path,
        Credential(token="stale", server_url="https://other.example", claimed=True),
    )
    server = FakeServer()
    agent = service(agent_config, server)

    delays = run_rounds(agent, 1)

    assert server.enroll_calls == [], "服务不许自己注册"
    assert server.tick_calls == [], "没有可用凭据就不该 tick"
    assert delays == [REGISTRATION_POLL_SECONDS]

    # 注册单元再来一次之后，凭据属于当前这个服务端
    provision(agent_config, server)
    credential = load_credential(agent_config.credential_path)
    assert credential is not None
    assert credential.server_url == agent_config.base_url
    assert len(server.enroll_calls) == 1


def test_unclaimed_machine_hands_over_an_uninstall_token(agent_config: AgentConfig) -> None:
    """未配对的机器收到卸载授权也要转交给 root 管理单元。

    装错了、不该装的那台多半还没配对；以前只有正常路径读 ``uninstall_token``，
    未配对的机器收到令牌一直不动（systemd 245 冒烟实测）。
    """
    import json

    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_response["uninstall_token"] = "tok.en"

    run_rounds(agent, 1)

    request = agent_config.state_dir / "handoff" / "request.json"
    assert json.loads(request.read_text(encoding="utf-8")) == {
        "kind": "uninstall", "token": "tok.en",
    }


def test_provision_does_not_touch_the_desktop(agent_config: AgentConfig) -> None:
    """root 跑的注册不往选手桌面写：那里属选手，一个符号链接就能让 root 改写任意文件。"""
    server = FakeServer()
    agent = make_agent(agent_config)
    attach(agent, server)
    agent.touch_desktop = False

    agent.ensure_credential(allow_enroll=True)

    assert not pair_code_file(agent_config).exists()


def test_install_root_not_writable_reports_health_through_the_handoff(
    agent_config: AgentConfig, monkeypatch
) -> None:
    """真机上安装根属 root：回滚状态由 root 清，Agent 只递一份"平稳运行"的请求。"""
    import json

    from syncoj_agent import selfupdate as selfupdate_module
    from syncoj_agent.upgrade import UpgradeState, save_state

    agent_config.install_root = agent_config.state_dir.parent / "opt"
    agent_config.install_root.mkdir()
    save_state(agent_config.install_root, UpgradeState(version="2.0.0", previous="1.0.0"))
    agent = make_agent(agent_config)
    monkeypatch.setattr(selfupdate_module, "_writable", lambda root: False)
    monkeypatch.setattr(selfupdate_module, "current_release", lambda root: "2.0.0")

    request = agent_config.state_dir / "handoff" / "request.json"
    request.parent.mkdir(parents=True)
    request.write_text("{\"kind\": \"upgrade\"}", encoding="utf-8")
    agent._report_healthy()
    assert json.loads(request.read_text(encoding="utf-8")) == {"kind": "upgrade"}, "不覆盖别的请求"

    request.unlink()
    agent._report_healthy()
    assert json.loads(request.read_text(encoding="utf-8")) == {"kind": "healthy", "version": "2.0.0"}
    assert (agent_config.install_root / "upgrade-state.json").exists(), "Agent 自己不动 root 的状态"


def test_handoff_slot_is_not_overwritten_except_by_uninstall(agent_config: AgentConfig) -> None:
    """交接只有一个槽：升级 / 平稳报告不冲掉还没处理的请求；卸载可以冲掉它们。"""
    import json

    agent = make_agent(agent_config)
    request = agent_config.state_dir / "handoff" / "request.json"

    assert agent._write_handoff({"kind": "upgrade"}) is True
    assert agent._write_handoff({"kind": "healthy"}) is False
    assert json.loads(request.read_text(encoding="utf-8")) == {"kind": "upgrade"}

    assert agent._write_handoff({"kind": "uninstall", "token": "t"}, replace=True) is True
    assert json.loads(request.read_text(encoding="utf-8"))["kind"] == "uninstall"


def test_rounds_failing_on_the_network_still_count_as_healthy(agent_config: AgentConfig) -> None:
    """服务端没开时的那几轮也算"这一版跑得起来"：只数成功心跳的话，两次没有服务端的
    开机就会让启动守卫把好好的新版本回滚掉、并永久记进 rolled-back.json。"""
    from syncoj_agent.client import NetworkError
    from syncoj_agent.constants import HEALTHY_CYCLES_BEFORE_TRUST

    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = NetworkError("connection refused")
    reported = []
    agent._report_healthy = lambda: reported.append(True)  # type: ignore[assignment]
    agent._try_rediscover = lambda: None  # type: ignore[assignment]

    run_rounds(agent, HEALTHY_CYCLES_BEFORE_TRUST)

    assert reported, "连不上服务端的轮次也要算平稳"


def test_unexpected_crashes_do_not_count_as_healthy(agent_config: AgentConfig) -> None:
    server = FakeServer()
    provision(agent_config, server)
    agent = service(agent_config, server)
    server.tick_error = RuntimeError("新版本的 bug")
    reported = []
    agent._report_healthy = lambda: reported.append(True)  # type: ignore[assignment]

    run_rounds(agent, 5)

    assert not reported, "一跑就崩的版本不能被当成平稳"
