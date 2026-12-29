"""fix/signal-group-routing-session-keys-clean: things meant for a Signal group arrive in that group."""

import asyncio

from duty_kit import ALICE, BOT, FakeSignal

GROUP = "RHV0eS9TaWduYWwrR3JvdXAvYWJjZGVmZ2hpams="  # a real group id's alphabet: + / =


def test_a_delivery_to_a_signal_group_reaches_that_group(monkeypatch):
    """If this fails, a delivery stored as 'signal:group:<id>' is sent to a chat named 'group' and is lost."""
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.delivery import DeliveryRouter, DeliveryTarget
    from gateway.run import GatewayRunner
    from hermes_cli.plugins import discover_plugins

    discover_plugins()  # the Signal adapter may be one
    daemon = FakeSignal()
    written = f"signal:group:{GROUP}"
    target = DeliveryTarget.parse(written)

    async def deliver():
        config = PlatformConfig(enabled=True, extra={"http_url": daemon.url, "account": BOT})
        adapter = GatewayRunner(GatewayConfig(platforms={Platform.SIGNAL: config}))._create_adapter(Platform.SIGNAL, config)
        assert await adapter.connect()
        try:
            router = DeliveryRouter(GatewayConfig(platforms={Platform.SIGNAL: config}), {Platform.SIGNAL: adapter})
            await router.deliver("the nightly report", [target])
        finally:
            daemon.stop_events()
            await adapter.disconnect()

    try:
        asyncio.run(deliver())
    finally:
        daemon.close()
    assert [m.get("groupId") for m in daemon.sent] == [GROUP], daemon.sent
    assert target.to_string() == written


def test_a_background_result_finds_its_signal_group_again():
    """If this fails, a background task started in a Signal group whose chat has to be worked out from the
    session key (after a restart) reports to a chat named 'group' instead of the group."""
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource, build_session_key

    runner = GatewayRunner(GatewayConfig())
    for per_user in (False, True):
        key = build_session_key(SessionSource(platform=Platform.SIGNAL, chat_id=f"group:{GROUP}", chat_type="group",
                                              user_id=ALICE), group_sessions_per_user=per_user)
        source = runner._build_process_event_source({"session_key": key, "session_id": "proc_duty"})
        assert source is not None and source.chat_id == f"group:{GROUP}", source
