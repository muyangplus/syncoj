#!/bin/bash
# 算衡评测机一键安装（Linux + systemd，§12.10）。服务端 GET /judge/install.sh 发出。
#
#   curl -fsSL http://<服务端管理端口>/judge/install.sh | sudo bash -s -- <评测机令牌>
#
# 可选参数（放在令牌后面）：
#   --server URL      服务端管理端口地址（默认：发这个脚本的那台服务端）
#   --backend NAME    isolate / rlimit（默认：装了 isolate 用 isolate，否则 rlimit）
#   --run-as USER     rlimit 后端下选手程序的运行账号（默认 syncoj-judge-run）
#   --slots N         同时评几个任务（默认 1）
#   --yes             没有 isolate 时不询问，直接用 rlimit
#
# 幂等：重复运行 = 换令牌 / 换参数 / 升级评测机程序，然后重启服务。
#
# 0.17.0 之前装的机器，目录名是 syncoj-judge：重跑时搬到新目录，新的跑稳了才删旧的，起不来就退回去。
# 服务端有场次在进行时不搬，照旧装在旧目录。
#
# 装到：
#   /opt/algogauge-judge/algogauge-judge.pyz  评测机程序（服务端按需打包的 zipapp，只用标准库）
#   /opt/algogauge-judge/uninstall.sh      卸载脚本（root 所有，0755）：sudo /opt/algogauge-judge/uninstall.sh
#   /opt/algogauge-judge/install.json      安装方式（评测机远程卸载时据此清理自己）
#   /etc/algogauge-judge/token                令牌（0600）
#   /var/cache/algogauge-judge             数据包缓存
#   /etc/systemd/system/algogauge-judge.service
#   /etc/systemd/system/algogauge-judge-setup.{path,service}
#                                          环境管理（§12.22）：评测机写了标记才以 root 安装 / 更新 / 卸载编译环境

set -euo pipefail

# 服务端发脚本时换成自己的地址与评测机程序的 sha256；从仓库里直接跑时占位符原样留着，视为没有
EMBEDDED_SERVER="__ALGOGAUGE_SERVER__"
PYZ_SHA256="__ALGOGAUGE_PYZ_SHA256__"
case "$EMBEDDED_SERVER" in __ALGOGAUGE_*__) EMBEDDED_SERVER="" ;; esac
case "$PYZ_SHA256" in __ALGOGAUGE_*__) PYZ_SHA256="" ;; esac
# 服务端有场次在进行（或马上开始）时改成 1
CONTEST_RUNNING=0

SERVICE=algogauge-judge
# 0.15.0 之前的服务名与程序文件名（ADR-0025）：重跑时停掉、删掉。账号不改名
LEGACY=syncoj-judge
# 0.17.0 之前的目录（ADR-0026、ADR-0027）：新服务跑稳后删掉
LEGACY_CONF_DIR=/etc/syncoj-judge
LEGACY_INSTALL_DIR=/opt/syncoj-judge
LEGACY_CACHE_DIR=/var/cache/syncoj-judge
LEGACY_ENV_DIR=/usr/local/lib/syncoj-judge
ACCOUNT=syncoj-judge
INSTALL_DIR=/opt/algogauge-judge
CONF_DIR=/etc/algogauge-judge
UNIT=/etc/systemd/system/$SERVICE.service
CACHE_DIR=/var/cache/algogauge-judge
ENV_DIR=/usr/local/lib/algogauge-judge
KOTLIN_LINK=/usr/local/bin/kotlinc
SETUP_UNIT=/etc/systemd/system/$SERVICE-setup

TOKEN=""
SERVER="$EMBEDDED_SERVER"
BACKEND=""
RUN_AS=""
SLOTS=1
YES=0

die() { echo "错误：$*" >&2; exit 1; }
say() { echo "==> $*"; }
warn() { echo "!!  $*" >&2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER="${2:-}"; shift 2 ;;
        --backend) BACKEND="${2:-}"; shift 2 ;;
        --run-as) RUN_AS="${2:-}"; shift 2 ;;
        --slots) SLOTS="${2:-}"; shift 2 ;;
        --yes|-y) YES=1; shift ;;
        --token) TOKEN="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,20p' "$0" 2>/dev/null || true; exit 0 ;;
        # 令牌是 base64url，可能以 - 开头：不认识的参数先当令牌收下，下面按形状与长度把关
        *) [ -z "$TOKEN" ] || die "多了一个参数：$1"; TOKEN="$1"; shift ;;
    esac
done

[ -n "$TOKEN" ] || die "缺少评测机令牌：curl ... | sudo bash -s -- <令牌>"
case "$TOKEN" in *[!A-Za-z0-9_-]*) die "令牌只含字母、数字、- 和 _（抄错了？）" ;; esac
[ "${#TOKEN}" -ge 32 ] || die "令牌太短（抄漏了？或者参数写错了：$TOKEN）"
[ -n "$SERVER" ] || die "缺少服务端地址：加 --server http://<服务端>:8000"
SERVER="${SERVER%/}"
case "$SLOTS" in ''|*[!0-9]*) die "--slots 要是正整数" ;; esac
[ "$SLOTS" -ge 1 ] || die "--slots 要是正整数"
[ "$(id -u)" -eq 0 ] || die "需要 root：在命令前加 sudo"
command -v systemctl >/dev/null 2>&1 || die "没有 systemd（systemctl）；请手动运行 algogauge-judge"

PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] || die "没有 python3（需要 3.8 或更新）"
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 8) else 1)' \
    || die "python3 版本太旧（$("$PYTHON" -V 2>&1)），需要 3.8 或更新"

if ! command -v g++ >/dev/null 2>&1; then
    warn "没有 g++：装好之前不领任务。到管理端「评测」→「环境管理」里装"
fi

# ---- 沙箱后端 ----
if [ -z "$BACKEND" ]; then
    if command -v isolate >/dev/null 2>&1; then
        BACKEND=isolate
    else
        warn "没有找到 isolate（https://github.com/ioi/isolate）"
        warn "rlimit 后端不隔离网络与文件系统，结果标记为「不隔离」"
        if [ "$YES" -ne 1 ]; then
            if [ -r /dev/tty ]; then
                printf '用 rlimit 后端继续安装？[y/N] ' >/dev/tty
                read -r answer </dev/tty || answer=""
                case "$answer" in y|Y|yes|YES) ;; *) die "已取消；装好 isolate 后重跑，或加 --yes 用 rlimit" ;; esac
            else
                die "没有 isolate；加 --yes 用 rlimit 后端，或先装 isolate"
            fi
        fi
        BACKEND=rlimit
    fi
fi
case "$BACKEND" in
    isolate) command -v isolate >/dev/null 2>&1 || die "--backend isolate 但没有找到 isolate" ;;
    rlimit) ;;
    *) die "Linux 上的后端只有 isolate / rlimit（收到 $BACKEND）" ;;
esac
if [ "$BACKEND" != isolate ] && [ "$SLOTS" -gt 1 ]; then
    die "--slots 大于 1 只能用 isolate（rlimit 的并发任务共用一个运行账号，能互相读写）"
fi

# ---- 搬不搬目录 ----
UNIT_DIR=/etc/systemd/system
# 现有的单元还指着旧目录 = 旧的正在用；只剩目录没人指着 = 上次没删干净，这次顺手删
LEGACY_IN_USE=0
grep -qs "$LEGACY_INSTALL_DIR/" "$UNIT" "$UNIT_DIR/$LEGACY.service" && LEGACY_IN_USE=1
MOVING=0
if [ "$LEGACY_IN_USE" -eq 1 ]; then
    stay=""
    need_kb="$(du -skc "$LEGACY_INSTALL_DIR" "$LEGACY_CACHE_DIR" "$LEGACY_ENV_DIR" 2>/dev/null | tail -n 1 | cut -f1)"
    for parent in /opt /var/cache /usr/local; do
        free_kb="$(df -Pk "$parent" 2>/dev/null | awk 'NR == 2 { print $4 }')"
        [ "${free_kb:-0}" -gt "$((${need_kb:-0} + 65536))" ] || stay="$parent 空间不够"
    done
    [ "$CONTEST_RUNNING" -eq 0 ] || stay="服务端有场次正在进行"
    if [ -n "$stay" ]; then
        warn "$stay：这次仍装在旧目录 $LEGACY_INSTALL_DIR，以后再跑一次安装命令就会搬"
        INSTALL_DIR="$LEGACY_INSTALL_DIR"
        CACHE_DIR="$LEGACY_CACHE_DIR"
        ENV_DIR="$LEGACY_ENV_DIR"
    else
        MOVING=1
    fi
fi

# ---- 账号 ----
NOLOGIN="$(command -v nologin || echo /usr/sbin/nologin)"
ensure_account() {
    if ! id "$1" >/dev/null 2>&1; then
        useradd --system --no-create-home --home-dir /nonexistent --shell "$NOLOGIN" "$1"
        say "已建账号 $1"
    fi
}
ensure_account "$ACCOUNT"
if [ "$BACKEND" = rlimit ]; then
    # rlimit 后端要切换账号运行选手程序，服务本身以 root 跑，选手程序换成一个专用的低权限账号
    if [ -z "$RUN_AS" ]; then
        RUN_AS=syncoj-judge-run
        ensure_account "$RUN_AS"
    fi
    id "$RUN_AS" >/dev/null 2>&1 || die "--run-as 账号不存在：$RUN_AS"
    SERVICE_USER=root
else
    SERVICE_USER="$ACCOUNT"
fi

# ---- 程序 ----
mkdir -p "$INSTALL_DIR" "$CONF_DIR"
# umask 0 下 mkdir 出来是 0777：这两个目录里放着以 root 执行的卸载脚本与令牌，收紧
chown root:root "$INSTALL_DIR" "$CONF_DIR"
chmod 0755 "$INSTALL_DIR" "$CONF_DIR"
TMP="$(mktemp "$INSTALL_DIR/.algogauge-judge.pyz.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
say "下载评测机程序：$SERVER/judge/worker.pyz"
if command -v curl >/dev/null 2>&1; then
    curl -fsSL --noproxy '*' -o "$TMP" "$SERVER/judge/worker.pyz" || die "下载失败：$SERVER/judge/worker.pyz"
elif command -v wget >/dev/null 2>&1; then
    wget -q --no-proxy -O "$TMP" "$SERVER/judge/worker.pyz" || die "下载失败：$SERVER/judge/worker.pyz"
else
    die "没有 curl 也没有 wget"
fi
if [ -n "$PYZ_SHA256" ] && command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$TMP" | cut -d' ' -f1)"
    if [ "$actual" != "$PYZ_SHA256" ]; then
        rm -f "$TMP"
        die "评测机程序的 sha256 与脚本里记的不同（$actual）：下载被篡改，或服务端刚升级过 —— 重新复制安装命令再跑"
    fi
fi
"$PYTHON" "$TMP" --help >/dev/null || die "下载的评测机程序跑不起来"
chmod 0755 "$TMP"
mv -f "$TMP" "$INSTALL_DIR/algogauge-judge.pyz"
trap - EXIT

# ---- 卸载脚本与安装清单 ----
# 卸载脚本由服务端发脚本时嵌进下面的 heredoc；从仓库里直接跑时占位符原样留着，取旁边那份
write_uninstaller() {
    cat > "$1" <<'ALGOGAUGE_UNINSTALL_EOF'
__ALGOGAUGE_UNINSTALL_SH__
ALGOGAUGE_UNINSTALL_EOF
}
UNINSTALL_TMP="$(mktemp "$INSTALL_DIR/.uninstall.sh.XXXXXX")"
trap 'rm -f "$UNINSTALL_TMP"' EXIT
write_uninstaller "$UNINSTALL_TMP"
if grep -qx '__ALGOGAUGE_UNINSTALL''_SH__' "$UNINSTALL_TMP"; then
    LOCAL_UNINSTALLER="$(dirname "$0")/uninstall.sh"
    [ -f "$LOCAL_UNINSTALLER" ] || die "缺少卸载脚本（从服务端下载 install.sh 再跑）"
    cat "$LOCAL_UNINSTALLER" > "$UNINSTALL_TMP"
fi
bash -n "$UNINSTALL_TMP" || die "卸载脚本语法不对"
chown root:root "$UNINSTALL_TMP"
chmod 0755 "$UNINSTALL_TMP"
mv -f "$UNINSTALL_TMP" "$INSTALL_DIR/uninstall.sh"
trap - EXIT
MARKER="$CACHE_DIR/.uninstall-requested"
SETUP_MARKER="$CACHE_DIR/.setup-requested"
cat > "$INSTALL_DIR/install.json" <<EOF
{"kind": "systemd", "service": "$SERVICE", "marker": "$MARKER", "setup_marker": "$SETUP_MARKER",
 "paths": ["$INSTALL_DIR", "$CONF_DIR", "$CACHE_DIR", "$UNIT", "$SETUP_UNIT.path", "$SETUP_UNIT.service"],
 "accounts": ["$ACCOUNT", "syncoj-judge-run"]}
EOF
chown root:root "$INSTALL_DIR/install.json"
chmod 0644 "$INSTALL_DIR/install.json"
# 重装：上一次远程卸载没做完留下的标记会让新服务一起来就退出，清掉
rm -f "$MARKER" "$SETUP_MARKER"

# ---- 令牌 ----
umask 077
printf '%s\n' "$TOKEN" > "$CONF_DIR/token"
chown "$SERVICE_USER" "$CONF_DIR/token"
chmod 0600 "$CONF_DIR/token"

# ---- 从旧目录搬过来 ----
# 顺序：停旧的 → 复制 → 新单元写好并启用 → 停用旧单元 → 新的跑稳了才删旧目录。
# 断电在哪一步，启用着的单元都指着一个完整的目录
SAVED=""
# 一个文件先写好再改名换上去：断电时不会留下半个单元
put_unit() { cat > "$1.new"; chmod 0644 "$1.new"; mv -f "$1.new" "$1"; }
unit_names() { printf '%s\n' "$SERVICE-setup.path" "$SERVICE-setup.service" "$SERVICE.service" \
    "$LEGACY-setup.path" "$LEGACY-setup.service" "$LEGACY.service"; }
stop_units() {
    for name in $(unit_names); do
        [ ! -e "$UNIT_DIR/$name" ] || systemctl stop "$name" >/dev/null 2>&1 || true
    done
}
roll_back() {
    code=$?
    trap - EXIT INT TERM
    [ "$code" -ne 0 ] || code=1
    warn "没有装成：退回旧目录 $LEGACY_INSTALL_DIR"
    set +e
    # systemd 正在关机时连不上它：什么都别动，启用着的单元指着的目录是完整的，开机后照样跑
    systemctl daemon-reload || { sleep 2; systemctl daemon-reload; } || exit "$code"
    stop_units
    # 先把旧单元放回去、启用，再删新的：断在中间也有一个能开机启动的
    for dropin in "$SAVED/units"/*.d; do
        [ ! -d "$dropin" ] || cp -a "$dropin" "$UNIT_DIR/"
    done
    for name in $(unit_names); do
        [ ! -e "$SAVED/units/$name" ] || put_unit "$UNIT_DIR/$name" < "$SAVED/units/$name"
    done
    if [ -L "$SAVED/kotlinc" ]; then rm -f "$KOTLIN_LINK"; cp -a "$SAVED/kotlinc" "$KOTLIN_LINK"; fi
    systemctl daemon-reload
    while read -r name; do
        systemctl enable "$name" >/dev/null 2>&1 || { warn "启用 $name 失败，新旧目录都留着"; exit "$code"; }
    done < "$SAVED/enabled"
    for name in $(unit_names); do
        if [ -e "$UNIT_DIR/$name" ] && [ ! -e "$SAVED/units/$name" ]; then
            systemctl disable "$name" >/dev/null 2>&1
            rm -f "$UNIT_DIR/$name"
        fi
    done
    for name in "$SERVICE" "$LEGACY"; do
        [ -d "$SAVED/units/$name.service.d" ] || rm -rf "$UNIT_DIR/$name.service.d"
    done
    systemctl daemon-reload
    for name in "$SERVICE-setup.path" "$LEGACY-setup.path" "$SERVICE.service" "$LEGACY.service"; do
        [ ! -e "$SAVED/units/$name" ] || systemctl start "$name"
    done
    rm -rf "$INSTALL_DIR" "$CACHE_DIR" "$ENV_DIR" "$SAVED"
    [ ! -f "$LEGACY_CONF_DIR/token" ] || rm -rf "$CONF_DIR"
    warn "已退回旧目录，评测机照原来的样子运行"
    exit "$code"
}
if [ "$MOVING" -eq 1 ]; then
    say "把 $LEGACY_INSTALL_DIR 搬到 $INSTALL_DIR（评完手上的任务再停）"
    rm -rf /var/tmp/algogauge-judge-move.*  # 上次断电留下的
    SAVED="$(mktemp -d /var/tmp/algogauge-judge-move.XXXXXX)"
    mkdir "$SAVED/units"
    : > "$SAVED/enabled"
    for name in $(unit_names); do
        [ -e "$UNIT_DIR/$name" ] || continue
        cp -a "$UNIT_DIR/$name" "$SAVED/units/"
        if systemctl is-enabled --quiet "$name" 2>/dev/null; then echo "$name" >> "$SAVED/enabled"; fi
    done
    for name in "$SERVICE" "$LEGACY"; do
        [ ! -d "$UNIT_DIR/$name.service.d" ] || cp -a "$UNIT_DIR/$name.service.d" "$SAVED/units/"
    done
    [ ! -L "$KOTLIN_LINK" ] || cp -a "$KOTLIN_LINK" "$SAVED/kotlinc"
    trap roll_back EXIT INT TERM
    # 上一次远程卸载没做完留下的标记：停旧服务时它会让旧目录被整个删掉
    rm -f "$LEGACY_CACHE_DIR/.uninstall-requested" "$LEGACY_CACHE_DIR/.setup-requested"
    stop_units
    # 环境管理的记录（装过什么）跟着走；程序、卸载脚本、安装清单上面已经写了新的
    for path in "$LEGACY_INSTALL_DIR"/*.json; do
        [ ! -f "$path" ] || [ "$(basename "$path")" = install.json ] || cp -a "$path" "$INSTALL_DIR/"
    done
    [ ! -d "$LEGACY_CACHE_DIR" ] || { rm -rf "$CACHE_DIR"; cp -a "$LEGACY_CACHE_DIR" "$CACHE_DIR"; }
    if [ -d "$LEGACY_ENV_DIR" ]; then
        rm -rf "$ENV_DIR"
        cp -a "$LEGACY_ENV_DIR" "$ENV_DIR"
        case "$(readlink "$KOTLIN_LINK" 2>/dev/null)" in
            "$LEGACY_ENV_DIR"/*) ln -sfn "$ENV_DIR/kotlinc/bin/kotlinc" "$KOTLIN_LINK" ;;
        esac
    fi
    sync
fi

# ---- 服务 ----
ARGS="--server $SERVER --token-file $CONF_DIR/token --backend $BACKEND --slots $SLOTS --cache-dir $CACHE_DIR"
ARGS="$ARGS --install-manifest $INSTALL_DIR/install.json"
[ "$BACKEND" = rlimit ] && ARGS="$ARGS --run-as $RUN_AS"
put_unit "$UNIT" <<EOF
[Unit]
Description=AlgoGauge judge worker
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
ExecStart=$PYTHON $INSTALL_DIR/algogauge-judge.pyz $ARGS
CacheDirectory=$(basename "$CACHE_DIR")
# 远程卸载（§12.10）：评测机告别后写标记、以 0 退出；这里以 root（+）看到标记就脱离本单元卸载。
# 没有标记时什么都不做（平常的停止 / 重启照常）
ExecStopPost=+$INSTALL_DIR/uninstall.sh --if-requested
# 停止（systemctl stop / 管理端「停止」）= 评完手上的任务再退出
KillMode=mixed
TimeoutStopSec=300
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
# 环境管理：评测机没有权限装软件，只写标记；装什么、从哪下载由这份 root 所有的程序决定，标记里只认几个固定的名字
put_unit "$SETUP_UNIT.service" <<EOF
[Unit]
Description=AlgoGauge judge environment setup

[Service]
Type=oneshot
ExecStart=$PYTHON -I $INSTALL_DIR/algogauge-judge.pyz setup-env --requested $SETUP_MARKER
TimeoutStartSec=2h
EOF
put_unit "$SETUP_UNIT.path" <<EOF
[Unit]
Description=AlgoGauge judge environment setup request

[Path]
PathExists=$SETUP_MARKER

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
# 先启用新的再停用旧的：两步之间断电，开机后仍有一个评测机
systemctl enable "$SERVICE-setup.path" "$SERVICE" >/dev/null 2>&1
# 旧名字的单元：两套同时在跑会用同一个令牌抢任务。现场改过的覆盖片段（systemctl edit）跟着过来
if [ -e "/etc/systemd/system/$LEGACY.service" ] || [ -e "/etc/systemd/system/$LEGACY-setup.path" ]; then
    say "停掉旧服务 $LEGACY（评完手上的任务再退出），换成 $SERVICE"
    systemctl disable --now "$LEGACY-setup.path" >/dev/null 2>&1 || true
    systemctl stop "$LEGACY-setup.service" >/dev/null 2>&1 || true
    systemctl disable --now "$LEGACY.service" >/dev/null 2>&1 || true
    if [ -d "/etc/systemd/system/$LEGACY.service.d" ] && [ ! -e "$UNIT.d" ]; then
        mv "/etc/systemd/system/$LEGACY.service.d" "$UNIT.d"
    fi
    rm -f "/etc/systemd/system/$LEGACY.service" "/etc/systemd/system/$LEGACY-setup.path" \
        "/etc/systemd/system/$LEGACY-setup.service"
fi
rm -f "$INSTALL_DIR/$LEGACY.pyz"
# 覆盖片段里指向旧目录的路径一起改
for dropin in "$UNIT.d"/*.conf; do
    [ -f "$dropin" ] || continue
    sed -i -e "s#$LEGACY_CONF_DIR/token#$CONF_DIR/token#g" "$dropin"
    [ "$MOVING" -eq 0 ] || sed -i -E \
        -e "s#$LEGACY_INSTALL_DIR(/|[[:space:]]|\$)#$INSTALL_DIR\1#g" \
        -e "s#$LEGACY_CACHE_DIR(/|[[:space:]]|\$)#$CACHE_DIR\1#g" "$dropin"
done
systemctl daemon-reload
systemctl restart "$SERVICE-setup.path"
systemctl restart "$SERVICE"

# 搬过目录的要看它连续跑 10 秒、中间没有重启过（起不来时 systemd 5 秒后会再拉一次）
main_pid() { systemctl show -p MainPID "$SERVICE" | cut -d= -f2; }
sleep 2
STARTED_PID="$(main_pid)"
[ "$MOVING" -eq 0 ] || sleep 10
if systemctl is-active --quiet "$SERVICE" && { [ "$MOVING" -eq 0 ] || [ "$(main_pid)" = "$STARTED_PID" ]; }; then
    trap - EXIT INT TERM
    [ -z "$SAVED" ] || rm -rf "$SAVED"
    # 旧配置目录里只有令牌，上面已经写了新的一份
    if [ -d "$LEGACY_CONF_DIR" ]; then
        rm -f "$LEGACY_CONF_DIR/token"
        rmdir "$LEGACY_CONF_DIR" 2>/dev/null || warn "$LEGACY_CONF_DIR 里还有别的文件，原样留着"
    fi
    if [ "$INSTALL_DIR" != "$LEGACY_INSTALL_DIR" ] && [ -e "$LEGACY_INSTALL_DIR" ]; then
        rm -rf "$LEGACY_INSTALL_DIR" "$LEGACY_CACHE_DIR" "$LEGACY_ENV_DIR"
        say "已删除旧目录 $LEGACY_INSTALL_DIR"
    fi
    say "评测机已启动：后端 $BACKEND，并发 $SLOTS，服务端 $SERVER"
    say "日志：journalctl -u $SERVICE -f"
else
    systemctl --no-pager status "$SERVICE" || true
    die "评测机没有起来，见上面的日志"
fi
