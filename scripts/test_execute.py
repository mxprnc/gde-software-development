import io
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch

import execute as gde


def response(status="completed", value="done"):
    return dict(status=status, summary=value if status == "completed" else None,
                error_message=value if status == "error" else None,
                blocked_reason=value if status == "blocked" else None,
                ac_passed=status == "completed")


class TestInvokeCodex(unittest.TestCase):
    def test_result(self):
        for bad in (None, {}, [], response(value=" "), response() | {"ac_passed": 1},
                    response() | {"extra": 1}, response("blocked", None), response("error", "")):
            with self.assertRaises((ValueError, TypeError, KeyError)):
                gde.parse_result(bad)

    def test_adjust_is_review_only(self):
        self.assertEqual(gde.parse_review({"status": "adjust", "recap": "fix"}), ("adjust", "fix"))
        for bad in ({"status": "adjust", "recap": " "}, response(), {"status": "unknown", "recap": "x"}):
            with self.assertRaises(ValueError):
                gde.parse_review(bad)
        with self.assertRaises(ValueError):
            gde.parse_result(response("adjust"))

    def test_stdin_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp)
            cli = log / "codex"
            cli.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
assert sys.argv[1:5] == ['exec','--sandbox','workspace-write','--json']
assert sys.argv[-1] == '-' and sys.stdin.read() == 'hello'
assert '--output-schema' in sys.argv
print('{{}}')
print('diagnostic', file=sys.stderr)
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({json.dumps(response())!r})
""")
            cli.chmod(0o755)
            with patch.dict(os.environ, PATH=tmp):
                self.assertEqual(gde._invoke_codex("hello", log), ("completed", "done"))
            self.assertEqual((log / "events.jsonl").read_text().strip(), "{}")
            self.assertIn("diagnostic", (log / "stderr").read_text())

    def test_invalid_output(self):
        for code, body in [(1, json.dumps(response())), (0, None), (0, "{")]:
            with tempfile.TemporaryDirectory() as tmp, patch.object(sp, "run") as proc:
                if body:
                    Path(tmp, "result.json").write_text(body)
                proc.return_value.returncode = code
                self.assertEqual(gde._invoke_codex("", Path(tmp))[0], "error")


class TestLocation(unittest.TestCase):
    def test_policy(self):
        home = Path.home()
        for root in (home/"Downloads", home/"Trash", home/".Trash", Path("/tmp"),
                     Path("/var/tmp"), Path(tempfile.gettempdir())):
            with self.subTest(root=root):
                self.assertTrue(gde.location_blocked(root))
                self.assertTrue(gde.location_blocked(root/"testbed"/"demo"))
        with patch.object(gde, "blocked_roots", return_value=(home/"Downloads",)):
            self.assertFalse(gde.location_blocked(home/"Downloads-old"))
            self.assertFalse(gde.location_blocked(home/"workspace"/"demo"))

    def test_symlink_and_testbed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gde-template-software-development").mkdir()
            target = root / "testbed" / "demo"
            target.mkdir(parents=True)
            link = root/"alias"
            link.symlink_to(target)
            with patch.object(gde, "blocked_roots", return_value=(root,)), patch.object(sys, "stderr") as err:
                self.assertTrue(gde.location_blocked(link, announce=True))
                self.assertNotIn("Git", str(err.write.call_args_list))
            with patch.object(gde, "blocked_roots", return_value=()), patch.object(sys, "stderr") as err:
                self.assertFalse(gde.location_blocked(link, announce=True))
                self.assertIn("testbed", str(err.write.call_args_list))


class TestPhase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(gde.__file__).resolve().parents[1]
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        # 임시 저장소에 실제 OS 임시 경로 정책이 적용되지 않도록 테스트에서만 대체한다.
        roots = patch.object(gde, "blocked_roots", return_value=())
        self.roots = roots.start()
        self.addCleanup(roots.stop)
        shutil.copy(root / ".gitignore", ".gitignore")
        gde.PROMPT.parent.mkdir(parents=True)
        for path in (gde.PROMPT, gde.REUSABILITY, gde.REVIEW):
            shutil.copy(root / path, path)
        Path("docs").mkdir()
        for name in ("ADR", "ARCHITECTURE", "PRD", "UI_GUIDE"):
            Path(f"docs/{name}.md").write_text("body-" + name)
        Path("AGENTS.md").write_text("unique-L1")
        self.index = Path("phases/demo/index.json")
        self.index.parent.mkdir(parents=True)
        gde.save(gde.TOP, {"phases": [{"dir": "demo", "status": "pending"}]})
        self.check = [[sys.executable, "-c", "pass"]]
        gde.save(Path("gde.json"), {"checks": self.check})
        steps = []
        for n in range(2):
            self.index.with_name(f"step{n}.md").write_text(f"AC-{n}")
            steps.append(dict(step=n, name=f"s{n}", status="pending", checks=self.check,
                              paths=["src", "docs/ADR.md"]))
        gde.save(self.index, dict(phase="demo", steps=steps))
        gde.git("init", "-q")
        gde.git("config", "user.email", "test@example.org")
        gde.git("config", "user.name", "Test")
        gde.git("config", "commit.gpgsign", "false")
        gde.git("add", ".")
        gde.git("commit", "-qm", "init")
        mock = patch.object(gde, "_invoke_codex", return_value=("completed", "built"))
        self.invoke = mock.start()
        self.addCleanup(mock.stop)
        review = patch.object(gde, "_run_codex", return_value=("completed", "verified"))
        self.review = review.start()
        self.addCleanup(review.stop)

    def state(self):
        return json.loads(self.index.read_text())

    def update(self, path, data):
        gde.save(path, data)
        gde.commit({str(path)}, "fixture")

    def test_location_blocks_before_git_changes(self):
        self.roots.return_value = (Path.cwd(),)
        branch = gde.git("branch", "--show-current")
        with patch.object(sys, "stderr") as err:
            self.assertEqual(gde.run("demo", push=True), 2)
        self.assertIn(str(Path.cwd()), str(err.write.call_args_list))
        self.assertEqual(branch, gde.git("branch", "--show-current"))
        self.assertFalse(gde.changes())
        self.assertFalse(Path(".gde").exists())
        self.invoke.assert_not_called()

    def test_recheck_before_next_step(self):
        self.roots.side_effect = [(), (), (Path.cwd(),)]
        self.assertEqual(gde.run("demo"), 2)
        first, second = self.state()["steps"]
        self.assertEqual(first["status"], "completed")
        self.assertNotIn("attempts", second)
        self.assertFalse(gde.changes())
        self.roots.side_effect = None
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 2)

    def test_retry_context_and_commits(self):
        def invoke(prompt, log):
            if self.invoke.call_count == 1:
                return "error", "failure-0"
            Path("docs/ADR.md").write_text("changed-ADR")
            return "completed", "artifact"
        self.invoke.side_effect = invoke
        self.assertEqual(gde.run("demo"), 0)
        first, retry, last = [call.args[0] for call in self.invoke.call_args_list]
        for name in ("ADR", "ARCHITECTURE", "PRD", "UI_GUIDE"):
            self.assertEqual(first.count("body-" + name), 1)
        self.assertNotIn("unique-L1", first)
        for prompt in (first, retry, last):
            self.assertEqual(prompt.count(gde.read(gde.PROMPT)), 1)
        self.assertIn("### 현재 Step의 직전 실패\n\n없음", first)
        self.assertIn("failure-0", retry)
        self.assertNotIn("failure-0", last)
        self.assertIn("artifact", last)
        self.assertIn("changed-ADR", last)
        self.assertEqual(len(set(c.args[1] for c in self.invoke.call_args_list)), 3)
        self.assertEqual(gde.git("log", "-3", "--skip=1", "--format=%s").splitlines(),
                         ["chore(demo): step 1 completed", "chore(demo): step 0 completed", "feat(demo): s0"])
        self.assertEqual(gde.git("show", "--name-only", "--format=", "HEAD~3").strip(), "docs/ADR.md")
        self.assertEqual(json.loads(gde.TOP.read_text())["phases"][0]["status"], "completed")
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 3)

    def test_reusability_reference(self):
        prompt = gde._build_preamble([], None)
        self.assertIn(gde.REUSABILITY.as_posix(), prompt)
        self.assertNotIn(gde.read(gde.REUSABILITY), prompt)

    def test_protect_reusability_guide(self):
        state = self.state()
        state["steps"][0]["paths"].append("scripts")
        self.update(self.index, state)

        def invoke(prompt, log):
            gde.REUSABILITY.write_text("changed")
            return "completed", "built"

        self.invoke.side_effect = invoke
        self.assertEqual(gde.run("demo"), 2)
        self.assertIn(str(gde.REUSABILITY), self.state()["steps"][0]["blocked_reason"])

    def test_checkpoint_reasons(self):
        for size, expected in [(1, []), (2, []), (3, []), (4, [2]), (5, [3]), (6, [3])]:
            steps = [{} for _ in range(size)]
            self.assertEqual([n for n in range(size + 1) if gde.checkpoint_reasons(steps, n)], expected)
        steps = [dict(attempts=2), dict(attempts=3, review_after=True), {}, {}]
        self.assertEqual(gde.checkpoint_reasons(steps, 2),
                         ["midpoint", "planned", "repeated_failures", "consecutive_retries"])
        self.assertEqual(gde.checkpoint_reasons([{}, dict(attempts=3, review_after=True)], 2), [])

    def test_midpoint_block_resume(self):
        state = self.state()
        for n in (2, 3):
            path = self.index.with_name(f"step{n}.md")
            path.write_text(f"AC-{n}")
            state["steps"].append(dict(state["steps"][0], step=n, name=f"s{n}"))
        gde.commit(gde.changes(), "extra AC")
        state["steps"][1]["review_after"] = True
        self.update(self.index, state)
        self.review.side_effect = [("blocked", "gap"), ("completed", "check integration"),
                                   ("completed", "done")]
        self.assertEqual(gde.run("demo", push=True), 2)
        self.assertEqual(self.invoke.call_count, 2)
        self.assertEqual(self.state()["status"], "blocked")
        prompt = self.review.call_args.args[0]
        self.assertIn("Step 2: 예정", prompt)
        self.assertIn("AC-3", prompt)
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 4)
        self.assertIn("check integration", self.invoke.call_args_list[2].args[0])
        reviews = self.state()["reviews"]
        self.assertEqual([r["kind"] for r in reviews], ["interim", "interim", "final"])
        self.assertEqual(reviews[0]["reasons"], ["midpoint", "planned"])

    def test_retry_checkpoint_survives_interruption(self):
        self.invoke.side_effect = [("error", "one"), ("error", "two"), ("completed", "ok")]
        self.roots.side_effect = [()] * 5 + [(Path.cwd(),)]
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(self.state()["status"], "pending")
        self.assertEqual(self.state()["reviews"][0]["reasons"], ["repeated_failures"])
        self.roots.side_effect = None
        self.invoke.side_effect = None
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.invoke.call_count, 4)

    def request_adjustment(self, target="src/fix", verdict="completed"):
        self.review.side_effect = [("adjust", "missing edge case"), (verdict, "second verdict")]

        def implement(prompt, log):
            if "구현 조정" in prompt:
                self.assertIn("missing edge case", prompt)
                path = Path(target)
                path.parent.mkdir(exist_ok=True)
                path.write_text("fixed")
                return "completed", "edge covered"
            return "completed", "built"
        self.invoke.side_effect = implement

    def test_adjust_and_recheck_all(self):
        self.request_adjustment()
        with patch.object(gde, "attempt", wraps=gde.attempt) as attempts:
            self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(attempts.call_args.args[1], self.check * 3)
        state = self.state()
        self.assertEqual(state["reviews"][0]["adjustment"]["status"], "completed")
        self.assertIn("edge covered", self.review.call_args.args[0])
        self.assertEqual(gde.git("show", "HEAD:src/fix"), "fixed")
        self.assertEqual(gde.git("show", "--name-only", "--format=", "HEAD~2").strip(), "src/fix")

    def test_interim_adjust(self):
        state = self.state()
        state["steps"][0]["review_after"] = True
        self.update(self.index, state)
        self.request_adjustment()
        self.review.side_effect = [("adjust", "missing edge case"), ("completed", "ok"), ("completed", "ok")]
        self.assertEqual(gde.run("demo"), 0)
        self.assertIn("edge covered", self.invoke.call_args.args[0])
        self.assertEqual([r["kind"] for r in self.state()["reviews"]], ["interim", "interim", "final"])

    def test_adjust_limit_persists(self):
        self.request_adjustment(verdict="adjust")
        self.assertEqual(gde.run("demo", push=True), 2)
        self.review.side_effect = [("adjust", "again")]
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(self.invoke.call_count, 3)
        self.assertEqual(self.state()["status"], "blocked")

    def test_adjust_protects_design(self):
        self.request_adjustment(target="docs/ADR.md")
        self.assertEqual(gde.run("demo", push=True), 2)
        self.assertEqual(gde.changes(), {"docs/ADR.md"})
        self.assertEqual(self.review.call_count, 1)
        self.assertIn("범위 밖", self.state()["reviews"][0]["adjustment"]["detail"])

    def test_adjust_regression(self):
        state = self.state()
        state["steps"][0]["checks"] = [[sys.executable, "-c",
            "from pathlib import Path; assert not Path('src/fix').exists()"]]
        self.update(self.index, state)
        self.request_adjustment()
        self.assertEqual(gde.run("demo", push=True), 1)
        self.assertEqual(self.state()["reviews"][0]["adjustment"]["attempts"], 3)
        self.assertEqual(gde.changes(), {"src/fix"})
        Path("src/fix").unlink()
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(self.review.call_count, 1)

    def propose(self, interim=False):
        if interim:
            state = self.state()
            state["steps"][0]["review_after"] = True
            self.update(self.index, state)
        self.review.return_value = ("replan", "split integration")
        self.assertEqual(gde.run("demo", push=True), 2)
        self.assertEqual(self.state()["status"], "blocked")
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(self.review.call_count, 1)
        self.review.return_value = ("completed", "approved scope verified")
        return Path(".gde/runs/demo", f"plan-{self.state()['reviews'][-1]['head']}.json")

    def preview_token(self):
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(gde.run("demo", plan_action="preview"), 0)
        return out.getvalue().split("--approve-plan ")[1].split()[0]

    def test_replan_after_final(self):
        draft = self.propose()
        completed = self.state()["steps"]
        item = dict(name="integration", paths=["src"], checks=self.check, body="AC-new")
        gde.save(draft, [item])
        token = self.preview_token()
        gde.save(draft, [dict(item, body="changed")])
        with self.assertRaisesRegex(ValueError, "다시 미리보기"):
            gde.run("demo", plan_action="approve", token=token)
        self.assertFalse(gde.changes())
        token = self.preview_token()
        self.assertEqual(gde.run("demo", plan_action="approve", token=token), 0)
        self.assertEqual(self.state()["steps"][:2], completed)
        self.assertEqual(self.state()["steps"][2]["status"], "pending")
        self.assertEqual(self.invoke.call_count, 2)
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 3)
        self.assertIn("changed", self.invoke.call_args.args[0])
        self.assertEqual(self.review.call_count, 3)

    def test_replan_keep(self):
        self.propose(interim=True)
        head = gde.git("rev-parse", "HEAD").strip()
        self.assertEqual(gde.run("demo", plan_action="keep", token=head), 0)
        self.assertEqual(self.invoke.call_count, 1)
        self.assertEqual(self.state()["reviews"][-1]["decision"]["action"], "keep")
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 2)

    def test_replan_delete_pending(self):
        draft = self.propose(interim=True)
        gde.save(draft, [])
        token = self.preview_token()
        self.assertEqual(gde.run("demo", plan_action="approve", token=token), 0)
        self.assertFalse(self.index.with_name("step1.md").exists())
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 1)
        self.assertEqual(self.state()["reviews"][-1]["kind"], "final")

    def test_replan_reorder_and_stale_head(self):
        draft = self.propose(interim=True)
        items = [dict(name=name, body=name, paths=["src"], checks=self.check) for name in ("new", "s1")]
        gde.save(draft, items)
        token = self.preview_token()
        gde.git("commit", "--allow-empty", "-qm", "changed HEAD")
        with self.assertRaisesRegex(ValueError, "다시 미리보기"):
            gde.run("demo", plan_action="approve", token=token)
        self.assertEqual(gde.run("demo", plan_action="approve", token=self.preview_token()), 0)
        self.assertEqual([s["name"] for s in self.state()["steps"]], ["s0", "new", "s1"])
        self.assertEqual(gde.read(self.index.with_name("step2.md")), "s1")
        self.assertFalse(gde.changes())

    def test_replan_invalid(self):
        draft = self.propose(interim=True)
        item = dict(name="extra", paths=["src"], checks=self.check, body="AC-new")
        for data in [[dict(item, status="completed")], [dict(item, paths=["../other"])],
                     [dict(item, checks=[])], [item, item]]:
            gde.save(draft, data)
            with self.assertRaises(ValueError):
                gde.run("demo", plan_action="preview")
        self.assertFalse(gde.changes())
        self.assertEqual(self.state()["status"], "blocked")

    def test_review_block_and_resume(self):
        base = gde.git("rev-parse", "HEAD").strip()
        self.review.return_value = ("blocked", "missing integration")
        self.assertEqual(gde.run("demo", push=True), 2)
        prompt, log, sandbox = self.review.call_args.args
        self.assertEqual(sandbox, "read-only")
        for evidence in ("AC-0", "AC-1", "body-PRD", "built", "git diff " + base):
            self.assertIn(evidence, prompt)
        self.assertEqual(self.state()["status"], "blocked")
        self.assertEqual(json.loads(gde.TOP.read_text())["phases"][0]["status"], "blocked")
        self.assertEqual(json.loads(gde.git("show", "HEAD~1:" + str(self.index)))["status"], "pending")
        self.review.return_value = ("completed", "fixed")
        self.assertEqual(gde.run("demo"), 0)
        self.assertIn("missing integration", self.review.call_args.args[0])
        self.assertEqual([r["recap"] for r in self.state()["reviews"]], ["missing integration", "fixed"])
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.invoke.call_count, 2)

    def test_legacy_review_without_base(self):
        state = self.state()
        state["goal"] = "integration goal"
        for step in state["steps"]:
            step.update(status="completed", summary="previous work")
        self.update(self.index, state)
        self.assertEqual(gde.run("demo"), 0)
        self.invoke.assert_not_called()
        prompt = self.review.call_args.args[0]
        self.assertIn("기준 커밋 없음", prompt)
        self.assertIn("integration goal", prompt)

    def test_review_commit_failure(self):
        commit = gde.commit

        def fail_review(paths, message):
            if message.endswith("review completed"):
                raise sp.CalledProcessError(1, "review commit")
            commit(paths, message)

        with patch.object(gde, "commit", side_effect=fail_review):
            with self.assertRaises(sp.CalledProcessError) as failure:
                gde.run("demo", push=True)
        self.assertEqual(failure.exception.cmd, "review commit")
        self.assertEqual(json.loads(gde.git("show", "HEAD:" + str(self.index)))["status"], "pending")

    def test_review_retry_limit(self):
        self.review.side_effect = sp.TimeoutExpired(["codex"], 1)
        self.assertEqual(gde.run("demo", push=True), 1)
        self.assertEqual(self.review.call_count, 3)
        self.assertEqual(self.state()["status"], "error")
        self.assertFalse(gde.changes())

    def test_review_mutation(self):
        def mutate(*args):
            Path("unexpected").touch()
            return "completed", "ok"
        self.review.side_effect = mutate
        with self.assertRaisesRegex(ValueError, "Git 상태"):
            gde.run("demo")
        self.assertEqual(self.state()["status"], "pending")

    def test_block_and_resume(self):
        self.invoke.side_effect = [("completed", "first"), ("blocked", "ADR conflicts with AC")]
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(gde.run("demo"), 2)
        state = self.state()
        state["steps"][1]["status"] = "pending"
        self.update(self.index, state)
        self.invoke.side_effect = None
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 3)
        self.assertIn("AC-1", self.invoke.call_args.args[0])

    def test_timeout(self):
        self.invoke.side_effect = sp.TimeoutExpired(["codex"], 1)
        self.assertEqual(gde.run("demo"), 1)
        self.assertEqual(self.invoke.call_count, 3)
        self.assertEqual(self.state()["steps"][0]["status"], "error")

    def test_verification(self):
        self.update(Path("gde.json"), {"checks": [[sys.executable, "-c", "exit(1)"]]})
        self.assertEqual(gde.run("demo"), 1)
        self.assertEqual(self.invoke.call_count, 3)
        self.assertIn("검증 실패", self.state()["steps"][0]["error_message"])

    def test_missing_summary(self):
        state = self.state()
        state["steps"][0]["status"] = "completed"
        self.update(self.index, state)
        with self.assertRaises(ValueError):
            gde.run("demo")
        self.invoke.assert_not_called()

    def test_required_docs(self):
        path = Path("docs/ADR.md")
        for body in (" ", None):
            if body:
                path.write_text(body)
            else:
                path.unlink()
            gde.commit({str(path)}, "fixture")
            with self.assertRaises((ValueError, FileNotFoundError)):
                gde.run("demo")
        self.invoke.assert_not_called()

    def test_dirty(self):
        Path("user").write_text("mine")
        with self.assertRaises(ValueError):
            gde.run("demo")
        self.assertEqual(Path("user").read_text(), "mine")
        self.invoke.assert_not_called()

    def test_unrelated(self):
        def invoke(*args):
            Path("user").write_text("mine")
            return "completed", "done"
        self.invoke.side_effect = invoke
        self.assertEqual(gde.run("demo"), 2)
        self.assertEqual(gde.changes(), {"user"})

    def test_resume_after_state_commit_failure(self):
        def invoke(*args):
            Path("src").mkdir(exist_ok=True)
            Path("src/a").write_text("verified")
            return "completed", "first"

        commit = gde.commit

        def fail_state(paths, message):
            if message.startswith("chore"):
                raise sp.CalledProcessError(1, "git")
            commit(paths, message)

        self.invoke.side_effect = invoke
        with patch.object(gde, "commit", side_effect=fail_state):
            with self.assertRaises(sp.CalledProcessError):
                gde.run("demo")
        self.assertEqual(gde.git("show", "HEAD:src/a"), "verified")
        self.assertEqual(gde.changes(), {str(self.index)})
        commit(gde.changes(), "recover state")
        self.invoke.side_effect = None
        self.assertEqual(gde.run("demo"), 0)
        self.assertEqual(self.invoke.call_count, 2)
        self.assertIn("AC-1", self.invoke.call_args.args[0])

    def test_commit_failure(self):
        with patch.object(gde, "git", wraps=gde.git) as git:
            with patch.object(gde, "commit", side_effect=sp.CalledProcessError(1, "git")):
                with self.assertRaises(sp.CalledProcessError):
                    gde.run("demo", True)
            self.assertFalse(any(c.args[0] == "push" for c in git.call_args_list))
        self.assertEqual(self.invoke.call_count, 1)


if __name__ == "__main__":
    unittest.main()
