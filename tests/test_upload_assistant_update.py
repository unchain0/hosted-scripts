import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT_ROOT = Path(__file__).resolve().parent
if not (SCRIPT_ROOT / "upload_assistant_update.sh").is_file():
    SCRIPT_ROOT = SCRIPT_ROOT.parent
UPDATE_SCRIPT = SCRIPT_ROOT / "upload_assistant_update.sh"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class UpdateRollbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.remote = root / "remote.git"
        self.author = root / "author"
        self.ua = root / "ua"
        self.bin = root / "bin"
        self.state = root / "state"
        self.bin.mkdir()
        git("init", "--bare", "--initial-branch=development", str(self.remote), cwd=root)
        git("init", "--initial-branch=development", str(self.author), cwd=root)
        git("config", "user.name", "Test Operator", cwd=self.author)
        git("config", "user.email", "operator@example.test", cwd=self.author)
        (self.author / ".gitignore").write_text(".venv/\n")
        (self.author / "requirements.txt").write_text("original requirements\n")
        (self.author / "upload.py").write_text("placeholder\n")
        git("add", ".", cwd=self.author)
        git("commit", "-m", "initial", cwd=self.author)
        git("remote", "add", "origin", str(self.remote), cwd=self.author)
        git("push", "-u", "origin", "development", cwd=self.author)
        git("clone", "--branch", "development", str(self.remote), str(self.ua), cwd=root)
        git("config", "user.name", "Test Operator", cwd=self.ua)
        git("config", "user.email", "operator@example.test", cwd=self.ua)
        self.previous = git("rev-parse", "HEAD", cwd=self.ua)
        git("remote", "set-url", "origin", str(self.remote), cwd=self.author)
        (self.author / "requirements.txt").write_text("updated requirements\n")
        git("add", "requirements.txt", cwd=self.author)
        git("commit", "-m", "update", cwd=self.author)
        git("push", "origin", "development", cwd=self.author)
        venv = self.ua / ".venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "pip").write_text("#!/bin/sh\nexit 0\n")
        (venv / "python").write_text(
            "#!/bin/sh\ncase \"$*\" in *\"upload.py --help\"*) [ \"${FAIL_SMOKE:-0}\" != 1 ];; *) exit 0;; esac\n"
        )
        for path in (venv / "pip", venv / "python"):
            path.chmod(0o755)
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        (self.bin / "systemctl").chmod(0o755)

    def tearDown(self):
        self.temp.cleanup()

    def run_update(self, fail_smoke):
        env = os.environ.copy()
        env.update(
            UA_DIR=str(self.ua),
            UA_DATA_DIR=str(self.ua / "state"),
            UA_AUTOMATION_STATE_DIR=str(self.state),
            PATH=f"{self.bin}:{env['PATH']}",
            FAIL_SMOKE="1" if fail_smoke else "0",
        )
        return subprocess.run(["bash", str(UPDATE_SCRIPT)], env=env, capture_output=True, text=True)

    def test_smoke_failure_restores_previous_commit(self):
        result = self.run_update(fail_smoke=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.ua), self.previous)

    def test_success_keeps_pulled_development_commit(self):
        result = self.run_update(fail_smoke=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=self.ua), self.previous)


if __name__ == "__main__":
    unittest.main()
