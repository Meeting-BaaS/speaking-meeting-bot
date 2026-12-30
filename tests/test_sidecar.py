"""Sidecar pool: the token on the audio URL and the configuration it collects."""

from utils import sidecar


def test_marked_url_leads_to_the_config_of_the_same_server():
    url = sidecar.mark_stream_url("wss://speaking.example.com/p1/ws/abc-123", "tok")
    assert url == "wss://speaking.example.com/p1/ws/abc-123?sidecar=tok"
    assert sidecar.config_request(url) == (
        "https://speaking.example.com/p1/sidecar-config/abc-123",
        "tok",
        "abc-123",
    )


def test_plain_ws_maps_to_http():
    url = sidecar.mark_stream_url("ws://localhost:7014/ws/abc", "t")
    assert sidecar.config_request(url)[0] == "http://localhost:7014/sidecar-config/abc"


def test_unmarked_or_foreign_urls_are_not_collectable():
    assert sidecar.config_request("wss://speaking.example.com/ws/abc") is None
    assert sidecar.config_request("wss://speaking.example.com/other/abc?sidecar=t") is None
    assert sidecar.config_request("wss://speaking.example.com/ws/?sidecar=t") is None
    assert sidecar.config_request("file:///ws/abc?sidecar=t") is None
    assert sidecar.config_request("not a url") is None


def test_token_opens_only_its_own_bot_until_forgotten():
    tokens = sidecar.HandoffTokens()
    token = tokens.mint("bot")
    assert not tokens.redeem("bot", "wrong")
    assert not tokens.redeem("other", token)
    assert tokens.redeem("bot", token)
    # A bot sent again after a failed join collects again from its new pod.
    assert tokens.redeem("bot", token)
    tokens.forget("bot")
    assert not tokens.redeem("bot", token)


def test_token_expires():
    now = [0.0]
    tokens = sidecar.HandoffTokens(ttl_secs=10, clock=lambda: now[0])
    token = tokens.mint("bot")
    now[0] = 11
    assert not tokens.redeem("bot", token)


def test_config_round_trip_keeps_details_and_credentials():
    details = (
        "https://meet.google.com/abc-defg-hij",
        "Vibe",
        "mb-bot-1",
        True,
        "16khz",
        {"name": "Vibe", "prompt": "You are Vibe."},
        [{"server": "crm", "headers": {"Authorization": "Bearer x"}}],
    )
    config = sidecar.build_config("abc", details, {"llm_api_key": "sk-test"})
    assert config["client_id"] == "abc"
    assert sidecar.details_from_config(config) == (details, {"llm_api_key": "sk-test"})


def test_call_file_is_read_once_complete(tmp_path):
    assert sidecar.read_call_file(str(tmp_path)) is None
    (tmp_path / sidecar.CALL_FILE).write_text("{")
    assert sidecar.read_call_file(str(tmp_path)) is None
    (tmp_path / sidecar.CALL_FILE).write_text('{"stream_url": "wss://h/ws/a?sidecar=t"}')
    assert sidecar.read_call_file(str(tmp_path)) == "wss://h/ws/a?sidecar=t"


def test_only_our_own_server_is_collected_from():
    url = "https://speaking.example.com/p1/sidecar-config/abc"
    assert sidecar.from_our_server(url, "https://speaking.example.com")
    assert sidecar.from_our_server(url, "wss://Speaking.example.com/")
    assert not sidecar.from_our_server(url, "https://other.example.com")
    assert not sidecar.from_our_server(url, "http://speaking.example.com")
    assert not sidecar.from_our_server(url, None)
