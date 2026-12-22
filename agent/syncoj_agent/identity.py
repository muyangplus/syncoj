"""身份：凭据与注册、配对码与桌面提示文件、云控配置、改派与解绑。"""

from __future__ import annotations

import logging
import socket
from pathlib import Path
from typing import Dict, Optional

from . import __version__
from .config import WAITING_FILE_NAME, ConfigError
from .constants import ENROLL_UNIT_NAME
from .policy import merge_policy
from .state import (
    STATE_READY,
    STATE_UNCLAIMED,
    STATE_WAITING,
    Credential,
    atomic_write_text,
    describe_os,
    load_credential,
    read_bootstrap_key,
    save_credential,
)

log = logging.getLogger("syncoj.agent")


def _read_desktop_text(path: Path) -> Optional[str]:
    """读桌面提示文件的现有内容；读不到（不存在/读不了/不是 UTF-8）返回 ``None``。

    ``None`` 一律当作"内容不一致" → 会触发重写。文件被人删掉正是靠这一条自愈的。
    """
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


class IdentitySteps:
    """``Agent`` 的一部分（见 ``main.py``），不单独使用。"""

    def _ensure_credential(self) -> Optional[Credential]:
        return self.ensure_credential()

    def ensure_credential(self, *, allow_enroll: bool = False) -> Optional[Credential]:
        """确保手上有一份可用凭据；没有就返回 ``None``（或按参数去注册）。

        **常驻服务永不自己注册**（``allow_enroll=False``，默认）：注册密钥是 root
        只读的，注册由 root 的 ``syncoj-agent-enroll.service`` 做一次。Agent 以
        选手身份跑，读不到密钥 —— 去撞它只会 ``PermissionError`` → 抛异常 → 退出
        → 被 systemd 反复重启，而**注册单元从来没被跑过**（真机上就是这么卡住的）。
        所以没凭据时返回 ``None``，由 :meth:`_wait_for_credential` 进入"等凭据"这个
        **正常状态**。

        ``--provision``（root 跑的那条路）传 ``allow_enroll=True`` —— 它才是唯一
        会注册的地方，缺密钥/读不到密钥在那里仍然是错误（那时它是 root，读不到
        就是真的配置错了）。

        公开名字（无下划线）是因为 ``--provision`` 也要用它 —— 装机时的 root
        一次性单元与常驻循环**必须走同一条凭据读取路径**，否则"装机时能注册、
        开机后认不出来"这类问题会以最难查的方式出现。
        """
        if self._credential is not None:
            return self._credential

        stored = load_credential(self.config.credential_path)
        if stored is not None and stored.server_url in ("", self.config.base_url):
            self._credential = stored
            self.client.set_token(stored.token)
            if stored.state == STATE_UNCLAIMED:
                log.info(
                    "这台机器还没配对到人（配对码 %s），等待认领", stored.pair_code
                )
            elif stored.state == STATE_WAITING:
                log.info(
                    "已配对给 %s，但当前没有包含本人的场次，等待开赛",
                    stored.player_no or "?",
                )
            else:
                log.info("使用已保存的凭据：选手 %s @ %s", stored.player_no, stored.contest_slug)
            return stored

        if not allow_enroll:
            return None

        return self._enroll()

    def _enroll(self) -> Credential:
        """注册。**只有一条路**：读镜像里那份 root 只读的统一密钥。

        没有「每选手注册码」那条路了 —— 它已经被"机器永久绑定名单条目"取代
        （见 docs/reference/protocol.md §1）。密钥缺失或读不出来时把下一步动作说清楚 ——
        而不是笼统地说"注册失败"。
        """
        key_path = self.config.bootstrap_key_file or "/etc/syncoj/bootstrap.key"
        bootstrap_key = read_bootstrap_key(self.config.bootstrap_key_file)
        if bootstrap_key is None:
            raise ConfigError(
                "找不到统一密钥文件 %s。\n"
                "  这台机器还没有注册过，而注册只有这一条路 —— 需要镜像里那份\n"
                "  root 只读的统一密钥（在服务端用 syncoj-server bootstrap-key issue 签发）：\n"
                "    sudo install -m 0600 -o root -g root <密钥文件> %s\n"
                "  装好之后重启 %s（它以 root 身份跑一次注册）。"
                % (key_path, key_path, ENROLL_UNIT_NAME)
            )
        if not bootstrap_key:
            raise ConfigError(
                "统一密钥文件 %s 存在但读不出来。\n"
                "Agent 以选手身份运行，读不到 root 只读的文件 —— 这是**设计如此**：\n"
                "密钥能注册整间机房，不该躺在学生读得到的地方。\n"
                "请交给装机时的 %s 去注册。"
                % (key_path, ENROLL_UNIT_NAME)
            )

        hostname = socket.gethostname()
        log.info("正在注册（machine_id=%s，machine_uuid=%s）", self.machine_id, self.machine_uuid)
        data = self.client.enroll(
            bootstrap_key=bootstrap_key,
            machine_id=self.machine_id,
            machine_uuid=self.machine_uuid,
            machine_fingerprint=self.machine_fingerprint,
            hostname=hostname,
            agent_version=__version__,
            os_info=describe_os(),
        )

        credential = Credential(
            token=data["token"],
            agent_id=int(data.get("agent_id") or 0),
            player_no=data.get("player_no") or "",
            contest_id=int(data.get("contest_id") or 0),
            contest_slug=data.get("contest_slug") or "",
            contest_name=data.get("contest_name", ""),
            machine_id=self.machine_id,
            server_url=self.config.base_url,
            claimed=bool(data.get("claimed", True)),
            bound=bool(data.get("bound", True)),
            pair_code=data.get("pair_code") or "",
        )
        # Credential.from_dict 里做过同一件事（未配对就不可能是"能干活"），
        # 这里直接构造对象绕过了它 —— 手工补上，免得后面各处都要再拼一次
        credential.bound = credential.bound and credential.claimed
        save_credential(self.config.credential_path, credential)
        self.client.set_token(credential.token)
        self._credential = credential

        config = data.get("config")
        if isinstance(config, dict):
            self.policy = merge_policy(config)

        reason = str(data.get("reason") or "")
        if credential.state == STATE_READY:
            log.info(
                "注册成功：选手 %s，场次 %s（agent_id=%d）",
                credential.player_no, credential.contest_slug, credential.agent_id,
            )
        elif credential.state == STATE_UNCLAIMED:
            # 未配对**不是失败**：这个 token 是有效的，只是还没有归属。
            # 把它当失败丢掉会导致下一轮重新注册，而服务端每次注册都会换一个
            # 新配对码 —— 教师刚在屏幕上读到的那个当场失效。
            log.warning(
                "这台机器还没有配对到人。配对码：%s\n"
                "请教师在管理界面「机器配对」里用这个码认领到人。",
                credential.pair_code or "（等服务端下发）",
            )
        else:
            log.warning("已配对给 %s，但当前场次里没有这个人：%s",
                        credential.player_no or "?", reason or "（服务端未说明）")

        # **无论哪一态**都要把桌面上的提示文件刷成对的：这次注册直接就是
        # "能干活"时（快照还原后重注册的常见结果），上一轮留下的「配对码.txt」
        # 必须消失 —— 否则下一个人看见会以为这台机器还没配对。
        self._sync_notice_files(credential, reason)
        return credential

    def _pair_code_path(self) -> Path:
        return self.config.deploy_root / self.config.pairing_file_name

    def _waiting_file_path(self) -> Path:
        return self.config.deploy_root / WAITING_FILE_NAME

    def _show_pair_code(self, code: str) -> None:
        """把配对码写到桌面上，并在日志里再说一遍。

        为什么要落到桌面：配对码的价值在于**被人在机器前读到**。日志要
        journalctl 才看得到，而教师是走到机器前看屏幕的 —— 桌面上一个
        「配对码.txt」是他最可能看见的东西，也是这个部署方式里唯一顺手的公示位。
        """
        if not self.config.pairing_show_on_desktop or not code:
            return
        path = self._pair_code_path()
        text = (
            "SyncOJ 配对码\n"
            "\n"
            "    %s\n"
            "\n"
            "把这串码告诉老师，或让老师在管理界面「机器配对」里输入它。\n"
            "配对成功后这个文件会自动消失。\n" % code
        )
        self._write_desktop_file(path, text, "配对码")

    def _write_waiting_file(self, reason: str) -> None:
        """写「等待场次.txt」。

        为什么需要这个中间状态：机器绑的是**人**，而"这场比赛有没有这个人"
        取决于那份名单有没有被应用到场次里。所以配对成功不等于马上能干活 ——
        说不出来的话，客户端只能猜，猜错的后果是它去扫一个用准考证号展开不出来的
        目录；而教师看到的是"这台机器就是不收代码"。
        """
        if not self.config.pairing_show_on_desktop:
            return
        path = self._waiting_file_path()
        text = (
            "SyncOJ 等待场次\n"
            "\n"
            "    %s\n"
            "\n"
            "这台机器已经配对好了，但当前场次里还没有你。\n"
            "请告诉老师，等老师把名单应用到场次里；之后这个文件会自动消失。\n"
            % (reason.strip() or "还没有包含你的场次")
        )
        self._write_desktop_file(path, text, "等待场次说明")

    def _write_desktop_file(self, path: Path, text: str, label: str) -> None:
        """把提示文件刷成 ``text``；**内容已经一致就什么都不做**。

        为什么还要"每轮都来"：教师可能刚开机才看桌面，而上一次写是在重启之前
        ——文件被删掉、被改坏、或被别的程序覆盖，都要能自己补回来。

        为什么"一致就不写"：以前是无条件重写，心跳改成 30 秒之后
        「等待场次.txt」会在 ``agent.log`` 里留下一天几千行"已写到…"，而日志
        4 MB 就轮转 —— 真正要看的"状态变化"会被这些"我还活着"冲掉。

        **自愈性质没丢**：文件被人删掉 = 读不到 = 内容不一致 → 下一轮自然补写。
        这条日志的价值在"状态（或内容）变了"，不在"进程还活着"。
        """
        if not self.touch_desktop:
            return
        try:
            if _read_desktop_text(path) == text:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, text, mode=0o644)
            log.info("%s 已写到 %s", label, path)
        except OSError as exc:
            # 写不进去不算致命：日志里还有一份，教师可以查日志
            log.warning("无法把%s写到 %s：%s（日志里还有一份）", label, path, exc)

    def _remove_desktop_file(self, path: Path, label: str) -> None:
        if not self.touch_desktop:
            return
        try:
            path.unlink()
            log.info("已删除%s %s", label, path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("无法删除%s %s：%s", label, path, exc)

    def clear_pair_code_file(self) -> None:
        """配对成功后把桌面上的那个文件删掉。

        留着它会让人以为还没配对 —— 下一个人走过来看见，就会去问老师，
        老师再查一遍，白折腾一轮。
        """
        self._remove_desktop_file(self._pair_code_path(), "配对码文件")

    def clear_waiting_file(self) -> None:
        """拿到场次之后把「等待场次.txt」删掉。理由同上。"""
        self._remove_desktop_file(self._waiting_file_path(), "等待场次文件")

    def _show_state_files(self, credential: Credential, reason: str = "") -> None:
        """按当前三态把桌面上的提示文件刷成对的。

        **每轮都来核对一遍**（不只是状态变化时）：教师可能刚开机才来看，文件
        可能在上次写完之后被删掉/被改坏 —— 那都要能补回来。但**内容一致就不写、
        也不记日志**（判据在 :meth:`_write_desktop_file`）：心跳 30 秒一轮，
        无条件重写会把 agent.log 刷满。无关的文件也要清掉 ——
        「配对码.txt」和「等待场次.txt」同时躺在桌面上，谁也不知道该信哪个。

        ``reason`` 是服务端给的那句话，直接写进「等待场次.txt」：**只有服务端
        知道为什么**（"这场没有你"还是"名单还没应用"），客户端猜不出来。
        """
        if credential.state == STATE_UNCLAIMED:
            self.clear_waiting_file()
            if credential.pair_code:
                self._show_pair_code(credential.pair_code)
        elif credential.state == STATE_WAITING:
            self.clear_pair_code_file()
            self._write_waiting_file(reason)
        else:
            self.clear_pair_code_file()
            self.clear_waiting_file()

    def _sync_notice_files(self, credential: Credential, reason: str = "") -> None:
        """状态**变化**时把桌面上的提示文件刷成对的，并留一条审计事件。

        只在变化时做：每轮都去 unlink 是每两秒两次系统调用，而它要防的那件事
        （桌面上留着一个已经作废的提示文件）只在状态刚变的那一瞬间才会出现。
        """
        if self._last_state == credential.state:
            return
        self._note_state(credential, reason)
        self._show_state_files(credential, reason)

    def _note_state(self, credential: Credential, reason: str = "") -> str:
        """状态变化时留一条审计事件，返回新状态。

        **只在变化时报**：这一轮的 tick 每 2~60 秒就可能来一次，每轮报一条会让
        事件列表全是噪音，而它本来是给"出事了"用的。
        """
        state = credential.state
        if state == self._last_state:
            return state
        previous, self._last_state = self._last_state, state
        log.info("机器状态：%s -> %s", previous or "（启动）", state)
        if state == STATE_UNCLAIMED:
            self._emit(
                "info", "pairing_required",
                "这台机器还没有配对到人，配对码：%s" % (credential.pair_code or "?"),
                {"pair_code": credential.pair_code},
            )
        elif state == STATE_WAITING:
            message = reason.strip() or "已配对，但当前没有包含本人的场次"
            self._emit("info", "pairing_wait", message)
        return state

    def _apply_cloud_config(self, remote_config: Dict[str, object]) -> bool:
        """套用服务端下发的云控配置；扫描或下发目录变了时返回 True（本轮余下的事跳过）。"""
        remote = remote_config.get("machine")
        if not isinstance(remote, dict):
            return False  # 旧服务端不发这一段：维持现状
        # 先按新值算一遍有没有变：提示文件要趁还知道旧位置时删掉
        values, _ = self.cloud.resolve(remote)
        if any(
            getattr(self.config, name) != values[name]
            for name in ("deploy_root", "pairing_file_name", "pairing_show_on_desktop")
        ):
            self.clear_pair_code_file()
            self.clear_waiting_file()
            self._last_state = None  # 下次按新位置重新写
        changed, problems = self.cloud.apply(remote)
        self.cloud.save(remote)
        self._emit_on_change(
            "warning", "cloud_config_rejected", "\n".join(problems) if problems else None,
            "云控配置有 %d 项不能用，已用本机的值：%s" % (len(problems), "；".join(problems)),
        )
        if not changed:
            return False
        log.info("云控配置已生效：%s", "、".join(changed))
        self._emit("info", "cloud_config_applied", "云控配置已生效：%s" % "、".join(changed))
        if not {"scan_roots", "scan_prefix", "deploy_root"} & set(changed):
            return False
        self._roots_ready = False
        self._roots = []
        self._roots_identity = None
        self._local_paths = {}
        return True

    def _identity_changed(self, tick: Dict[str, object]) -> bool:
        """服务端解析出的身份与扫描根所用的身份不同 → 重置扫描根，跳过本轮余下的事。

        曾经 READY→READY 时根本不接新身份：机器被改派（S001 → S002）或者两场之间
        不重启，``_ensure_roots`` 的缓存让它一直扫 ``桌面/S001``、却以 S002 的身份
        上传 —— S001 的代码进了 S002 的 ``source/``，S002 自己的一份也收不上来。

        这一轮的上传与下载都跳过：服务端算 ``need_upload`` 用的是上一个人的扫描
        （它也会因 ``scanned_for`` 对不上而拒收对账，见服务端 tick）。下一轮按新身份
        重新展开扫描根、重新扫。
        """
        player_no = str(tick.get("player_no") or "")
        contest_slug = str(tick.get("contest_slug") or "")
        if not player_no or self._roots_identity is None:
            return False
        if (player_no, contest_slug) == self._roots_identity:
            return False
        old_player, old_contest = self._roots_identity
        log.warning(
            "身份已变化（%s/%s → %s/%s），重新计算扫描目录",
            old_contest or "-", old_player, contest_slug or "-", player_no,
        )
        self._emit(
            "info", "identity_changed",
            "身份变化：%s/%s → %s/%s，扫描目录已重算" % (
                old_contest or "-", old_player, contest_slug or "-", player_no,
            ),
        )
        self._adopt_identity(tick)
        self._roots_ready = False
        self._roots = []
        self._roots_identity = None
        self._local_paths = {}
        # 哈希缓存按扫描根下的相对路径记：换了根，同名同大小同 mtime 的文件会拿到
        # 上一个人那份的指纹
        self.cache.prune_to(set())
        return True

    def _adopt_identity(self, data: Dict[str, object]) -> Credential:
        """从 tick 响应里接住当前状态以及随之而来的身份。

        服务端把身份放在每次 tick 的响应里，而不是要求 Agent 再 enroll 一次 ——
        少一次可能失败的网络往返，也不会多刷一条注册审计。

        三种状态都走这里：服务端才是权威，它说"现在还没配对"那就还没配对。
        """
        credential = self._credential
        if credential is None:  # pragma: no cover - 调用方已经确保
            return credential  # type: ignore[return-value]

        credential.claimed = bool(data.get("claimed", True))
        credential.bound = bool(data.get("bound", True)) and credential.claimed
        credential.player_no = str(data.get("player_no") or "")
        credential.contest_slug = str(data.get("contest_slug") or "")
        credential.contest_id = int(data.get("contest_id") or 0)
        credential.contest_name = str(data.get("contest_name") or "")
        # 未配对时服务端可能每轮都带一个新码回来（旧的可能已过期），接住它
        credential.pair_code = str(data.get("pair_code") or "")
        save_credential(self.config.credential_path, credential)

        self._note_state(credential, str(data.get("reason") or ""))
        self._show_state_files(credential, str(data.get("reason") or ""))
        return credential

    def _mark_unbound(self, reason: str) -> None:
        """服务端说"这台机器还没配对到人"时，把本地状态同步过去。

        服务端是权威。不同步的话，我们会继续扫一个用准考证号展开不出来的目录，
        每一轮都失败 —— 看起来像"Agent 坏了"，其实是本地状态没跟上服务端。
        """
        credential = self._credential
        if credential is None:  # pragma: no cover - 调用方已经确保
            return
        credential.claimed = False
        credential.bound = False
        save_credential(self.config.credential_path, credential)
        self._note_state(credential, reason)
        self._show_state_files(credential)

    def _forget_credential(self, reason: str) -> None:
        """凭据被服务端拒绝时清空本地凭据，**回到"等注册"状态**。

        **服务不会自己重新注册**：注册密钥是 root 只读的，注册只由
        :data:`ENROLL_UNIT_NAME` 那条 root 一次性单元做（见
        :meth:`ensure_credential`）。所以清掉之后的下一步是把那个单元再跑一次
        —— 它每次开机都会跑（``WantedBy=multi-user.target``），也可以马上手工
        触发。日志里必须说清这一步，否则现场只看到"凭据失效"，然后机器一直不出现。
        """
        log.warning(
            "凭据被服务端拒绝（%s），已清除本地凭据，回到等待注册状态。\n"
            "  Agent 自己不会重新注册（注册密钥 root 只读）；请让注册单元再跑一次：\n"
            "  systemctl reset-failed %s; systemctl start %s（下次开机也会自动重试）",
            reason,
            ENROLL_UNIT_NAME,
            ENROLL_UNIT_NAME,
        )
        self._credential = None
        self._registration_logged = False
        self.client.set_token(None)
        self._roots_ready = False
        self._roots = []
        self._roots_identity = None
        # 把状态记忆也清掉：重新注册之后可能直接就是另一态，
        # 不清的话"未配对 -> 未配对"这种变化会被当成没变化，审计事件就不报了
        self._last_state = None
        try:
            self.config.credential_path.unlink()
        except OSError:
            pass
