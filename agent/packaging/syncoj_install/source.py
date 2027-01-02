"""取安装包：本地、URL、从服务端。"""

from __future__ import annotations

import json
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from .bundle import _sha256_file
from .constants import INSTALL_BUNDLE_PATH, INSTALL_LEDGER_PATH, PUBLIC_KEY_FILENAME
from .discovery import discover, machine_id_hint
from .report import InstallError
from .rsa import _decode_signature, load_public_key, release_signing_message, verify_pkcs1v15_sha256


class SourceSteps:
    def _scratch_dir(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="syncoj-install-"))
        self._scratch.append(path)
        return path

    def fetch_bundle(self) -> Path:
        """把安装包弄到本地，返回路径。"""
        if self.options.bundle:
            return Path(self.options.bundle)

        if self.options.from_server:
            return self.fetch_from_server()

        if self.options.download_url:
            url = self.options.download_url
            target = self._scratch_dir() / "bundle.tar.gz"
            if self.report.dry_run:
                self.report.plan("从 %s 下载安装包" % url)
                return target
            self.report.plan("从 %s 下载安装包" % url)
            self._download(url, target)
            self.report.action("已下载 %s" % url)
            return target

        # --from-dir：直接用一个已经解开的目录（镜像预装时最方便）
        return Path(self.options.from_dir)

    def _download(self, url: str, target: Path) -> int:
        """下载到 ``target``，返回字节数。"""
        try:
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
                with open(str(target), "wb") as handle:
                    shutil.copyfileobj(response, handle, 1024 * 1024)
        except (urllib.error.URLError, OSError) as exc:
            raise InstallError("下载失败 %s: %s" % (url, exc))
        return target.stat().st_size

    def fetch_from_server(self) -> Path:
        """``--from-server``：从服务端直接拿当前可装机的那个版本。

        ## 鉴权取舍（这是有意选的，不是漏了）

        初次安装时机器手上**什么都没有** —— 没有 Agent、没有凭据，所以服务端那
        三个装机端点（``/api/v1/agent/install.json``、``/install/bundle``、
        ``/install/installer``）**不鉴权**。装完之后靠**配对**建立信任：机器注册
        上来是"待认领"状态，教师必须在管理界面把它绑到名单里的某个人，它才开始
        收代码、收文件、收成绩。

        ## 能验的都验上

        这一层的职责是把免费的检查全部做掉，并**如实报告做了哪些**：

        * **sha256 一定验**（对照服务端给的台账）。它挡的是传输损坏与"传了一半"。
          挡不住恶意服务端 —— 台账和包来自同一个未鉴权的地方，这是明摆着的。
        * **有发布公钥就再验签名**。那一步才真正挡住"有人替你换了一个包"：
          签名由发布私钥签，机器上用公钥验，中间人凑不出来。
          公钥可以来自 ``--public-key``，也可以来自已经装好的机器。
        * 两者都没有 → **明说未验签**，并把 sha256 打出来，供人跟服务端界面上那个
          对一遍。"装了但不知道装的是什么"比"装不上"更糟。
        """
        base = self._fetch_base_url()
        if self.report.dry_run:
            # 预览**不联网**（与 --check 同一条约定）：拿不到版本号就不显示它，
            # 而不是先去把台账拉下来 —— 那样"预览"会在服务端没起来时直接失败。
            self.report.plan("从 %s 取装机台账（当前已铺开的版本）" % base)
            self.report.plan("下载并校验 sha256" + ("与签名" if self.options.public_key else "（未给 --public-key，只能校验 sha256）"))
            return self._scratch_dir() / "bundle.tar.gz"

        ledger_url = "%s%s" % (base, INSTALL_LEDGER_PATH)
        self.report.plan("从 %s 取装机台账" % base)
        ledger = self._fetch_ledger(ledger_url)

        version = str(ledger.get("version") or "").strip()
        expected = str(ledger.get("sha256") or "").strip().lower()
        if not version or len(expected) != 64:
            raise InstallError("服务端给的装机台账不合法（version=%r sha256=%r）" % (version, expected))
        # 教师从界面上抄来的校验和是**更强**的证据（它不来自那台服务端），
        # 所以两边都要对得上，而不是"有一个就行"。
        given = (self.options.sha256 or "").strip().lower()
        if given and given != expected:
            raise InstallError(
                "服务端给的校验和与你给的 --sha256 不一致：\n"
                "  服务端: %s\n  你给的: %s\n"
                "这通常意味着中间有人改过（或者界面上的版本换了）。停下来是对的。" % (expected, given)
            )

        target = self._scratch_dir() / "bundle.tar.gz"
        bundle_path = str(ledger.get("bundle") or INSTALL_BUNDLE_PATH)
        url = bundle_path if bundle_path.startswith("http") else base + bundle_path
        size = self._download(url, target)
        self.report.action("已下载 Agent %s（%d 字节）" % (version, size))

        actual = _sha256_file(target)
        if actual != expected:
            raise InstallError(
                "下载下来的包和台账对不上：\n  台账: %s\n  实际: %s\n"
                "可能是传输损坏，也可能是中间有人改了包。" % (expected, actual)
            )
        self.report.note("sha256 校验通过: %s" % expected[:16])
        # 记下"台账已经验过"：安装包完整性到此为止已经确认过了，后面
        # `_verify_checksum` 不该再说"未提供 --sha256，跳过完整性校验" —— 那句话
        # 在现场把教师看糊涂了（明明刚验过），还会让人以为每次都得手抄校验和。
        self.ledger_sha256 = expected
        # 台账里可能带安装策略（键名与服务端冻结的一致）。整份留着，
        # 后面 `load_install_policy` 挑那三个键。
        self.ledger = ledger

        self._verify_signature_if_possible(ledger, expected)
        return target

    def _fetch_base_url(self) -> str:
        """``--from-server`` 该往哪个地址要包。

        只认两条：显式 ``--server``，或者**验得过签的**局域网发现。刻意**不接**
        :meth:`resolve_server_url` 里那条"退回 127.0.0.1"的兜底 —— 那条兜底会让人
        从一个不存在的本机服务端下载，而报错会是"下载失败"，指不到真正的原因。
        """
        if self.options.server:
            return self.options.server.rstrip("/")
        if self.options.public_key:
            key = load_public_key(self.options.public_key)
            if key is None:
                raise InstallError("--public-key 读不出来: %s" % self.options.public_key)
            outcome = discover(
                key,
                timeout=self.options.discover_timeout,
                machine_id=machine_id_hint(),
                targets=[self.options.discover_address] if self.options.discover_address else None,
            )
            if outcome.url:
                return outcome.url
            raise InstallError("没找到服务端：%s" % outcome.explain())
        raise InstallError(
            "用 --from-server 时必须给 --server，或者给 --public-key 让它去局域网里找：\n"
            "  sudo python3 install.py --from-server --server http://10.0.0.5:8000\n"
            "（不给公钥就没法验证局域网里那个应答是不是服务端发的，所以不接受"
            "「不给地址、盲信一个应答」。）"
        )

    def _fetch_ledger(self, url: str) -> dict:
        try:
            with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as exc:
            # 404 是"还没铺开任何版本"，不是网络问题 —— 把它和网络错误分开报，
            # 否则教师会去查网线，而真正要做的动作是在界面上点「铺开」。
            detail = ""
            try:
                detail = str(json.loads(exc.read().decode("utf-8")).get("detail") or "")
            except (ValueError, OSError):
                pass
            if exc.code == 404:
                raise InstallError("服务端说还没有可装机的版本：%s" % (detail or url))
            raise InstallError("取装机台账失败（HTTP %d）%s" % (exc.code, ("：" + detail) if detail else ""))
        except (urllib.error.URLError, OSError) as exc:
            raise InstallError("连不上服务端 %s: %s" % (url, exc))
        try:
            ledger = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise InstallError("装机台账不是合法 JSON: %s" % exc)
        if not isinstance(ledger, dict):
            raise InstallError("装机台账不是一个对象")
        return ledger

    def _verify_signature_if_possible(self, ledger: dict, sha256_hex: str) -> None:
        """有公钥就验签；没有就**明说没验**。"""
        signature = str(ledger.get("signature") or "").strip()
        key_path = self.options.public_key
        if not key_path:
            # 这一步在搬配置目录之前：老机器的信任锚还在旧目录里，不能当成没有
            folders = [self.config_dir, self.legacy_config_dir()]
            installed = [folder / PUBLIC_KEY_FILENAME for folder in folders if folder is not None]
            key_path = next((str(path) for path in installed if path.is_file()), None)
        if not key_path:
            self.report.warn(
                "包**未验签**：机器上没有发布公钥，只校验了 sha256（它来自同一台服务端，"
                "挡得住传输损坏、挡不住恶意服务端）"
            )
            self.report.note("要验签就加 --public-key <release-key.pub.json>；")
            self.report.note("抄下这个校验和，跟服务端「Agent 发布」页上那个对一遍：")
            self.report.note("  %s" % sha256_hex)
            return
        if not signature:
            self.report.warn("服务端没给签名，跳过验签（机器上有公钥却用不上）")
            return
        key = load_public_key(key_path)
        if key is None:
            self.report.warn("发布公钥读不出来（%s），跳过验签" % key_path)
            return
        raw = _decode_signature(signature)
        try:
            message = release_signing_message(
                str(ledger.get("version") or ""), sha256_hex, int(ledger.get("size") or 0)
            )
        except (TypeError, ValueError):
            message = None
        if raw is None or message is None or not verify_pkcs1v15_sha256(key, message, raw):
            raise InstallError(
                "**签名校验不通过** —— 这个包不是这台服务端的发布私钥签的。\n"
                "安装被中止。请核对：服务端是不是换过密钥、这个地址是不是你以为的那台。"
            )
        self.report.action("签名校验通过（key_id=%s）" % (ledger.get("key_id") or "?"))
