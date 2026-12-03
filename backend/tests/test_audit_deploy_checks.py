"""Verify healthwatches and Compose gates with local fixture inputs."""
import json
import os
import subprocess
import sys
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def test_compose_gate_requires_healthy_and_present_services(tmp_path):
    expected = tmp_path / "services"
    expected.write_text("db\nbackend\nfrontend\n")
    rows = [{"Service": name, "State": "running", "Health": "healthy" if name != "frontend" else ""}
            for name in ("db", "backend", "frontend")]
    command = [sys.executable, str(DEPLOY / "check-compose-health.py"), str(expected), "db", "backend"]
    assert subprocess.run(command, input=json.dumps(rows), text=True, capture_output=True).returncode == 0
    for changed in (
        [dict(rows[0], Health="unhealthy"), *rows[1:]], rows[:2],
        [rows[0], dict(rows[1], Health=""), rows[2]], [dict(rows[0], State="exited"), *rows[1:]],
    ):
        assert subprocess.run(command, input=json.dumps(changed), text=True, capture_output=True).returncode != 0


def test_healthwatch_retries_until_telegram_acknowledges_delivery(tmp_path):
    (tmp_path / ".env").write_text("SERVER_DOMAIN=fixture.invalid\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    date = bin_dir / "date"
    date.write_text('#!/bin/sh\ncase "$*" in *%3N*) echo 1796250000000;; +%s) echo 1796250000;; *) echo 2026-12-03T00:00:00Z;; esac\n')
    curl = bin_dir / "curl"
    curl.write_text("""#!/bin/sh
case "$*" in
  *sendMessage*)
    echo notify >> "$FIXTURE_CALLS"
    if [ "$FIXTURE_DELIVER" = 1 ]; then echo '{"ok":true}'; else echo '{"ok":false}'; fi ;;
  *) if [ "$FIXTURE_HEALTH" = ok ]; then
       echo '{"database":"ok","scheduler":"ok"}'
     else exit 22; fi ;;
esac
""")
    docker = bin_dir / "docker"
    docker.write_text('#!/bin/sh\necho unexpected-db-read >> "$FIXTURE_CALLS"\nexit 1\n')
    for path in (date, curl, docker):
        path.chmod(0o700)
    state = tmp_path / "state"
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "REPO_DIR": str(tmp_path),
           "STATE_DIR": str(state), "LOG_FILE": str(tmp_path / "logs"), "ALERT_AFTER": "1",
           "HEALTHWATCH_BOT_TOKEN": "fixture-only", "HEALTHWATCH_CHAT_ID": "42", "FIXTURE_CALLS": str(calls)}

    def run(health, delivered):
        return subprocess.run(["bash", str(DEPLOY / "healthwatch.sh")],
                              env={**env, "FIXTURE_HEALTH": health, "FIXTURE_DELIVER": delivered},
                              capture_output=True).returncode

    assert run("down", "0") == 1
    assert not (state / "last_alert_epoch").exists()
    assert run("down", "1") == 1
    assert (state / "last_alert_epoch").exists()
    assert run("down", "1") == 1
    assert run("ok", "0") == 0 and (state / "was_down").exists()
    assert run("ok", "1") == 0 and not (state / "was_down").exists()
    assert calls.read_text().splitlines() == ["notify"] * 4
