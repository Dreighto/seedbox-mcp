from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from seedbox_mcp.clients.plex import PlexClient
from seedbox_mcp.errors import MediaMcpError

HISTORY = """<MediaContainer size="4" totalSize="4">
<Video historyKey="/status/sessions/history/4" key="/library/metadata/917" ratingKey="917"
  parentKey="/library/metadata/916" grandparentKey="/library/metadata/871" type="episode"
  title="Pilot" viewedAt="1767225600" accountID="7" />
<Video historyKey="/status/sessions/history/3" key="/library/metadata/100" ratingKey="100"
  type="movie" title="Heat" viewedAt="1767139200" accountID="7" />
<Video historyKey="/status/sessions/history/2" type="movie" title="Deleted since"
  viewedAt="1767052800" accountID="1" />
<Video historyKey="/status/sessions/history/1" key="/library/metadata/100" ratingKey="100"
  type="movie" title="Heat" viewedAt="1419652344" accountID="1" />
</MediaContainer>"""


class _PlexHttp:
    """Answers plexapi's own requests, so its parsing is part of the test."""

    def __init__(self, history_status: int = 200) -> None:
        self.history_status = history_status
        self.history_urls: list[str] = []

    def get(self, url: str, **_: Any) -> SimpleNamespace:
        if "/status/sessions/history/all" not in url:
            return SimpleNamespace(status_code=200, text='<MediaContainer friendlyName="nas" />')
        self.history_urls.append(url)
        return SimpleNamespace(status_code=self.history_status, text=HISTORY, url=url)


def _client(monkeypatch: pytest.MonkeyPatch, http: _PlexHttp) -> PlexClient:
    client = PlexClient("http://plex.example", "token")
    monkeypatch.setattr(client, "_session", lambda: http)
    return client


@pytest.mark.asyncio
async def test_last_plays_covers_every_account_and_counts_episodes_for_their_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = _PlexHttp()
    last = await _client(monkeypatch, http).last_plays()
    assert set(last) == {"917", "871", "100"}
    assert last["871"] == last["917"]
    assert last["100"].startswith("2025-12-3")  # the friend's play, not the owner's from 2014
    assert "accountID" not in http.history_urls[0]


@pytest.mark.asyncio
async def test_last_plays_failure_is_an_upstream_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(MediaMcpError):
        await _client(monkeypatch, _PlexHttp(history_status=500)).last_plays()


def test_plex_client_verifies_tls_by_default() -> None:
    assert PlexClient("https://plex.example", "token")._session().verify is True


def test_plex_client_can_disable_tls_verification() -> None:
    assert PlexClient("https://plex.example", "token", verify_tls=False)._session().verify is False
