"""The shared bug-report skill posts only what the person allowed, once."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as mock
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "shared" / "report-aegolius-bug"
SCRIPT = SKILL / "scripts" / "report_bug.py"
spec = importlib.util.spec_from_file_location("report_bug", SCRIPT)
report_bug = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report_bug)


def sample(**changes):
    report = {
        "product": "agentic-backlog-kit",
        "product_version": "v0.25.1",
        "component": "sync-plan",
        "error_class": "KeyError",
        "summary": "sync-plan crashes when an item has no parent",
        "did": "Planned a sync for a manifest with one Epic.",
        "steps": ["Create a manifest with one Epic.", "Run sync-plan."],
        "expected": "A plan with one issue to create.",
        "actual": "KeyError: 'parent' and no plan.",
        "impact": "workaround",
        "reproduced": True,
        "security": False,
        "private_names": [],
    }
    report.update(changes)
    return report


class FakeGitHub:
    def __init__(self, issues=(), post_error=False, arrives=True):
        self.issues = list(issues)
        self.posts = []
        self.post_error = post_error
        self.arrives = arrives

    def __call__(self, method, path, payload=None):
        if method == "GET":
            return self.issues
        self.posts.append((path, payload))
        issue = {
            "number": 100 + len(self.posts),
            "state": "open",
            "html_url": f"https://github.com/{path[6:]}/{100 + len(self.posts)}",
            **payload,
        }
        if self.arrives:
            self.issues.append(issue)
        if self.post_error:
            raise report_bug.TransportError("connection lost")
        return issue


def existing(number, title, body="", state="open"):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "html_url": f"https://github.com/aegolius-labs/agentic-backlog-kit/issues/{number}",
    }


class ReportBugTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "state"
        self.project = Path(folder.name) / "walnut-shop"
        self.project.mkdir()
        environment = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CLAUDECODE", report_bug.HOST_VARIABLE)
        }
        environment[report_bug.HOME_VARIABLE] = str(self.home)
        environment.pop(report_bug.MODE_VARIABLE, None)
        patcher = mock.patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def choose(self, mode):
        with redirect_stdout(io.StringIO()):
            code = report_bug.main(["choose", mode, "--authorized-by", "yes, do that"])
        self.assertEqual(0, code)

    def file(self, report=None, fake=None, confirmed=False, not_duplicate_of=()):
        fake = fake or FakeGitHub()
        with mock.patch.object(report_bug, "github", fake):
            result = report_bug.file_report(
                report or sample(),
                self.project,
                confirmed=confirmed,
                not_duplicate_of=set(not_duplicate_of),
            )
        return result, fake

    # The person's choice

    def test_nothing_is_posted_before_the_person_chose(self):
        result, fake = self.file()
        self.assertEqual("needs_confirmation", result["result"])
        self.assertEqual("unset", result["mode"])
        self.assertEqual([], fake.posts)

    def test_ask_posts_only_a_confirmed_report(self):
        self.choose("ask")
        result, fake = self.file()
        self.assertEqual("needs_confirmation", result["result"])
        self.assertEqual([], fake.posts)
        shown = result["title"], result["body"]
        result, fake = self.file(confirmed=True)
        self.assertEqual("filed", result["result"])
        self.assertEqual(shown, (fake.posts[0][1]["title"], fake.posts[0][1]["body"]))

    def test_auto_posts_and_says_nobody_may_have_read_it(self):
        self.choose("auto")
        result, fake = self.file()
        self.assertEqual("filed", result["result"])
        path, payload = fake.posts[0]
        self.assertEqual("repos/aegolius-labs/agentic-backlog-kit/issues", path)
        self.assertIn("may not have read this one", payload["body"])

    def test_off_wins_over_a_confirmation(self):
        self.choose("off")
        result, fake = self.file(confirmed=True)
        self.assertEqual("off", result["result"])
        self.assertEqual([], fake.posts)

    def test_environment_overrides_the_saved_choice(self):
        self.choose("auto")
        with mock.patch.dict(os.environ, {report_bug.MODE_VARIABLE: "off"}):
            self.assertEqual("off", self.file()[0]["result"])
        with mock.patch.dict(os.environ, {report_bug.MODE_VARIABLE: "yes"}):
            with self.assertRaises(report_bug.ReportError):
                self.file()

    def test_damaged_settings_post_nothing(self):
        self.home.mkdir()
        for text in (
            "{",
            '{"schema": "aegolius-bug-reports/v1", "mode": "always"}',
            '{"schema": "aegolius-bug-reports/v1", "mode": "auto", "filed": [{}]}',
        ):
            report_bug.settings_path().write_text(text, encoding="utf-8")
            with self.assertRaises(report_bug.ReportError):
                self.file()

    # Privacy

    def test_private_details_are_refused(self):
        self.choose("auto")
        leaks = (
            r"Failed in C:\work\thing.py",
            "Failed in /home/someone/thing.py",
            "Failed in ~/thing.py",
            "See https://internal.corp.net/x",
            "Cloned git@github.com:someone/else.git",
            "Mail someone@corp.net",
            "Used gh" + "p_" + "a1" * 18,
            "Sent password" + "=hunter2x",
            "Digest " + "ab12" * 16,
            "Host 10.1.2.3 refused",
            "Ran it in walnut-shop",
            "Ran it in Walnut Shop",
        )
        for text in leaks:
            for field in ("actual", "summary", "steps"):
                with self.subTest(text=text, field=field):
                    value = [text] if field == "steps" else text
                    fake = FakeGitHub()
                    with self.assertRaises(report_bug.ReportError) as caught:
                        self.file(sample(**{field: value}), fake)
                    self.assertEqual([], fake.posts)
                    self.assertNotIn(text, str(caught.exception))

    def test_a_declared_name_is_refused_and_never_repeated(self):
        self.choose("auto")
        for text in ("Bluefin Ledger", "bluefin-ledger", "BLUEFIN_LEDGER"):
            with self.subTest(text=text):
                fake = FakeGitHub()
                report = sample(
                    actual=f"Broke in {text}.", private_names=["Bluefin Ledger"]
                )
                with self.assertRaises(report_bug.ReportError) as caught:
                    self.file(report, fake)
                message = str(caught.exception)
                self.assertEqual([], fake.posts)
                self.assertIn("run it again, even if the person asked", message)
                self.assertNotIn("bluefin", message.casefold())

    def test_names_must_be_declared_before_anything_is_posted(self):
        self.choose("auto")
        missing = sample()
        del missing["private_names"]
        for report in (
            missing,
            sample(private_names=None),
            sample(private_names="Bluefin"),
            sample(private_names=["Bluefin", 3]),
            sample(private_names=[" - "]),
        ):
            with self.subTest(names=report.get("private_names", "missing")):
                fake = FakeGitHub()
                with self.assertRaises(report_bug.ReportError) as caught:
                    self.file(report, fake)
                self.assertIn("private_names must list", str(caught.exception))
                self.assertEqual([], fake.posts)

    def test_declared_names_are_neither_posted_nor_saved(self):
        self.choose("auto")
        report = sample(private_names=["Bluefin Ledger", "agentic-backlog-kit"])
        result, fake = self.file(report)
        self.assertEqual("filed", result["result"])
        unreachable = mock.Mock(side_effect=report_bug.TransportError("no network"))
        with mock.patch.object(report_bug, "github", unreachable):
            draft = report_bug.file_report(
                {**report, "summary": "Another defect entirely"},
                self.project,
                confirmed=False,
                not_duplicate_of=set(),
            )
        self.assertEqual("draft", draft["result"])
        saved = [
            path.read_text(encoding="utf-8")
            for path in self.home.rglob("*")
            if path.is_file()
        ]
        self.assertEqual(2, len(saved))
        everything = json.dumps([result, draft, fake.posts, saved])
        self.assertNotIn("bluefin", everything.casefold())

    def test_ordinary_error_text_is_accepted(self):
        for text in (
            "ManifestError: item 'EPIC-1' is unknown (exit code 2)",
            "Unexpected token: } at line 3, and/or/not in src/app/main.py",
            "See https://github.com/aegolius-labs/agentic-backlog-kit/blob/main/README.md",
            "someone@example.com at 127.0.0.1",
            "Failed in src/agentic_backlog_kit/some/quite/long/module_name_here.py",
        ):
            with self.subTest(text=text):
                report_bug.validate(sample(actual=text), self.project)

    def test_repository_owner_and_person_names_are_refused(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.project), *args], check=True)

        git("init", "-q")
        git("config", "user.name", "Robin Quill")
        git("remote", "add", "origin", "git@github.com:quillworks/nutcracker.git")
        for text in ("quillworks", "Nutcracker", "robin quill"):
            with self.subTest(text=text), self.assertRaises(report_bug.ReportError):
                report_bug.validate(sample(actual=f"for {text} only"), self.project)

    def test_the_products_themselves_may_be_named(self):
        project = self.project.parent / "agentic-backlog-kit"
        project.mkdir()
        report_bug.validate(sample(actual="agentic-backlog-kit failed"), project)

    def test_text_cannot_notify_people_or_hide_content(self):
        report = report_bug.validate(
            sample(actual="ping @octocat <!-- hidden -->"), self.project
        )
        _, body = report_bug.render(report, "auto")
        self.assertNotIn("@octocat", body)
        self.assertEqual(1, body.count("<!--"))

    def test_a_vulnerability_is_never_posted(self):
        self.choose("auto")
        result, fake = self.file(sample(security=True, actual="secret detail"))
        self.assertEqual("security", result["result"])
        self.assertTrue(result["url"].endswith("/security/advisories/new"))
        self.assertEqual([], fake.posts)
        self.assertNotIn("secret detail", json.dumps(result))

    # Report shape

    def test_incomplete_reports_are_refused(self):
        for changes in (
            {"product": "their-app"},
            {"steps": []},
            {"steps": ["x"] * 11},
            {"summary": "x" * 101},
            {"summary": "two\nlines"},
            {"actual": " "},
            {"reproduced": "yes"},
            {"impact": "huge"},
            {"host": "emacs"},
            {"product_version": "the newest one, installed yesterday\n"},
            {"logs": "everything"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(report_bug.ReportError):
                    report_bug.validate(sample(**changes), self.project)

    # Duplicates and limits

    def test_the_same_report_is_not_filed_twice(self):
        self.choose("auto")
        _, fake = self.file()
        report_bug.settings_path().unlink()
        self.choose("auto")
        result, _ = self.file(sample(actual="Other words, same defect."), fake)
        self.assertEqual("duplicate", result["result"])
        self.assertEqual(1, len(fake.posts))

    def test_a_repeat_is_caught_while_github_still_omits_the_first(self):
        self.choose("auto")
        first, _ = self.file()
        result, fake = self.file(fake=FakeGitHub())
        self.assertEqual("duplicate", result["result"])
        self.assertEqual(first["issue"]["url"], result["issue"]["url"])
        self.assertEqual([], fake.posts)

    def test_lookalikes_must_be_read_first(self):
        self.choose("auto")
        fake = FakeGitHub(
            [
                existing(7, "sync-plan crashes when item has no parent set"),
                existing(8, "Gantt chart omits the last sprint"),
            ]
        )
        result, _ = self.file(fake=fake)
        self.assertEqual("possible_duplicates", result["result"])
        self.assertEqual([7], [issue["number"] for issue in result["issues"]])
        self.assertEqual([], fake.posts)
        result, _ = self.file(fake=fake, not_duplicate_of=[7])
        self.assertEqual("filed", result["result"])

    def test_a_closed_report_that_returns_is_filed_and_linked(self):
        self.choose("auto")
        fake = FakeGitHub(
            [existing(5, "old", report_bug.marker(sample()), state="closed")]
        )
        result, _ = self.file(fake=fake)
        self.assertEqual("filed", result["result"])
        self.assertIn("closed before as #5", fake.posts[0][1]["body"])

    def test_automatic_reports_stop_at_the_daily_limit(self):
        self.choose("auto")
        now = datetime.now(timezone.utc)

        def fill(age):
            settings = report_bug.load_settings()
            at = (now - age).strftime(report_bug.TIMESTAMP)
            settings["filed"] = [{"at": at, "url": "x"}] * report_bug.DAILY_LIMIT
            report_bug.save_settings(settings)

        fill(timedelta(hours=1))
        result, fake = self.file()
        self.assertEqual("draft", result["result"])
        self.assertEqual([], fake.posts)
        fill(timedelta(days=2))
        self.assertEqual("filed", self.file()[0]["result"])
        self.assertEqual(1, len(report_bug.load_settings()["filed"]))

    # Transport

    def test_an_unreachable_github_leaves_a_draft(self):
        self.choose("auto")
        with (
            mock.patch.object(report_bug.shutil, "which", return_value=None),
            mock.patch.dict(os.environ),
        ):
            os.environ.pop("GH_TOKEN", None)
            os.environ.pop("GITHUB_TOKEN", None)
            result = report_bug.file_report(
                sample(), self.project, confirmed=False, not_duplicate_of=set()
            )
        self.assertEqual("draft", result["result"])
        self.assertIn("KeyError", Path(result["draft"]).read_text(encoding="utf-8"))
        self.assertIn("/issues/new?title=", result["open_to_post"])

    def block_home(self):
        """Put the state folder under a regular file, where nothing can write."""

        blocker = self.home.parent / "blocker"
        blocker.write_text("", encoding="utf-8")
        os.environ[report_bug.HOME_VARIABLE] = str(blocker / "state")

    def test_a_draft_that_cannot_be_saved_is_returned_in_full(self):
        self.block_home()
        os.environ[report_bug.MODE_VARIABLE] = "auto"
        unreachable = mock.Mock(side_effect=report_bug.TransportError("no network"))
        output = io.StringIO()
        source = self.project.parent / "report.json"
        source.write_text(json.dumps(sample()), encoding="utf-8")
        with (
            mock.patch.object(report_bug, "github", unreachable),
            redirect_stdout(output),
        ):
            code = report_bug.main(
                ["file", str(source), "--project", str(self.project)]
            )
        result = json.loads(output.getvalue())
        self.assertEqual((0, "draft"), (code, result["result"]))
        self.assertIsNone(result["draft"])
        self.assertIn("sync-plan crashes", result["title"])
        self.assertIn("KeyError", result["body"])
        self.assertIn("no network", result["reason"])
        self.assertIn("not saved", result["reason"])
        self.assertIn("/issues/new?title=", result["open_to_post"])

    def test_nothing_is_posted_automatically_when_it_cannot_be_counted(self):
        self.block_home()
        os.environ[report_bug.MODE_VARIABLE] = "auto"
        result, fake = self.file()
        self.assertEqual("draft", result["result"])
        self.assertIn("daily limit", result["reason"])
        self.assertEqual([], fake.posts)

    def test_a_posted_report_is_never_called_refused(self):
        self.block_home()
        os.environ[report_bug.MODE_VARIABLE] = "ask"
        result, fake = self.file(confirmed=True)
        self.assertEqual("filed", result["result"])
        self.assertIn("Do not file it again", result["warning"])
        self.assertEqual(1, len(fake.posts))

    def test_a_lost_answer_does_not_hide_or_repeat_the_issue(self):
        self.choose("auto")
        result, fake = self.file(fake=FakeGitHub(post_error=True))
        self.assertEqual("filed", result["result"])
        self.assertEqual(1, len(fake.posts))
        result, fake = self.file(
            sample(summary="Another defect entirely"),
            fake=FakeGitHub(post_error=True, arrives=False),
        )
        self.assertEqual("draft", result["result"])

    # Version and skill text

    def test_the_installed_commit_is_used_only_for_its_own_product(self):
        root = self.project.parent / "0123456789abcdef"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(
            '{"name": "agentic-backlog-kit"}', encoding="utf-8"
        )
        script = root / "skills" / "report-aegolius-bug" / "scripts" / "report_bug.py"
        with mock.patch.object(report_bug, "__file__", str(script)):
            self.assertEqual(
                "commit 0123456789ab",
                report_bug.installed_version("agentic-backlog-kit"),
            )
            self.assertIsNone(report_bug.installed_version("agentic-qa-kit"))

    def test_a_plugin_of_several_products_names_each_release(self):
        root = self.project.parent / "0123456789abcdef"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(
            '{"name": "aio-agentic-sdlc"}', encoding="utf-8"
        )
        listed = root / "components.json"
        listed.write_text(
            '{"components": [{"name": "aio-agentic-sdlc", "tag": "v1.2.3"},'
            ' {"name": "agentic-backlog-kit", "tag": "v0.4.0"}]}',
            encoding="utf-8",
        )
        script = root / "skills" / "report-aegolius-bug" / "scripts" / "report_bug.py"
        with mock.patch.object(report_bug, "__file__", str(script)):
            version = report_bug.installed_version
            self.assertEqual("v1.2.3", version("aio-agentic-sdlc"))
            self.assertEqual("v0.4.0", version("agentic-backlog-kit"))
            self.assertIsNone(version("agentic-qa-kit"))
            listed.write_text("[]", encoding="utf-8")
            self.assertEqual("commit 0123456789ab", version("aio-agentic-sdlc"))

    def install(self, folder, product, declared=None):
        root = self.project.parent / folder
        for name, manifest in (
            (".claude-plugin", {"name": product}),
            (".codex-plugin", {"name": product, "version": declared}),
        ):
            (root / name).mkdir(parents=True)
            (root / name / "plugin.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
        script = root / "skills" / "report-aegolius-bug" / "scripts" / "report_bug.py"
        patcher = mock.patch.object(report_bug, "__file__", str(script))
        patcher.start()
        self.addCleanup(patcher.stop)
        return root

    def version_of(self, product):
        report = sample(product=product)
        del report["product_version"]
        return report_bug.validate(report, self.project)["product_version"]

    def tagged_repository(self, folder):
        for args in (
            ["init", "-q"],
            ["config", "user.name", "x"],
            ["config", "user.email", "x@example.com"],
            ["commit", "-q", "--allow-empty", "-m", "x"],
            ["tag", "v9.9.9"],
        ):
            subprocess.run(["git", "-C", str(folder), *args], check=True)

    def test_a_release_archive_reports_its_declared_version(self):
        self.install("archive", "agentic-product-playbook", "0.3.1+build.5")
        self.assertEqual(
            "0.3.1 (plugin manifest)", self.version_of("agentic-product-playbook")
        )

    def test_the_install_folder_is_not_the_persons_project(self):
        root = self.install("archive", "agentic-product-playbook", "0.3.1")
        inside = root / "skills"
        inside.mkdir()
        for project in (root, inside, root / "missing"):
            with (
                self.subTest(project=project.name),
                self.assertRaisesRegex(report_bug.ReportError, "--project must be"),
            ):
                report_bug.validate(sample(), project)
        # A repository that holds a copy of the plugin is still the project.
        report_bug.validate(sample(), root.parent)
        # So is the product's own checkout, for the people who maintain it.
        (root / ".claude-plugin" / "marketplace.json").write_text(
            '{"plugins": [{"name": "agentic-product-playbook"}]}', encoding="utf-8"
        )
        self.tagged_repository(root)
        report_bug.validate(sample(), root)

    def test_an_unknown_version_does_not_stop_a_report(self):
        self.choose("auto")
        self.install("archive", "agentic-backlog-kit", "0.2.0")
        for product in report_bug.PRODUCTS:
            with self.subTest(product=product):
                self.assertEqual("unknown", self.version_of(product))
        report = sample()
        del report["product_version"]
        result, fake = self.file(report)
        self.assertEqual("filed", result["result"])
        self.assertIn("**Version:** unknown", fake.posts[0][1]["body"])

    def test_the_version_a_repository_declares_between_releases_is_not_used(self):
        for product, declared in (
            ("agentic-backlog-kit", "0.2.0"),
            ("agentic-product-playbook", "0.1.0"),
            ("agentic-qa-kit", "0.1.0+codex.20260902182712"),
        ):
            with self.subTest(product=product):
                self.install(f"copy-of-{product}", product, declared)
                self.assertEqual("unknown", self.version_of(product))

    def test_the_users_own_tags_are_never_the_version(self):
        root = self.install("archive", "agentic-product-playbook", "0.3.1")
        self.tagged_repository(self.project.parent)
        self.assertEqual(
            "0.3.1 (plugin manifest)", self.version_of("agentic-product-playbook")
        )
        (root / ".claude-plugin" / "marketplace.json").write_text(
            '{"plugins": [{"name": "agentic-product-playbook"}]}', encoding="utf-8"
        )
        self.tagged_repository(root)
        self.assertEqual("v9.9.9", self.version_of("agentic-product-playbook"))

    def test_the_example_in_the_skill_is_a_valid_report(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        example = json.loads(text.split("```json\n")[1].split("```")[0])
        example["product_version"] = "v1.0.0"
        report_bug.validate(example, self.project)

    def test_the_skill_names_no_agent_host(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8").lower()
        for host in ("claude", "codex", "antigravity"):
            self.assertNotIn(host, text)

    def test_the_skill_fits_the_line_limit_of_the_repositories_that_copy_it(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        body = text.split("---", 2)[2]  # aio-agentic-sdlc lints prose at 400
        self.assertLessEqual(max(map(len, body.splitlines())), 400)

    def test_a_piped_report_is_read_as_utf8_whatever_the_locale(self):
        text = json.dumps(sample(did="Planned a caf\u00e9 sync."), ensure_ascii=False)
        for prefix in (b"", b"\xef\xbb\xbf"):
            with self.subTest(prefix=prefix):
                result = subprocess.run(
                    [
                        *(sys.executable, "-B", str(SCRIPT), "check", "-"),
                        *("--project", str(self.project)),
                    ],
                    input=prefix + text.encode("utf-8") + b"\r\n",
                    env={**os.environ, "PYTHONIOENCODING": "cp1252"},
                    capture_output=True,
                )
                output = json.loads(result.stdout)
                self.assertEqual("valid", output["result"])
                self.assertIn("caf\u00e9", output["body"])

    def test_every_result_is_explained_in_the_skill(self):
        source = SCRIPT.read_text(encoding="utf-8")
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        results = set(report_bug.re.findall(r'"result": "(\w+)"', source)) - {"valid"}
        for result in results:
            self.assertIn(f"`{result}`", text)


if __name__ == "__main__":
    unittest.main()
