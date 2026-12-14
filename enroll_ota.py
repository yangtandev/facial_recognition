"""One-time production OTA enrollment and main checkout for existing field hosts."""

import argparse
import getpass
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import uuid
import warnings
from contextlib import contextmanager
from pathlib import Path

REPO = "yangtandev/facial_recognition"
BOOTSTRAP_TAG = "v1.6.0"
BOOTSTRAP_COMMIT = "caaa9753f50b990258e7c779f49bbd2e15592dac"
MEDIA_SHA = "9b1e72d754cd9e1b4b88d80ec9ead2f1cbe8424b7f883d3bda53341b982a9f8b"
MEDIA_CDN = ("https://files.pythonhosted.org/packages/11/73/"
             "07c6dcbb322f86e2b8526e0073456dbdd2813d5351f772f882123c985fda/")
OLD_LFS_SHA = "70d6e7150730dea4ea75700edb5d2f87ab715a3c9efee50953ba08ade1940c7c"
SHARED = ("data", "media", "voice", "log", "reports", "img_log", "config.json")
PRESERVE = {"config.json", "data/pending_api_calls.json"}
APP = "facial_recognition.service"
TOKEN_PROMPT = "GitHub 唯讀 token（公開 repo 可留空）"
PASSWORD_PROMPT = "SMTP 密碼／應用程式密碼"


def git(cwd, *args, allowed=(0,)):
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=300)
    if result.returncode not in allowed:
        raise RuntimeError("Git 作業失敗：" + " ".join(args[:2]))
    return result.stdout


def names(output):
    return sorted(os.fsdecode(path) for path in output.split(b"\0") if path)


def inspect_checkout(project):
    git(project, "diff", "--cached", "--quiet")
    tracked = names(git(project, "ls-files", "-z", "--", *SHARED))
    incoming = names(git(project, "ls-tree", "-rz", "--name-only", "origin/main", "--", *SHARED))
    unknown = sorted(set(tracked) - PRESERVE)
    if unknown or incoming:
        raise RuntimeError("業務路徑被 Git 追蹤，請人工確認：" + ", ".join(unknown + incoming))
    excludes = [":(exclude)" + path for path in tracked]
    if git(project, "status", "--porcelain", "--untracked-files=no", "--", ".", *excludes):
        raise RuntimeError("工作目錄有其他已追蹤的修改，請先處理。")
    for path in tracked:
        file = project / path
        if not file.is_file() or file.resolve() != file:
            raise RuntimeError("無法安全保存此追蹤路徑：" + path)
    return tracked


def boot_tools(tools):
    git(tools, "init", "--quiet")
    git(tools, "fetch", "--depth=1", "--no-tags", "https://github.com/" + REPO + ".git",
        "refs/tags/" + BOOTSTRAP_TAG)
    if git(tools, "rev-parse", "FETCH_HEAD^{commit}").decode().strip() != BOOTSTRAP_COMMIT:
        raise RuntimeError("OTA 工具 tag 的提交與固定來源不符。")
    archive = tools / "ota.tar"
    git(tools, "archive", "--output=" + str(archive), "FETCH_HEAD", "--", "ota")
    with tarfile.open(archive) as bundle:
        bundle.extractall(tools, filter="data")
    sys.path.insert(0, str(tools))


def seed_mediapipe(agent, app, manifest):
    from ota.tag_source import obtain_wheel

    for item in manifest["wheels"]:
        if item["sha256"] == MEDIA_SHA and "path" not in item:
            obtain_wheel(agent, app, {**item, "url": MEDIA_CDN + item["filename"]})
            return


def known_wheel_failure(agent, failure):
    from ota.core import read_json
    from ota.tag_source import cached_wheel, validate

    if failure.get("error") != "HTTP 404" or failure.get("rollback") != "not_needed":
        return None
    tag = failure.get("target_version", "")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        return None
    try:
        attempt = str(uuid.UUID(failure.get("attempt_id", "")))
    except (TypeError, ValueError):
        return None
    app = agent.root / "releases" / (tag + "-" + attempt) / "app"
    path = app / "ota/deploy.json"
    if not path.is_file():
        return None
    manifest = validate(read_json(path))
    for item in manifest["wheels"]:
        if "path" not in item and not cached_wheel(agent, app, item):
            return (app, manifest) if item["sha256"] == MEDIA_SHA else None
    return None


def wait_until_idle(agent, deadline):
    from ota.setup import SERVICE, active, launch

    while active(SERVICE) or agent.setup_pending():
        if time.monotonic() >= deadline:
            raise RuntimeError("OTA 尚在進行，未切換 Git。稍後可重跑繼續驗收。")
        if agent.setup_pending() and not active(SERVICE):
            launch(agent.shared, agent.root / "agent.json")
        time.sleep(2)


def newest_production_release(agent):
    from ota.core import select_release

    releases = agent.releases()
    while candidate := select_release(releases, "production", "v0.0.0"):
        manifest = agent.manifest(candidate)
        if manifest is not None:
            return candidate["tag_name"], manifest
        releases.remove(candidate)
    return None, None


def collect_credentials(project, state, reconfigure):
    existing = (state / "agent.json").is_file() or (project / "ota/agent.local.json").is_file()
    if existing and not reconfigure:
        return None
    if not sys.stdin.isatty():
        raise RuntimeError("請在現場終端輸入 OTA 與 SMTP 帳密。")
    suffix = "（Enter 保留既有值）" if existing else ""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return {
                TOKEN_PROMPT: getpass.getpass(TOKEN_PROMPT + suffix + "："),
                PASSWORD_PROMPT: getpass.getpass("Gmail 應用程式密碼" + suffix + "："),
            }
    except getpass.GetPassWarning:
        raise RuntimeError("這個終端無法隱藏密碼輸入，請換用互動式終端。") from None


def configure_field(project, credentials):
    from ota import configure as wizard

    original = wizard.prompt

    def prompt(label, default="", secret=False):
        if secret and label in credentials:
            return credentials.pop(label) or default
        return original(label, default, secret=secret)

    # The pinned wizard has no in-memory profile parameter. Supply only its secret prompts.
    wizard.prompt = prompt
    try:
        return wizard.configure(project, role="production")
    finally:
        wizard.prompt = original
        credentials.clear()


def prepare_ota(project, state, tools, credentials, wait_seconds):
    from ota.configure import configuration_path
    from ota.core import digest, file_lock, read_json, version_key
    from ota.setup import launch
    from ota.updater import Agent

    config_path = configuration_path(project)
    if config_path.is_file():
        existing = read_json(config_path)
        if (existing.get("role") != "production" or existing.get("repo") != REPO
                or Path(existing["shared_dir"]).expanduser().resolve() != project
                or Path(existing["state_dir"]).expanduser().resolve() != state):
            raise RuntimeError("既有 OTA 角色、來源或目錄不同，請人工確認。")
    if credentials is not None:
        config_path = configure_field(project, credentials)
    elif not config_path.is_file():
        raise RuntimeError("找不到既有 OTA 設定；請用 --configure 重跑。")
    if read_json(config_path)["repo"] != REPO:
        raise RuntimeError("本腳本只支援 " + REPO)

    agent = Agent(config_path)
    deadline = time.monotonic() + wait_seconds
    if (state / "agent.json").exists():
        wait_until_idle(agent, deadline)
    if agent.store.get("blocked"):
        raise RuntimeError("OTA 已受阻，請先檢查回退及服務狀態。")
    old_tag_source = state / "agent/ota/tag_source.py"
    old_lfs = old_tag_source.is_file() and digest(old_tag_source) == OLD_LFS_SHA
    failure = agent.store.latest_summary()
    retry = None
    with file_lock(state / "update.lock", blocking=False):
        expected, manifest = newest_production_release(agent)
        if expected is None or version_key(expected) < version_key(BOOTSTRAP_TAG):
            raise RuntimeError("沒有可部署的 " + BOOTSTRAP_TAG + " 或更新正式版。")
        if failure.get("phase") == "failed" and failure.get("target_version") == expected:
            wheel_failure = known_wheel_failure(agent, failure)
            if wheel_failure:
                seed_mediapipe(agent, *wheel_failure)
                retry = failure["target_version"]
            elif (old_lfs and failure.get("rollback") == "not_needed"
                  and failure.get("error") == "ValueError: Model integrity check failed"):
                retry = failure["target_version"]
            else:
                # Do not blindly retry a failed installation, even if its original service was restored.
                raise RuntimeError("前次 OTA 失敗不符合已知自動補救條件；請查 OTA 狀態。")
        if not (state / "current").is_symlink():
            try:
                seed_mediapipe(agent, tools, manifest)
            except (urllib.error.URLError, TimeoutError):
                print("暫時無法預存 mediapipe；改由 OTA 使用正常下載來源。", flush=True)
    if not (state / "agent.json").is_file() or old_lfs:
        launch(project, config_path)
        wait_until_idle(agent, deadline)

    if not (state / "agent.json").is_file():
        raise RuntimeError("OTA agent 未建立；請查 facial-ota-setup.service 的日誌。")
    agent = Agent(state / "agent.json")
    if retry:
        # Let the normal CLI enforce that this is a failed, role-eligible tag.
        subprocess.run([sys.executable, "-m", "ota.updater", "--config", str(state / "agent.json"),
                        "retry", "--version", retry], cwd=tools, check=True)
    while True:
        try:
            if time.time() < agent.store.get("poll_after", 0):
                raise RuntimeError("GitHub 查詢仍在退避中；請稍後重跑，這次未切換 Git。")
            agent.once()
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RuntimeError("背景 OTA 仍在作業，未切換 Git。") from None
            time.sleep(2)
    wait_until_idle(agent, deadline)
    if not (state / "current").is_symlink():
        raise RuntimeError("未接入適用的正式版；請查 OTA 狀態，Git 分支尚未切換。")
    return agent, expected


@contextmanager
def preserve_live_files(project, state, tracked, systemctl, backup):
    from ota.core import atomic_json, sync_directory, sync_tree

    if not tracked:
        yield
        return
    marker = state / "main-cutover.json"
    try:
        systemctl("stop", APP)
        for path in tracked:
            copy = backup / "before-main" / path
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / path, copy)
        sync_tree(backup)
        sync_directory(backup.parent)
        atomic_json(marker, {"backup": str(backup / "before-main"), "paths": tracked})
        git(project, "restore", "--worktree", "--", *tracked)
        yield
    finally:
        for path in tracked if marker.exists() else ():
            target = project / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copy2(backup / "before-main" / path, temporary)
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
                temporary.replace(target)
                sync_directory(target.parent)
            finally:
                temporary.unlink(missing_ok=True)
        systemctl("start", APP)
        marker.unlink(missing_ok=True)
        sync_directory(state)


def switch_main(project, agent, backup, verified_pid):
    from ota.core import file_lock
    from ota.setup import property_value
    from ota.updater import systemctl

    tracked = inspect_checkout(project)
    branch = git(project, "branch", "--show-current").decode().strip()
    target = git(project, "rev-parse", "origin/main").strip()
    if branch == "main" and git(project, "rev-parse", "HEAD").strip() == target:
        return False
    git(project, "lfs", "install", "--local", "--skip-repo")
    git(project, "lfs", "fetch", "origin", "origin/main")
    with (file_lock(agent.root / "update.lock", blocking=False),
          file_lock(str((project / "config.json").resolve()) + ".lock", blocking=False)):
        if agent.setup_pending() or str(verified_pid) != property_value(APP, "MainPID"):
            raise RuntimeError("驗收後服務已有變動，請重跑驗收。")
        if Path(property_value(APP, "WorkingDirectory")).resolve() != (agent.root / "current").resolve():
            raise RuntimeError("辨識服務未從 OTA 的 current 啟動。")
        tracked = inspect_checkout(project)
        specs = git(project, "config", "--get-all", "remote.origin.fetch", allowed=(0, 1))
        if not any(spec.lstrip(b"+") in (b"refs/heads/*:refs/remotes/origin/*",
                                         b"refs/heads/main:refs/remotes/origin/main")
                   for spec in specs.splitlines()):
            git(project, "remote", "set-branches", "--add", "origin", "main")
        main = git(project, "branch", "--list", "main")
        if main:
            git(project, "merge-base", "--is-ancestor", "main", "origin/main")
            if branch != "main":
                git(project, "fetch", "--no-tags", ".", "refs/remotes/origin/main:refs/heads/main")
        with preserve_live_files(project, agent.root, tracked, systemctl, backup):
            if branch == "main":
                git(project, "merge", "--ff-only", "--no-overwrite-ignore", "origin/main")
            elif main:
                git(project, "switch", "--no-overwrite-ignore", "main")
            else:
                git(project, "switch", "--no-overwrite-ignore", "-c", "main", "--track", "origin/main")
            if git(project, "rev-parse", "HEAD").strip() != target:
                raise RuntimeError("main 與本次抓取的 origin/main 不一致。")
        if not tracked and str(verified_pid) != property_value(APP, "MainPID"):
            raise RuntimeError("main 已切換，但辨識程序有變動，請重跑驗收。")
    return bool(tracked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.home() / "facial_recognition")
    parser.add_argument("--configure", action="store_true", help="重新開啟 OTA／SMTP 設定精靈")
    parser.add_argument("--wait-seconds", type=int, default=1800, help="等待背景作業的上限")
    args = parser.parse_args()
    os.umask(0o077)
    if (sys.version_info[:2] != (3, 12) or platform.machine() != "x86_64"
            or platform.system() != "Linux" or os.geteuid() == 0):
        parser.error("請用執行辨識服務的桌面帳號，以 Linux x86_64 的 Python 3.12 執行。")
    if args.wait_seconds <= 0:
        parser.error("--wait-seconds 必須大於 0")
    import ensurepip  # Confirm the same interpreter can build the OTA venv.

    project = args.project.expanduser().resolve(strict=True)
    state = Path.home() / ".local/share/facial-ota"
    if state.is_symlink() or not (project / "config.json").is_file():
        raise RuntimeError("請確認 OTA 狀態目錄及現場 config.json。")
    if (state / "main-cutover.json").exists():
        raise RuntimeError("上次 Git 切換中斷，請依 main-cutover.json 核對備份及現行佇列。")
    credentials = collect_credentials(project, state, args.configure)
    git(project, "lfs", "version")
    if Path(os.fsdecode(git(project, "rev-parse", "--show-toplevel").strip())) != project:
        raise RuntimeError("請指定辨識專案的 Git 根目錄。")
    subprocess.run(["systemctl", "--user", "is-active", "--quiet", APP], check=True, timeout=30)
    git(project, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    inspect_checkout(project)
    git(project, "merge-base", "--is-ancestor", BOOTSTRAP_COMMIT, "origin/main")

    with tempfile.TemporaryDirectory(prefix="facial-ota-tools-") as directory:
        tools = Path(directory)
        boot_tools(tools)
        from ota.core import file_lock
        from ota.diagnostics import check

        with file_lock(state / "field-enrollment.lock", blocking=False):
            backup = Path(tempfile.mkdtemp(prefix="facial-ota-before-", dir=Path.home()))
            shutil.copyfile(project / "config.json", backup / "config.json")
            print("現場備份：", backup, flush=True)
            agent, expected = prepare_ota(project, state, tools, credentials, args.wait_seconds)
            result = check(project, expect_role="production", expect_version=expected, seconds=15)
            if result["result"] != "pass":
                raise RuntimeError("健康檢查未通過，未切換 Git：" + "、".join(result["warnings"]))
            if switch_main(project, agent, backup, result["pid"]):
                agent.wait_healthy(agent.current()[1])
                result = check(project, expect_role="production", expect_version=expected, seconds=15)
                if result["result"] != "pass":
                    raise RuntimeError("main 已切換，但重啟後健康檢查有警告：" + "、".join(result["warnings"]))
            print(f"完成：OTA {result['version']}，Git main {git(project, 'rev-parse', '--short', 'HEAD').decode().strip()}")


if __name__ == "__main__":
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (BlockingIOError, KeyboardInterrupt):
        raise SystemExit("操作中斷或有其他 OTA 作業；請檢查狀態後再執行。") from None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        raise SystemExit("未完成：" + message) from None
