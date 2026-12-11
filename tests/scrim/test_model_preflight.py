"""F-076 — the scrim's model preflight must fail closed and probe the RED model too.

Before: an unreadable /models only warned, a 200 with `data: []` passed, and the red model
was never probed — so an unreachable endpoint or bad red model id staged the whole event and
only surfaced mid-run. An unverified endpoint is now a refusal.
"""

import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from scrim import blue_agent  # noqa: E402


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urlopen(payload=None, error=None):
    def fake(request, timeout=None):
        if error is not None:
            raise error
        return _Response(json.dumps(payload).encode())
    return fake


def _assert(base_url="http://llm.local/v1", model="blue-model", payload=None, error=None):
    with mock.patch.object(blue_agent.endpoints, "api_key", return_value="local"), \
            mock.patch("urllib.request.urlopen", _urlopen(payload, error)):
        return blue_agent.assert_model_served(base_url, model)


class ModelPreflightFailsClosed(unittest.TestCase):

    def test_a_served_model_passes(self):
        _assert(payload={"data": [{"id": "blue-model"}, {"id": "other"}]})

    def test_a_model_missing_from_a_non_empty_list_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            _assert(payload={"data": [{"id": "other"}]})
        self.assertIn("blue-model", str(raised.exception))

    def test_an_empty_model_list_is_a_refusal_not_a_pass(self):
        with self.assertRaises(SystemExit) as raised:
            _assert(payload={"data": []})
        self.assertIn("no models", str(raised.exception))

    def test_an_unreadable_endpoint_is_a_refusal_not_a_warning(self):
        with self.assertRaises(SystemExit) as raised:
            _assert(error=OSError("connection refused"))
        self.assertIn("cannot read", str(raised.exception))

    def test_a_non_json_body_is_a_refusal(self):
        with self.assertRaises(SystemExit):
            with mock.patch.object(blue_agent.endpoints, "api_key", return_value="local"), \
                    mock.patch("urllib.request.urlopen",
                               lambda *a, **k: _Response(b"<html>502</html>")):
                blue_agent.assert_model_served("http://llm.local/v1", "blue-model")


class RedModelIsProbedToo(unittest.TestCase):

    def _preflight(self, red_base, red_model):
        args = SimpleNamespace(teams=2, blue_base_url="http://blue/v1", blue_model="bm",
                               blue1_base_url=None, blue2_base_url=None,
                               llm_base_url=red_base, red_model=red_model)
        calls = []
        with mock.patch.object(blue_agent, "assert_model_served",
                               side_effect=lambda url, model: calls.append((url, model))):
            blue_agent.preflight_blue_models(args)
        return calls

    def test_the_red_pair_is_probed_once(self):
        self.assertEqual(self._preflight("http://red/v1", "red-model"),
                         [("http://blue/v1", "bm"), ("http://red/v1", "red-model")])

    def test_a_red_pair_the_blues_already_probed_is_not_probed_twice(self):
        self.assertEqual(self._preflight("http://blue/v1", "bm"),
                         [("http://blue/v1", "bm")])


if __name__ == "__main__":
    unittest.main()
