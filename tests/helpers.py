"""Test helpers: a fake requests session and a pytest-agnostic live-mode switch."""
from contextlib import contextmanager
from unittest import mock

import requests


class FakeResponse:
    def __init__(self, status, json_data=None, headers=None, text=""):
        self.status_code = status
        self._json = json_data
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json


class FakeSession:
    """Scripted replacement for requests.Session; records every call."""

    def __init__(self, get=None, post=None):
        self.get_responses = list(get or [FakeResponse(200, {"sub": "abc123"})])
        self.post_responses = list(post or [FakeResponse(201, headers={"x-restli-id": "urn:li:share:1"})])
        self.gets, self.posts = [], []

    def _next(self, seq):
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kw):
        self.gets.append((url, kw))
        return self._next(self.get_responses)

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return self._next(self.post_responses)


@contextmanager
def live_mode_allowed():
    """Lift ONLY the 'not under pytest' guard so mocked live paths can be tested.

    The client still uses FakeSession, so nothing leaves the process (and the
    autouse no_network fixture blocks sockets anyway).
    """
    with mock.patch("publisher.config.running_under_tests", return_value=False):
        yield


def live_settings(settings):
    from dataclasses import replace
    return replace(settings, publish_mode="live")


__all__ = ["FakeResponse", "FakeSession", "live_mode_allowed", "live_settings", "requests"]
