import hashlib
import subprocess

from scripts.battles._experiment_meta import collect_git_state


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_collect_git_state_hashes_tracked_and_untracked_files(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    tracked = tmp_path / "tracked.txt"
    tracked.write_text("initial\n", encoding="utf-8")
    _git(tmp_path, "add", "tracked.txt")
    _git(tmp_path, "commit", "-m", "initial")

    tracked.write_text("changed\n", encoding="utf-8")
    untracked = tmp_path / "new.txt"
    untracked.write_text("untracked\n", encoding="utf-8")

    state = collect_git_state(tmp_path)

    assert state["git_dirty"] is True
    assert set(state["git_dirty_files"]) == {"new.txt", "tracked.txt"}
    assert state["git_dirty_file_hashes"] == {
        "new.txt": hashlib.sha256(untracked.read_bytes()).hexdigest(),
        "tracked.txt": hashlib.sha256(tracked.read_bytes()).hexdigest(),
    }
