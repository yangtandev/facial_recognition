import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import enroll_ota as field


class SwitchMainTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        source = self.root / "source"
        source.mkdir()
        self.project = self.root / "site"
        self.state = self.root / "state"
        self.state.mkdir()
        self.backup = self.root / "backup"
        self.backup.mkdir()
        current = self.state / "current"
        current.symlink_to(self.root / "installed", target_is_directory=True)
        self.agent = SimpleNamespace(root=self.state, setup_pending=lambda: False)
        self.queue = "data/pending_api_calls.json"
        field.git(source, "init", "-q", "-b", "develop")
        for key, value in (("user.email", "test@example.invalid"), ("user.name", "test")):
            field.git(source, "config", key, value)
        (source / "data").mkdir()
        (source / self.queue).write_bytes(b"[]\n")
        (source / "config.json").write_bytes(b"{}\n")
        field.git(source, "add", "--", self.queue, "config.json")
        field.git(source, "commit", "-qm", "legacy")
        field.git(source, "switch", "-qc", "main")
        field.git(source, "rm", "-q", "--", self.queue, "config.json")
        (source / ".gitignore").write_text("data/\nconfig.json\n")
        (source / "new.txt").write_text("main")
        field.git(source, "add", "--", ".gitignore", "new.txt")
        field.git(source, "commit", "-qm", "main")
        field.git(self.root, "clone", "-q", "--single-branch", "-b", "develop", str(source), str(self.project))
        field.git(self.project, "fetch", "-q", "origin", "refs/heads/main:refs/remotes/origin/main")
        self.live = {self.queue: b'[{"pending": 123}]\n', "config.json": b'{"host": "local"}\n'}
        for name, contents in self.live.items():
            (self.project / name).write_bytes(contents)
        self.service = Mock(side_effect=self.service_action)
        self.restart_verified = False
        service = patch("ota.updater.systemctl", self.service)
        service.start()
        self.addCleanup(service.stop)
        prop = patch("ota.setup.property_value", side_effect=lambda _, name: (
            "123" if name == "MainPID" else str(current)))
        prop.start()
        self.addCleanup(prop.stop)
        # Leave actual Git checkout behavior intact, but no Git LFS or network is needed for these files.
        real_git = field.git
        git = patch.object(field, "git", side_effect=lambda cwd, *args, **kwargs:
                          b"" if args[0] == "lfs" else real_git(cwd, *args, **kwargs))
        git.start()
        self.addCleanup(git.stop)

    def service_action(self, action, service):
        self.assertEqual(service, field.APP)
        if action == "start":
            for name, contents in self.live.items():
                self.assertEqual((self.project / name).read_bytes(), contents)
            self.restart_verified = True

    def test_new_main_tracks_origin_and_preserves_live_files(self):
        self.assertTrue(field.switch_main(self.project, self.agent, self.backup, 123))
        self.assertEqual(field.git(self.project, "branch", "--show-current").strip(), b"main")
        self.assertEqual(field.git(self.project, "rev-parse", "@{upstream}"),
                         field.git(self.project, "rev-parse", "HEAD"))
        self.assertTrue(self.restart_verified)
        self.assertFalse((self.state / "main-cutover.json").exists())
        for name, contents in self.live.items():
            self.assertEqual((self.backup / "before-main" / name).read_bytes(), contents)
        self.service.reset_mock()
        self.assertFalse(field.switch_main(self.project, self.agent, self.backup, 123))
        self.service.assert_not_called()

    def test_git_collision_restores_files_and_restarts_legacy_service(self):
        (self.project / ".git/info/exclude").write_text("new.txt\n")
        (self.project / "new.txt").write_text("preserve this local file")
        with self.assertRaisesRegex(RuntimeError, "Git 作業失敗"):
            field.switch_main(self.project, self.agent, self.backup, 123)
        self.assertTrue(self.restart_verified)
        self.assertEqual(field.git(self.project, "branch", "--show-current").strip(), b"develop")
        self.assertEqual((self.project / "new.txt").read_text(), "preserve this local file")

    def test_unknown_tracked_data_stops_before_service_changes(self):
        (self.project / "data/other.txt").touch()
        field.git(self.project, "add", "data/other.txt")
        field.git(self.project, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                  "commit", "-qm", "local")
        with self.assertRaisesRegex(RuntimeError, "data/other.txt"):
            field.switch_main(self.project, self.agent, self.backup, 123)
        self.service.assert_not_called()

    def test_changed_pid_stops_before_switch(self):
        with self.assertRaisesRegex(RuntimeError, "驗收後服務已有變動"):
            field.switch_main(self.project, self.agent, self.backup, 1234)
        self.service.assert_not_called()


class EnrollmentTests(unittest.TestCase):
    def test_collects_secrets_in_order_and_preserves_existing_on_rerun(self):
        with TemporaryDirectory() as directory:
            project = state = Path(directory)
            with (patch("sys.stdin.isatty", return_value=True),
                  patch("getpass.getpass", side_effect=["fake-token", "fake-password"]) as prompt):
                pair = field.collect_credentials(project, state, False)
                self.assertEqual(pair, {field.TOKEN_PROMPT: "fake-token",
                                        field.PASSWORD_PROMPT: "fake-password"})
                self.assertIn(field.TOKEN_PROMPT, prompt.call_args_list[0].args[0])
                self.assertIn("Gmail", prompt.call_args_list[1].args[0])
                (state / "agent.json").touch()
                self.assertIsNone(field.collect_credentials(project, state, False))
                self.assertEqual(prompt.call_count, 2)

    def test_wizard_uses_precollected_values_without_asking_again(self):
        from ota import configure as wizard

        values = {field.TOKEN_PROMPT: "fake-token", field.PASSWORD_PROMPT: ""}

        def configure(project, role):
            self.assertEqual(role, "production")
            self.assertEqual(wizard.prompt(field.TOKEN_PROMPT, "old-token", secret=True), "fake-token")
            self.assertEqual(wizard.prompt(field.PASSWORD_PROMPT, "old-password", secret=True), "old-password")
            self.assertEqual(wizard.prompt("SMTP 主機", ""), "smtp.gmail.com")
            return project / "agent.local.json"

        with (patch.object(wizard, "prompt", return_value="smtp.gmail.com") as original,
              patch.object(wizard, "configure", side_effect=configure)):
            self.assertEqual(field.configure_field(Path("project"), values), Path("project/agent.local.json"))
            self.assertIs(wizard.prompt, original)
        self.assertEqual(values, {})
        original.assert_called_once_with("SMTP 主機", "", secret=False)

    def test_first_run_configures_once_and_rerun_reuses_existing_agent(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            state = root / "state"
            tools = root / "tools"
            local_config = root / "agent.local.json"
            installed_config = state / "agent.json"
            config = {"repo": field.REPO, "role": "production",
                      "shared_dir": str(project), "state_dir": str(state)}
            agent = Mock(root=state, shared=project)
            agent.setup_pending.return_value = False
            agent.store.get.side_effect = lambda _, default=None: default
            agent.store.latest_summary.return_value = {}

            def configure(*_args, **_kwargs):
                local_config.write_text(json.dumps(config))
                return local_config

            def launch(*_args):
                installed_config.write_text(local_config.read_text())

            def once():
                current = state / "current"
                if not current.is_symlink():
                    current.symlink_to(root / "installed")

            agent.once.side_effect = once
            with (patch("ota.configure.configuration_path", side_effect=lambda _: (
                      installed_config if installed_config.exists() else local_config)),
                  patch("ota.configure.configure", side_effect=configure) as wizard,
                  patch("ota.setup.launch", side_effect=launch) as setup,
                  patch("ota.setup.active", return_value=False),
                  patch("ota.updater.Agent", return_value=agent),
                  patch.object(field, "newest_production_release", return_value=("v1.6.0", {"wheels": []})),
                  patch("sys.stdin.isatty", return_value=True)):
                self.assertEqual(field.prepare_ota(project, state, tools, {}, 10), (agent, "v1.6.0"))
                self.assertEqual(field.prepare_ota(project, state, tools, None, 10), (agent, "v1.6.0"))
                wizard.assert_called_once_with(project, role="production")
                setup.assert_called_once_with(project, local_config)
                self.assertEqual(agent.once.call_count, 2)

    def test_waiting_without_current_is_not_success(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            project = state / "project"
            config = state / "agent.json"
            config.write_text(json.dumps({
                "repo": field.REPO, "role": "production",
                "shared_dir": str(project), "state_dir": str(state),
            }))
            agent = Mock(root=state)
            agent.store.get.side_effect = lambda _, default=None: default
            agent.store.latest_summary.return_value = {}
            agent.setup_pending.return_value = False
            with (patch("ota.setup.active", return_value=False),
                  patch("ota.configure.configuration_path", return_value=config),
                  patch.object(field, "newest_production_release", return_value=("v1.6.0", {"wheels": []})),
                  patch("ota.updater.Agent", return_value=agent)):
                with self.assertRaisesRegex(RuntimeError, "未接入適用的正式版"):
                    field.prepare_ota(project, state, state, None, 10)

    def test_known_404_only_matches_first_missing_locked_wheel(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = str(uuid4())
            app = root / "releases" / ("v1.6.0-" + attempt) / "app"
            manifest = json.loads(Path("ota/deploy.json").read_text())
            (app / "ota").mkdir(parents=True)
            (app / "ota/deploy.json").write_text(json.dumps(manifest))
            agent = SimpleNamespace(root=root)
            failure = {"attempt_id": attempt, "target_version": "v1.6.0",
                       "error": "HTTP 404", "rollback": "not_needed"}
            with patch("ota.tag_source.cached_wheel", side_effect=lambda _, __, item:
                       None if item["sha256"] == field.MEDIA_SHA else Path("cached")):
                self.assertEqual(field.known_wheel_failure(agent, failure), (app, manifest))
            with patch("ota.tag_source.cached_wheel", return_value=None):
                self.assertIsNone(field.known_wheel_failure(agent, failure))
            self.assertIsNone(field.known_wheel_failure(agent, {**failure, "rollback": "success"}))

    def test_seed_keeps_contract_identity_and_uses_official_direct_url(self):
        manifest = json.loads(Path("ota/deploy.json").read_text())
        item = next(item for item in manifest["wheels"] if item["sha256"] == field.MEDIA_SHA)
        with patch("ota.tag_source.obtain_wheel") as obtain:
            field.seed_mediapipe("agent", "app", manifest)
        obtain.assert_called_once_with("agent", "app", {**item, "url": field.MEDIA_CDN + item["filename"]})

    def test_production_tag_selection_ignores_rcs_and_tags_without_contract(self):
        agent = Mock()
        agent.releases.return_value = [
            {"tag_name": "v1.6.0"}, {"tag_name": "v1.6.1"},
            {"tag_name": "v1.7.0-rc.1"}]
        agent.manifest.side_effect = lambda release: {} if release["tag_name"] == "v1.6.0" else None
        self.assertEqual(field.newest_production_release(agent), ("v1.6.0", {}))


if __name__ == "__main__":
    unittest.main()
