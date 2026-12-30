from pathlib import Path
import re
import subprocess


def git(worktree, *args):
    return subprocess.check_output(["git", "-C", str(worktree), *args], text=True).strip()


def test_rerun_reads_reservation_at_branch_tip_before_checkpointing(tmp_path):
    remote = tmp_path / "origin.git"
    live = tmp_path / "live"
    checkout = tmp_path / "checkout"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    git(tmp_path, "clone", str(remote), str(live))
    git(live, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "event commit")
    git(live, "push", "-u", "origin", "main")
    git(tmp_path, "clone", str(remote), str(checkout))
    git(checkout, "checkout", "--detach")
    stale = git(checkout, "rev-parse", "HEAD")
    ledger = live / "trials.jsonl"
    ledger.write_text('{"mode":"vault","type":"reserve"}\n')
    git(live, "add", "--", ledger.name)
    git(live, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "reservation")
    git(live, "push")

    rejected = subprocess.run(["git", "push", "origin", "HEAD:refs/heads/main"], cwd=checkout,
                              capture_output=True, text=True)
    assert "[rejected]" in rejected.stderr
    assert git(checkout, "rev-parse", "HEAD") == stale
    workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "darwin-lab.yml"
    text = workflow.read_text()
    step = re.search(r'- name: Sync to latest branch tip\n\s+run: (.+)', text)
    assert step and step.start() < text.index("- name: Run one generation")
    subprocess.run(["bash", "-c", 'export GITHUB_REF_NAME=main; ' + step[1]], cwd=checkout, check=True)
    assert (checkout / ledger.name).read_text() == ledger.read_text()
    assert git(checkout, "rev-parse", "HEAD") == git(live, "rev-parse", "HEAD")
