"""VVPhmi 入口。

    python main.py                      # 首次运行会在工程仓库建一个示例工程并打开
    python main.py --sample "SST 固态变压器"
    python main.py --project my.iprj    # 打开工程包
    python main.py --project path/to/project.json
    python main.py --project-home D:/VVPproject   # 指定工程仓库目录
    python main.py --db D:/data/x.db    # 覆盖历史库路径（自定义路径 = 松散模式）
    python main.py --sim                # 演示模式：同时拉起内置仿真器并开始采集
    python main.py --agent read --agent-name bench  # 本次运行开放本机只读接口
    python main.py --version            # 显示软件版本

工程仓库（VVPproject）默认不用手填：见 :func:`icomm.core.project_store.discover_project_home`。
软件目录里只放软件，工程与测试结果都落在工程仓库里：

    VVPproject/<工程名>/
        配置/   project.json + parameters.csv + diagram.svg
        数据/   history.db
        报表/   录波 / 截图 / 录音 / 数据记录 等导出的测试结果
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from icomm import APP_SHORT, APP_VERSION  # noqa: E402
from icomm.core import project as project_io  # noqa: E402
from icomm.core import settings as app_settings  # noqa: E402

#: 首次运行默认载入的示例工程（软件设置里可以改；权威默认值在 core.project）
DEFAULT_SAMPLE = project_io.DEFAULT_SAMPLE


def _mac_app_support_dir() -> str:
    """macOS 上的用户数据目录（``~/Library/Application Support/VVPhmi``）。

    打包成 ``.app`` 之后 ``sys.executable`` 在包里面（``Contents/MacOS``），
    把 settings.json 写在那儿既别扭、签名后还可能不可写，所以按 macOS 的规矩来。
    """
    target = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "VVPhmi")
    try:
        os.makedirs(target, exist_ok=True)
    except OSError:
        return os.path.expanduser("~")
    return target


def app_base_dir() -> str:
    """程序基准目录。

    打包成 exe 后取 exe 所在目录，源码运行时取 main.py 所在目录。
    这样双击 exe 启动时，工程与历史库会落在 exe 旁边，
    而不是跟着「当前工作目录」跑（从快捷方式启动时 cwd 常常不是程序目录）。

    macOS 的 ``.app`` 例外：exe 在包内部，用户数据改放
    ``~/Library/Application Support/VVPhmi``。
    """
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
        if sys.platform == "darwin" and ".app/Contents/MacOS" in base.replace("\\", "/"):
            return _mac_app_support_dir()
        return base
    return os.path.dirname(os.path.abspath(__file__))


def load_startup_project(args, workdir: str, settings):
    """按命令行参数决定启动时打开哪个工程。返回 (工程, 路径信息, 是否新建)。"""
    from icomm.core import project_store

    if args.project:
        project, paths = project_store.open_project(
            args.project, workdir=workdir, upgrade=True
        )
        return project, paths, False
    if settings.last_project and os.path.exists(settings.last_project):
        project, paths = project_store.open_project(
            settings.last_project, workdir=workdir, upgrade=True
        )
        return project, paths, False

    sample_name = args.sample or settings.default_sample or DEFAULT_SAMPLE
    builder = project_io.BUILTIN_SAMPLES.get(sample_name) or project_io.sst_project
    # 先按工程名（内置示例有英文名）算出目录；这个目录已经存在就直接打开
    project = builder()
    wanted = os.path.join(workdir, project_store.project_folder_name(project))
    marker = project_store.find_project_in(wanted)
    if marker:
        project, paths = project_store.open_project(wanted, workdir=workdir, upgrade=True)
        return project, paths, False

    root = os.path.join(workdir, project_store.suggest_folder_name(workdir, project))
    paths = project_store.create_project_dir(root, project)
    return project, paths, True


def main() -> int:
    parser = argparse.ArgumentParser(description=f"{APP_SHORT} 电气设备联调与运行监视")
    parser.add_argument("--version", action="version", version=f"{APP_SHORT} {APP_VERSION}")
    parser.add_argument(
        "--project",
        default="",
        help="要打开的工程：.iprj 工程包 / project.json / 含 project.json 的目录",
    )
    parser.add_argument(
        "--sample",
        default="",
        choices=[""] + list(project_io.BUILTIN_SAMPLES),
        help="首次运行时载入哪个内置示例工程",
    )
    parser.add_argument(
        "--workdir",
        default="",
        help="工程仓库目录（一个工程一个子目录），默认自动查找 VVPproject",
    )
    parser.add_argument(
        "--project-home",
        default="",
        help="同 --workdir，写法更直白：指定工程仓库 VVPproject 的位置",
    )
    parser.add_argument("--db", default="", help="覆盖历史库路径（设为自定义路径即松散模式）")
    parser.add_argument(
        "--sim", action="store_true", help="演示模式：按启用通道启动本机仿真器，并按工程配置开始采集"
    )
    parser.add_argument("--agent", choices=("read", "control"), help="仅本次运行开放本机 AI Agent，只读或控制")
    parser.add_argument("--agent-name", default="default", help="本机 Agent 实例名，默认 default")
    args = parser.parse_args()

    # --version / --help 无需初始化 Qt，也无需加载工程和驱动。
    from PySide6.QtWidgets import QApplication
    from icomm.ui import qtboot
    from icomm.ui.startup import StartupRuntime

    if args.agent or args.agent_name != "default":
        from icomm.api.local_agent import validate_instance
        try:
            validate_instance(args.agent_name)
        except ValueError as exc:
            parser.error(str(exc))

    base = app_base_dir()
    settings = app_settings.load_settings(base)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_SHORT)

    # 必须在建窗口之前：某些中文 locale 下 Qt 会用 CJK 数字格式化数字框
    if qtboot.prepare_qt():
        print(f"[{APP_SHORT}] 系统 locale 的数字格式不是 0-9，已切换为英文数字格式")

    # 任务栏/窗口图标（源码运行时读 assets/，打包后读解包目录）
    from icomm.ui.resources import app_icon

    icon = app_icon()
    if icon is not None:
        app.setWindowIcon(icon)

    runtime = StartupRuntime(app, args, base, settings, load_startup_project)
    try:
        runtime.start()
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
