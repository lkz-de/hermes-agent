"""What else the Signal group-id patch promises: commands, cron jobs and gateway notices reach the group."""

import asyncio
import base64
import contextlib
import queue
from unittest.mock import MagicMock

from duty_kit import ALICE, BOT, FakeSignal, hermes, write_config

# 32 bytes as padded base64, holding '+', '/' and '='
GROUP = base64.b64encode(bytes(range(0xF8, 0x100)) * 4).decode()


@contextlib.contextmanager
def signal_daemon(hermes_home, **settings):
    """A fake Signal daemon that the config under *hermes_home* points at."""
    daemon = FakeSignal()
    write_config(hermes_home, "http://127.0.0.1:9", platforms={"signal": {"enabled": True, "extra": {
        "http_url": daemon.url, "account": BOT}}}, **settings)
    try:
        yield daemon
    finally:
        daemon.close()


def recipients(daemon):
    return [(m.get("groupId"), m.get("recipient")) for m in daemon.sent]


def session_key(per_user):
    from gateway.config import Platform
    from gateway.session import SessionSource, build_session_key
    return build_session_key(SessionSource(platform=Platform.SIGNAL, chat_id=f"group:{GROUP}", chat_type="group",
                                           user_id=ALICE), group_sessions_per_user=per_user)


def with_gateway(hermes_home, scenario, **settings):
    """Run *scenario(runner, adapter, daemon)* on a gateway that has a connected Signal adapter and, as after
    a restart that lost the chat's origin, nothing but the session key to find the chat by."""
    with signal_daemon(hermes_home, **settings) as daemon:
        async def run():
            from gateway.config import Platform, load_gateway_config
            from gateway.run import GatewayRunner
            from plugins.platforms.signal.adapter import SignalAdapter

            config = load_gateway_config()
            runner = GatewayRunner(config)
            adapter = SignalAdapter(config.platforms[Platform.SIGNAL])
            assert await adapter.connect()
            runner.adapters[Platform.SIGNAL] = adapter
            try:
                await scenario(runner, adapter, daemon)
            finally:
                daemon.stop_events()
                await adapter.disconnect()

        asyncio.run(run())


def test_hermes_send_to_a_signal_group_reaches_that_group(hermes_home):
    """If this fails, a message the user sends to 'signal:group:<id>' does not arrive in their group."""
    with signal_daemon(hermes_home) as daemon:
        code, out = hermes("send", "--to", f"signal:group:{GROUP}", "backup finished", home=hermes_home)
        assert code == 0, out
        assert recipients(daemon) == [(GROUP, None)], out


def test_a_cron_job_delivers_to_its_signal_group(hermes_home):
    """If this fails, the user's scheduled report never shows up in the Signal group they chose for it."""
    scripts = hermes_home / "scripts"
    scripts.mkdir()
    (scripts / "report.sh").write_text("echo disk-usage-is-fine\n")
    with signal_daemon(hermes_home) as daemon:
        code, out = hermes("cron", "create", "every 4h", "--name", "duty-report", "--script", "report.sh",
                           "--no-agent", "--deliver", f"signal:group:{GROUP}", home=hermes_home)
        assert code == 0, out
        code, out = hermes("cron", "run", "duty-report", home=hermes_home)
        assert code == 0, out
        code, ticked = hermes("cron", "tick", home=hermes_home)
        assert code == 0, ticked
        assert daemon.heard("disk-usage-is-fine"), out + ticked
        assert recipients(daemon) == [(GROUP, None)], out + ticked


def test_a_background_process_notification_lands_in_its_signal_group(hermes_home):
    """If this fails, the user is never told in their group what their background process reported."""
    async def scenario(runner, adapter, daemon):
        async def answer(event):
            return "the build printed READY"

        adapter.set_message_handler(answer)
        events = queue.Queue()
        events.put({"type": "watch_match", "session_id": "proc_duty", "session_key": session_key(per_user=False),
                    "command": "make", "pattern": "READY", "output": "READY", "suppressed": 0})
        await runner._drain_watch_notifications(events)
        for _ in range(300):  # the adapter delivers in its own task
            if daemon.sent:
                break
            await asyncio.sleep(0.01)
        assert recipients(daemon) == [(GROUP, None)], daemon.sent

    # One session shared by the whole group. With one session per member (the default) a notification
    # that only has the key is dropped on this version, so that case is not asked for here.
    with_gateway(hermes_home, scenario, group_sessions_per_user=False)


def test_a_shutdown_notice_reaches_the_signal_group_with_work_in_progress(hermes_home):
    """If this fails, the gateway stops in the middle of a group's task and the group is not told."""
    async def scenario(runner, adapter, daemon):
        runner._running_agents[session_key(per_user=True)] = MagicMock()
        runner._restart_drain_timeout = 0.1
        await runner.stop()
        assert recipients(daemon) == [(GROUP, None)], daemon.sent

    with_gateway(hermes_home, scenario)
