#!/usr/bin/env python3
"""
cli.py — xskill 紧凑 CLI
═══════════════════════════════════════════════════════
仅 5 个子命令（无 --no-watch / --no-ui / --skill-dir / --llm-* 这类散 flag）：
    xskill serve [--host] [--port]
    xskill registry add|remove|list <path>
    xskill search <关键词...> [--top-k]
    xskill download <skill-id>

所有筛选/格式化交给 shell（grep/awk）。状态/配置全在 ~/.xskill/。
"""

from __future__ import annotations

import argparse
import logging
import re
import sys

from xskill import __version__
from xskill._sqlite_connect import connect_with_lock
from xskill.config import set_overrides
from xskill.ecosystems import SQLITE_SPEC_BY_ECO

logger = logging.getLogger("xskill.cli")


_MANAGEMENT_COMMANDS = {
    "init", "connect", "start", "download", "upload", "generate", "import",
    "read", "rebuild", "repair-baselines", "registry",
}


def _check_persisted_cli_management() -> None:
    """Fresh CLI processes must read fixed authority before any side effect."""
    import yaml
    from xskill.config import XSKILL_HOME, get_registry_db_path, get_skill_dir
    from xskill.pipeline.distillation import DistillationStore
    from xskill.skill.write_policy import SkillWriteDenied, current_write_policy
    config_path = XSKILL_HOME / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    config = config or {}
    if not isinstance(config, dict):
        raise ValueError("config.yaml must contain a mapping")
    root = get_skill_dir(config, xskill_home=XSKILL_HOME)
    status = DistillationStore(get_registry_db_path(xskill_home=XSKILL_HOME), root).status()
    if status["mode"] != "auto" or current_write_policy(root).mode != "auto":
        raise SkillWriteDenied("administrative writes are disabled during targeted distillation; stop serve and configure auto first")


def _cli_mutates(command: str, args) -> bool:
    if command == "registry":
        return getattr(args, "registry_action", "") != "list"
    if command == "search":
        return bool(getattr(args, "download", False))
    return command in _MANAGEMENT_COMMANDS


def _guard_cli_mutation(function):
    from functools import wraps
    @wraps(function)
    def guarded(args, *positional, **keywords):
        command = function.__name__.removeprefix("cmd_").replace("_", "-")
        if _cli_mutates(command, args):
            try:
                _check_persisted_cli_management()
            except Exception as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        return function(args, *positional, **keywords)
    return guarded


# ═══════════════════════════════════════════════════════════════
# 子命令
# ═══════════════════════════════════════════════════════════════

def cmd_serve(args, xskill) -> int:
    # --home 用于 debug 模式：生态扫描只看该目录下的 .claude/，不碰真实
    # $HOME。要求顶层 --debug 同时打开，避免生产环境误用。
    home_root = None
    if args.home:
        if not args.debug:
            print("error: --home 仅在 --debug 模式下生效；加 --debug 或去掉 --home",
                  file=sys.stderr)
            return 2
        from pathlib import Path
        home_root = Path(args.home).expanduser().resolve()
        if not home_root.is_dir():
            print(f"error: --home 目录不存在: {home_root}", file=sys.stderr)
            return 2
    from xskill.runtime import read_status, write_running
    # ── 单实例守卫：已有活 daemon 时拒绝启动 ──
    # 双 daemon 会抢同一 registry（rebuild 后旧 daemon 可能用旧模型抢先处理）。
    # read_status 已校验 pid 存活，陈旧运行态文件不会误拦。--force 强行接管。
    status = read_status()
    if status.get("running") and not args.force:
        print(
            f"✗ 已有 xskill daemon 在运行（pid {status.get('pid')}, "
            f"端口 {status.get('port')}）。",
            file=sys.stderr,
        )
        print(
            "  双 daemon 会抢同一 registry，导致换模型 rebuild 被旧 daemon 抢去用旧"
            "模型处理。\n  先停掉它再起；确认要强行接管可加 --force。",
            file=sys.stderr,
        )
        return 2
    write_running(port=args.port, mode="server" if args.server else "standalone")
    xskill.serve(host=args.host, port=args.port, home_root=home_root,
                 server_mode=args.server)
    return 0


@_guard_cli_mutation
def cmd_registry(args, xskill) -> int:
    action = args.registry_action
    if action == "add":
        wd = xskill.registry.add(args.path, label=args.label or "")
        print(f"Registered: {wd.path}  id={wd.id}  label={wd.label!r}")
        return 0
    if action == "remove":
        ok = xskill.registry.remove(args.path)
        print("Removed." if ok else "Not found.")
        return 0 if ok else 1
    if action == "list":
        dirs = xskill.registry.list()
        if not dirs:
            print("(no registered directories)")
            return 0
        # 列序: id  ecosystem  traj  indexed  label  path
        # ecosystem 是来源标签：``manual`` = 用户手动注册；其他如
        # ``claude_code`` = daemon 启动时自动 detect 出来的生态目录。
        # 同时用 codex / opencode 等其他工具时一眼能区分来源。
        # 表头与数据行都用 \t 分隔；解析方只取含 ecosystem 名的数据行即可。
        print("ID\tECOSYSTEM\tTRAJ\tINDEXED\tLABEL\tPATH")
        for w in dirs:
            print(
                f"{w.id}\t{w.ecosystem}\t{w.traj_count}\t{w.indexed_count}\t"
                f"{w.label or '-'}\t{w.path}"
            )
        return 0
    return 1


def _standalone_watch_dir_count() -> int:
    """轻量读 registry.db 里 watch_dirs 行数（不建表、不走 facade/config）。

    用于判断本机是否有 standalone/server 数据。库文件或表不存在都视作 0
    ——这是"尚未初始化"的正常状态，不是错误，故显式查表而非吞异常。
    """
    import sqlite3
    from xskill.config import get_registry_db_path
    db = get_registry_db_path()
    if not db.is_file():
        return 0
    conn = connect_with_lock(sqlite3.connect, str(db))
    try:
        has_table = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='watch_dirs'"
        ).fetchone()
        if not has_table:
            return 0
        return int(conn.execute("SELECT COUNT(*) FROM watch_dirs").fetchone()[0])
    finally:
        conn.close()


def cmd_registry_list_client() -> int:
    """team 客户端模式的 ``registry list``。

    瘦客户端不写 ``watch_dirs`` / ``trajectories`` 表（那是 standalone/server
    的存储），它靠实时 ``detect_known_ecosystems`` 采集 + client SQLite 状态
    记上传进度。所以这里**现算**视图：每个探测到的生态显示

        ECOSYSTEM  COLLECTED  UPLOADED  SOURCE

    - COLLECTED = 该生态 bridge 目录下 ``traj_*.json`` 数（已镜像采集的轨迹）
    - UPLOADED  = 上述轨迹里已记入 client_state.db（已上传 server）的数
    - SOURCE    = 用户真实的原生目录（如 ~/.claude/projects），非内部 bridge

    不依赖 config.yaml / XSkill 门面——纯客户端机器也能直接看。
    """
    from pathlib import Path
    from xskill.config import (
        XSKILL_HOME, get_team_client_state_path, get_team_client_cursor_path,
        get_team_client_state_db_path,
    )
    from xskill.ecosystems import detect_known_ecosystems
    from xskill.team.client.state import load_client_state
    from xskill.team.client.upload_state import TrajectoryUploadStateStore

    home = XSKILL_HOME.parent  # 与 XSKILL_HOME 同源,避免 home 解析漂移
    # 上传状态按 server 分目录（方案 A）——先读连接状态拿 server_url 才能定位。
    # 没连过 server（无 state）则没有任何上传状态，uploaded 全 0。
    uploaded_ids: set[str] = set()
    state_path = get_team_client_state_path()
    if state_path.is_file():
        state = load_client_state(state_path)
        store = TrajectoryUploadStateStore(
            db_path=get_team_client_state_db_path(state.server_url),
            legacy_cursor_path=get_team_client_cursor_path(state.server_url),
            home_root=home,
        )
        uploaded_ids = store.uploaded_trajectory_ids()

    dets = detect_known_ecosystems(home_root=home)
    if not dets:
        print("(no agent ecosystems detected)")
        return 0
    print("ECOSYSTEM\tCOLLECTED\tUPLOADED\tSOURCE")
    for det in dets:
        bridge = Path(det["bridge"])
        bridge_ids = (
            {p.stem for p in bridge.glob("traj_*.json")}
            if bridge.is_dir() else set()
        )
        collected = len(bridge_ids)
        uploaded = len(bridge_ids & uploaded_ids)
        print(f"{det['ecosystem']}\t{collected}\t{uploaded}\t{det['source']}")
    return 0


def _print_init_harnesses(detections: list[dict]) -> None:
    if not detections:
        print(
            "未扫到已知 harness（Claude Code、Codex、Cursor、OpenCode、"
            "Trae、DeepSeek Harness、ngagent）。"
        )
        return
    print("本机扫到这些 harness：")
    for index, detection in enumerate(detections, 1):
        print(
            f"  [{index}] {detection['ecosystem']}  "
            f"源={detection['source']}  轨迹目录={detection['bridge']}"
        )


def _print_init_next_steps(connected: bool) -> None:
    if connected:
        print("已连接 team server。默认 xskill traj search 走团队；只看本机加 --local。")
    else:
        print("当前没有 team 连接。本机轨迹可以搜：")
        print("  xskill traj search <词>")
        print("  xskill traj read <traj_id>")
    print("连远端团队拿共享 skill 和同事轨迹：")
    print("  xskill connect <host:port> --token <token> --name <工号>")
    print("也可以自己起一台团队服务：")
    print("  xskill serve --server")


def _print_init_connect_guide(*, address: str = "") -> None:
    print("token 向你们的 server 管理员要，他们执行 xskill serve --server 时会打印。")
    print("不要用网上搜到的公共地址。")
    if address:
        print("补 token 后再连：")
        print(f"  xskill connect {address} --token <token> --name <工号>")
    else:
        print("以后要连，再跑：")
        print("  xskill connect <host:port> --token <token> --name <工号>")
    print("也可以自己起一台：")
    print("  xskill serve --server")


def _init_connect_args(args, address: str, token: str, name: str | None):
    return argparse.Namespace(
        address=address,
        token=token,
        label=getattr(args, "label", "") or "",
        name=name,
        use_proxy=bool(getattr(args, "use_proxy", False)),
        foreground=False,
        no_auto_update=bool(getattr(args, "no_auto_update", False)),
        no_skill=True,
        target_root=getattr(args, "target_root", None),
        privacy=None,
    )


def _offer_optional_connect(args, connected: bool) -> None:
    """交互式可选连团队。回车或空 token 都算跳过，不让 init 失败。"""
    if connected or args.yes:
        _print_init_next_steps(connected)
        return
    print("连团队 server 是可选的。现在可以跳过，本机 traj search 已经能用。")
    print("  回车 / skip：先不连")
    print("  1：现在连接（要管理员给的地址和 token）")
    print("  2：看自己起团队服务的命令")
    choice = input("选择：").strip().lower()
    if choice in ("", "0", "skip", "n", "no", "none", "later"):
        print("已跳过连接。本机检索：")
        print("  xskill traj search <词>")
        print("  xskill traj read <traj_id>")
        _print_init_connect_guide()
        return
    if choice in ("2", "serve", "server"):
        print("自己起团队服务：")
        print("  xskill serve --server")
        print("启动后终端会打印 join token。本机或同事再：")
        print("  xskill connect <host:port> --token <刚打印的 token> --name <工号>")
        print("不要用网上搜到的公共地址。")
        print("本机检索现在就能用：xskill traj search <词>")
        return
    if choice not in ("1", "c", "connect", "y", "yes"):
        print("未识别的选项，已按跳过连接处理。")
        print("本机检索：xskill traj search <词>")
        _print_init_connect_guide()
        return
    address = input("server 地址 host:port（回车=跳过连接）：").strip()
    if not address:
        print("没有填写地址，已跳过连接。")
        _print_init_connect_guide()
        return
    token = input("join token（回车=跳过；向 server 管理员要）：").strip()
    if not token:
        print("没有填写 token，已跳过连接。")
        _print_init_connect_guide(address=address)
        return
    name = input("工号 / 用户 ID（回车可后补）：").strip() or None
    print(f"正在连接 {address} …")
    code = cmd_connect(_init_connect_args(args, address, token, name))
    if code != 0:
        print("连接没有成功。本机引导已经完成，可以先用：")
        print("  xskill traj search <词>")
        print("连上后再跑 connect。")


def _choose_helper_ecosystems(args, detections: list[dict], interactive: bool) -> list[str]:
    names = [str(row["ecosystem"]) for row in detections]
    selected = [str(item) for item in (getattr(args, "harness", None) or []) if item]
    if selected:
        unknown = [name for name in selected if name not in names]
        if unknown:
            print("warning: 未扫到 " + "、".join(unknown), file=sys.stderr)
        return [name for name in selected if name in names]
    if not names:
        return []
    if (not interactive) or args.yes:
        return names
    print("要把 /xskill-helper 装进哪些 harness？")
    print("  回车或 all：全部    none：不装    或输入编号，逗号分隔")
    raw = input("选择：").strip().lower()
    if raw in ("", "all", "y", "yes"):
        return names
    if raw in ("none", "n", "no", "skip"):
        return []
    picked: list[str] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            index = int(part)
            if 1 <= index <= len(names):
                picked.append(names[index - 1])
        elif part in names:
            picked.append(part)
    return picked


@_guard_cli_mutation
def cmd_init(args) -> int:
    """本机引导：扫描 harness、转换轨迹、可选装 /xskill-helper。

    不要求 connect。交互时可选连团队，回车或空 token 都跳过并给出后续命令。
    ``--yes`` 无头：全量扫描并把 helper 装到已扫到的 harness，不询问连接。
    """
    from pathlib import Path

    from xskill.config import get_team_client_state_path
    from xskill.ecosystems import detect_known_ecosystems
    from xskill.ecosystems.bundled_guide import install_bundled_xskill_guide
    from xskill.ecosystems.local_bootstrap import ensure_local_sessions

    interactive = not args.yes
    home = None
    if args.target_root:
        home = Path(args.target_root).expanduser().resolve()

    detections = detect_known_ecosystems(home_root=home)
    _print_init_harnesses(detections)
    connected = get_team_client_state_path().is_file()
    if connected:
        print("已有 team 连接，团队检索可用。")
    else:
        print("未连接 team server。先完成本机轨迹处理，不必先 connect。")

    if not args.skills_only:
        print("轨迹处理：开启。正在扫描并转换本机会话…")
        report = ensure_local_sessions(
            home_root=home, force=args.force, skip_if_server=False,
        )
        if report.get("ran"):
            for eco, count in (report.get("bridged") or {}).items():
                print(f"  {eco}: 新转换 {count} 条")
            for eco, err in (report.get("errors") or {}).items():
                print(f"  warning: {eco} {err}", file=sys.stderr)
        elif report.get("reason") == "already":
            print("轨迹处理：本机索引已在，未重复全量扫描（加 --force 可重扫）。")
        print("本机检索：xskill traj search <词>    读原文：xskill traj read <id>")

    if args.no_skill:
        _offer_optional_connect(args, connected)
        return 0

    chosen = _choose_helper_ecosystems(args, detections, interactive)
    if chosen:
        install_bundled_xskill_guide(target_root=home, ecosystems=chosen)
    elif detections:
        print("未安装 /xskill-helper。以后可再跑 xskill init，或 xskill connect 后自动装。")
    _offer_optional_connect(args, connected)
    return 0


@_guard_cli_mutation
def cmd_connect(args) -> int:
    """team 瘦客户端：连上 server。

    ``xskill connect <host:port> --token <t>``  首次握手 + 落盘连接信息
    ``xskill connect``                          复用已存连接
    ``xskill connect ... --foreground``          前台阻塞跑守护循环

    默认（非 --foreground）：完成握手 / 校验连接信息后，把常驻循环交给操作系统的
    守护设施（Windows「计划任务」；Linux/WSL 优先 systemd user）在
    后台拉起，命令随即返回——用户不必一直开着终端。``--foreground`` 才是真正阻塞的
    轮询循环，也是后台任务实际 execute 的形态（见 team.client.service）。
    """
    from xskill.config import get_team_client_state_path
    from xskill.team.client.state import load_client_state

    state_path = get_team_client_state_path()

    requested_privacy = getattr(args, "privacy", None)
    if requested_privacy:
        from xskill.team.client.privacy import load_policy, save_policy
        try:
            policy = load_policy()
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        policy.local_mode = requested_privacy
        save_policy(policy)

    if args.address:
        state = _connect_handshake(args, state_path)
        if state is None:
            return 1 if args.token else 2
    else:
        try:
            state = load_client_state(state_path)
        except FileNotFoundError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

    from xskill.team.client.privacy import load_policy
    try:
        report = _privacy_report(state, load_policy(), time_budget_seconds=2.0)
    except ValueError as exc:
        report = None
        print(f"privacy: 规则文件损坏，采集已停止：{exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 摘要只是展示，不能挡住 connect
        report = None
        print(f"privacy: 本机轨迹清单统计失败，稍后用 xskill privacy status 查看：{exc}", file=sys.stderr)
    if report is not None:
        print(f"privacy: {report.mode}（{_PRIVACY_ORIGIN_LABEL[report.origin]}；"
              f"{_PRIVACY_MODE_MEANING[report.mode]}）")
        total = report.upload + report.skip
        if not report.complete:
            print("  本机轨迹较多，项目清单仍在统计中，稍后用 xskill privacy status 查看。")
        elif report.mode == "allowlist":
            if report.upload == 0:
                print(f"  本机发现 {len(report.projects)} 个项目、共 {total} 条轨迹，当前全部不会上传。")
            else:
                print(f"  本机发现 {len(report.projects)} 个项目、共 {total} 条轨迹，"
                      f"将上传 {report.upload} 条，不上传 {report.skip} 条。")
            print("  放行方式：")
            print("    cd <项目目录> && xskill privacy allow     放行一个项目")
            print("    xskill privacy review                       逐个过一遍")
            print("    xskill privacy status                       查看清单")
        else:
            print(f"  本机发现 {len(report.projects)} 个项目、共 {total} 条轨迹，将在后台开始上传。")
            print("  不想上传的项目：xskill privacy deny <path>（下一轮扫描即生效，已传的不会删除）")
            print("  改为只传放行项目：xskill privacy mode allowlist")

    # 握手或复用已存连接成功后再装 /xskill-helper：前台阻塞循环开始前必须先装，
    # 否则 Linux 退化成 run_forever 后这条命令再也走不到安装。
    if not getattr(args, "no_skill", False):
        from xskill.ecosystems.bundled_guide import install_bundled_xskill_guide
        install_bundled_xskill_guide(
            target_root=getattr(args, "target_root", None),
        )

    from xskill.team.client.service import ServiceError, get_backend
    backend = get_backend()

    # 前台模式，或本平台还没有原生常驻后端：直接阻塞跑守护循环。
    if args.foreground or not backend.supported:
        print(f"reconnecting: client_id={state.client_id}  server={state.server_url}")
        _run_team_client_forever(state, use_proxy=args.use_proxy,
                                 auto_update=not args.no_auto_update)
        return 0

    # 默认（有原生后端的平台，如 Windows）：交给操作系统守护设施后台拉起。
    try:
        st = backend.install_and_start()
    except ServiceError as e:
        print(f"error: 后台常驻启动失败：{e}", file=sys.stderr)
        print("  可先用 `xskill connect --foreground` 在前台验证连接是否正常。",
              file=sys.stderr)
        return 1
    print(f"background task started: {st.get('task_name') or st.get('backend')}"
          f"  (pid={st.get('pid')})")
    print("  用 `xskill status` 查看，`xskill stop` 停止。")
    return 0


def _connect_handshake(args, state_path):
    """带 address 的首次/重连握手：register → 落盘 state。返回 ClientState 或 None。"""
    import socket as _socket
    from xskill.team.client.state import (
        ClientState, load_client_state, save_client_state,
    )
    from xskill.team.client.daemon import register_with_server_full

    if not args.token:
        print("error: 首次 connect 必须带 --token（server 启动时打印的 join token）",
              file=sys.stderr)
        return None
    server_url = args.address
    if not server_url.startswith("http"):
        server_url = f"http://{server_url}"
    # 带参 connect 也尽量保身份不漂移：本地 state 文件若存在就读出已有 client_id，
    # 作为 ``claimed_client_id`` 一起发给 server——server 按 (claimed/fingerprint/
    # new) 三级判定续用。state 不在 → existing_client_id=None，让 server 按指纹回查。
    existing_client_id: str | None = None
    if state_path.is_file():
        try:
            existing_client_id = load_client_state(state_path).client_id
        except Exception:
            # state 文件损坏不阻断重连——按"无本地身份"处理，让 server 走指纹回查
            # 或新发。损坏的 state 接下来会被新的 save 覆盖。
            existing_client_id = None
    import httpx
    # 默认 trust_env=False：team server 是已知、可直连的内网主机，绕开公司代理
    # （SWG）才是正确语义——经代理常因代理出口连不上 server 而 504。--use-proxy 时
    # 恢复读取系统/环境代理（含 Windows 注册表代理）。
    http = httpx.Client(base_url=server_url, timeout=30.0,
                        trust_env=args.use_proxy)
    try:
        reg = register_with_server_full(
            http, token=args.token,
            label=args.label or _socket.gethostname(),
            hostname=_socket.gethostname(),
            existing_client_id=existing_client_id,
            user_name=args.name or None,
        )
        client_id = reg["client_id"]
    except Exception as e:
        print(f"error: 注册失败: {e}", file=sys.stderr)
        return None
    state = ClientState(server_url=server_url, client_id=client_id,
                        join_token=args.token,
                        server_privacy_mode=(reg.get("privacy_mode")
                                             if reg.get("privacy_mode") in ("allowlist", "denylist")
                                             else None))
    save_client_state(state, state_path)
    name_hint = f"  (--name={args.name})" if args.name else ""
    print(f"connected: client_id={client_id}  server={server_url}{name_hint}")
    # P2-2.2(Q2a):server 为命名用户发放 dashboard 登录 token,这里打印一次。
    # token 幂等(重连拿到同一个),丢了重新 connect 即可再看到。
    dash_token = reg.get("dashboard_token")
    if dash_token:
        print(f"dashboard 登录: 用户名 {args.name} + token {dash_token}"
              f"  (server 看板地址 {server_url}/)")
    return state


def _run_team_client_forever(state, *, use_proxy: bool,
                             auto_update: bool = True) -> None:
    """构造 TeamClient 并阻塞跑守护循环。"""
    import httpx
    from xskill.config import (
        get_team_client_cursor_path, get_team_client_history_path,
        get_team_client_state_path, resolve_local_skill_dir,
    )
    from xskill.team.client.daemon import TeamClient

    http = httpx.Client(base_url=state.server_url, timeout=30.0,
                        trust_env=use_proxy)
    client = TeamClient(
        state=state, http=http,
        skill_dir=resolve_local_skill_dir(),
        cursor_path=get_team_client_cursor_path(state.server_url),
        history_path=get_team_client_history_path(state.server_url),
        auto_update=auto_update,
        use_proxy=use_proxy,
        state_path=get_team_client_state_path(),
    )
    client.run_forever()   # 阻塞


def _print_connect_status(st: dict, as_json: bool) -> None:
    """渲染 `xskill status` 输出。"""
    import json as _json
    if as_json:
        printable = {k: v for k, v in st.items() if k != "schtasks_query"}
        print(_json.dumps(printable, ensure_ascii=False, indent=2))
        return
    running = st.get("running")
    mark = "● running" if running else ("○ stopped" if st.get("installed")
                                        else "— not installed")
    print(f"connect daemon: {mark}")
    if st.get("task_name"):
        print(f"  task     : {st['task_name']} ({st.get('backend')})")
    elif st.get("unit_name"):
        print(f"  service  : {st['unit_name']} ({st.get('backend')})")
    elif st.get("backend"):
        print(f"  backend  : {st['backend']}")
    if st.get("platform"):
        print(f"  platform : {st['platform']}")
    if st.get("method"):
        print(f"  method   : {st['method']}")
    if st.get("pid"):
        print(f"  pid      : {st['pid']}")
    if st.get("log_path"):
        print(f"  log      : {st['log_path']}")
    if st.get("server_url"):
        print(f"  server   : {st['server_url']}")
    if st.get("client_id"):
        print(f"  client_id: {st['client_id']}")
    privacy = st.get("privacy")
    # 纯升级用户（无规则、生效 denylist）status 输出保持原样，不多这一行。
    if privacy and (privacy["mode"] == "allowlist" or privacy["rules"]["allow"] or privacy["rules"]["deny"]):
        rules = privacy["rules"]
        server_text = privacy["server_mode"] or ("未下发" if privacy["connected"] else "(未连接)")
        print(f"  privacy  : {privacy['mode']} ({_PRIVACY_ORIGIN_LABEL[privacy['mode_origin']]}"
              f"; server {server_text})  "
              f"allow {rules['allow']}, deny {rules['deny']}; "
              f"上传 {privacy['upload']} 条 / 不上传 {privacy['skip']} 条")
    if st.get("privacy_error"):
        print(f"  privacy  : 规则文件损坏，采集已停止：{st['privacy_error']}")
    if st.get("warning"):
        print(f"  warning  : {st['warning']}")


@_guard_cli_mutation
def cmd_start(args) -> int:
    """安装并启动 connect 常驻任务（未 connect 过则提示先 connect）。"""
    from xskill.config import get_team_client_state_path
    from xskill.team.client.service import ServiceError, get_backend
    if not get_team_client_state_path().is_file():
        print("error: 尚未连接过 server。先跑一次：\n"
              "  xskill connect <host:port> --token <token>",
              file=sys.stderr)
        return 2
    try:
        st = get_backend().install_and_start()
    except ServiceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print_connect_status(st, as_json=getattr(args, "json", False))
    return 0


def cmd_update(args) -> int:
    """立即检查 PyPI 是否有新版 xskill；PyPI 通道失败时走 team server wheel 回退。"""
    from packaging.version import Version
    from xskill.config import get_team_client_state_path
    from xskill.team.client.updater import (
        AutoUpdater, _current_version, _latest_pypi_version, _restart,
    )
    current = _current_version("xskill")
    if not current:
        print("error: 无法读取当前版本", file=sys.stderr)
        return 1
    try:
        current_version = Version(current)
    except Exception:
        current_version = None

    # 已 connect 过 team server 时带上连接信息，PyPI 失败可回退 server wheel。
    server_kwargs: dict = {}
    client_state_path = get_team_client_state_path()
    if client_state_path.is_file():
        from xskill.team.client.state import load_client_state
        try:
            client_state = load_client_state(client_state_path)
            server_kwargs = {
                "server_url": client_state.server_url,
                "client_id": client_state.client_id,
                "join_token": client_state.join_token,
            }
        except Exception as state_error:
            # 连接信息坏了只影响回退通道，不该挡住 PyPI 主路径。
            print(f"warning: 读取 team 连接信息失败，禁用 server 回退（{state_error}）",
                  file=sys.stderr)
    updater = AutoUpdater(**server_kwargs, use_proxy=args.use_proxy)

    print(f"当前版本: {current}")
    print("正在查询 PyPI...")
    latest = _latest_pypi_version("xskill")
    if not latest:
        print("查询 PyPI 失败，尝试 team server 通道...")
        if current_version is not None and updater._check_server_fallback(
            current, current_version, reason="pypi_query_failed", restart=False,
        ):
            print("已通过 team server wheel 升级完成")
            return 0
        print("error: 查询 PyPI 失败且 server 通道不可用，请检查网络",
              file=sys.stderr)
        return 1
    try:
        if current_version is not None and Version(latest) <= current_version:
            if updater._check_server_fallback(
                current, current_version, reason="pypi_not_ahead", restart=False,
            ):
                print("已通过 team server wheel 升级完成")
                return 0
            print(f"已是最新版本 ({current})")
            return 0
    except Exception:
        logger.warning("PyPI 返回的版本号无法比较：%s", latest, exc_info=True)
    print(f"发现新版本: {latest}，开始升级...")
    if not updater._install(latest):
        print("pip 升级失败，尝试 team server 通道...")
        if current_version is not None and updater._check_server_fallback(
            current, current_version, reason="pypi_install_failed", restart=False,
        ):
            print("已通过 team server wheel 升级完成")
            return 0
        print("error: 升级失败，请检查 pip 配置和日志", file=sys.stderr)
        return 1
    print(f"升级到 {latest} 成功，正在重启...")
    _restart()
    return 0  # 不会到达这里


def cmd_dashboard(args) -> int:
    """向 server 要一条免密登录链接并打印：点开即以自己的身份进入看板。"""
    del args  # CLI handler signature compatibility.
    import json
    import urllib.error
    import urllib.request
    from xskill.config import get_team_client_state_path
    from xskill.team.client.state import load_client_state

    state_path = get_team_client_state_path()
    if not state_path.is_file():
        from xskill.runtime import read_status
        status = read_status()
        if status.get("running"):
            print(f"本机看板: http://127.0.0.1:{status.get('port')}/")
            return 0
        print("error: 未连接 team server，本机也没有运行中的 serve。\n"
              "  先跑：xskill connect <host:port> --token <t> --name <你的名字>",
              file=sys.stderr)
        return 1
    state = load_client_state(state_path)
    server_base = state.server_url.rstrip("/")
    request = urllib.request.Request(
        f"{server_base}/api/v1/team/dashboard_link",
        method="POST",
        headers={
            "X-Xskill-Token": state.join_token,
            "X-Xskill-Client": state.client_id,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            link_info = json.loads(
                response.read().decode("utf-8", errors="strict")
            )
    except urllib.error.HTTPError as http_error:
        detail = http_error.read().decode("utf-8", "replace")[:300]
        if http_error.code == 404:
            print("error: server 版本过旧，不支持免密链接（需 ≥0.6.14），"
                  "请管理员先升级 server", file=sys.stderr)
        else:
            print(f"error: server 拒绝签发登录链接（HTTP {http_error.code}）: "
                  f"{detail}", file=sys.stderr)
        return 1
    except Exception as network_error:
        print(f"error: 连不上 server: {network_error}", file=sys.stderr)
        return 1
    print(f"身份: {link_info['user']}")
    print("免密登录链接（10 分钟内有效，仅可用一次）:")
    print(f"  {server_base}{link_info['path']}")
    print("  （打不开时：需 server 看板允许远程访问，见 dashboard.public 配置）")
    return 0


def cmd_stop(args) -> int:
    """停止并撤销 connect 常驻任务。"""
    from xskill.team.client.service import ServiceError, get_backend
    try:
        st = get_backend().stop()
    except ServiceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        _print_connect_status(st, as_json=True)
        return 0
    if st.get("warning"):
        print(f"warning: {st['warning']}", file=sys.stderr)
    print("stopped.")
    return 0


def cmd_status(args) -> int:
    """汇报 connect 常驻任务状态。"""
    from xskill.team.client.service import ServiceError, get_backend
    try:
        st = get_backend().status()
    except ServiceError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        from xskill.config import get_team_client_state_path
        from xskill.team.client.privacy import default_privacy_path, load_policy
        from xskill.team.client.state import load_client_state
        state_path = get_team_client_state_path()
        state = load_client_state(state_path) if state_path.is_file() else None
        policy_path = default_privacy_path()
        policy = load_policy(policy_path)
        report = _privacy_report(state, policy, time_budget_seconds=2.0)
        st["privacy"] = {
            **report.to_dict(),
            "connected": state is not None,
            "rules": {
                "allow": sum(1 for rule in policy.projects.values() if rule.rule == "allow"),
                "deny": sum(1 for rule in policy.projects.values() if rule.rule == "deny"),
            },
        }
    except Exception as exc:  # noqa: BLE001 隐私行只是展示，不能挡住 status
        st["privacy_error"] = str(exc)
    _print_connect_status(st, as_json=getattr(args, "json", False))
    return 0


def cmd_stats(args) -> int:
    """token/成本统计。直接读 registry(~/.xskill/registry.db)。

    模型分布的 unknown 兜底标签复用 config 的 ``dashboard.default_model``——与看板
    口径一致，让"没记到模型名"的存量轨迹在 stats 里也归到指定模型而非 unknown。
    经 ``dashboard_attribution_defaults`` 读取：只看 dashboard 段、不校验
    llm/embedding key，config.yaml 缺失则退 'unknown'，瘦客户端无 config 也能用。
    纯展示——不改库里真实值、不影响 canary（灰度走 runner 里另一条默认 unknown 的
    路径，与此互不串）。
    """
    import json as _json
    import threading
    from xskill.config import dashboard_attribution_defaults
    from xskill.pipeline.registry import model_share, usage_summary
    from xskill.runtime import read_status
    from xskill.usage import render_stats

    unknown_model = dashboard_attribution_defaults()["model"]

    def _emit() -> None:
        s = usage_summary()
        st = read_status()
        ms = model_share(unknown_label=unknown_model)
        if args.json:
            print(_json.dumps({"status": st, "cost": s, "models": ms},
                              ensure_ascii=False, indent=2))
        else:
            print(render_stats(s, status=st, models=ms))

    if args.watch and not args.json:
        refresh_waiter = threading.Event()
        try:
            while True:
                print("\033[2J\033[H", end="")  # 清屏 + 光标归位
                _emit()
                refresh_waiter.wait(2)
        except KeyboardInterrupt:
            return 0
    _emit()
    return 0


def _team_client_http_and_headers():
    """瘦客户端命令共用：读连接 state，返回 (httpx client, 鉴权头)。

    未 connect 过返回 (None, None)（调用方打印引导后退出）。
    """
    from xskill.config import get_team_client_state_path
    from xskill.team.client.state import load_client_state

    state_path = get_team_client_state_path()
    if not state_path.is_file():
        print("error: 未连接 team server。先跑：\n"
              "  xskill connect <host:port> --token <t> --name <你的名字>",
              file=sys.stderr)
        return None, None
    state = load_client_state(state_path)
    import httpx
    http = httpx.Client(base_url=state.server_url, timeout=60.0, trust_env=False)
    headers = {"X-Xskill-Token": state.join_token,
               "X-Xskill-Client": state.client_id,
               "X-Xskill-Version": __version__}
    return http, headers


def _write_search_output(text: str, *, to_stderr: bool = False) -> None:
    """仅为 search 子命令做终端编码安全写入，不改变其他 CLI 输出。"""
    stream = sys.stderr if to_stderr else sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    safe_text = text.encode(
        encoding, errors="backslashreplace",
    ).decode(encoding, errors="strict")
    stream.write(safe_text)
    if not safe_text.endswith("\n"):
        stream.write("\n")


def _emit_skillhub_search_meta_warnings(
    search_meta: dict, *, has_results: bool,
) -> None:
    """根据 skill_hub/search 的 meta 向 stderr 提示空库 / BM25 降级。"""
    if search_meta.get("corpus_empty") and not has_results:
        _write_search_output(
            "warning: skillhub 暂无可搜索的 skill（库为空）",
            to_stderr=True,
        )
    if search_meta.get("degraded_to_bm25"):
        _write_search_output(
            "warning: 语义检索不可用，已降级为 BM25 关键词搜索",
            to_stderr=True,
        )


_DOWNLOAD_AGENT_OPTIONS = (
    ("claude_code", "claude-code", "Claude Code"),
    ("codex", "codex", "Codex"),
    ("nga3", "nga3", "CodeAgent3 / NGA3"),
    ("opencode", "opencode", "OpenCode"),
    ("ngagent", "ngagent", "NGAgent"),
    ("openclaw", "openclaw", "OpenClaw"),
    ("cursor", "cursor", "Cursor"),
    ("trae", "trae", "Trae"),
    ("deepseek_harness", "deepseek-harness", "DeepSeek Harness"),
)
_DOWNLOAD_AGENT_ALIASES = {
    "claude-code": "claude_code",
    "claude_code": "claude_code",
    "cc": "claude_code",
    "codex": "codex",
    "nga3": "nga3",
    "codeagent3": "nga3",
    "code-agent3": "nga3",
    "opencode": "opencode",
    "open-code": "opencode",
    "ngagent": "ngagent",
    "ng-agent": "ngagent",
    "openclaw": "openclaw",
    "open-claw": "openclaw",
    "cursor": "cursor",
    "trae": "trae",
    "deepseek-harness": "deepseek_harness",
    "deepseek_harness": "deepseek_harness",
    "dsh": "deepseek_harness",
}
_DOWNLOAD_AGENT_CHOICES = tuple(_DOWNLOAD_AGENT_ALIASES)
_DOWNLOAD_AGENT_LABELS = {
    ecosystem: label
    for ecosystem, _cli_name, label in _DOWNLOAD_AGENT_OPTIONS
}


def _source_label(row: dict) -> str:
    source = str(row.get("source") or "")
    source_path = str(row.get("source_path") or "")
    path_parts = source_path.replace("\\", "/").split("/")
    if source == "repo":
        return "XSkill 自蒸馏生成"
    if source.startswith("上传者:"):
        return f"{source}（用户上传）"
    if len(path_parts) >= 2 and path_parts[0] == "user_skill_hub":
        return f"用户上传（{path_parts[1]}）"
    return "SkillHub"


def _match_summary(row: dict) -> str:
    match = row.get("match")
    match_parts: list[str] = []
    if isinstance(match, dict) and match.get("bm25_rank") is not None:
        match_parts.append(f"关键词排名 #{match['bm25_rank']}")
    if isinstance(match, dict) and match.get("semantic_rank") is not None:
        match_parts.append(f"语义排名 #{match['semantic_rank']}")
    if row.get("ux_avg") is not None:
        match_parts.append(f"ux {row['ux_avg']}")
    return "    ".join(match_parts)


def _render_search_metadata_results(results: list[dict], query: str) -> None:
    """精简渲染只读搜索结果，绝不展示本机路径或 harness 安装信息。"""
    output_lines = [
        f"搜索：{query}",
        f"找到 {len(results)} 个 skill",
        "=" * 64,
    ]
    for index, row in enumerate(results, start=1):
        if index > 1:
            output_lines.append("-" * 64)
        display_name = row.get("display_name") or row.get("name")
        output_lines.append(
            f"[{index}/{len(results)}] {display_name or row['skill_id']}"
        )
        output_lines.append(f"ID：{row['skill_id']}")
        description = " ".join(str(row.get("description") or "").split())
        if len(description) > 180:
            description = f"{description[:177].rstrip()}..."
        output_lines.append(f"描述：{description or '（无描述）'}")
        output_lines.append(f"来源：{_source_label(row)}")
        match_summary = _match_summary(row)
        if match_summary:
            output_lines.append(f"匹配：{match_summary}")
        output_lines.append(f"下载：xskill download {row['skill_id']}")
    output_lines.append("=" * 64)
    _write_search_output("\n".join(output_lines))


def _render_search_results(
    results: list[dict], query: str, *, heading: str = "搜索",
) -> None:
    """渲染已经下载/安装的结果，不重新探测本机生态。"""
    harness_names = {
        "claude_code": "Claude Code",
        "codex": "Codex",
        "opencode": "OpenCode",
        "openclaw": "OpenClaw",
        "ngagent": "NGAgent",
        "nga3": "CodeAgent3 / NGA3",
        "cursor": "Cursor",
        "trae": "Trae",
    }
    output_lines = [
        f"{heading}：{query}",
        f"找到 {len(results)} 个 skill",
        "=" * 64,
    ]
    successful_installations = 0
    for index, row in enumerate(results, start=1):
        if index > 1:
            output_lines.append("-" * 64)
        display_name = row.get("display_name") or row.get("name")
        output_lines.append(
            f"[{index}/{len(results)}] {display_name or row['skill_id']}"
        )
        output_lines.append(f"ID：{row['skill_id']}")

        description = " ".join(str(row.get("description") or "").split())
        if len(description) > 180:
            description = f"{description[:177].rstrip()}..."
        output_lines.append(f"描述：{description or '（无描述）'}")

        source_path = str(row.get("source_path") or "")
        output_lines.append(f"来源: {_source_label(row)}")
        if source_path:
            output_lines.append(f"  {source_path}")

        match_summary = _match_summary(row)
        if match_summary:
            output_lines.append(f"匹配：{match_summary}")

        installation_records = row.get("installations")
        if not isinstance(installation_records, list):
            installation_records = []
        local_path = row.get("path")
        if local_path:
            output_lines.append(f"本地：{local_path}")
        successful_groups: dict[tuple[str, str], list[str]] = {}
        failed_records: list[dict] = []
        for record in installation_records:
            if not isinstance(record, dict):
                continue
            ecosystem = str(record.get("ecosystem") or "")
            harness_name = harness_names.get(ecosystem, ecosystem)
            if record.get("status") == "installed":
                group_key = (
                    str(record.get("target") or ""),
                    str(record.get("mode") or ""),
                )
                names = successful_groups.setdefault(group_key, [])
                if harness_name and harness_name not in names:
                    names.append(harness_name)
                successful_installations += 1
            elif record.get("status") == "failed":
                failed_record = dict(record)
                failed_record["harness_name"] = harness_name
                failed_records.append(failed_record)
        if successful_groups or failed_records:
            output_lines.append("已安装到：")
        for (target, mode), names in successful_groups.items():
            output_lines.append(f"  [成功] {' / '.join(names)} [{mode}]")
            output_lines.append(f"    {target}")
        for record in failed_records:
            error_text = " ".join(str(record.get("error") or "").split())
            output_lines.append(
                f"  [失败] {record['harness_name']} 安装失败"
            )
            output_lines.append(
                f"    目标：{record.get('target') or '（未知）'}"
            )
            output_lines.append(
                f"    原因：{error_text or '安装器未提供错误信息'}"
            )
    output_lines.append("=" * 64)
    output_lines.append(
        f"完成：{len(results)} 个 skill，"
        f"{successful_installations} 条 harness 安装记录"
    )
    _write_search_output("\n".join(output_lines))


def _safe_search_http_error(response) -> dict:
    """只从已知结构化错误中提取安全字段，绝不回显原始响应。"""
    canonical_messages = {
        "SKILL_HUB_SOURCE_UNAVAILABLE": "SkillHub 数据源暂时不可用",
        "SKILL_HUB_SEARCH_FAILED": "服务器执行 SkillHub 搜索时发生异常",
    }
    try:
        response_payload = response.json()
    except (TypeError, ValueError) as parse_error:
        error_type = (
            "TypeError" if isinstance(parse_error, TypeError) else "ValueError"
        )
        logging.getLogger("xskill.cli").warning(
            "search error JSON parse failed http_status=%s error_type=%s",
            int(response.status_code), error_type,
        )
        response_payload = {}
    if not isinstance(response_payload, dict):
        response_payload = {}
    raw_code = response_payload.get("code")
    code = raw_code if raw_code in canonical_messages else "HTTP_ERROR"
    message = canonical_messages.get(
        code, "服务器未提供可安全展示的结构化错误信息",
    )
    raw_request_id = response_payload.get("request_id")
    response_headers = getattr(response, "headers", {})
    header_request_id = (
        response_headers.get("X-Request-ID")
        if hasattr(response_headers, "get") else None
    )
    request_id = None
    if (
        isinstance(raw_request_id, str)
        and re.fullmatch(r"search-[0-9a-f]{16}", raw_request_id) is not None
        and header_request_id == raw_request_id
    ):
        request_id = raw_request_id
    safe_error = {
        "http_status": int(response.status_code),
        "code": code,
        "message": message[:200],
        "request_id": request_id,
    }
    if isinstance(response_payload.get("retryable"), bool):
        safe_error["retryable"] = response_payload["retryable"]
    return safe_error


def _normalize_download_agents(raw_agents: list[str]) -> list[str]:
    normalized: list[str] = []
    for raw_agent in raw_agents:
        canonical = _DOWNLOAD_AGENT_ALIASES.get(
            str(raw_agent).strip().lower(),
        )
        if canonical is None:
            raise ValueError(f"unsupported agent: {raw_agent}")
        if canonical not in normalized:
            normalized.append(canonical)
    return normalized


def _detected_download_agents() -> list[str]:
    from pathlib import Path
    from xskill.ecosystems import detect_known_ecosystems

    detected = {
        str(record.get("ecosystem") or "")
        for record in detect_known_ecosystems(home_root=Path.home())
        if isinstance(record, dict)
    }
    return [
        ecosystem for ecosystem, _cli_name, _label
        in _DOWNLOAD_AGENT_OPTIONS
        if ecosystem in detected
    ]


def _stdin_is_interactive() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def _prompt_download_agents(candidates: list[str]) -> list[str] | None:
    """用无依赖的编号多选询问 harness；None 表示用户取消。"""
    lines = ["选择要安装到的 harness（可多选）："]
    for index, ecosystem in enumerate(candidates, start=1):
        lines.append(
            f"  {index}. {_DOWNLOAD_AGENT_LABELS[ecosystem]}"
        )
    lines.append("输入编号（逗号/空格分隔）；直接回车全选；q 取消。")
    _write_search_output("\n".join(lines), to_stderr=True)
    while True:
        sys.stderr.write("> ")
        sys.stderr.flush()
        raw_selection = sys.stdin.readline()
        if raw_selection == "":
            return None
        selection = raw_selection.strip().lower()
        if selection in {"q", "quit", "cancel"}:
            return None
        if not selection:
            return list(candidates)
        tokens = [
            token for token in re.split(r"[\s,]+", selection) if token
        ]
        try:
            indexes = [int(token) for token in tokens]
        except ValueError:
            indexes = []
        if (
            indexes and all(1 <= index <= len(candidates) for index in indexes)
        ):
            return list(dict.fromkeys(
                candidates[index - 1] for index in indexes
            ))
        _write_search_output(
            f"请输入 1-{len(candidates)} 的编号，或 q 取消。",
            to_stderr=True,
        )


def _select_download_agents(args) -> tuple[list[str] | None, int]:
    """解析 download 的自动/交互选择；返回 (agents, rc)。"""
    try:
        explicit_agents = _normalize_download_agents(
            list(getattr(args, "agent", None) or [])
        )
    except ValueError as agent_error:
        _write_search_output(
            f"error: {agent_error}", to_stderr=True,
        )
        return None, 2

    if bool(getattr(args, "yes", False)):
        selected = explicit_agents or _detected_download_agents()
        if not selected:
            _write_search_output(
                "warning: 未检测到可安装的 harness；skill 将仅持久下载，"
                "也可用 --agent <name> -y 显式安装。",
                to_stderr=True,
            )
        return selected, 0

    if not _stdin_is_interactive():
        _write_search_output(
            "error: 当前不是交互终端；请使用可重复的 "
            "--agent <name> 并加 -y，或仅加 -y 自动选择已检测 harness。",
            to_stderr=True,
        )
        return None, 2
    candidates = explicit_agents or _detected_download_agents()
    if not candidates:
        _write_search_output(
            "warning: 未检测到可安装的 harness；skill 将仅持久下载，"
            "也可用 --agent <name> -y 显式安装。",
            to_stderr=True,
        )
        return [], 0
    selected = _prompt_download_agents(candidates)
    if selected is None:
        _write_search_output("已取消下载。", to_stderr=True)
        return None, 0
    return selected, 0


def cmd_search_hub(args, http=None, headers=None) -> int:
    """`xskill search <query>` —— 默认只搜元信息。

    结果由 BM25 关键词与语义向量混合检索自产 skill 与 SkillHub；语义服务
    不可用时退化为 BM25。下载由 ``xskill download <skill-id>`` 显式执行。
    ``--download`` 兼容旧 search：把全部命中放进 10 槽 LRU 并自动安装到
    已检测 harness。
    ``http``/``headers`` 参数仅测试注入用。
    """
    import json as _json
    import httpx

    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    query = " ".join(args.terms).strip()
    try:
        resp = http.get("/api/v1/team/skill_hub/search",
                        params={"query": query, "limit": args.top_k},
                        headers=headers)
        if resp.status_code == 404:
            _write_search_output(
                "error: server 版本过旧，不支持 skillhub 搜索（需 ≥0.6.17），"
                "请管理员先升级 server",
                to_stderr=True,
            )
            return 1
        if resp.status_code != 200:
            safe_error = _safe_search_http_error(resp)
            if args.json:
                _write_search_output(_json.dumps(
                    {"error": safe_error}, ensure_ascii=True, indent=2,
                ))
            else:
                error_lines = [
                    f"error: 搜索失败 HTTP {safe_error['http_status']}",
                    f"  原因: {safe_error['message']}",
                ]
                if safe_error["request_id"]:
                    error_lines.append(
                        f"  错误编号: {safe_error['request_id']}"
                    )
                _write_search_output(
                    "\n".join(error_lines), to_stderr=True,
                )
            return 1
        payload = resp.json()
        results = payload.get("results", [])
        search_meta = payload.get("meta") or {}
        _emit_skillhub_search_meta_warnings(search_meta, has_results=bool(results))
        if not results:
            if args.json:
                _write_search_output("[]")
            else:
                if search_meta.get("corpus_empty"):
                    _write_search_output("skillhub 暂无可搜索的 skill")
                else:
                    _write_search_output("skillhub 无匹配 skill")
            return 0
        if getattr(args, "download", False):
            from xskill.config import XSKILL_HOME
            from xskill.team.client.search_slots import SearchSlots

            slots = SearchSlots(xskill_home=XSKILL_HOME)
            installed = []
            for result in results:
                bundle = http.get(
                    f"/api/v1/team/skill/{result['skill_id']}/bundle",
                    headers=headers,
                )
                if bundle.status_code != 200:
                    _write_search_output(
                        f"warning: 拉取 {result['skill_id']} 失败 "
                        f"HTTP {bundle.status_code}",
                        to_stderr=True,
                    )
                    continue
                slot_result = slots.install(
                    result, bundle.content, query=query,
                    return_details=True,
                )
                local_path = slot_result["cache_path"]
                installed_entry = dict(result)
                installed_entry["name"] = (
                    result.get("display_name") or result["skill_id"]
                )
                installed_entry["path"] = str(local_path)
                installed_entry["cache_path"] = str(local_path)
                installed_entry["installations"] = [
                    dict(record)
                    for record in slot_result["installations"]
                ]
                installed.append(installed_entry)
    except (httpx.HTTPError, OSError) as network_error:
        _write_search_output(
            f"error: 无法连接 team server（{type(network_error).__name__}），"
            "server 可能未响应，请检查网络或联系管理员",
            to_stderr=True,
        )
        return 1
    output_results = (
        installed if getattr(args, "download", False) else results
    )
    if args.json:
        _write_search_output(_json.dumps(
            output_results, ensure_ascii=True, indent=2,
        ))
        return 0
    if getattr(args, "download", False):
        _render_search_results(output_results, query)
    else:
        _render_search_metadata_results(output_results, query)
    return 0


def _clip_search_description(text: str) -> str:
    description = " ".join(str(text or "").split())
    if len(description) > 180:
        return f"{description[:177].rstrip()}..."
    return description


def _traj_search_extra_flags(args) -> str:
    if getattr(args, "local", False):
        return "--local"
    return ""


def _render_traj_search_lines(
    hits: list[dict], query: str, *, meta: dict | None = None, extra_flags: str = "",
) -> None:
    from xskill.traj_browse import format_listing

    info = meta or {}
    total = int(info.get("total") if info.get("total") is not None else len(hits))
    page = int(info.get("page") or 1)
    page_size = int(info.get("page_size") or max(len(hits), 1))
    _write_search_output(format_listing(
        query, hits, total=total, page=page, page_size=page_size,
        extra_flags=extra_flags,
    ))


def _traj_match_line(hit: dict) -> str:
    labels: list[str] = []
    for item in hit.get("sources") or []:
        name = str(item)
        if name == "vector":
            labels.append("语义")
        elif name == "keyword":
            labels.append("关键词")
        elif name:
            labels.append(name)
    score = f"{float(hit.get('score') or 0.0):.3f}"
    if labels:
        return f"{score}（{'、'.join(labels)}）"
    return score


def _render_search_kind_hits(
    hits: list[dict], query: str, *, kind: str, meta: dict | None = None,
) -> None:
    unknown = list((meta or {}).get("unknown_names") or [])
    if unknown:
        _write_search_output(
            "warning: 未识别工号 " + "、".join(unknown),
            to_stderr=True,
        )
    if kind != "atom":
        _render_traj_search_lines(
            hits, query, meta=meta, extra_flags=str((meta or {}).get("extra_flags") or ""),
        )
        return
    if not hits:
        if (meta or {}).get("corpus_empty"):
            _write_search_output(
                "Atom 索引尚未建成，或指定工号还没有可搜目录",
            )
        else:
            _write_search_output(f"Atom 无匹配：{query}")
        return
    count_label = f"找到 {len(hits)} 个 Atom"
    output_lines = [
        f"搜索：{query}",
        count_label,
        "=" * 64,
    ]
    for index, hit in enumerate(hits, start=1):
        if index > 1:
            output_lines.append("-" * 64)
        title = (
            hit.get("intent")
            or hit.get("summary")
            or hit.get("traj_id")
            or "(unnamed)"
        )
        description = hit.get("summary") or ""
        output_lines.append(f"[{index}/{len(hits)}] {title}")
        output_lines.append(f"轨迹 ID：{hit.get('traj_id') or '-'}")
        output_lines.append(f"工号：{hit.get('user') or '（未知）'}")
        if hit.get("atom_id"):
            output_lines.append(f"Atom ID：{hit['atom_id']}")
        start = hit.get("offset_start")
        end = hit.get("offset_end")
        if start is not None or end is not None:
            output_lines.append(f"行号：L{start}-L{end}")
        output_lines.append(
            f"描述：{_clip_search_description(description) or '（无描述）'}"
        )
        output_lines.append(f"匹配：{_traj_match_line(hit)}")
        used = [str(item) for item in (hit.get("used_skills") or []) if item]
        if used:
            output_lines.append("用过：" + "、".join(used))
    output_lines.append("=" * 64)
    _write_search_output("\n".join(output_lines))


def _local_traj_md_hint() -> str:
    """``--local`` 时告诉 agent 本机 traj_*.md 在哪，方便用 harness 自带 grep。"""
    from xskill.traj_search import iter_local_bridge_session_dirs

    directories = [
        str(path) for _label, path in iter_local_bridge_session_dirs()
        if path.is_dir()
    ]
    if not directories:
        return (
            "本机还没有 ~/.xskill/*_sessions。"
            "可先 xskill init，再用本 harness 的 grep 搜这些目录里的 traj_*.md。"
        )
    lines = [
        "本机轨迹原文目录如下，可用本 harness 的 grep 直接搜里面的 traj_*.md：",
    ]
    lines.extend(f"  {directory}" for directory in directories)
    return "\n".join(lines)


def _write_local_traj_md_hint(*, json_mode: bool) -> None:
    _write_search_output(_local_traj_md_hint(), to_stderr=json_mode)


def _maybe_bootstrap_local_traj() -> None:
    """standalone 或 --local 时，首次把本机 harness 会话转成可搜轨迹。

    提示一律打 stderr，避免污染 ``--json`` 的 stdout。
    """
    from xskill.ecosystems.local_bootstrap import ensure_local_sessions

    report = ensure_local_sessions()
    if not report.get("ran"):
        return
    harnesses = [str(name) for name in (report.get("harnesses") or [])]
    new_count = sum((report.get("bridged") or {}).values())
    if harnesses:
        message = (
            f"已扫描本机 {('、'.join(harnesses))}，转换 {new_count} 条新会话。"
            "之后可用 xskill traj search。"
        )
    else:
        message = (
            "未检测到 Claude Code、Codex、Cursor 等 harness。"
            "装好其中之一后再跑 xskill init。"
        )
    _write_search_output(message, to_stderr=True)


def cmd_search_traj(args, http=None, headers=None) -> int:
    """`xskill traj search <query>` —— 搜已上传轨迹文件，不经拆分代理。"""
    return _cmd_search_kind(args, kind="traj", http=http, headers=headers)


def cmd_search_atom(args, http=None, headers=None) -> int:
    """`xskill atom search <query>` —— 搜已拆好的 Atom。

    Atom 是拆分代理的中间产物，粒度可能随版本变化。
    """
    return _cmd_search_kind(args, kind="atom", http=http, headers=headers)


def _cmd_search_kind(args, *, kind: str, http=None, headers=None) -> int:
    from xskill.traj_search import parse_search_names

    terms = [str(item) for item in (getattr(args, "terms", None) or []) if item]
    cards = bool(getattr(args, "cards", False)) if kind == "traj" else False
    id_mode = bool(cards and terms and all(item.startswith("traj_") for item in terms))
    query = "" if id_mode else " ".join(terms).strip()
    usage = "xskill atom search <query>" if kind == "atom" else "xskill traj search <query>"
    if not query and not id_mode:
        _write_search_output(f"error: 用法 {usage}", to_stderr=True)
        return 2
    page = int(getattr(args, "page", 1) or 1)
    if page < 1:
        _write_search_output("error: --page 从 1 起", to_stderr=True)
        return 2
    names = parse_search_names(getattr(args, "name", "") or "")
    force_team = getattr(args, "team", False)
    force_local = getattr(args, "local", False)
    extra = _traj_search_extra_flags(args) if kind == "traj" else ""
    if force_local:
        return _cmd_search_kind_local(
            query, kind=kind, top_k=args.top_k, json_mode=args.json, names=names,
            announce_local_dirs=True, cards=cards, page=page, card_ids=terms if id_mode else None,
            extra_flags=extra,
        )
    if force_team:
        return _cmd_search_kind_team(
            query, kind=kind, args=args, http=http, headers=headers, names=names,
            cards=cards, page=page, card_ids=terms if id_mode else None,
        )
    from xskill.runtime import role
    if role() == "client":
        return _cmd_search_kind_team(
            query, kind=kind, args=args, http=http, headers=headers, names=names,
            cards=cards, page=page, card_ids=terms if id_mode else None,
        )
    return _cmd_search_kind_local(
        query, kind=kind, top_k=args.top_k, json_mode=args.json, names=names,
        cards=cards, page=page, card_ids=terms if id_mode else None,
        extra_flags=extra,
    )


def _cmd_search_kind_local(
    query: str, *, kind: str, top_k: int, json_mode: bool, names: list[str],
    announce_local_dirs: bool = False, cards: bool = False, page: int = 1,
    card_ids: list[str] | None = None, extra_flags: str = "",
) -> int:
    import json as _json

    from xskill.traj_search import search_indexed_atoms

    if names:
        _write_search_output(
            "warning: --name 仅 team 检索有效，本机检索忽略",
            to_stderr=True,
        )
    if kind == "traj":
        _maybe_bootstrap_local_traj()
        return _cmd_search_traj_local(
            query, json_mode=json_mode, cards=cards, page=page,
            card_ids=card_ids, extra_flags=extra_flags,
            announce_local_dirs=announce_local_dirs, top_k=top_k,
        )
    try:
        hits = search_indexed_atoms(query, top_k=top_k)
    except Exception as search_error:
        _write_search_output(
            f"error: 本地Atom检索失败（{type(search_error).__name__}）",
            to_stderr=True,
        )
        return 1
    if json_mode:
        _write_search_output(_json.dumps(hits, ensure_ascii=True, indent=2))
        return 0
    from xskill.pipeline.registry import all_index_paths

    meta = {"corpus_empty": not hits and not all_index_paths()}
    _render_search_kind_hits(hits, query, kind="atom", meta=meta)
    return 0


def _cmd_search_traj_local(
    query: str, *, json_mode: bool, cards: bool, page: int,
    card_ids: list[str] | None, extra_flags: str,
    announce_local_dirs: bool, top_k: int,
) -> int:
    import json as _json

    from xskill.traj_browse import (
        CARDS_MAX,
        LIST_PAGE,
        find_query_hits,
        format_cards,
        listing_rows,
        page_slice,
        format_listing,
    )

    try:
        if card_ids:
            ordered_ids = list(card_ids)
            matches = []
        else:
            matches = find_query_hits(query)
            ordered_ids = [hit.traj_id for hit in matches]
        if cards:
            size = CARDS_MAX
            shown_ids = page_slice(ordered_ids, page, size)
            leftover = max(0, len(ordered_ids) - ((page - 1) * size + len(shown_ids)))
            text = format_cards(
                shown_ids, leftover=leftover, query=query,
                page=page, extra_flags=extra_flags,
            )
            if json_mode:
                _write_search_output(_json.dumps(
                    {"text": text, "traj_ids": shown_ids, "page": page, "total": len(ordered_ids)},
                    ensure_ascii=True, indent=2,
                ))
            else:
                _write_search_output(text)
        else:
            if card_ids:
                _write_search_output(
                    "error: 指定 traj_id 时请加 --cards",
                    to_stderr=True,
                )
                return 2
            size = max(1, min(int(top_k or LIST_PAGE), LIST_PAGE))
            shown = listing_rows(page_slice(matches, page, size))
            if json_mode:
                _write_search_output(_json.dumps(shown, ensure_ascii=True, indent=2))
            else:
                _write_search_output(format_listing(
                    query, shown, total=len(matches), page=page, page_size=size,
                    extra_flags=extra_flags,
                ))
    except Exception as search_error:
        _write_search_output(
            f"error: 本地轨迹检索失败（{type(search_error).__name__}）",
            to_stderr=True,
        )
        return 1
    if announce_local_dirs:
        _write_local_traj_md_hint(json_mode=json_mode)
    return 0


def _cmd_search_kind_team(
    query: str, *, kind: str, args, http=None, headers=None, names: list[str],
    cards: bool = False, page: int = 1, card_ids: list[str] | None = None,
) -> int:
    import json as _json
    import httpx

    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    params: dict[str, object] = {"query": query, "limit": args.top_k}
    if kind == "traj":
        params["page"] = page
        if cards:
            params["cards"] = "1"
        if card_ids:
            params["ids"] = ",".join(card_ids)
    if names:
        params["names"] = ",".join(names)
    path = (
        "/api/v1/team/atoms/search"
        if kind == "atom"
        else "/api/v1/team/trajectories/search"
    )
    label = "Atom" if kind == "atom" else "轨迹"
    try:
        resp = http.get(path, params=params, headers=headers)
    except (httpx.HTTPError, OSError) as network_error:
        _write_search_output(
            f"error: 无法连接 team server（{type(network_error).__name__}），"
            "server 可能未响应，请检查网络或联系管理员",
            to_stderr=True,
        )
        return 1
    if resp.status_code == 404:
        _write_search_output(
            f"error: server 版本过旧，不支持{label}检索，请管理员先升级 server",
            to_stderr=True,
        )
        return 1
    if resp.status_code != 200:
        _write_search_output(
            f"error: {label}检索失败 HTTP {resp.status_code}",
            to_stderr=True,
        )
        return 1
    payload = resp.json()
    hits = payload.get("results") or []
    meta = payload.get("meta") or {}
    if args.json:
        if kind == "traj" and payload.get("text"):
            _write_search_output(_json.dumps(payload, ensure_ascii=True, indent=2))
        else:
            _write_search_output(_json.dumps(hits, ensure_ascii=True, indent=2))
        return 0
    if kind == "traj" and payload.get("text"):
        _write_search_output(str(payload["text"]))
        return 0
    if kind == "traj":
        meta = dict(meta)
        meta["extra_flags"] = ""
        _render_search_kind_hits(hits, query, kind=kind, meta=meta)
        return 0
    _render_search_kind_hits(hits, query, kind=kind, meta=meta)
    return 0


@_guard_cli_mutation
def cmd_search(args) -> int:
    """`xskill search` 部署模式自适应入口（#201）。

    只搜 skill。轨迹与 Atom 走 ``xskill traj search``、``xskill atom search``，
    不再看查询词首词。``--team`` / ``--local`` 显式覆盖 >
    team client 状态文件（已 connect → SkillHub 路径）> 本地技能库路径。
    """
    if getattr(args, "team", False):
        return cmd_search_hub(args)
    if getattr(args, "local", False):
        return _cmd_search_local(args)
    from xskill.runtime import role
    if role() == "client":
        return cmd_search_hub(args)
    return _cmd_search_local(args)


def _cmd_search_local(args, *, post=None) -> int:
    """本地技能库搜索：优先本机 daemon 语义检索，不可用时回退 BM25。

    降级必须对用户可见（stderr 警告），不静默空结果也不 traceback——
    与 server 端 skill_hub「语义不可用退化 BM25」同一契约。
    ``post`` 参数仅测试注入用。
    """
    import json as _json

    from xskill.runtime import read_status

    query = " ".join(args.terms).strip()
    if getattr(args, "download", False):
        _write_search_output(
            "warning: --download 仅 team 模式有效，本地技能已在本机，忽略",
            to_stderr=True,
        )

    st = read_status()
    hits: list[dict] = []
    semantic_ok = False
    if st.get("running") and st.get("port"):
        if post is None:
            import httpx

            def post(url, **kw):
                return httpx.post(url, trust_env=False, timeout=15.0, **kw)
        try:
            resp = post(
                f"http://127.0.0.1:{st['port']}/api/v1/skills/search",
                json={"query": query, "top_k": args.top_k},
            )
            if resp.status_code == 200:
                data = resp.json()
                # 兼容历史空索引 dict 包络（#46 Bug A 的形状）：统一成 list
                if isinstance(data, dict):
                    data = data.get("results", [])
                if isinstance(data, list):
                    semantic_ok = True
                    hits = [h for h in data if isinstance(h, dict)]
        except Exception as search_error:  # noqa: BLE001 — 降级路径必须兜住
            logger.debug("local semantic search failed: %s", search_error)

    used_bm25 = False
    if not hits:
        if not st.get("running"):
            _write_search_output(
                "⚠ 本地 daemon 未运行（先 `xskill serve`），"
                "本次搜索回退 BM25 关键词检索",
                to_stderr=True,
            )
        elif not semantic_ok:
            _write_search_output(
                "⚠ 本地语义搜索不可用（embedding 未配置或索引缺失），"
                "本次搜索回退 BM25 关键词检索",
                to_stderr=True,
            )
        bm25_hits = _local_bm25_hits(query, top_k=args.top_k)
        if bm25_hits and semantic_ok:
            _write_search_output(
                "⚠ 语义索引无命中（索引未建或 embedding 未配置），"
                "以下为 BM25 关键词匹配结果",
                to_stderr=True,
            )
        hits = bm25_hits
        used_bm25 = True

    if getattr(args, "json", False):
        _write_search_output(_json.dumps(hits, ensure_ascii=True, indent=2))
        return 0
    if not hits:
        _write_search_output("本地技能库无匹配 skill")
        return 0
    _render_local_search_results(hits, query, keyword_only=used_bm25)
    return 0


def _local_bm25_hits(query: str, *, top_k: int) -> list[dict]:
    """对本地 skill 的 name+description+tags 做 BM25 关键词检索。

    分词复用 skillhub 的 ``_tokenize``（ASCII 切词 + 中文 bigram），打分
    复用 skillhub 的 Lucene 风格公式 ``log(1 + (N-df+0.5)/(df+0.5))``
    （k1=1.2, b=0.75）——IDF 恒正，本地小语料（几个 skill）不会像
    BM25Okapi 那样把全部分数压成 0。"""
    import math

    from xskill.config import resolve_local_skill_dir
    from xskill.recommend.skillhub import BM25_B, BM25_K1, _tokenize
    from xskill.skill.skill import _load_skill

    skill_dir = resolve_local_skill_dir()
    entries: list[dict] = []
    if skill_dir.exists():
        for d in sorted(skill_dir.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            fm, _body, _path = _load_skill(d)
            if not fm:
                continue
            meta = fm.get("metadata", {}) or {}
            description = (fm.get("description") or "").strip()
            tags = [str(t) for t in (meta.get("tags", []) or [])]
            entries.append({
                "skill_name": d.name,
                "description": description,
                "tags": tags,
                "version": int(meta.get("version", 0) or 0),
                "text": " ".join([d.name, description, *tags]),
            })

    query_tokens = set(_tokenize(query))
    if not entries or not query_tokens:
        return []
    corpus = [_tokenize(e["text"]) for e in entries]
    doc_count = len(corpus)
    avg_doc_len = sum(len(doc) for doc in corpus) / doc_count
    if avg_doc_len == 0:
        return []
    doc_freq = {
        token: sum(1 for doc in corpus if token in doc)
        for token in query_tokens
    }
    scores: list[float] = []
    for doc in corpus:
        score = 0.0
        for token in query_tokens:
            tf = doc.count(token)
            if tf == 0 or doc_freq[token] == 0:
                continue
            idf = math.log(
                1 + (doc_count - doc_freq[token] + 0.5)
                / (doc_freq[token] + 0.5)
            )
            denominator = tf + BM25_K1 * (
                1 - BM25_B + BM25_B * len(doc) / avg_doc_len
            )
            score += idf * tf * (BM25_K1 + 1) / denominator
        scores.append(score)
    ranked = sorted(
        zip(entries, scores), key=lambda pair: pair[1], reverse=True,
    )
    out: list[dict] = []
    for entry, score in ranked[:top_k]:
        if score <= 0:
            continue
        hit = {k: v for k, v in entry.items() if k != "text"}
        hit["bm25_score"] = float(score)
        out.append(hit)
    return out


def _render_local_search_results(
    hits: list[dict], query: str, *, keyword_only: bool,
) -> None:
    """渲染本地技能库搜索结果（本机 skill，无下载步骤）。"""
    mode_label = "BM25 关键词" if keyword_only else "语义"
    output_lines = [
        f"搜索：{query}（本地技能库，{mode_label}）",
        f"找到 {len(hits)} 个 skill",
        "=" * 64,
    ]
    for index, row in enumerate(hits, start=1):
        if index > 1:
            output_lines.append("-" * 64)
        output_lines.append(
            f"[{index}/{len(hits)}] {row.get('skill_name') or '(unnamed)'}"
        )
        description = " ".join(str(row.get("description") or "").split())
        if len(description) > 180:
            description = f"{description[:177].rstrip()}..."
        output_lines.append(f"描述：{description or '（无描述）'}")
        if row.get("similarity") is not None:
            output_lines.append(f"匹配：语义相似度 {row['similarity']:.4f}")
        elif row.get("bm25_score") is not None:
            output_lines.append(f"匹配：BM25 {row['bm25_score']:.2f}")
    output_lines.append("=" * 64)
    _write_search_output("\n".join(output_lines))


@_guard_cli_mutation
def cmd_download(args, http=None, headers=None) -> int:
    """`xskill download <skill-id>` —— 显式下载并持久安装一个搜索结果。"""
    import json as _json
    import zipfile
    import httpx
    from xskill.config import XSKILL_HOME
    from xskill.team.client.search_slots import DownloadedSkills

    skill_id = str(args.skill_id).strip()
    if (
        not skill_id or skill_id in {".", ".."}
        or "/" in skill_id or "\\" in skill_id or "\x00" in skill_id
    ):
        _write_search_output("error: 非法 skill ID", to_stderr=True)
        return 2
    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    selected_agents, selection_rc = _select_download_agents(args)
    if selected_agents is None:
        return selection_rc
    try:
        metadata_response = http.get(
            f"/api/v1/team/skill_hub/entry/{skill_id}",
            headers=headers,
        )
        if metadata_response.status_code != 200:
            _write_search_output(
                f"error: 找不到可下载的 skill（HTTP "
                f"{metadata_response.status_code}）",
                to_stderr=True,
            )
            return 1
        result = metadata_response.json().get("result")
        if not isinstance(result, dict):
            _write_search_output(
                "error: server 返回了无效的 skill 元信息",
                to_stderr=True,
            )
            return 1
        bundle = http.get(
            f"/api/v1/team/skill/{skill_id}/bundle",
            headers=headers,
        )
        if bundle.status_code != 200:
            _write_search_output(
                f"error: 下载 skill 失败（HTTP {bundle.status_code}）",
                to_stderr=True,
            )
            return 1
        manager = DownloadedSkills(xskill_home=XSKILL_HOME)
        installed = manager.install(
            result, bundle.content, ecosystems=selected_agents,
            return_details=True,
        )
        output = dict(result)
        output["name"] = result.get("display_name") or skill_id
        output["path"] = str(installed["path"])
        output["installations"] = [
            dict(record) for record in installed["installations"]
        ]
    except (
        httpx.HTTPError, OSError, RuntimeError, ValueError, zipfile.BadZipFile,
    ) as download_error:
        _write_search_output(
            f"error: 下载失败（{type(download_error).__name__}）",
            to_stderr=True,
        )
        return 1
    if args.json:
        _write_search_output(_json.dumps(
            output, ensure_ascii=True, indent=2,
        ))
    else:
        _render_search_results([output], skill_id, heading="下载")
    return 0


@_guard_cli_mutation
def cmd_upload(args, http=None, headers=None) -> int:
    """`xskill upload <dir>` —— 打包 skill 文件夹上传到 server 的 user skillhub。

    server 落盘到 ``<skillhub>/user_skill_hub/<用户目录>/<skill名>/``，之后
    团队成员可用 `xskill search` 搜到。``http``/``headers`` 仅测试注入用。
    """
    import io as _io
    import json as _json
    import zipfile as _zipfile
    import httpx
    from pathlib import Path
    from xskill.skill.frontmatter import FrontmatterError, parse_strict

    skill_dir = Path(args.path).expanduser().resolve()
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        print(f"error: {skill_dir} 下没有 SKILL.md，不是合法 skill 目录",
              file=sys.stderr)
        return 2
    try:
        frontmatter, _body = parse_strict(skill_md.read_text(encoding="utf-8"))
    except (FrontmatterError, UnicodeDecodeError) as bad_skill:
        print(f"error: SKILL.md 校验失败: {bad_skill}", file=sys.stderr)
        return 2

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, "w", compression=_zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(skill_dir.rglob("*")):
            rel_parts = file_path.relative_to(skill_dir).parts
            if any(part in (".git", "__pycache__") or part.startswith(".xskill_")
                   for part in rel_parts):
                continue
            if file_path.is_file():
                zf.write(file_path, file_path.relative_to(skill_dir).as_posix())
    payload = buffer.getvalue()
    if len(payload) > 20 * 1024 * 1024:
        print("error: 打包后超过 20MB，请清理 skill 目录里的大文件",
              file=sys.stderr)
        return 2

    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    archive_name = f"{frontmatter['name']}.zip"
    try:
        resp = http.post("/api/v1/team/skill_hub/upload",
                         files={"file": (archive_name, payload, "application/zip")},
                         headers=headers)
        if resp.status_code == 404:
            print("error: server 版本过旧，不支持 skill 上传（需 ≥0.6.17），"
                  "请管理员先升级 server", file=sys.stderr)
            return 1
        if resp.status_code != 200:
            print(f"error: 上传失败 HTTP {resp.status_code}: {resp.text[:300]}",
                  file=sys.stderr)
            return 1
        stored = resp.json()
    except (httpx.HTTPError, OSError) as network_error:
        print(f"error: 无法连接 team server（{type(network_error).__name__}: "
              f"{network_error}），server 可能未响应，请检查网络或联系管理员",
              file=sys.stderr)
        return 1
    if args.json:
        print(_json.dumps(stored, ensure_ascii=False, indent=2))
        return 0
    print(f"uploaded: {stored['display_name']}  ({stored['skill_id']})")
    print(f"  server 路径: {stored['stored_path']}")
    print("  团队成员现在可以: xskill search "
          f"{stored['display_name']}")
    return 0


def _parse_sse_block(block: str) -> dict | None:
    import json as _json
    for line in block.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if not payload:
                continue
            try:
                parsed = _json.loads(payload)
            except _json.JSONDecodeError:
                return None
            if isinstance(parsed, dict):
                return parsed
    return None


@_guard_cli_mutation
def cmd_generate(args, http=None, headers=None) -> int:
    """`xskill generate "指令"` —— 在 team server 上即时生成或改写 skill。"""
    import httpx

    instruction = " ".join(args.instruction).strip()
    if not instruction:
        print("error: instruction 不能为空", file=sys.stderr)
        return 2
    names = [
        part.strip()
        for part in str(getattr(args, "name", "") or "").split(",")
        if part.strip()
    ]
    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    try:
        resp = http.post(
            "/api/v1/team/generate",
            json={"instruction": instruction, "names": names},
            headers=headers,
        )
        if resp.status_code == 404:
            print(
                "error: server 版本过旧，不支持 generate，请管理员先升级 server",
                file=sys.stderr,
            )
            return 1
        if resp.status_code != 200:
            print(
                f"error: generate 提交失败 HTTP {resp.status_code}: "
                f"{resp.text[:300]}",
                file=sys.stderr,
            )
            return 1
        job_id = resp.json().get("job_id")
        if not job_id:
            print("error: server 未返回 job_id", file=sys.stderr)
            return 1
        print(f"generate job {job_id}", flush=True)
        stream_timeout = httpx.Timeout(None)
        with httpx.Client(
            base_url=str(http.base_url),
            timeout=stream_timeout,
            trust_env=False,
        ) as stream_http:
            with stream_http.stream(
                "GET",
                f"/api/v1/team/generate/{job_id}/events",
                headers=headers,
            ) as stream:
                if stream.status_code != 200:
                    print(
                        f"error: 无法读取 generate 日志 HTTP {stream.status_code}",
                        file=sys.stderr,
                    )
                    return 1
                buffer = ""
                final = None
                for text in stream.iter_text():
                    buffer += text
                    while "\n\n" in buffer:
                        block, buffer = buffer.split("\n\n", 1)
                        event = _parse_sse_block(block)
                        if event is None:
                            continue
                        if event.get("type") == "log":
                            chunk = event.get("chunk") or ""
                            if chunk:
                                sys.stdout.write(chunk)
                                sys.stdout.flush()
                        elif event.get("type") == "ping":
                            status = event.get("status") or ""
                            if status == "queued":
                                print("仍在排队，等待席位…", flush=True)
                            else:
                                print("仍在执行…", flush=True)
                        elif event.get("type") == "done":
                            final = event
                if final is None and buffer.strip():
                    final = _parse_sse_block(buffer)
    except (httpx.HTTPError, OSError) as network_error:
        print(
            f"error: 无法连接 team server（{type(network_error).__name__}），"
            "server 可能未响应，请检查网络或联系管理员",
            file=sys.stderr,
        )
        return 1
    if not final:
        print("error: generate 结束但没有收到完成事件", file=sys.stderr)
        return 1
    if not final.get("ok"):
        err = final.get("error") or "generate 失败"
        print(f"error: {err}", file=sys.stderr)
        return 1
    skills = final.get("skill_names") or []
    pinned = final.get("pinned") or []
    if skills:
        print("generate 完成: " + "、".join(skills))
    else:
        print("generate 完成")
    if pinned:
        print("已钉到发起人推荐列表: " + "、".join(pinned))
    return 0


def _is_thin_team_client() -> bool:
    """已 connect 且本机没有 standalone/server 的 watch_dirs → 瘦客户端。"""
    from xskill.config import get_team_client_state_path
    return (
        get_team_client_state_path().is_file()
        and _standalone_watch_dir_count() == 0
    )


def _local_import_skill_dir():
    from xskill.config import resolve_local_skill_dir
    return resolve_local_skill_dir()


def _print_import_result(imported, *, json_mode: bool) -> None:
    import json as _json
    if json_mode:
        print(_json.dumps({
            "name": imported.name,
            "sha": imported.sha,
            "existed": imported.existed,
            "baby_overwritten": imported.baby_overwritten,
            "staging_kept": imported.staging_kept,
            "main_round_scores_cleared": imported.main_round_scores_cleared,
            "stash_path": imported.stash_path,
            "warnings": imported.warnings,
            "pinned": imported.pinned,
        }, ensure_ascii=False, indent=2))
        return
    verb = "更新" if imported.existed else "纳入"
    print(f"imported: {imported.name}  ({verb} 主干 {imported.sha[:8]})")
    if imported.pinned:
        print("已钉到发起人推荐列表: " + "、".join(imported.pinned))
    if imported.baby_overwritten:
        print("  原来停在预备分支 baby 的草稿已被这次导入覆盖")
    if imported.staging_kept:
        print("  灰度分支 staging 仍在，继续和新主干对比"
              f"（清了当前轮主干体验分 {imported.main_round_scores_cleared} 条）")
    if imported.stash_path:
        print(f"  未提交内容已拷到 {imported.stash_path}，本机已换成这次导入的版本")
    for warning in imported.warnings:
        print(f"warning: {warning}", file=sys.stderr)


@_guard_cli_mutation
def cmd_import(args, http=None, headers=None) -> int:
    """`xskill import <路径>` —— 把已有技能目录纳入自有仓，不是 upload。"""
    from pathlib import Path
    from xskill.config import XSKILL_HOME
    from xskill.skill.importer import discover_import_sources, import_skill_path

    source = Path(args.path).expanduser()
    try:
        sources = discover_import_sources(source)
    except FileNotFoundError as missing:
        print(f"error: {missing}", file=sys.stderr)
        return 2

    if _is_thin_team_client():
        return _cmd_import_team(
            args, sources, http=http, headers=headers,
        )

    home = Path.home()
    skill_dir = _local_import_skill_dir()
    try:
        results = import_skill_path(
            skill_dir, source, install=True, home_root=home,
            stash_home=XSKILL_HOME,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as failed:
        print(f"error: {failed}", file=sys.stderr)
        return 1
    for imported in results:
        _print_import_result(imported, json_mode=args.json)
    return 0


def _cmd_import_team(args, sources, *, http=None, headers=None) -> int:
    import httpx
    from pathlib import Path
    from xskill.config import (
        XSKILL_HOME,
        get_team_client_history_path,
        get_team_client_state_path,
        resolve_local_skill_dir,
        resolve_team_client_skill_dir,
    )
    from xskill.skill.importer import (
        HARNESS_IMPORT_WARNING,
        ImportResult,
        is_harness_skill_path,
        maybe_stash_overwrite_dir,
        pack_import_zip,
    )
    from xskill.team.client.import_follow import follow_imported_skill
    from xskill.team.client.state import load_client_state

    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
        http.timeout = 120.0

    skill_dir = resolve_team_client_skill_dir(resolve_local_skill_dir())
    home = Path.home()
    state = load_client_state(get_team_client_state_path())
    history_path = get_team_client_history_path(state.server_url)

    for source in sources:
        name = source.name
        if is_harness_skill_path(source, home_root=home):
            print(f"warning: {HARNESS_IMPORT_WARNING}", file=sys.stderr)
        stash = maybe_stash_overwrite_dir(
            source, name, home_root=XSKILL_HOME,
        )
        working = skill_dir / name
        if working.exists() and working.resolve() != source.resolve():
            extra = maybe_stash_overwrite_dir(
                working, name, home_root=XSKILL_HOME,
            )
            stash = stash or extra
        payload = pack_import_zip(source, include_git=True)
        if len(payload) > 50 * 1024 * 1024:
            print(f"error: {name} 打包后超过 50MB", file=sys.stderr)
            return 2
        try:
            resp = http.post(
                "/api/v1/team/skills/import",
                files={"file": (f"{name}.zip", payload, "application/zip")},
                data={"name": name},
                headers=headers,
            )
        except (httpx.HTTPError, OSError) as network_error:
            print(f"error: 无法连接 team server（{type(network_error).__name__}: "
                  f"{network_error}）", file=sys.stderr)
            return 1
        if resp.status_code == 404:
            print("error: server 版本过旧，不支持技能纳入（需含 /skills/import）",
                  file=sys.stderr)
            return 1
        if resp.status_code != 200:
            print(f"error: 纳入失败 HTTP {resp.status_code}: {resp.text[:300]}",
                  file=sys.stderr)
            return 1
        body = resp.json()
        imported = ImportResult(
            name=body.get("name") or name,
            existed=bool(body.get("existed")),
            sha=str(body.get("sha") or ""),
            baby_overwritten=bool(body.get("baby_overwritten")),
            staging_kept=bool(body.get("staging_kept")),
            main_round_scores_cleared=int(
                body.get("main_round_scores_cleared") or 0
            ),
            stash_path=str(stash) if stash else "",
            pinned=list(body.get("pinned") or []),
        )
        if is_harness_skill_path(source, home_root=home):
            imported.warnings.append(HARNESS_IMPORT_WARNING)
        try:
            follow_imported_skill(
                http=http,
                headers=headers,
                skill_dir=skill_dir,
                name=imported.name,
                sha=imported.sha,
                home_root=home,
                history_path=history_path,
            )
        except RuntimeError as follow_error:
            print(f"error: 本机跟上这次主干失败: {follow_error}", file=sys.stderr)
            return 1
        _print_import_result(imported, json_mode=args.json)
    return 0


@_guard_cli_mutation
def cmd_read(args, xskill=None) -> int:
    """`xskill read <PATH>` —— 把 ngagent、opencode 的 db 桥接入库。"""
    del xskill
    path = getattr(args, "path", None)
    if not path:
        print("error: 用法 xskill read <db路径>", file=sys.stderr)
        return 2
    from xskill.pipeline.db_ingest import read_db_files
    try:
        summary = read_db_files(
            path,
            eco=args.eco,
            register=not args.no_register,
            recursive=args.recursive,
        )
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(
        f"read: {len(summary['db_files'])} db 文件 → 桥接 {summary['bridged']} "
        f"条轨迹到 {summary['target_dir']}"
    )
    if not args.no_register:
        print("已注册为 watch_dir —— 启动 `xskill serve` 后将自动拆分入库。")
    return 0


def cmd_read_traj(args, http=None, headers=None) -> int:
    """`xskill traj read <traj_id>` —— 按行号读轨迹原文。"""
    return _cmd_read_kind(args, kind="traj", http=http, headers=headers)


def cmd_read_atom(args, http=None, headers=None) -> int:
    """`xskill atom read <atom_id>` —— 按行号读 Atom 对应的轨迹原文。

    Atom 是拆分代理的中间产物，粒度可能随版本变化。
    """
    return _cmd_read_kind(args, kind="atom", http=http, headers=headers)


def _render_read_payload(payload: dict, *, unknown_names: list[str] | None = None) -> None:
    if unknown_names:
        _write_search_output(
            "warning: 未识别工号 " + "、".join(unknown_names),
            to_stderr=True,
        )
    kind = str(payload.get("kind") or "traj")
    title = payload.get("traj_id") or payload.get("atom_id") or "(unnamed)"
    lines = [
        f"读取：{title}",
        f"当前行号：L{payload.get('offset_start')}-L{payload.get('offset_end')}",
        f"总行号：L{payload.get('total_start')}-L{payload.get('total_end')}",
    ]
    if kind == "atom":
        if payload.get("atom_id"):
            lines.append(f"Atom ID：{payload['atom_id']}")
        lines.append(f"轨迹 ID：{payload.get('traj_id') or '-'}")
    else:
        lines.append(f"轨迹 ID：{payload.get('traj_id') or '-'}")
    if payload.get("user"):
        lines.append(f"工号：{payload['user']}")
    if payload.get("truncated"):
        nxt = payload.get("offset_end")
        lines.append(f"warning: 单次最多 200 行，下一段从 L{nxt} 继续")
    lines.append("=" * 64)
    text = str(payload.get("text") or "")
    if text.endswith("\n"):
        text = text[:-1]
    lines.append(text)
    lines.append("=" * 64)
    _write_search_output("\n".join(lines))


def _cmd_read_kind(args, *, kind: str, http=None, headers=None) -> int:
    from xskill.traj_read import parse_read_offsets
    from xskill.traj_search import parse_search_names

    target = str(getattr(args, "target", "") or "").strip()
    usage = "xskill atom read <atom_id>" if kind == "atom" else "xskill traj read <traj_id>"
    if not target:
        _write_search_output(f"error: 用法 {usage}", to_stderr=True)
        return 2
    start, end, offset_error = parse_read_offsets(
        getattr(args, "offset_start", None),
        getattr(args, "offset_end", None),
    )
    if offset_error:
        _write_search_output(f"error: {offset_error}", to_stderr=True)
        return 2
    names = parse_search_names(getattr(args, "name", "") or "")
    force_team = getattr(args, "team", False)
    force_local = getattr(args, "local", False)
    if force_local:
        return _cmd_read_kind_local(
            target, kind=kind, offset_start=start, offset_end=end,
            json_mode=bool(getattr(args, "json", False)), names=names,
            announce_local_dirs=True,
        )
    if force_team:
        return _cmd_read_kind_team(
            target, kind=kind, args=args, offset_start=start, offset_end=end,
            http=http, headers=headers, names=names,
        )
    from xskill.runtime import role
    if role() == "client":
        return _cmd_read_kind_team(
            target, kind=kind, args=args, offset_start=start, offset_end=end,
            http=http, headers=headers, names=names,
        )
    return _cmd_read_kind_local(
        target, kind=kind, offset_start=start, offset_end=end,
        json_mode=bool(getattr(args, "json", False)), names=names,
    )


def _cmd_read_kind_local(
    target: str, *, kind: str, offset_start: int | None, offset_end: int | None,
    json_mode: bool, names: list[str],
    announce_local_dirs: bool = False,
) -> int:
    import json as _json

    from xskill.traj_read import read_atom, read_trajectory

    if names:
        _write_search_output(
            "warning: --name 仅 team 检索有效，本机读取忽略",
            to_stderr=True,
        )
    if kind == "traj":
        _maybe_bootstrap_local_traj()
    try:
        if kind == "atom":
            payload = read_atom(
                target, offset_start=offset_start, offset_end=offset_end,
            )
        else:
            payload = read_trajectory(
                target, offset_start=offset_start, offset_end=offset_end,
            )
    except Exception as read_error:
        label = "Atom" if kind == "atom" else "轨迹"
        _write_search_output(
            f"error: 本地{label}读取失败（{type(read_error).__name__}）",
            to_stderr=True,
        )
        return 1
    if payload is None:
        label = "Atom" if kind == "atom" else "轨迹"
        _write_search_output(f"error: 未找到{label} {target}", to_stderr=True)
        return 1
    if payload["offset_start"] >= payload["total_end"] and payload["total_lines"] > 0:
        _write_search_output(
            "error: 行号超出总区间 "
            f"L{payload['total_start']}-L{payload['total_end']}",
            to_stderr=True,
        )
        return 2
    if json_mode:
        _write_search_output(_json.dumps(payload, ensure_ascii=True, indent=2))
        if announce_local_dirs:
            _write_local_traj_md_hint(json_mode=True)
        return 0
    _render_read_payload(payload)
    if announce_local_dirs:
        _write_local_traj_md_hint(json_mode=False)
    return 0


def _cmd_read_kind_team(
    target: str, *, kind: str, args, offset_start: int | None, offset_end: int | None,
    http=None, headers=None, names: list[str],
) -> int:
    import json as _json
    import httpx

    if http is None:
        http, headers = _team_client_http_and_headers()
        if http is None:
            return 1
    params: dict[str, object] = (
        {"atom_id": target} if kind == "atom" else {"traj_id": target}
    )
    if offset_start is not None:
        params["offset_start"] = offset_start
    if offset_end is not None:
        params["offset_end"] = offset_end
    if names:
        params["names"] = ",".join(names)
    path = (
        "/api/v1/team/atoms/read"
        if kind == "atom"
        else "/api/v1/team/trajectories/read"
    )
    label = "Atom" if kind == "atom" else "轨迹"
    try:
        resp = http.get(path, params=params, headers=headers)
    except (httpx.HTTPError, OSError) as network_error:
        _write_search_output(
            f"error: 无法连接 team server（{type(network_error).__name__}），"
            "server 可能未响应，请检查网络或联系管理员",
            to_stderr=True,
        )
        return 1
    if resp.status_code == 403:
        detail = ""
        try:
            detail = str((resp.json() or {}).get("detail") or "")
        except Exception:
            detail = ""
        if detail == "others_read_disabled":
            _write_search_output(
                "error: server 未开放阅读他人轨迹",
                to_stderr=True,
            )
        else:
            _write_search_output(f"error: {label}读取被拒绝", to_stderr=True)
        return 1
    if resp.status_code == 404:
        detail = ""
        try:
            detail = str((resp.json() or {}).get("detail") or "")
        except Exception:
            detail = ""
        if detail == "not found":
            _write_search_output(f"error: 未找到{label} {target}", to_stderr=True)
        else:
            _write_search_output(
                f"error: server 版本过旧，不支持{label}读取，请管理员先升级 server",
                to_stderr=True,
            )
        return 1
    if resp.status_code in (400, 422):
        _write_search_output(
            f"error: {label}读取参数不合法",
            to_stderr=True,
        )
        return 2
    if resp.status_code != 200:
        _write_search_output(
            f"error: {label}读取失败 HTTP {resp.status_code}",
            to_stderr=True,
        )
        return 1
    body = resp.json()
    payload = body.get("result") if isinstance(body, dict) else None
    if not isinstance(payload, dict):
        _write_search_output(f"error: {label}读取失败，返回不是结果对象", to_stderr=True)
        return 1
    if getattr(args, "json", False):
        _write_search_output(_json.dumps(payload, ensure_ascii=True, indent=2))
        return 0
    meta = body.get("meta") or {}
    _render_read_payload(payload, unknown_names=list(meta.get("unknown_names") or []))
    return 0


@_guard_cli_mutation
def cmd_rebuild(args, _xskill) -> int:
    """`xskill rebuild [--force]` —— 用现有原始轨迹重跑蒸馏。

    默认：删除已拆 atom + index.pkl、轨迹状态翻回 discovered，让运行中的 watcher
    从头重拆重聚（删 atom 是真正触发重拆的动作——splitter 续接点取自 atom 文件，
    不读 DB offset）。``--force``：额外先清空蒸馏所得 skill（``xskill import``
    纳入的留下）、看板派生埋点和安装历史。

    换模型护栏：rebuild 的重跑是交给**正在运行的 daemon**，而 daemon 的模型是
    启动时缓存的（改 config 不重启不生效）。若 daemon 在跑且其模型 ≠ 当前 config
    模型 → 默认拒绝并提示先重启 serve，否则会静默用旧模型重生成（`--ignore-
    model-mismatch` 可强行用当前运行的模型重跑）。
    """
    from xskill.config import XSKILL_HOME
    from xskill.pipeline.registry import reset_trajectories
    from xskill.runtime import config_models, read_status

    # ── 换模型护栏（先于任何清仓/重置）──
    status = read_status()
    if status.get("running") and not args.ignore_model_mismatch:
        daemon_model = status.get("llm_model")
        config_model = config_models().get("llm_model")
        if daemon_model != config_model:
            print(
                f"✗ 运行中的 daemon 在用模型 {daemon_model!r}，但 config.yaml "
                f"现在是 {config_model!r}。",
                file=sys.stderr,
            )
            print(
                "  daemon 的模型是启动时缓存的——直接 rebuild 会用旧模型重生成。\n"
                "  换模型请先干净重启：停掉 serve（确认进程真退了）→ 重新 "
                "`xskill serve` → 再 rebuild。\n"
                "  确认就是要用当前运行的模型重跑，可加 --ignore-model-mismatch。",
                file=sys.stderr,
            )
            return 2

    if args.force:
        from xskill.config import get_registry_db_path, get_skill_dir
        from xskill.pipeline.registry import clear_rebuild_derived_state
        from xskill.skill.repo import SkillRepo
        skill_count, kept_names = SkillRepo(get_skill_dir()).wipe_all_skills(
            db_path=get_registry_db_path(),
        )
        print(f"--force: 清空蒸馏 skill（删 {skill_count} 个）")
        if kept_names:
            print(
                "--force: 保留 "
                f"{len(kept_names)} 个 import 纳入的技能"
            )
        deleted_counts = clear_rebuild_derived_state()
        print(
            "--force: 清空看板派生数据（"
            f"recommendation_log={deleted_counts['recommendation_log']}, "
            f"atom_adoption={deleted_counts['atom_adoption']}, "
            f"canary_decision={deleted_counts['canary_decision']}, "
            f"skill_trigger_eval={deleted_counts['skill_trigger_eval']}）"
        )
        install_history_path = XSKILL_HOME / "install_history.jsonl"
        if install_history_path.is_file():
            install_history_path.unlink()
            print("--force: 删除安装历史 install_history.jsonl")
        else:
            print("--force: 安装历史为空")

    reset_trajectory_ids = reset_trajectories(eco=args.eco, traj_id=args.traj)
    print(
        f"rebuild: 重置 {len(reset_trajectory_ids)} 条轨迹"
        "（已删 atom + index.pkl，将从头重拆）"
    )

    from xskill.pipeline.cold_start import ColdStartSignal
    cold_start_signal = ColdStartSignal(XSKILL_HOME)
    cold_start_signal.create(reset_trajectory_ids)
    print(
        "cold-start: 已写入本批轨迹快照信号，watcher 会在这批轨迹处理完成后 flush "
        f"({cold_start_signal.file_path})"
    )

    if read_status().get("running"):
        print("watcher 运行中 —— 30s 内将自动重跑这些轨迹。")
    else:
        print("⚠ 未检测到运行中的 daemon —— 请 `xskill serve` 启动后才会重跑。")
    return 0


@_guard_cli_mutation
def cmd_repair_baselines(args) -> int:
    """审计并安全重算已有 copy 安装基线。"""
    import hashlib
    import json as _json
    from pathlib import Path

    from xskill.ecosystems.install_ledger import get_default_ledger
    from xskill.ecosystems.installation import (
        CopyBaselineRepairStatus,
        repair_copy_install_baseline,
    )

    try:
        installs = get_default_ledger().list_active_install_targets(
            mode="copy", skill_name=args.skill,
        )
    except Exception as ledger_error:  # noqa: BLE001
        logger.error(
            "copy baseline repair ledger read failed error_type=%s",
            type(ledger_error).__name__,
        )
        print("error: 无法读取本机安装账本", file=sys.stderr)
        return 1

    results: list[dict[str, str]] = []
    for install in installs:
        dest_key = install.get("dest_key")
        skill_name = install.get("skill_name")
        if not isinstance(dest_key, str) or not isinstance(skill_name, str):
            results.append({
                "skill": (
                    skill_name
                    if isinstance(skill_name, str)
                    else "<invalid>"
                ),
                "target_id": "",
                "status": CopyBaselineRepairStatus.INVALID.value,
            })
            continue
        status = repair_copy_install_baseline(
            Path(dest_key), apply=not args.dry_run,
        )
        results.append({
            "skill": skill_name,
            "target_id": hashlib.sha256(
                dest_key.encode("utf-8", errors="surrogatepass"),
            ).hexdigest()[:16],
            "status": status.value,
        })

    counts = {
        status.value: sum(
            result["status"] == status.value for result in results
        )
        for status in CopyBaselineRepairStatus
    }
    if args.json:
        print(_json.dumps(
            {
                "dry_run": bool(args.dry_run),
                "counts": counts,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ))
    elif not results:
        print("没有匹配的 active copy 安装。")
    else:
        labels = {
            CopyBaselineRepairStatus.CURRENT.value: "无需修复",
            CopyBaselineRepairStatus.REPAIRABLE.value: "可安全修复",
            CopyBaselineRepairStatus.REPAIRED.value: "已修复",
            CopyBaselineRepairStatus.DIVERGED.value: "已跳过：source 与安装副本存在分叉",
            CopyBaselineRepairStatus.INVALID.value: "已跳过：安装身份或元数据无效",
            CopyBaselineRepairStatus.CONCURRENT.value: "已跳过：安装在检查期间发生换代",
            CopyBaselineRepairStatus.FAILED.value: "修复失败：文件在检查期间变化或不可安全读取",
        }
        for result in results:
            print(
                f"{result['skill']} [{result['target_id']}]: "
                f"{labels[result['status']]}"
            )

    safe_statuses = {
        CopyBaselineRepairStatus.CURRENT.value,
        CopyBaselineRepairStatus.REPAIRABLE.value,
        CopyBaselineRepairStatus.REPAIRED.value,
    }
    return 0 if all(
        result["status"] in safe_statuses for result in results
    ) else 1


# ═══════════════════════════════════════════════════════════════
# argparse
# ═══════════════════════════════════════════════════════════════


_PRIVACY_HELP_DESCRIPTION = """\
管理本机轨迹是否上传到 team server。规则只保存在本机，不会发送服务器。

模式决定"没写规则的项目怎么办"，server 与本机各有一个设置，生效的是更严的那个：
  allowlist  默认不上传，只上传你用 allow 放行的项目
  denylist   默认上传，只跳过你用 deny 排除的项目（server 默认）"""

_PRIVACY_HELP_EPILOG = """\
说明:
  · 项目按绝对路径匹配，会解析符号链接；macOS 与 Windows 上不区分大小写。
    子目录规则优先于父目录规则。
  · 不上传的轨迹不会被读取、不会上传，也不会记为已上传；之后放行会在
    下一轮扫描中正常上传。
  · 轨迹 sidecar 没记录工作目录时（目前 Cursor 与 Trae 都不记）无法归属到项目：
    allowlist 模式下不上传，denylist 模式下上传。status 会单独列出。

examples:
  xskill privacy mode allowlist            # 本机改为白名单，server 无法放宽
  cd ~/code/my-service && xskill privacy allow
  xskill privacy deny ~/code/secret-project
  xskill privacy status
"""

_PRIVACY_ORIGIN_LABEL = {
    "local": "本机设置",
    "server_required": "server 要求",
    "server_default": "server 默认",
    "server_missing": "server 未下发，按 denylist",
    "disconnected": "未连接 server",
}

_PRIVACY_MODE_MEANING = {
    "allowlist": "默认不上传，只上传你放行的项目",
    "denylist": "默认上传，只跳过你排除的项目",
}


def _privacy_report(state, policy, *, time_budget_seconds=None):
    from xskill.config import XSKILL_HOME
    from xskill.team.client.privacy import build_report, scan_local_trajectories
    rows, complete = scan_local_trajectories(
        XSKILL_HOME, time_budget_seconds=time_budget_seconds,
    )
    return build_report(
        policy, state.server_privacy_mode if state else None, rows,
        complete=complete, connected=state is not None,
    )


def cmd_privacy(args) -> int:
    import json as _json
    from pathlib import Path
    from xskill.config import XSKILL_HOME
    from xskill.team.client.privacy import (
        LOCAL_MODES, canonical_project_path, effective_mode, mode_origin,
        normalize_project_path, path_is_within, save_policy, scan_local_trajectories,
    )
    as_json = getattr(args, "json", False)
    try:
        from xskill.config import get_team_client_state_path
        from xskill.team.client.privacy import default_privacy_path, load_policy
        from xskill.team.client.state import load_client_state
        state_path = get_team_client_state_path()
        state = load_client_state(state_path) if state_path.is_file() else None
        policy_path = default_privacy_path()
        policy = load_policy(policy_path)
    except ValueError as exc:
        _write_search_output(f"error: {exc}", to_stderr=True)
        return 2
    server_mode = state.server_privacy_mode if state else None
    action = args.privacy_action

    def emit(payload: dict, lines: list[str]) -> None:
        if as_json:
            _write_search_output(_json.dumps(payload, ensure_ascii=False, indent=2))
            return
        for line in lines:
            _write_search_output(line)

    if action == "mode":
        if not args.target:
            effective = effective_mode(server_mode, policy.local_mode)
            emit({"local_mode": policy.local_mode, "server_mode": server_mode,
                  "mode": effective,
                  "mode_origin": mode_origin(server_mode, policy.local_mode, connected=state is not None)},
                 [f"mode: {policy.local_mode}"
                  + ("（跟随 server）" if policy.local_mode == "auto" else "（本机设置）")
                  + f"  server: {server_mode or '(未连接)' if state is None else server_mode or '未下发'}"
                  + f"  生效: {effective}"])
            return 0
        if args.target not in LOCAL_MODES:
            _write_search_output(f"error: mode 只能是 {' / '.join(LOCAL_MODES)}", to_stderr=True)
            return 2
        policy.local_mode = args.target
        save_policy(policy, policy_path)
        effective = effective_mode(server_mode, policy.local_mode)
        server_text = server_mode or ("(未连接)" if state is None else "未下发")
        head = (f"Mode: {policy.local_mode}（本机设置；server 当前 {server_text}，生效 {effective}"
                + ("，server 要求" if server_mode == "allowlist" and policy.local_mode != "allowlist" else "")
                + "）")
        if policy.local_mode == "auto":
            head = f"Mode: auto（跟随 server；server 当前 {server_text}，生效 {effective}）"
        lines = [head]
        allowed_count = sum(1 for rule in policy.projects.values() if rule.rule == "allow")
        if policy.local_mode == "allowlist":
            lines.append(f"  未放行的项目从下一轮扫描起不再上传。已放行 {allowed_count} 个项目不受影响。")
        elif policy.local_mode == "denylist" and server_mode == "allowlist":
            lines.append("  server 要求白名单，本机设置暂不生效；server 放宽后自动按 denylist 运行。")
        elif effective == "denylist":
            lines.append("  未排除的项目默认上传。")
        emit({"status": "set", "local_mode": policy.local_mode, "server_mode": server_mode,
              "mode": effective}, lines)
        return 0

    if action == "status":
        report = _privacy_report(state, policy)
        if as_json:
            _write_search_output(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0
        server_text = report.server_mode or ("(未连接)" if state is None else "未下发")
        _write_search_output(f"mode: {report.mode}（{_PRIVACY_ORIGIN_LABEL[report.origin]}；server {server_text}）"
              f"  {_PRIVACY_MODE_MEANING[report.mode]}")
        _write_search_output("")
        rows = [(summary.path, summary.traj, ", ".join(summary.harnesses),
                 summary.rule or ("默认·上传" if summary.effective == "upload" else "默认·不上传"))
                for summary in report.projects]
        for extra in (report.no_cwd, report.broken_sidecar):
            if extra.traj:
                rows.append((extra.path, extra.traj, ", ".join(extra.harnesses),
                             "默认·上传" if extra.effective == "upload" else "默认·不上传"))
        if not rows:
            _write_search_output("(本机尚未发现任何轨迹)")
            return 0
        import unicodedata

        def padded(text: str, width: int) -> str:
            display_width = sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)
            return text + " " * max(0, width - display_width)

        path_width = max(len("PROJECT"), *(len(row[0]) for row in rows))
        harness_width = max(len("SOURCES"), *(len(row[2]) for row in rows))
        _write_search_output(f"{padded('PROJECT', path_width)}  {'TRAJ':>5}  {padded('SOURCES', harness_width)}  DECISION")
        for path, traj, harnesses, decision in rows:
            _write_search_output(f"{padded(path, path_width)}  {traj:>5}  {padded(harnesses, harness_width)}  {decision}")
        _write_search_output("")
        _write_search_output(f"上传 {report.upload} 条，不上传 {report.skip} 条。")
        if report.no_cwd.traj:
            _write_search_output(f"提示：{report.no_cwd.traj} 条轨迹的 sidecar 未记录工作目录（Cursor / Trae 等），无法按项目放行。")
        if report.broken_sidecar.traj:
            _write_search_output(f"提示：{report.broken_sidecar.traj} 条轨迹的 sidecar 缺失或损坏，无法归属项目。")
        if not report.complete:
            _write_search_output("提示：本机轨迹较多，清单在时间预算内未统计完整。")
        return 0

    if action == "review":
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            _write_search_output("error: review 需要交互式终端。脚本里请用 xskill privacy allow <path> / deny <path>。", to_stderr=True)
            return 2
        report = _privacy_report(state, policy)
        _write_search_output(f"mode: {report.mode}  本机发现 {len(report.projects)} 个项目。"
              "每项输入 a=放行 d=排除 回车=保持不变 q=退出")
        _write_search_output("")
        allowed = denied = kept = 0
        for index, summary in enumerate(report.projects, start=1):
            current = summary.rule or ("默认·上传" if summary.effective == "upload" else "默认·不上传")
            _write_search_output(f"[{index}/{len(report.projects)}] {summary.path}   {summary.traj} 条  "
                  f"{', '.join(summary.harnesses)}   当前: {current}")
            choice = input("  > ").strip().lower()
            if choice == "q":
                break
            if choice == "a":
                policy.set_project(summary.path, "allow")
                allowed += 1
                _write_search_output("  Allowed.")
            elif choice == "d":
                policy.set_project(summary.path, "deny")
                denied += 1
                _write_search_output("  Denied.")
            else:
                kept += 1
        save_policy(policy, policy_path)
        final_report = _privacy_report(state, policy)
        _write_search_output("")
        _write_search_output(f"完成：放行 {allowed} 个，排除 {denied} 个，保持不变 {kept} 个。"
              f"上传 {final_report.upload} 条，不上传 {final_report.skip} 条。")
        if final_report.no_cwd.traj:
            default_text = "上传" if final_report.no_cwd.effective == "upload" else "不上传"
            _write_search_output(f"另有 {final_report.no_cwd.traj} 条轨迹未记录工作目录（Cursor / Trae 等），按模式默认处理（{default_text}）。")
        return 0

    target_path = Path(args.target) if args.target else Path.cwd()
    shown = canonical_project_path(target_path)
    key = normalize_project_path(target_path)
    if action == "clear":
        removed, _key = policy.clear_project(target_path)
        if not removed:
            emit({"status": "not_found", "path": shown}, [f"Not found: {shown}"])
            return 1
        save_policy(policy, policy_path)
        effective = effective_mode(server_mode, policy.local_mode)
        default_text = "不上传" if effective == "allowlist" else "上传"
        emit({"status": "cleared", "path": shown, "mode": effective},
             [f"Cleared: {shown}", f"  回到模式默认（{effective}：{default_text}）。"])
        return 0

    rule = "allow" if action == "allow" else "deny"
    changed, _key = policy.set_project(target_path, rule)
    if not changed:
        emit({"status": f"already_{rule}ed", "path": shown},
             [f"Already {'allowed' if rule == 'allow' else 'denied'}: {shown}"])
        return 0
    save_policy(policy, policy_path)
    rows, _complete = scan_local_trajectories(XSKILL_HOME)
    matched = [row for row in rows if row.cwd and path_is_within(normalize_project_path(row.cwd), key)]
    no_cwd_count = sum(1 for row in rows if row.cwd is None and row.sidecar_readable)
    effective = effective_mode(server_mode, policy.local_mode)
    payload = {"status": f"{rule}ed", "path": shown, "matched": len(matched),
               "unattributed": no_cwd_count, "mode": effective}
    if rule == "allow":
        lines = [f"Allowed: {shown}",
                 f"  该目录及子目录下的轨迹将上传（含已有的 {len(matched)} 条，下一轮扫描开始）。"]
        if not Path(shown).exists():
            lines[1] = "  提示：该目录当前不存在，规则已保存，将对之后在此目录下产生的轨迹生效。"
        if no_cwd_count:
            lines.append(f"  注意：本机另有 {no_cwd_count} 条轨迹未记录工作目录（Cursor / Trae 等），本规则对它们不生效。")
        lines.append("  取消：xskill privacy deny  或  xskill privacy clear")
        emit(payload, lines)
        return 0
    lines = [f"Denied: {shown}",
             f"  该目录及子目录下的轨迹不会读取、不会上传（含已有的 {len(matched)} 条）。"]
    if not Path(shown).exists():
        lines[1] = "  提示：该目录当前不存在，规则已保存，将对之后在此目录下产生的轨迹生效。"
    import sqlite3
    previously_uploaded: set[str] = set()
    for db_path in sorted((XSKILL_HOME / "clients").glob("*/client_state.db")):
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as readonly_db:
                for row in matched:
                    found = readonly_db.execute(
                        "SELECT 1 FROM trajectory_upload_state "
                        "WHERE trajectory_id=? AND uploaded_cleaned_content_hash IS NOT NULL",
                        (row.traj_id,),
                    ).fetchone()
                    if found:
                        previously_uploaded.add(row.traj_id)
        except sqlite3.Error:
            continue
    uploaded_count = len(previously_uploaded)
    payload["previously_uploaded"] = uploaded_count
    if uploaded_count:
        lines.append(f"  注意：其中 {uploaded_count} 条此前已上传过，本规则只阻止之后的上传，不会删除服务器上的副本。")
    if effective == "allowlist":
        lines.append("  当前模式下该目录本来就不上传；此规则会在 server 切换为 denylist 后继续生效。")
    emit(payload, lines)
    return 0


def cmd_distill(args) -> int:
    """Prepare a standalone run or read its persistent audit, without agents."""
    import json
    import sqlite3
    import yaml

    from xskill.config import XSKILL_HOME, get_registry_db_path, get_skill_dir
    from xskill.pipeline.distillation import DistillationStore
    from xskill.runtime import role

    if role() != "standalone":
        print("error: distill is a local standalone feature; team clients/servers are unsupported", file=sys.stderr)
        return 2
    try:
        config_path = XSKILL_HOME / "config.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        config = config or {}
        if not isinstance(config, dict):
            raise ValueError("config.yaml must contain a mapping")
        store = DistillationStore(get_registry_db_path(xskill_home=XSKILL_HOME),
                                  get_skill_dir(config, xskill_home=XSKILL_HOME))
        if args.distill_action == "configure":
            run = store.configure(mode=args.mode, skill=args.skill,
                                  description=args.description, resume=args.resume)
            if run:
                print(f"Prepared {run['mode']} run {run['run_id']} for {run['target_skill']}; start xskill serve to run it.")
            else:
                print("Configured automatic distillation for the next standalone serve.")
        else:
            status = store.status()
            if args.json:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                run = status["run"]
                print(f"mode: {status['mode']}")
                if run:
                    print(f"run: {run['run_id']}\ntarget: {run['target_skill']}\nstate: {run['state']}\nartifact: {run['artifact_state']}")
                    print(f"accepted: {status['accepted']}  skipped: {status['skipped']}  failed: {status['failed']}")
                    if run["error"]:
                        print(f"error: {run['error']}")
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, sqlite3.Error, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="xskill",
        description="xskill — distill reusable Skills from AI Agent trajectories",
    )
    # -v / --version 唯一从 xskill.__version__ 读取，而 __version__ 在
    # src/xskill/__init__.py 里只 import 自 setuptools_scm 写出的 _version.py
    # —— 即 git tag 是单一真源，不在任何代码里硬编。
    p.add_argument(
        "-v", "--version",
        action="version",
        version=f"xskill {__version__}",
    )
    p.add_argument("--debug", action="store_true", help="verbose logging")
    p.add_argument("--quiet", action="store_true", help="quiet mode")
    sub = p.add_subparsers(dest="command")

    p_distill = sub.add_parser("distill", help="Configure/query one-target local distillation")
    distill_sub = p_distill.add_subparsers(dest="distill_action", required=True)
    p_configure = distill_sub.add_parser("configure", help="Prepare the next run; does not start a model")
    selection = p_configure.add_mutually_exclusive_group(required=True)
    selection.add_argument("--mode", choices=["auto", "create_one", "update_only"])
    selection.add_argument("--resume", metavar="RUN_ID")
    p_configure.add_argument("--skill")
    p_configure.add_argument("--description")
    p_distill_status = distill_sub.add_parser("status", help="Read run state from the local database")
    p_distill_status.add_argument("--json", action="store_true")

    p_serve = sub.add_parser("serve", help="Start daemon (FastAPI + watcher)")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument(
        "--home", type=str, default=None,
        help="[debug only] 把生态扫描的 home 指向此目录，只看该目录下的 "
             ".claude/projects/*.jsonl + 装 skill 到 .claude/skills/。"
             "必须同时 --debug。用于隔离调试 (e.g. /tmp/xskill-test-home)。",
    )
    p_serve.add_argument(
        "--server", action="store_true",
        help="team server 模式：收 client 上传轨迹、跑全部 agent、"
             "提供 /api/v1/team/* 同步接口。不加则 standalone（仅本机）。",
    )
    p_serve.add_argument(
        "--force", action="store_true",
        help="已有 daemon 在跑时强行接管（默认拒绝启动，防双 daemon 抢 registry）",
    )

    p_reg = sub.add_parser("registry", help="Manage watched directories")
    p_reg.add_argument("registry_action", choices=["add", "remove", "list"])
    p_reg.add_argument("path", nargs="?", type=str,
                       help="directory path (for add/remove)")
    p_reg.add_argument("--label", type=str, default="",
                       help="human-friendly label (for add)")

    p_search = sub.add_parser("search", help="搜索 skill")
    p_search.add_argument(
        "terms", nargs="+", metavar="QUERY",
        help="技能搜索词。轨迹请用 xskill traj search，Atom 请用 xskill atom search",
    )
    p_search.add_argument("--top-k", "-k", type=int, default=5,
                          help="返回条数（skillhub 搜索最多 10）")
    p_search.add_argument(
        "--download", action="store_true",
        help="兼容旧 search：下载命中到 10 槽 LRU 并安装到已检测 harness",
    )
    p_search.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_search_mode = p_search.add_mutually_exclusive_group()
    p_search_mode.add_argument(
        "--team", action="store_true",
        help="强制走 team SkillHub 搜索（需先 xskill connect）",
    )
    p_search_mode.add_argument(
        "--local", action="store_true",
        help="强制搜本地技能库（daemon 语义检索，不可用回退 BM25）",
    )

    p_traj = sub.add_parser("traj", help="检索或读取已上传轨迹")
    traj_sub = p_traj.add_subparsers(dest="traj_action", required=True)
    p_traj_search = traj_sub.add_parser(
        "search", help="全文检索已上传轨迹，一行一条命中",
    )
    p_traj_search.add_argument(
        "terms", nargs="*", metavar="QUERY",
        help="检索词；加 --cards 时也可以直接跟 traj_id",
    )
    p_traj_search.add_argument(
        "--top-k", "-k", type=int, default=30, help="列表每页条数（最多 30）",
    )
    p_traj_search.add_argument(
        "--page", type=int, default=1, help="页码，从 1 起",
    )
    p_traj_search.add_argument(
        "--cards", action="store_true",
        help="返回轨迹卡片，每页最多 8 张",
    )
    p_traj_search.add_argument(
        "--name", default="",
        help="限定工号，逗号分隔；仅 team 模式有效",
    )
    p_traj_search.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_traj_search_mode = p_traj_search.add_mutually_exclusive_group()
    p_traj_search_mode.add_argument(
        "--team", action="store_true",
        help="强制走 team 检索（需先 xskill connect）",
    )
    p_traj_search_mode.add_argument(
        "--local", action="store_true",
        help="强制搜本机已登记轨迹目录",
    )
    p_traj_read = traj_sub.add_parser(
        "read", help="按行号读一条已上传轨迹原文",
    )
    p_traj_read.add_argument("target", metavar="TRAJ_ID", help="轨迹 ID")
    p_traj_read.add_argument(
        "--offset-start", type=int, default=None,
        help="起始行号，从 1 起，半开区间",
    )
    p_traj_read.add_argument(
        "--offset-end", type=int, default=None,
        help="结束行号（不含）。单次最多 200 行",
    )
    p_traj_read.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_traj_read.add_argument(
        "--name", default="",
        help="限定工号，逗号分隔；仅 team 模式有效。读他人需 server 开放",
    )
    p_traj_read_mode = p_traj_read.add_mutually_exclusive_group()
    p_traj_read_mode.add_argument(
        "--team", action="store_true",
        help="强制走 team 读取（需先 xskill connect）",
    )
    p_traj_read_mode.add_argument(
        "--local", action="store_true",
        help="强制读本机已登记轨迹目录",
    )

    p_atom = sub.add_parser(
        "atom",
        help="检索或读取系统拆分产物 Atom（粒度可能随版本变化）",
    )
    atom_sub = p_atom.add_subparsers(dest="atom_action", required=True)
    p_atom_search = atom_sub.add_parser(
        "search",
        help="搜已拆 Atom。Atom 为系统拆分产物，粒度可能随版本变化",
    )
    p_atom_search.add_argument(
        "terms", nargs="+", metavar="QUERY", help="Atom 检索词",
    )
    p_atom_search.add_argument(
        "--top-k", "-k", type=int, default=5, help="返回条数（最多 20）",
    )
    p_atom_search.add_argument(
        "--name", default="",
        help="限定工号，逗号分隔；仅 team 模式有效",
    )
    p_atom_search.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_atom_search_mode = p_atom_search.add_mutually_exclusive_group()
    p_atom_search_mode.add_argument(
        "--team", action="store_true",
        help="强制走 team 检索（需先 xskill connect）",
    )
    p_atom_search_mode.add_argument(
        "--local", action="store_true",
        help="强制搜本机已拆 Atom",
    )
    p_atom_read = atom_sub.add_parser(
        "read",
        help="按行号读一个 Atom 对应的轨迹原文。粒度可能随版本变化",
    )
    p_atom_read.add_argument("target", metavar="ATOM_ID", help="Atom ID")
    p_atom_read.add_argument(
        "--offset-start", type=int, default=None,
        help="起始行号，从 1 起，半开区间，且夹在该 Atom 区间内",
    )
    p_atom_read.add_argument(
        "--offset-end", type=int, default=None,
        help="结束行号（不含）。单次最多 200 行",
    )
    p_atom_read.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_atom_read.add_argument(
        "--name", default="",
        help="限定工号，逗号分隔；仅 team 模式有效。读他人需 server 开放",
    )
    p_atom_read_mode = p_atom_read.add_mutually_exclusive_group()
    p_atom_read_mode.add_argument(
        "--team", action="store_true",
        help="强制走 team 读取（需先 xskill connect）",
    )
    p_atom_read_mode.add_argument(
        "--local", action="store_true",
        help="强制读本机已拆 Atom",
    )

    p_download = sub.add_parser(
        "download", help="按 search 返回的 skill ID 显式下载并持久安装",
    )
    p_download.add_argument("skill_id", help="xskill search 返回的 skill ID")
    p_download.add_argument(
        "--agent", action="append", choices=_DOWNLOAD_AGENT_CHOICES,
        default=[], metavar="AGENT",
        help="安装目标，可重复（如 claude-code、codex、cursor）",
    )
    p_download.add_argument(
        "-y", "--yes", action="store_true",
        help="不询问；未指定 --agent 时自动选择已检测 harness",
    )
    p_download.add_argument(
        "--json", action="store_true", help="机读 JSON 输出",
    )

    p_upload = sub.add_parser(
        "upload", help="打包一个 skill 文件夹上传到 team server 的 user skillhub",
    )
    p_upload.add_argument("path", type=str, help="包含 SKILL.md 的 skill 目录")
    p_upload.add_argument("--json", action="store_true", help="机读 JSON 输出")

    p_gen = sub.add_parser(
        "generate",
        help="按指令在 team server 上即时生成或改写 skill（直接提交主干）",
    )
    p_gen.add_argument(
        "instruction", nargs="+", metavar="PROMPT",
        help="给生成代理的定向指令",
    )
    p_gen.add_argument(
        "--name", default="",
        help="优先阅读的工号，逗号分隔；不传则提示词里写可看全量",
    )

    p_import = sub.add_parser(
        "import", help="把已有技能目录纳入自有仓（不是 upload）",
    )
    p_import.add_argument("path", type=str, help="技能目录，或含多个技能的父目录")
    p_import.add_argument("--json", action="store_true", help="机读 JSON 输出")

    p_init = sub.add_parser(
        "init",
        help="本机引导：扫描 harness、转换轨迹、可选装 /xskill-helper；连团队可跳过",
    )
    p_init.add_argument("-y", "--yes", action="store_true",
                        help="非交互：扫描全部，并把 helper 装到已扫到的 harness")
    p_init.add_argument("--skills-only", action="store_true", dest="skills_only",
                        help="只装 /xskill-helper，不扫描转换轨迹")
    p_init.add_argument("--no-skill", action="store_true", dest="no_skill",
                        help="只扫描转换轨迹，不装 /xskill-helper")
    p_init.add_argument("--force", action="store_true",
                        help="已有本机索引时仍重新扫描转换")
    p_init.add_argument("--harness", action="append", default=[],
                        help="只把 /xskill-helper 装到这些生态（可重复）")
    p_init.add_argument("--target-root", default=None,
                        help="[测试/隔离] 安装与探测的 HOME 根（默认真实 HOME）")

    p_conn = sub.add_parser(
        "connect", help="Join a team server as a thin client",
    )
    p_conn.add_argument(
        "address", nargs="?", default=None,
        help="server 地址 host:port。省略则复用已存连接（~/.xskill/team_client.json）。",
    )
    p_conn.add_argument("--token", default=None,
                        help="join token（server 启动 `xskill serve --server` 时打印）")
    p_conn.add_argument("--label", default="",
                        help="本 client 的可读标签（默认主机名）")
    p_conn.add_argument(
        "--use-proxy", action="store_true",
        help="经系统/环境代理连 server（默认直连，绕开公司 SWG 代理）。"
             "仅当本机唯一出网路径是代理、且代理能到 server 时才需要。",
    )
    p_conn.add_argument(
        "--name", default=None, metavar="EMPLOYEE_ID",
        help="工号 / 用户 ID（推荐必填）。server 用它派生确定性 client_id——"
             "同一工号在不同设备或重装后身份保持一致，推荐算法也能跨设备积累。"
             "server 若设置了 allow_anonymous: false，则不带 --name 会被拒绝（403）。",
    )
    p_conn.add_argument(
        "--foreground", action="store_true",
        help="前台阻塞运行守护循环（默认交给操作系统守护设施后台常驻）。"
             "常驻任务内部 execute 的就是这个形态；调试时也可手动用。",
    )
    p_conn.add_argument(
        "--no-auto-update", action="store_true", dest="no_auto_update",
        help="禁用自动更新检查（默认每小时查一次 PyPI，有新版则升级重启）。",
    )
    p_conn.add_argument(
        "--no-skill", action="store_true", dest="no_skill",
        help="只连 server，不把 /xskill-helper 使用指南装进本机已探测的 agent",
    )
    p_conn.add_argument(
        "--target-root", default=None,
        help="[测试/隔离] 安装与探测的 HOME 根（默认真实 HOME）",
    )
    p_conn.add_argument(
        "--privacy", choices=["allowlist", "denylist", "auto"], default=None,
        help="连接前设置本机上传模式（同 xskill privacy mode）。allowlist=只上传放行的项目",
    )

    p_privacy = sub.add_parser(
        "privacy",
        help="管理本机哪些项目的轨迹上传到 team server",
        description=_PRIVACY_HELP_DESCRIPTION,
        epilog=_PRIVACY_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_privacy.add_argument(
        "privacy_action",
        choices=["status", "mode", "allow", "deny", "clear", "review"],
        metavar="<command>",
        help="status | mode [allowlist|denylist|auto] | allow [path] | deny [path] | clear [path] | review",
    )
    p_privacy.add_argument("target", nargs="?", type=str,
                           help="mode 的取值，或项目路径（默认当前目录）")
    p_privacy.add_argument("--json", action="store_true", help="机读 JSON 输出")

    p_start = sub.add_parser(
        "start", help="把 connect 装成后台常驻（开机自启 + 崩溃自愈）",
    )
    p_start.add_argument("--json", action="store_true", help="机读 JSON 输出")

    p_stop = sub.add_parser("stop", help="停止并撤销 connect 常驻任务")
    p_stop.add_argument("--json", action="store_true", help="机读 JSON 输出")

    p_status = sub.add_parser("status", help="查看 connect 常驻任务状态")

    p_update = sub.add_parser("update", help="立即检查 PyPI 新版并升级（有新版则重启）")
    p_update.add_argument(
        "--use-proxy", action="store_true",
        help="server wheel 回退经系统/环境代理拉取（默认直连，绕开公司 SWG 代理）。",
    )
    p_status.add_argument("--json", action="store_true", help="机读 JSON 输出")

    sub.add_parser(
        "dashboard",
        help="打印免密登录链接，点击即以自己的身份进入 server 看板",
    )

    from xskill.bench.cli import add_bench_parser
    add_bench_parser(sub)

    p_stats = sub.add_parser(
        "stats", help="Show token usage & estimated cost (Issue #43)",
    )
    p_stats.add_argument("--json", action="store_true", help="机读 JSON 输出")
    p_stats.add_argument("--watch", action="store_true",
                         help="htop 式整屏刷新（每 2s）")

    p_read = sub.add_parser(
        "read",
        help="把 ngagent、opencode 的 db 桥接入库",
    )
    p_read.add_argument("path", help="db 文件或目录")
    p_read.add_argument("--eco", default="ngagent",
                        choices=sorted(SQLITE_SPEC_BY_ECO),
                        help="db 所属生态（默认 ngagent）")
    p_read.add_argument("--recursive", "-r", action="store_true",
                        help="目录模式下递归查找 *.db")
    p_read.add_argument("--no-register", action="store_true",
                        help="只桥接不注册 watch_dir（一般不用）")

    p_rebuild = sub.add_parser(
        "rebuild", help="用现有原始轨迹重跑蒸馏（换强模型重生成 skill）",
    )
    p_rebuild.add_argument(
        "--force", action="store_true",
        help="先清空蒸馏所得 skill（import 纳入的留下）和已拆原子再全量重跑",
    )
    p_rebuild.add_argument("--eco", default=None,
                           help="只重跑某生态的轨迹（默认全部）")
    p_rebuild.add_argument("--traj", default=None,
                           help="只重跑某条轨迹 id（调试用）")
    p_rebuild.add_argument(
        "--ignore-model-mismatch", action="store_true",
        help="跳过'daemon 模型≠config 模型'护栏，用当前运行的模型重跑",
    )

    p_repair_baselines = sub.add_parser(
        "repair-baselines",
        help="安全审计并重算历史 copy 安装基线",
    )
    p_repair_baselines.add_argument(
        "--skill", default=None,
        help="只处理指定 skill 名（默认处理全部 active copy 安装）",
    )
    p_repair_baselines.add_argument(
        "--dry-run", action="store_true",
        help="只审计并报告可修复项，不写安装账本",
    )
    p_repair_baselines.add_argument(
        "--json", action="store_true", help="机读 JSON 输出",
    )

    return p


def _setup_logging(debug: bool, quiet: bool, *, command: str = "") -> None:
    """配置 logging。

    - ``serve``：用 ``log_setup.configure_logging`` 拆 component 到独立文件
      （~/.xskill/logs/xskill.<component>.log）+ stdout 简略输出，方便
      tail -f 单独跟某条流水。
    - 其他短命令（``search`` / ``registry``）：保留旧 basicConfig，stdout
      only，不创建文件 handler——这些命令几秒就退，没必要落日志。
    """
    if command in ("serve", "connect"):
        # serve / connect 都是长跑守护，用 file-split 模式落文件日志
        from xskill.config import get_logs_dir
        from xskill.utils.logging import configure_logging
        configure_logging(get_logs_dir(), debug=debug, quiet=quiet, stdout=True)
        return

    # 老 basicConfig 路径（短命令）
    if debug:
        level, fmt = logging.DEBUG, "%(asctime)s [%(name)s] %(levelname)s %(message)s"
    elif quiet:
        level, fmt = logging.WARNING, "%(message)s"
    else:
        level, fmt = logging.INFO, "%(asctime)s [%(name)s] %(message)s"
    logging.basicConfig(level=level, format=fmt, datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpcore", "openai", "xskill.utils.llm", "agno"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ═══════════════════════════════════════════════════════════════
# main
# ═══════════════════════════════════════════════════════════════

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 1

    set_overrides(debug=args.debug, quiet=args.quiet)

    if _cli_mutates(args.command, args):
        try:
            _check_persisted_cli_management()
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    _setup_logging(args.debug, args.quiet, command=args.command)

    if args.command == "distill":
        return cmd_distill(args)

    if args.command == "registry" and args.registry_action in ("add", "remove"):
        if not args.path:
            parser.error(f"path is required for 'registry {args.registry_action}'")

    # init 本机引导：扫 harness、转轨迹、可选装 helper，不碰 config.yaml。
    if args.command == "init":
        return cmd_init(args)

    # connect 是瘦客户端：不读 config.yaml / 不需要 llm.api_key / 不构造 XSkill 门面
    if args.command == "connect":
        return cmd_connect(args)

    # start/stop/status 管理 connect 常驻任务——同样是瘦客户端侧，不碰 config.yaml。
    if args.command == "start":
        return cmd_start(args)
    if args.command == "stop":
        return cmd_stop(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "privacy":
        return cmd_privacy(args)
    if args.command == "update":
        return cmd_update(args)
    if args.command == "dashboard":
        return cmd_dashboard(args)
    if args.command == "bench":
        from xskill.bench.cli import dispatch_bench
        return dispatch_bench(args)

    # skillhub 搜索/下载/上传是瘦客户端侧（走 team server），不碰 config.yaml。
    if args.command == "search":
        return cmd_search(args)
    if args.command == "traj":
        if args.traj_action == "search":
            return cmd_search_traj(args)
        if args.traj_action == "read":
            return cmd_read_traj(args)
        parser.error("traj 需要 search 或 read")
    if args.command == "atom":
        if args.atom_action == "search":
            return cmd_search_atom(args)
        if args.atom_action == "read":
            return cmd_read_atom(args)
        parser.error("atom 需要 search 或 read")
    if args.command == "download":
        return cmd_download(args)
    if args.command == "upload":
        return cmd_upload(args)
    if args.command == "generate":
        return cmd_generate(args)
    if args.command == "import":
        return cmd_import(args)

    # stats 只读 registry，不需要 config.yaml / llm.api_key / facade
    if args.command == "stats":
        return cmd_stats(args)

    # read / rebuild 只动 registry + 文件，不需要 llm.api_key / facade——
    # 重跑由运行中的 watcher 完成，本命令只做"重置/桥接"。
    if args.command == "read":
        return cmd_read(args, None)
    if args.command == "rebuild":
        return cmd_rebuild(args, None)
    if args.command == "repair-baselines":
        return cmd_repair_baselines(args)

    # team 客户端的 `registry list`：本机是 client（有 team_client.json）且没有
    # standalone 数据（watch_dirs 为空）时，改走现算视图。放在 config/facade
    # 之前——纯客户端没 config.yaml 也能直接看。standalone/server 机（watch_dirs
    # 非空）走原路，不受影响（哪怕本机也存了 team_client.json）。
    if args.command == "registry" and args.registry_action == "list":
        from xskill.config import get_team_client_state_path
        if (get_team_client_state_path().is_file()
                and _standalone_watch_dir_count() == 0):
            return cmd_registry_list_client()

    # 首次运行 auto-init：serve / registry 都需要 config.yaml。
    # 不存在就写一份模板并要求用户填 key 后重跑——比直接抛 traceback 友好。
    from xskill.config import CONFIG_PATH, ensure_config_exists
    if not ensure_config_exists():
        print(
            f"\n  Created a config template at {CONFIG_PATH}\n"
            f"  Edit it — fill in llm.api_key and embedding.api_key — "
            f"then run `xskill {args.command}` again.\n",
            file=sys.stderr,
        )
        return 0

    from xskill import XSkill
    xskill = XSkill()

    handler = {
        "serve":    cmd_serve,
        "registry": cmd_registry,
    }.get(args.command)
    return handler(args, xskill) if handler else (parser.print_help() or 1)


if __name__ == "__main__":
    sys.exit(main() or 0)
