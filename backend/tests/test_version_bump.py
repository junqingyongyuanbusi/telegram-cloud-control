"""版本号递增脚本（scripts/bump_version.py）与 Git hooks 回归测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import bump_version  # noqa: E402


class TestVersionMath(unittest.TestCase):
    def test_next_version_sequence(self) -> None:
        self.assertEqual(bump_version.next_version("0.7.0"), "0.7.01")
        self.assertEqual(bump_version.next_version("0.7.01"), "0.7.02")
        self.assertEqual(bump_version.next_version("0.7.09"), "0.7.10")
        self.assertEqual(bump_version.next_version("0.7.10"), "0.7.11")
        self.assertEqual(bump_version.next_version("0.7.98"), "0.7.99")
        self.assertEqual(bump_version.next_version("0.7.99"), "0.8.0")
        self.assertEqual(bump_version.next_version("0.8.0"), "0.8.01")
        self.assertEqual(bump_version.next_version("0.9.99"), "0.10.0")
        self.assertEqual(bump_version.next_version("1.0.0"), "1.0.01")

    def test_accepts_v_prefix_and_unpadded_patch(self) -> None:
        self.assertEqual(bump_version.next_version("v0.6.1"), "0.6.02")
        self.assertTrue(bump_version.is_milestone("0.7.0"))
        self.assertFalse(bump_version.is_milestone("0.7.01"))
        self.assertEqual(bump_version.semver_version("0.7.01"), "0.7.1")

    def test_invalid_version_raises(self) -> None:
        with self.assertRaises(ValueError):
            bump_version.next_version("0.7")
        with self.assertRaises(ValueError):
            bump_version.next_version("abc")

    def test_apply_version_syncs_frontend_only_on_milestone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "VERSION").write_text("0.7.0\n", encoding="utf-8")
            fe = root / "frontend"
            fe.mkdir()
            (fe / "package.json").write_text(
                '{\n  "name": "tgcc-frontend",\n  "version": "0.7.0"\n}\n',
                encoding="utf-8",
            )
            (fe / "package-lock.json").write_text(
                '{\n  "name": "tgcc-frontend",\n  "version": "0.7.0",\n  "packages": {\n    "": {\n      "name": "tgcc-frontend",\n      "version": "0.7.0"\n    }\n  }\n}\n',
                encoding="utf-8",
            )

            # 0.7.0 -> 0.7.01: 只写 VERSION，不动 package*.json
            touched = bump_version.apply_version("0.7.01", root=root)
            self.assertEqual([p.relative_to(root).as_posix() for p in touched], ["VERSION"])
            self.assertEqual((root / "VERSION").read_text(encoding="utf-8").strip(), "0.7.01")
            self.assertEqual(json.loads((fe / "package.json").read_text(encoding="utf-8"))["version"], "0.7.0")

            # 0.7.99 -> 0.8.0: 里程碑进位，同步前端 package.json 与 package-lock.json
            touched = bump_version.apply_version("0.8.0", root=root)
            self.assertEqual(
                [p.relative_to(root).as_posix() for p in touched],
                ["VERSION", "frontend/package.json", "frontend/package-lock.json"],
            )
            self.assertEqual(json.loads((fe / "package.json").read_text(encoding="utf-8"))["version"], "0.8.0")
            lock = json.loads((fe / "package-lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock["version"], "0.8.0")
            self.assertEqual(lock["packages"][""]["version"], "0.8.0")


class TestGitHooksIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="tgcc-hook-test-"))
        self._git("init", "-q")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")

        (self.tmp / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts" / "bump_version.py", self.tmp / "scripts" / "bump_version.py")
        (self.tmp / ".githooks").mkdir()
        for name in ("pre-commit", "commit-msg", "post-commit"):
            dst = self.tmp / ".githooks" / name
            shutil.copy2(ROOT / ".githooks" / name, dst)
            dst.chmod(0o755)

        (self.tmp / "frontend").mkdir()
        (self.tmp / "frontend" / "package.json").write_text(
            '{\n  "name": "tgcc-frontend",\n  "version": "0.7.0"\n}\n',
            encoding="utf-8",
        )
        (self.tmp / "frontend" / "package-lock.json").write_text(
            '{\n  "name": "tgcc-frontend",\n  "version": "0.7.0",\n  "packages": {\n    "": {\n      "name": "tgcc-frontend",\n      "version": "0.7.0"\n    }\n  }\n}\n',
            encoding="utf-8",
        )
        (self.tmp / "VERSION").write_text("0.7.0\n", encoding="utf-8")
        (self.tmp / "a.txt").write_text("a0\n", encoding="utf-8")
        (self.tmp / "b.txt").write_text("b0\n", encoding="utf-8")

        self._git("add", ".")
        self._git("commit", "-q", "-m", "chore: init 0.7.0")
        self._git("config", "--local", "core.hooksPath", ".githooks")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        merged = os.environ.copy()
        if env:
            merged.update(env)
        return subprocess.run(
            ["git", *args],
            cwd=self.tmp,
            env=merged,
            text=True,
            capture_output=True,
            check=True,
        )

    def test_normal_commit_bumps_0_7_0_to_0_7_01(self) -> None:
        (self.tmp / "a.txt").write_text("a1\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "登录页赞助区改横排", "-m", "实测：构建通过")

        self.assertEqual((self.tmp / "VERSION").read_text(encoding="utf-8").strip(), "0.7.01")
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：登录页赞助区改横排",
        )
        self.assertIn("实测：构建通过", self._git("log", "-1", "--pretty=format:%b").stdout)
        self.assertEqual(self._git("status", "--short").stdout.strip(), "")

    def test_pathspec_commit_leaves_other_files_untouched_and_index_clean(self) -> None:
        (self.tmp / "a.txt").write_text("a1\n", encoding="utf-8")
        (self.tmp / "b.txt").write_text("b1\n", encoding="utf-8")
        self._git("commit", "-q", "-m", "只改 a 文件", "--", "a.txt")

        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：只改 a 文件",
        )
        files_in_commit = set(self._git("show", "--pretty=format:", "--name-only", "HEAD").stdout.split())
        self.assertEqual(files_in_commit, {"VERSION", "a.txt"})
        # 只有 b.txt 保持未暂存修改，绝不能残留 MM VERSION
        self.assertEqual(self._git("status", "--short").stdout.strip(), "M b.txt")

    def test_commit_msg_avoids_double_prefix_and_normalizes_colon(self) -> None:
        # 已手写全角前缀不重复添加
        (self.tmp / "a.txt").write_text("a1\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "v0.7.01：已带标准前缀")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：已带标准前缀",
        )

        # 半角冒号自动规整为全角冒号
        (self.tmp / "a.txt").write_text("a2\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "v0.7.02: 半角冒号规整")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.02：半角冒号规整",
        )

    def test_commit_message_containing_amend_text_still_bumps_and_prefixes(self) -> None:
        (self.tmp / "a.txt").write_text("a1\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "说明 --amend 场景", "-m", "正文提到 --amend 不应误跳过钩子")

        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：说明 --amend 场景",
        )

    def test_amend_and_skip_env_and_manual_version(self) -> None:
        (self.tmp / "a.txt").write_text("a1\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "首次改动")
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：首次改动",
        )

        # --amend 不重复递增，也不重复加前缀
        self._git("commit", "--amend", "-q", "-m", "v0.7.01：首次改动（修正说明）")
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.01：首次改动（修正说明）",
        )

        # SKIP_VERSION_BUMP=1 跳过递增与前缀
        (self.tmp / "a.txt").write_text("a2\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "纯文档调整", env={"SKIP_VERSION_BUMP": "1"})
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.01")
        self.assertEqual(self._git("log", "-1", "--pretty=format:%s").stdout.strip(), "纯文档调整")

        # 手动修改并暂存 VERSION 时尊重手改值（且标题按手改版本号补齐前缀）
        (self.tmp / "VERSION").write_text("0.7.99\n", encoding="utf-8")
        self._git("add", "VERSION")
        self._git("commit", "-q", "-m", "准备进位测试")
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.7.99")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.7.99：准备进位测试",
        )

        # 下一次普通提交从 0.7.99 自动进位到 0.8.0 并同步 package*.json，标题自动为 v0.8.0：...
        (self.tmp / "a.txt").write_text("a3\n", encoding="utf-8")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "自动进位里程碑")
        self.assertEqual(self._git("show", "HEAD:VERSION").stdout.strip(), "0.8.0")
        self.assertEqual(
            self._git("log", "-1", "--pretty=format:%s").stdout.strip(),
            "v0.8.0：自动进位里程碑",
        )
        self.assertEqual(
            json.loads((self.tmp / "frontend" / "package.json").read_text(encoding="utf-8"))["version"],
            "0.8.0",
        )
        self.assertEqual(self._git("status", "--short").stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
