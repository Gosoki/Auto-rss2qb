#!/usr/bin/env bash
# autorss 一键部署（Debian/Ubuntu LXC 或裸机，root 运行）。
#
#   bash install.sh                        安装 / 升级（先自动 git pull）
#   bash install.sh --no-pull              不拉代码，用目录里现有的代码装
#   bash install.sh --uninstall [--purge]  卸载服务；加 --purge 连 .venv、.env 一起删（data/ 永远不删）
#
# 先 git pull 拉最新代码，再做四件事：装 uv（自带独立 Python，不依赖系统 python）→ 建 .venv 装依赖 →
# 写 .env → 生成 systemd 服务并启动。
#
# 幂等：任何一步失败会立刻停下并报错，修完重跑即可，不会留半成品；
#      重复跑（升级路径 `bash install.sh`）也不会在 uv venv 那一步炸掉。
# 路径全部由脚本自身位置推导，不写死，所以仓库克隆到哪都行。
set -euo pipefail

SVC=autorss
PYVER=3.12

# ---- 1. 定位项目（脚本就在项目根目录，自我定位，无需 cd 或传参）----
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$APP/main.py" ]          || { echo "❌ $APP 下没有 main.py —— install.sh 必须放在项目根目录"; exit 1; }
[ -f "$APP/requirements.txt" ] || { echo "❌ $APP 下没有 requirements.txt"; exit 1; }
[ "$(id -u)" -eq 0 ]           || { echo "❌ 需要 root（要写 /etc/systemd/system 并安装依赖）"; exit 1; }
echo "✔ 项目目录: $APP"

# ---- 1.2 参数 ----
NO_PULL=0; UNINSTALL=0; PURGE=0
for a in "$@"; do
  case "$a" in
    --no-pull)   NO_PULL=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --purge)     PURGE=1 ;;
    *) echo "用法：bash install.sh [--no-pull]  |  bash install.sh --uninstall [--purge]"; exit 1 ;;
  esac
done
[ "$PURGE" = 0 ] || [ "$UNINSTALL" = 1 ] || { echo "❌ --purge 要和 --uninstall 一起用"; exit 1; }

# ---- 1.3 卸载：停掉并删除 systemd 服务；--purge 再删 .venv 和 .env（代码、data/ 不删）----
if [ "$UNINSTALL" = 1 ]; then
  UNIT="/etc/systemd/system/${SVC}.service"
  if [ -f "$UNIT" ]; then
    # 指着别的目录的服务（另一份克隆装的）不归这一份管
    WD="$(sed -n 's/^WorkingDirectory=//p' "$UNIT" | head -1)"
    [ -z "$WD" ] || [ "$WD" = "$APP" ] || { echo "❌ $UNIT 指着 $WD，不是这一份装的，没动"; exit 1; }
    systemctl disable --now "$SVC" >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl daemon-reload
    systemctl reset-failed "$SVC" >/dev/null 2>&1 || true
    echo "✔ 已停止并删除服务 $SVC"
  else
    echo "✔ 没有 $UNIT，服务没装过（或已经卸载）"
  fi
  if [ "$PURGE" = 1 ]; then
    rm -rf "$APP/.venv" "$APP/.env"
    echo "✔ 已删除 .venv 和 .env"
  else
    echo "   保留了 .venv 和 .env；连它们一起删：bash install.sh --uninstall --purge"
  fi
  # 数据库（番剧、规则、下载记录、设置里的 qB 密码）删了就找不回来，脚本不替人删
  [ ! -d "$APP/data" ] || echo "   数据库和备份还在 $APP/data（含设置页里填的 qB 密码），确定不要了自己删"
  echo "   uv 和它下载的 Python 是整台机器共用的，没动（确定不要了：rm -rf ~/.local/bin/uv* ~/.local/share/uv）"
  echo "   项目代码还在 $APP，不需要了直接删掉这个目录"
  exit 0
fi

# ---- 1.4 拉最新代码（--no-pull 跳过；不是 git 仓库或没装 git 也跳过）----
# 用仓库主人的身份跑 git：root 直接操作别人的仓库会被 git 拒绝（dubious ownership），
# 硬绕过去又会在 .git 里留下 root 的文件，主人之后自己 git pull 就没权限了。
# 拉到新提交就换新版 install.sh 从头跑，免得旧脚本装新代码。
if [ "$NO_PULL" = 0 ] && [ -d "$APP/.git" ] && command -v git >/dev/null 2>&1; then
  OWNER="$(stat -c %U "$APP")"
  if [ "$OWNER" = root ]; then
    g() { git -C "$APP" "$@"; }
  else
    OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
    g() { runuser -u "$OWNER" -- env HOME="$OWNER_HOME" git -C "$APP" "$@"; }
  fi
  OLD="$(g rev-parse HEAD)"
  g pull --ff-only -q || { echo "❌ git pull 失败（没联网、本地改过代码或和远端分叉了）。处理好再重跑；只想用现在的代码装：bash install.sh --no-pull"; exit 1; }
  NEW="$(g rev-parse HEAD)"
  if [ "$OLD" != "$NEW" ]; then
    echo "✔ 代码已更新 ${OLD:0:7} → ${NEW:0:7}，用新版 install.sh 重新开始"
    exec bash "$APP/install.sh" --no-pull
  fi
  echo "✔ 代码已是最新（${NEW:0:7}）"
fi

# ---- 2. 确保 uv 可用（始终显式加 PATH，不依赖登录 shell 的 source）----
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "→ 安装 uv …"
  apt-get update -qq
  apt-get install -y -qq curl ca-certificates
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v uv >/dev/null 2>&1 || { echo "❌ uv 安装失败，检查容器能否联网"; exit 1; }
echo "✔ uv $(uv --version)"

# ---- 3. 虚拟环境 + 依赖（uv 下载独立 CPython，与系统 python 版本无关）----
# 需要 Python ≥ 3.11（asyncio.timeout，main.py 启动时会核）；Debian 11 自带 3.9 跑不了，故这里固定装 3.12。
cd "$APP"
uv python install "$PYVER"
# 【必须先判存在再建】`uv venv` 撞上已有目录会直接报错退出，而 set -e 会让整个脚本就此中止——
# README 承诺的升级路径 `bash install.sh` 会 100% 停在这里：新依赖没装、unit 没重写、
# 服务没重启，旧代码继续跑，而用户以为已经升级了。这正是"幂等"承诺最容易破掉的一处。
if [ ! -x "$APP/.venv/bin/python" ] || ! "$APP/.venv/bin/python" -V 2>/dev/null | grep -q "$PYVER"; then
  # 重建前先停服务：别在还在运行的解释器脚下换掉 site-packages。首次部署时服务还不存在，|| true 兜住。
  systemctl stop "$SVC" 2>/dev/null || true
  uv venv --clear --python "$PYVER"
fi
# 按锁文件装：只给下限的 requirements.txt 在重建 venv 时会拉当天最新、没测过的版本。
# 用 install 不用 sync：sync 只装清单里的包，不补 greenlet 这类开发机(macOS arm64)没装、
# 而 Linux 上 SQLAlchemy 需要的平台依赖；也不删用户手动装进 .venv 的东西。
[ -f "$APP/requirements.lock" ] || { echo "❌ $APP 下没有 requirements.lock"; exit 1; }
uv pip install -r requirements.lock

PY="$APP/.venv/bin/python"
[ -x "$PY" ] || { echo "❌ 虚拟环境没建出来：$PY"; exit 1; }
"$PY" -c "import nicegui, sqlmodel, httpx, feedparser" || { echo "❌ 依赖没装全"; exit 1; }
echo "✔ 依赖 OK（$("$PY" -V)）"

# ---- 4. 配置 ----
# WEB_HOST 默认 127.0.0.1（见 config.py），容器里不改成 0.0.0.0 就只有容器自己能访问。
[ -f .env ] || cp .env.example .env
grep -q '^WEB_HOST=' .env || echo "WEB_HOST=0.0.0.0" >> .env
echo "✔ $(grep '^WEB_HOST=' .env)"

# ---- 5. systemd（路径用上面检测到的，杜绝写错）----
cat > "/etc/systemd/system/${SVC}.service" <<EOF
[Unit]
Description=autorss
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP
ExecStart=$PY main.py
Restart=always
RestartSec=5
# 本服务以 root 跑（要能往 qB 的下载目录建目录，见 core/engine.py 的跨用户目录预建）。
# 既然降不了 uid，就把 root 能干的事收窄一点。
NoNewPrivileges=yes
# 【刻意不设 UMask】曾经这里写着 UMask=0077，看着人畜无害，实际会把 engine 预建的
# 下载目录中间层变成 0700 —— 而 qB 常常是【另一个用户】（debian 包的 debian-qbittorrent、
# Docker、群晖套件），它连目录都进不去，种子恒 0%，且没有任何一处会报错。
# 敏感文件的权限改由 config.py 在启动时单独收（chmod 0700 data/），不牵连下载目录。

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SVC" >/dev/null 2>&1 || true
# 【不能只看 is-active】main.py 把启动初始化（建表/迁移/读配置）的异常接住转成停摆，Web 照常起、进程活着，
# 以前这里照样打「✅ 部署完成」，而采集/下载其实全停了。所以按本次启动之后的日志判：
#   · 失败：main.py 启动时的两条停摆日志（初始化抛异常 / 业务库停摆中），或进程已退出；
#   · 就绪：「自动备份协程启动」—— 后台协程只在 _startup 跑完后才建，它出现时停摆日志若有必然已先写出。
#     不用 NiceGUI 的 "ready to go"：那行在本项目 _startup 之前就打了，证明不了初始化成功。
# 这些文案改了要同步这里（tests/test_ops_r41.py 核它们仍在源码里）。
T0="$(date +%s)"
systemctl restart "$SVC"
STATE=timeout
for _ in $(seq 30); do
  sleep 2
  LOG="$(journalctl -u "$SVC" --since "@$T0" --no-pager 2>/dev/null || true)"
  if grep -qF -e '启动初始化失败，系统停摆' -e '业务数据库停摆中' <<<"$LOG" || ! systemctl is-active --quiet "$SVC"; then
    STATE=fail; break
  fi
  if grep -qF '自动备份协程启动' <<<"$LOG"; then
    STATE=ok; break
  fi
done

if [ "$STATE" = ok ]; then
  # 探一下本机所在网段，只是把上面那条警告里的例子换成用户真实的网段（不自动写进配置：
  # 推错了会把用户挡在自己的面板外，这个决定留给人做）。
  # 【必须带 || true】grep 无匹配退出 1，而 set -euo pipefail 会让这条赋值直接掐死脚本——
  # 后果是服务已经起在 0.0.0.0，用户却既看不到访问地址、也收不到那条"无鉴权"的警告。
  # 无 iproute2 / 无 IPv4 scope-link 路由的机器上必然触发。
  LAN_HINT="$(ip -o -f inet route show scope link 2>/dev/null | awk '{print $1}' | grep -v '^169\.254' | head -1 || true)"
  PORT="$(sed -n 's/^WEB_PORT=\([0-9]*\).*/\1/p' .env | head -1)"; PORT="${PORT:-2333}"
  IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  echo
  # >>> done-hint（tests/test_r40_docs.py 按这对标记抽出来单跑；标记之间只用 SVC / PORT / IP / LAN_HINT 与 .env）
  # 只有 .env 里【每一条】WEB_HOST 都是回环才按"只有本机能进"提示：python-dotenv 重复键取最后一条，
  # 这里不猜哪条生效；带引号 / 带尾注释 / 认不出的一律按对外开放提示——这条警告宁可多说。
  # 判断必须写在 if 条件里：set -euo pipefail 下 grep 无匹配退出 1，写成裸赋值会掐死脚本。
  if grep '^WEB_HOST=' .env | grep -qvE '^WEB_HOST=(127\.[0-9]+\.[0-9]+\.[0-9]+|localhost|::1)[[:space:]]*$'; then
    echo "✅ 部署完成 → http://${IP:-<容器IP>}:${PORT}"
    echo "   ⚠ 已对局域网开放（$(grep '^WEB_HOST=' .env | tail -1)）：本工具【无鉴权】，设置页存有 qB 密码，且能让 qB 往任意目录下载、"
    echo "     能带文件删除种子。局域网内任何人访问到这个端口就等于管理员。"
    echo "     → 请立刻进『设置』页 →「站点 / Web 访问 / 高级」→『允许网段(CIDR)』填成你的网段（如 ${LAN_HINT:-192.168.1.0/24}），"
    echo "       该项即时生效、回环地址恒放行，锁不死你自己。"
  else
    echo "✅ 部署完成 → http://127.0.0.1:${PORT}（.env 里 WEB_HOST 是回环地址：只有本机能访问）"
    echo "   要让局域网访问：把 .env 的 WEB_HOST 改成 0.0.0.0 后 systemctl restart ${SVC}；"
    echo "   本工具【无鉴权】，开放前先在『设置』页 →「站点 / Web 访问 / 高级」→『允许网段(CIDR)』填好你的网段。"
  fi
  # <<< done-hint
  echo
  echo "   日志: journalctl -u ${SVC} -f     重启: systemctl restart ${SVC}"
  echo "   升级: bash install.sh（会自动 git pull）     卸载: bash install.sh --uninstall"
elif [ "$STATE" = fail ]; then
  echo "❌ 启动失败（或启动后停摆），最近日志："
  journalctl -u "$SVC" -n 30 --no-pager
  exit 1
else
  echo "⚠ 等了 60 秒没看到启动完成的日志，不能确认部署成功。看日志：journalctl -u ${SVC} -n 50 --no-pager"
  exit 1
fi
