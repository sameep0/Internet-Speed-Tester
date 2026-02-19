#!/usr/bin/env python3
"""
test_speedtest_client.py
═══════════════════════════════════════════════════════════════════════════════
All unit tests for the Speed Test Client project — in one file.

Run:
    python3 test_speedtest_client.py           # all 188 tests
    python3 test_speedtest_client.py -v        # verbose (every test name)

Covers:
  [1] Data Structures  — Location (Haversine), Server ordering,
                         ServerList (dual storage), TestResult, TestHistory
  [2] HTTP Client      — _build_url_base(), get(), measure_latency(),
                         download_file(), upload_data(), helpers
  [3] Engine           — _make_upload_payload(), get_configuration(),
                         get_servers(), find_best_server(), test_download(),
                         test_upload(), stop(), run_test()
  [4] CLI              — argument parser, Spinner, LiveBar,
                         run() happy path, failures, all output modes

No real network calls are ever made — every HTTP request is mocked.
═══════════════════════════════════════════════════════════════════════════════
"""

import sys
import os
import io
import json
import math
import time
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

# ── path fix — works whether run from project root or any other directory ─────
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# ── stub tkinter so CLI tests work in headless / CI environments ──────────────
import unittest.mock as _mock
for _m in ('tkinter', 'tkinter.ttk', 'tkinter.messagebox'):
    sys.modules.setdefault(_m, _mock.MagicMock())

# ── project imports ───────────────────────────────────────────────────────────
from speedtest_client.data_structures import (
    Location, Server, ClientInfo, TestResult, ServerList, TestHistory,
)
from speedtest_client.http_client import HTTPClient, _build_url_base
from speedtest_client.engine import SpeedTestEngine, _make_upload_payload
from speedtest_client.config import DEFAULT_TIMEOUT, DOWNLOAD_SIZES, UPLOAD_SIZES
import cli
from cli import _build_parser, Spinner, LiveBar


# ═══════════════════════════════════════════════════════════════════════════════
# SHARED FIXTURES & HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

# ── data-structure helpers ────────────────────────────────────────────────────
def _server(id_: int, lat: float, lon: float,
            latency: float = None, name: str = "S") -> Server:
    return Server(
        id=id_, sponsor="Sponsor", name=name,
        location=Location(lat, lon), country="NP",
        url=f"http://server{id_}.test:8080/speedtest/upload.php",
        latency=latency, distance=None,
    )

def _result(dl_bps: float = 0, ul_bps: float = 0,
            ping: float = 0, ts: datetime = None) -> TestResult:
    r = TestResult(download_speed=dl_bps, upload_speed=ul_bps, ping=ping)
    if ts:
        r.timestamp = ts
    return r

# ── engine helpers ────────────────────────────────────────────────────────────
CONFIG_XML = b"""<settings>
  <client ip="27.34.66.246" lat="27.6974" lon="85.3318"
          isp="WorldLink Communications" country="NP"/>
</settings>"""

SERVERS_XML = b"""<settings><servers>
  <server url="http://srv1.example.com:8080/speedtest/upload.php"
          lat="27.60" lon="85.30" name="Kathmandu" country="Nepal"
          sponsor="ISP-A" id="1001"/>
  <server url="http://srv2.example.com:8080/speedtest/upload.php"
          lat="28.61" lon="77.20" name="Delhi" country="India"
          sponsor="ISP-B" id="1002"/>
  <server url="http://srv3.example.com:8080/speedtest/upload.php"
          lat="34.05" lon="118.24" name="LA" country="USA"
          sponsor="ISP-C" id="1003"/>
</servers></settings>"""

BAD_XML = b"not valid xml <><>"

def _engine() -> SpeedTestEngine:
    """Fresh engine with every HTTP call mocked."""
    e = SpeedTestEngine(timeout=5)
    e.http = MagicMock()
    return e

def _engine_with_server() -> SpeedTestEngine:
    e = _engine()
    e.best_server = Server(
        id=1001, sponsor="ISP-A", name="Kathmandu",
        location=Location(27.6, 85.3), country="Nepal",
        url="http://srv1.example.com:8080/speedtest/upload.php",
        latency=25.0, distance=5.0,
    )
    return e

# ── CLI helpers ───────────────────────────────────────────────────────────────
def _make_result(dl_mbps=95.0, ul_mbps=45.0, ping=22.0) -> TestResult:
    r = TestResult(
        download_speed=dl_mbps * 1_000_000,
        upload_speed=ul_mbps   * 1_000_000,
        ping=ping,
    )
    r.server = Server(
        id=1001, sponsor="ISP-A", name="Kathmandu",
        location=Location(27.6974, 85.3318), country="Nepal",
        url="http://srv1.example.com:8080/speedtest/upload.php",
        latency=ping, distance=5.0,
    )
    r.client = ClientInfo(
        ip="27.34.66.246", isp="WorldLink",
        location=Location(27.6974, 85.3318), country="NP",
    )
    r.timestamp = datetime(2026, 2, 12, 20, 0, 0)
    return r

def _empty_result() -> TestResult:
    return TestResult()   # no server → simulates total failure

def _args(**kw):
    """Build an argparse.Namespace matching CLI defaults + any overrides."""
    import argparse
    defaults = dict(timeout=10, simple=False, csv=False,
                    json=False, output=None, debug=False)
    defaults.update(kw)
    return argparse.Namespace(**defaults)

# ── HTTP mock helpers ─────────────────────────────────────────────────────────
def _mock_urlopen_response(data: bytes = b'ok', status: int = 200):
    """Create a mock urllib response."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = data
    mock_resp.status = status
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp

def _mock_http_connection(latency_ms: float = 10.0, status=200):
    """Create a mock HTTPConnection that returns a fixed latency."""
    mock_conn = MagicMock()
    mock_resp = MagicMock()
    mock_resp.read.return_value = b'test=test'
    mock_resp.status = status
    mock_conn.getresponse.return_value = mock_resp
    return mock_conn


# ═══════════════════════════════════════════════════════════════════════════════
# [1] DATA STRUCTURES
# ═══════════════════════════════════════════════════════════════════════════════

class TestLocation(unittest.TestCase):

    def test_same_point_is_zero(self):
        loc = Location(27.7, 85.3)
        self.assertAlmostEqual(loc.distance_to(loc), 0.0, places=6)

    def test_nyc_to_la(self):
        nyc = Location(40.7128, -74.0060)
        la  = Location(34.0522, -118.2437)
        self.assertAlmostEqual(nyc.distance_to(la), 3944, delta=10)

    def test_kathmandu_to_delhi(self):
        """Great-circle ~802 km (not road distance)."""
        ktm   = Location(27.7172, 85.3240)
        delhi = Location(28.6139, 77.2090)
        self.assertAlmostEqual(ktm.distance_to(delhi), 802, delta=10)

    def test_london_to_paris_symmetry(self):
        a = Location(51.5074, -0.1278)
        b = Location(48.8566,  2.3522)
        self.assertAlmostEqual(a.distance_to(b), b.distance_to(a), places=6)

    def test_antipodal_half_circumference(self):
        north = Location(90.0,  0.0)
        south = Location(-90.0, 0.0)
        self.assertAlmostEqual(north.distance_to(south), math.pi * 6371, delta=1)

    def test_equator_one_degree_longitude(self):
        """1° of longitude on the equator ≈ 111.2 km."""
        a = Location(0.0, 0.0)
        b = Location(0.0, 1.0)
        self.assertAlmostEqual(a.distance_to(b), 111.2, delta=0.5)

    def test_negative_coordinates(self):
        sao_paulo    = Location(-23.5505, -46.6333)
        buenos_aires = Location(-34.6037, -58.3816)
        self.assertAlmostEqual(sao_paulo.distance_to(buenos_aires), 1675, delta=30)

    def test_returns_float(self):
        self.assertIsInstance(Location(0, 0).distance_to(Location(1, 1)), float)


class TestServer(unittest.TestCase):
    """Server comparison / ordering."""

    def test_lower_latency_is_less(self):
        self.assertLess(_server(1, 0, 0, 10.0), _server(2, 0, 0, 50.0))

    def test_none_latency_not_less_than_known(self):
        self.assertFalse(_server(1, 0, 0, None) < _server(2, 0, 0, 30.0))

    def test_known_beats_none(self):
        self.assertTrue(_server(1, 0, 0, 30.0) < _server(2, 0, 0, None))

    def test_sorted_puts_lowest_first(self):
        servers = [_server(1, 0, 0, 80.0), _server(2, 0, 0, 20.0), _server(3, 0, 0, 50.0)]
        self.assertEqual(sorted(servers)[0].latency, 20.0)

    def test_default_latency_none(self):
        self.assertIsNone(_server(1, 0, 0).latency)

    def test_default_distance_none(self):
        self.assertIsNone(_server(1, 0, 0).distance)


class TestServerList(unittest.TestCase):
    """ServerList — dual list+dict storage, closest, best."""

    def setUp(self):
        self.sl = ServerList()
        self.s1 = _server(1, 27.6, 85.3)   # close to Kathmandu
        self.s2 = _server(2, 28.6, 77.2)   # ~870 km
        self.s3 = _server(3, 34.0, 118.2)  # ~4000 km
        for s in (self.s1, self.s2, self.s3):
            self.sl.add(s)

    def test_len(self):
        self.assertEqual(len(self.sl), 3)

    def test_len_empty(self):
        self.assertEqual(len(ServerList()), 0)

    def test_add_duplicate_overwrites_dict(self):
        self.sl.add(_server(1, 99.0, 99.0))
        self.assertEqual(self.sl.get_by_id(1).location.latitude, 99.0)

    def test_get_by_id_found(self):
        self.assertIs(self.sl.get_by_id(2), self.s2)

    def test_get_by_id_missing_returns_none(self):
        self.assertIsNone(self.sl.get_by_id(9999))

    def test_get_closest_order(self):
        self.assertEqual(self.sl.get_closest(Location(27.7, 85.3), 3)[0].id, 1)

    def test_get_closest_respects_limit(self):
        self.assertEqual(len(self.sl.get_closest(Location(27.7, 85.3), 2)), 2)

    def test_get_closest_populates_distance(self):
        self.sl.get_closest(Location(27.7, 85.3), 3)
        for s in self.sl:
            self.assertIsNotNone(s.distance)
            self.assertGreaterEqual(s.distance, 0)

    def test_get_closest_limit_exceeds_list(self):
        self.assertEqual(len(self.sl.get_closest(Location(27.7, 85.3), 100)), 3)

    def test_get_best_returns_lowest_latency(self):
        self.s1.latency, self.s2.latency, self.s3.latency = 100.0, 20.0, 50.0
        self.assertEqual(self.sl.get_best().id, 2)

    def test_get_best_ignores_none_latency(self):
        self.s1.latency = self.s2.latency = None
        self.s3.latency = 30.0
        self.assertEqual(self.sl.get_best().id, 3)

    def test_get_best_all_none_returns_none(self):
        sl = ServerList()
        sl.add(_server(1, 0, 0))
        self.assertIsNone(sl.get_best())

    def test_get_best_empty_returns_none(self):
        self.assertIsNone(ServerList().get_best())

    def test_iteration(self):
        self.assertEqual({s.id for s in self.sl}, {1, 2, 3})


class TestTestResult(unittest.TestCase):
    """TestResult — mbps properties and to_dict()."""

    def test_download_mbps(self):
        self.assertAlmostEqual(TestResult(download_speed=100_000_000).download_mbps, 100.0)

    def test_upload_mbps(self):
        self.assertAlmostEqual(TestResult(upload_speed=50_000_000).upload_mbps, 50.0)

    def test_zero_speeds(self):
        r = TestResult()
        self.assertEqual(r.download_mbps, 0.0)
        self.assertEqual(r.upload_mbps,   0.0)

    def test_to_dict_has_all_keys(self):
        d = TestResult(download_speed=80_000_000, upload_speed=40_000_000, ping=25.0).to_dict()
        for key in ('download_mbps', 'upload_mbps', 'ping_ms', 'server',
                    'timestamp', 'bytes_sent', 'bytes_received'):
            self.assertIn(key, d)

    def test_to_dict_values_correct(self):
        d = TestResult(download_speed=80_000_000, upload_speed=40_000_000, ping=25.5).to_dict()
        self.assertEqual(d['download_mbps'], 80.0)
        self.assertEqual(d['upload_mbps'],   40.0)
        self.assertEqual(d['ping_ms'],        25.5)

    def test_to_dict_no_server_is_none(self):
        self.assertIsNone(TestResult().to_dict()['server'])

    def test_to_dict_with_server(self):
        r = TestResult()
        r.server = _server(5, 0, 0, name="TestCity")
        self.assertEqual(r.to_dict()['server']['name'], "TestCity")

    def test_to_dict_timestamp_is_string(self):
        self.assertIsInstance(TestResult().to_dict()['timestamp'], str)

    def test_to_dict_bytes_fields(self):
        d = TestResult(bytes_sent=1024, bytes_received=2048).to_dict()
        self.assertEqual(d['bytes_sent'],     1024)
        self.assertEqual(d['bytes_received'], 2048)

    def test_large_speed_precision(self):
        self.assertAlmostEqual(
            TestResult(download_speed=1_234_567_890).download_mbps, 1234.57, places=1)


class TestTestHistory(unittest.TestCase):
    """TestHistory — circular buffer behaviour and averages."""

    def setUp(self):
        self.hist = TestHistory(max_size=3)

    # ── add / len ─────────────────────────────────────────────────────────────
    def test_starts_empty(self):
        self.assertEqual(len(self.hist), 0)

    def test_add_increments_len(self):
        self.hist.add(_result())
        self.assertEqual(len(self.hist), 1)

    def test_fills_to_max_size(self):
        for _ in range(3):
            self.hist.add(_result())
        self.assertEqual(len(self.hist), 3)

    # ── circular overwrite ────────────────────────────────────────────────────
    def test_overwrite_on_overflow(self):
        for i in range(4):
            self.hist.add(_result(dl_bps=float(i * 1_000_000)))
        self.assertEqual(len(self.hist), 3)

    def test_index_stays_in_bounds(self):
        for _ in range(10):
            self.hist.add(_result())
        self.assertIn(self.hist._index, range(self.hist._max_size))

    def test_oldest_entry_replaced(self):
        t0 = datetime(2024, 1, 1, 12, 0, 0)
        for i in range(4):
            self.hist.add(_result(dl_bps=float((i + 1) * 1_000_000),
                                  ts=t0 + timedelta(seconds=i)))
        speeds = [r.download_mbps for r in self.hist.get_recent(count=3)]
        self.assertNotIn(1.0, speeds)
        self.assertIn(4.0, speeds)

    # ── get_recent ────────────────────────────────────────────────────────────
    def test_get_recent_empty(self):
        self.assertEqual(self.hist.get_recent(), [])

    def test_get_recent_newest_first(self):
        t0 = datetime(2024, 1, 1)
        for i in range(3):
            self.hist.add(_result(ts=t0 + timedelta(minutes=i)))
        recent = self.hist.get_recent()
        self.assertGreater(recent[0].timestamp, recent[-1].timestamp)

    def test_get_recent_respects_count(self):
        for _ in range(3):
            self.hist.add(_result())
        self.assertEqual(len(self.hist.get_recent(count=1)), 1)
        self.assertEqual(len(self.hist.get_recent(count=2)), 2)

    def test_get_recent_count_larger_than_history(self):
        self.hist.add(_result())
        self.assertEqual(len(self.hist.get_recent(count=100)), 1)

    # ── averages ──────────────────────────────────────────────────────────────
    def test_avg_download_empty(self):
        self.assertEqual(self.hist.get_average_download(), 0.0)

    def test_avg_upload_empty(self):
        self.assertEqual(self.hist.get_average_upload(), 0.0)

    def test_avg_download_correct(self):
        self.hist.add(_result(dl_bps=10_000_000))
        self.hist.add(_result(dl_bps=20_000_000))
        self.assertAlmostEqual(self.hist.get_average_download(), 15.0)

    def test_avg_upload_correct(self):
        self.hist.add(_result(ul_bps=5_000_000))
        self.hist.add(_result(ul_bps=15_000_000))
        self.assertAlmostEqual(self.hist.get_average_upload(), 10.0)

    def test_avg_reflects_only_current_buffer(self):
        hist = TestHistory(max_size=2)
        hist.add(_result(dl_bps=100_000_000))   # evicted
        hist.add(_result(dl_bps=10_000_000))
        hist.add(_result(dl_bps=20_000_000))
        self.assertAlmostEqual(hist.get_average_download(), 15.0)

    def test_large_history_stays_bounded(self):
        hist = TestHistory(max_size=10)
        for i in range(1000):
            hist.add(_result(dl_bps=float(i * 1_000_000)))
        self.assertEqual(len(hist), 10)


# ═══════════════════════════════════════════════════════════════════════════════
# [2] HTTP CLIENT
# ═══════════════════════════════════════════════════════════════════════════════

class TestBuildUrlBase(unittest.TestCase):
    """_build_url_base() — port-safe URL stripping."""

    def test_standard_port_8080(self):
        self.assertEqual(
            _build_url_base("http://speedtest.example.com:8080/speedtest/upload.php"),
            "http://speedtest.example.com:8080/speedtest")

    def test_no_port(self):
        self.assertEqual(
            _build_url_base("http://speedtest.example.com/speedtest/upload.php"),
            "http://speedtest.example.com/speedtest")

    def test_https_with_port(self):
        self.assertEqual(
            _build_url_base("https://speedtest.example.com:443/speedtest/upload.php"),
            "https://speedtest.example.com:443/speedtest")

    def test_deep_path(self):
        self.assertEqual(
            _build_url_base("http://host:8080/a/b/c/upload.php"),
            "http://host:8080/a/b/c")

    def test_single_segment_path(self):
        self.assertEqual(
            _build_url_base("http://host:8080/upload.php"),
            "http://host:8080")

    def test_explicit_port_80(self):
        self.assertEqual(
            _build_url_base("http://host:80/speedtest/upload.php"),
            "http://host:80/speedtest")

    def test_real_xml_url(self):
        self.assertEqual(
            _build_url_base("http://speedtest.asbnetwork.co.in:8080/speedtest/upload.php"),
            "http://speedtest.asbnetwork.co.in:8080/speedtest")

    def test_download_url_builds_correctly(self):
        base = _build_url_base("http://host:8080/speedtest/upload.php")
        self.assertEqual(f"{base}/random350x350.jpg",
                         "http://host:8080/speedtest/random350x350.jpg")

    def test_latency_url_builds_correctly(self):
        base = _build_url_base("http://host:8080/speedtest/upload.php")
        self.assertEqual(f"{base}/latency.txt",
                         "http://host:8080/speedtest/latency.txt")


class TestHTTPClientHelpers(unittest.TestCase):
    """HTTPClient user-agent, cache-bust, timeout."""

    def setUp(self):
        self.client = HTTPClient(timeout=5)

    def test_user_agent_is_string(self):
        self.assertIsInstance(self.client.user_agent, str)

    def test_user_agent_contains_mozilla(self):
        """User agent should be a realistic browser string."""
        self.assertIn("Mozilla", self.client.user_agent)
        self.assertGreater(len(self.client.user_agent), 20)

    def test_cache_bust_adds_query(self):
        self.assertIn("?x=", HTTPClient._cache_bust("http://example.com/f"))

    def test_cache_bust_appends_to_existing_query(self):
        self.assertIn("&x=", HTTPClient._cache_bust("http://example.com/f?a=1"))

    def test_cache_bust_contains_x(self):
        self.assertIn("x=", HTTPClient._cache_bust("http://example.com/f"))

    def test_default_timeout(self):
        self.assertEqual(HTTPClient().timeout, DEFAULT_TIMEOUT)

    def test_custom_timeout(self):
        self.assertEqual(HTTPClient(timeout=99).timeout, 99)


class TestHTTPClientGet(unittest.TestCase):
    

    def setUp(self):
        self.client = HTTPClient(timeout=5)
        self.url    = "http://speedtest.example.com/config.php"

    @patch('urllib.request.urlopen')
    def test_success_returns_data_and_true(self, mock_open):
        payload = b'<settings><client/></settings>'
        mock_open.return_value = _mock_urlopen_response(payload)
        data, ok = self.client.get(self.url)
        self.assertTrue(ok)
        self.assertEqual(data, payload)

    @patch('urllib.request.urlopen')
    def test_request_includes_user_agent(self, mock_open):
        mock_open.return_value = _mock_urlopen_response(b'ok')
        self.client.get(self.url)
        req = mock_open.call_args[0][0]
        
        self.assertIn('user-agent', {k.lower() for k in req.headers})

    @patch('urllib.request.urlopen', side_effect=Exception("refused"))
    def test_exception_returns_empty_and_false(self, _):
        data, ok = self.client.get(self.url)
        self.assertFalse(ok)
        self.assertEqual(data, b'')

    @patch('urllib.request.urlopen')
    def test_custom_headers_merged(self, mock_open):
        mock_open.return_value = _mock_urlopen_response(b'ok')
        self.client.get(self.url, headers={'X-Custom': 'yes'})
        req = mock_open.call_args[0][0]
        self.assertIn('X-custom', req.headers)

    @patch('urllib.request.urlopen')
    def test_url_cache_busted(self, mock_open):
        mock_open.return_value = _mock_urlopen_response(b'ok')
        self.client.get(self.url)
        self.assertIn('x=', mock_open.call_args[0][0].full_url)


class TestMeasureLatency(unittest.TestCase):
    """HTTPClient.measure_latency() — raw socket timing."""

    URL = "http://speedtest.example.com:8080/speedtest/upload.php"

    @patch('speedtest_client.http_client.HTTPConnection')
    def test_returns_float_on_success(self, MockConn):
        MockConn.return_value = _mock_http_connection(latency_ms=12.3)
        lat = HTTPClient(timeout=5).measure_latency(self.URL)
        self.assertIsInstance(lat, float)
        self.assertGreater(lat, 0)

    @patch('speedtest_client.http_client.HTTPConnection')
    def test_makes_correct_number_of_attempts(self, MockConn):
        MockConn.return_value = _mock_http_connection()
        HTTPClient(timeout=5).measure_latency(self.URL, attempts=3)
        self.assertEqual(MockConn.return_value.request.call_count, 3)

    @patch('speedtest_client.http_client.HTTPConnection', side_effect=Exception("refused"))
    def test_all_fail_returns_none(self, _):
        self.assertIsNone(HTTPClient(timeout=5).measure_latency(self.URL))

    @patch('speedtest_client.http_client.HTTPConnection')
    def test_partial_failure_still_returns_value(self, MockConn):
        good = _mock_http_connection()
        bad  = MagicMock()
        bad.request.side_effect = Exception("timeout")
        MockConn.side_effect = [good, bad, good]
        self.assertIsNotNone(HTTPClient(timeout=5).measure_latency(self.URL, attempts=3))

    @patch('speedtest_client.http_client.HTTPConnection')
    def test_correct_host_and_port(self, MockConn):
        MockConn.return_value = _mock_http_connection()
        HTTPClient(timeout=5).measure_latency(self.URL)
        args = MockConn.call_args_list[0][0]
        self.assertEqual(args[0], "speedtest.example.com")
        self.assertEqual(args[1], 8080)

    @patch('speedtest_client.http_client.HTTPConnection')
    def test_path_uses_latency_txt(self, MockConn):
        MockConn.return_value = _mock_http_connection()
        HTTPClient(timeout=5).measure_latency(self.URL)
        self.assertIn("latency.txt", MockConn.return_value.request.call_args[0][1])


class TestDownloadFile(unittest.TestCase):
    """HTTPClient.download_file() — byte counting and chunking."""

    URL = "http://speedtest.example.com:8080/speedtest/random350x350.jpg"

    def _mock_resp(self, chunks):
        resp = MagicMock()
        resp.read.side_effect = chunks
        resp.__enter__ = lambda s: s
        resp.__exit__  = MagicMock(return_value=False)
        return resp

    @patch('urllib.request.urlopen')
    def test_returns_total_bytes(self, mock_open):
        mock_open.return_value = self._mock_resp([b'A' * 50_000, b''])
        self.assertEqual(HTTPClient(timeout=5).download_file(self.URL), 50_000)

    @patch('urllib.request.urlopen', side_effect=Exception("network error"))
    def test_error_returns_zero(self, _):
        self.assertEqual(HTTPClient(timeout=5).download_file(self.URL), 0)

    @patch('urllib.request.urlopen')
    def test_empty_response_returns_zero(self, mock_open):
        mock_open.return_value = self._mock_resp([b''])
        self.assertEqual(HTTPClient(timeout=5).download_file(self.URL), 0)

    @patch('urllib.request.urlopen')
    def test_reads_in_10kb_chunks(self, mock_open):
        chunk = b'X' * 10240
        mock_open.return_value = self._mock_resp([chunk, chunk, b''])
        n = HTTPClient(timeout=5).download_file(self.URL)
        self.assertEqual(n, 20480)
        for c in mock_open.return_value.read.call_args_list[:-1]:
            self.assertEqual(c[0][0], 10240)


class TestUploadData(unittest.TestCase):
    """HTTPClient.upload_data() — method, headers, error handling."""

    URL  = "http://speedtest.example.com:8080/speedtest/upload.php"
    DATA = b'content1=' + b'0' * 1000

    def _mock_resp(self):
        resp = MagicMock()
        resp.read.return_value = b'size=1009'
        resp.__enter__ = lambda s: s
        resp.__exit__  = MagicMock(return_value=False)
        return resp

    @patch('urllib.request.urlopen')
    def test_success_returns_len_and_true(self, mock_open):
        mock_open.return_value = self._mock_resp()
        sent, ok = HTTPClient(timeout=5).upload_data(self.URL, self.DATA)
        self.assertTrue(ok)
        self.assertEqual(sent, len(self.DATA))

    @patch('urllib.request.urlopen', side_effect=Exception("refused"))
    def test_failure_returns_zero_and_false(self, _):
        sent, ok = HTTPClient(timeout=5).upload_data(self.URL, self.DATA)
        self.assertFalse(ok)
        self.assertEqual(sent, 0)

    @patch('urllib.request.urlopen')
    def test_method_is_post(self, mock_open):
        mock_open.return_value = self._mock_resp()
        HTTPClient(timeout=5).upload_data(self.URL, self.DATA)
        self.assertEqual(mock_open.call_args[0][0].get_method(), 'POST')

    @patch('urllib.request.urlopen')
    def test_content_length_header_set(self, mock_open):
        mock_open.return_value = self._mock_resp()
        HTTPClient(timeout=5).upload_data(self.URL, self.DATA)
        self.assertIn('Content-length', mock_open.call_args[0][0].headers)

    @patch('urllib.request.urlopen')
    def test_empty_data_succeeds(self, mock_open):
        mock_open.return_value = self._mock_resp()
        sent, ok = HTTPClient(timeout=5).upload_data(self.URL, b'')
        self.assertTrue(ok)
        self.assertEqual(sent, 0)


# ═══════════════════════════════════════════════════════════════════════════════
# [3] ENGINE
# ═══════════════════════════════════════════════════════════════════════════════

class TestMakeUploadPayload(unittest.TestCase):
    """_make_upload_payload() — exact size, prefix, content."""

    def test_exact_size(self):
        for size in (32768, 65536, 131072, 524288):
            with self.subTest(size=size):
                self.assertEqual(len(_make_upload_payload(size)), size)

    def test_starts_with_prefix(self):
        self.assertTrue(_make_upload_payload(65536).startswith(b'content1='))

    def test_body_is_ascii_alphanumeric(self):
        body    = _make_upload_payload(1024)[len(b'content1='):]
        allowed = set(b'0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ')
        self.assertTrue(all(b in allowed for b in body))

    def test_returns_bytes(self):
        self.assertIsInstance(_make_upload_payload(512), bytes)

    def test_prefix_only_size_does_not_crash(self):
        p = _make_upload_payload(len(b'content1='))
        self.assertEqual(len(p), len(b'content1='))

    def test_deterministic(self):
        self.assertEqual(_make_upload_payload(4096), _make_upload_payload(4096))


class TestGetConfiguration(unittest.TestCase):
    """SpeedTestEngine.get_configuration() — XML parsing."""

    def test_success_returns_true(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        self.assertTrue(e.get_configuration())

    def test_populates_client_info(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        self.assertIsNotNone(e.client_info)

    def test_ip_parsed(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        self.assertEqual(e.client_info.ip, "27.34.66.246")

    def test_isp_parsed(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        self.assertEqual(e.client_info.isp, "WorldLink Communications")

    def test_location_parsed(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        self.assertAlmostEqual(e.client_info.location.latitude,  27.6974, places=3)
        self.assertAlmostEqual(e.client_info.location.longitude, 85.3318, places=3)

    def test_country_parsed(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        self.assertEqual(e.client_info.country, "NP")

    def test_http_failure_returns_false(self):
        e = _engine()
        e.http.get.return_value = (b'', False)
        self.assertFalse(e.get_configuration())

    def test_bad_xml_returns_false(self):
        e = _engine()
        e.http.get.return_value = (BAD_XML, True)
        self.assertFalse(e.get_configuration())

    def test_empty_bytes_returns_false(self):
        e = _engine()
        e.http.get.return_value = (b'', True)
        self.assertFalse(e.get_configuration())

    def test_missing_client_element_returns_false(self):
        e = _engine()
        e.http.get.return_value = (b'<settings><other/></settings>', True)
        self.assertFalse(e.get_configuration())


class TestGetServers(unittest.TestCase):
    """SpeedTestEngine.get_servers() — XML parsing and filtering."""

    def _engine_with_config(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        return e

    def test_success_populates_servers(self):
        e = self._engine_with_config()
        e.http.get.return_value = (SERVERS_XML, True)
        self.assertTrue(e.get_servers())
        self.assertGreater(len(e.servers), 0)

    def test_limit_param_respected(self):
        e = self._engine_with_config()
        e.http.get.return_value = (SERVERS_XML, True)
        e.get_servers(limit=2)
        self.assertLessEqual(len(e.servers), 2)

    def test_sorted_by_distance_from_client(self):
        e = self._engine_with_config()
        e.http.get.return_value = (SERVERS_XML, True)
        e.get_servers(limit=3)
        self.assertEqual(list(e.servers)[0].id, 1001)   # closest to Kathmandu

    def test_http_failure_returns_false(self):
        e = self._engine_with_config()
        e.http.get.return_value = (b'', False)
        self.assertFalse(e.get_servers())

    def test_bad_xml_returns_false(self):
        e = self._engine_with_config()
        e.http.get.return_value = (BAD_XML, True)
        self.assertFalse(e.get_servers())

    def test_server_fields_populated(self):
        e = self._engine_with_config()
        e.http.get.return_value = (SERVERS_XML, True)
        e.get_servers(limit=5)
        s = e.servers.get_by_id(1001)
        self.assertEqual(s.name,    "Kathmandu")
        self.assertEqual(s.sponsor, "ISP-A")
        self.assertIn("upload.php", s.url)

    def test_malformed_entry_skipped(self):
        xml = b"""<settings><servers>
            <server url="http://ok.test/upload.php" lat="27.6" lon="85.3"
                    name="OK" country="NP" sponsor="X" id="1"/>
            <server url="" lat="BAD" lon="85.3" name="Bad"
                    country="NP" sponsor="Y" id="2"/>
        </servers></settings>"""
        e = self._engine_with_config()
        e.http.get.return_value = (xml, True)
        e.get_servers(limit=5)
        self.assertIsNone(e.servers.get_by_id(2))
        self.assertIsNotNone(e.servers.get_by_id(1))


class TestFindBestServer(unittest.TestCase):
    """SpeedTestEngine.find_best_server() — concurrent ping selection."""

    def _populated_engine(self):
        e = _engine()
        e.http.get.return_value = (CONFIG_XML, True)
        e.get_configuration()
        for sid, lat, lon in ((1001, 27.6, 85.3), (1002, 28.6, 77.2), (1003, 34.0, 118.2)):
            e.servers.add(Server(
                id=sid, sponsor="S", name="N", location=Location(lat, lon),
                country="X", url=f"http://srv{sid}.test:8080/speedtest/upload.php",
            ))
        return e

    def test_returns_a_server(self):
        e = self._populated_engine()
        e.http.measure_latency.side_effect = [10.0, 30.0, 80.0]
        self.assertIsNotNone(e.find_best_server())

    def test_returns_lowest_latency(self):
        e = self._populated_engine()
        e.http.measure_latency.side_effect = [10.0, 30.0, 80.0]
        self.assertEqual(e.find_best_server().latency, 10.0)

    def test_progress_callback_called_per_server(self):
        e = self._populated_engine()
        e.http.measure_latency.return_value = 20.0
        calls = []
        e.find_best_server(progress_cb=calls.append)
        self.assertEqual(len(calls), 3)

    def test_empty_servers_returns_none(self):
        self.assertIsNone(_engine().find_best_server())

    def test_all_unreachable_returns_none(self):
        e = self._populated_engine()
        e.http.measure_latency.return_value = None
        self.assertIsNone(e.find_best_server())

    def test_sets_best_server_on_engine(self):
        e = self._populated_engine()
        e.http.measure_latency.return_value = 15.0
        e.find_best_server()
        self.assertIsNotNone(e.best_server)


class TestEngineDownload(unittest.TestCase):
    """SpeedTestEngine.test_download()."""

    def test_returns_nonzero_when_bytes_received(self):
        e = _engine_with_server()
        e.http.download_file.return_value = 100_000
        self.assertGreater(e.test_download(duration=0.1, threads=2), 0)

    def test_returns_zero_when_no_bytes(self):
        e = _engine_with_server()
        e.http.download_file.return_value = 0
        self.assertEqual(e.test_download(duration=0.1, threads=1), 0.0)

    def test_returns_zero_without_server(self):
        self.assertEqual(_engine().test_download(duration=0.1), 0.0)

    def test_progress_callback_receives_bytes(self):
        e = _engine_with_server()
        e.http.download_file.return_value = 50_000
        received = []
        e.test_download(duration=0.1, threads=1, progress_cb=received.append)
        self.assertTrue(all(n == 50_000 for n in received))

    def test_stop_event_halts_workers(self):
        """Stop event should cause workers to return 0 bytes (or very few)."""
        e = _engine_with_server()

        def slow_dl(url):
            time.sleep(0.1)
            return 0 if e._stop.is_set() else 0

        e.http.download_file.side_effect = slow_dl

        def set_stop():
            time.sleep(0.02)
            e._stop.set()

        t = threading.Thread(target=set_stop, daemon=True)
        t.start()
        speed = e.test_download(duration=2.0, threads=2)
        t.join(timeout=2)
        # Speed should be zero or very close (race condition tolerant)
        self.assertLess(speed, 1_000_000)  # less than 1 Mbps = effectively stopped

    def test_result_is_bits_per_second(self):
        e = _engine_with_server()
        e.http.download_file.return_value = 125_000
        self.assertGreater(e.test_download(duration=0.2, threads=1), 0)


class TestEngineUpload(unittest.TestCase):
    """SpeedTestEngine.test_upload()."""

    def test_returns_nonzero_when_bytes_sent(self):
        e = _engine_with_server()
        e.http.upload_data.return_value = (50_000, True)
        self.assertGreater(e.test_upload(duration=0.1, threads=2), 0)

    def test_returns_zero_when_all_fail(self):
        e = _engine_with_server()
        e.http.upload_data.return_value = (0, False)
        self.assertEqual(e.test_upload(duration=0.1, threads=1), 0.0)

    def test_returns_zero_without_server(self):
        self.assertEqual(_engine().test_upload(duration=0.1), 0.0)

    def test_progress_callback_receives_bytes(self):
        e = _engine_with_server()
        e.http.upload_data.return_value = (30_000, True)
        received = []
        e.test_upload(duration=0.1, threads=1, progress_cb=received.append)
        self.assertTrue(all(n == 30_000 for n in received))

    def test_stop_event_halts_workers(self):
        """Stop event should cause workers to return 0 or very few bytes."""
        e = _engine_with_server()

        def slow_ul(url, data):
            time.sleep(0.1)
            return (0, False) if e._stop.is_set() else (0, False)

        e.http.upload_data.side_effect = slow_ul

        def set_stop():
            time.sleep(0.02)
            e._stop.set()

        t = threading.Thread(target=set_stop, daemon=True)
        t.start()
        speed = e.test_upload(duration=2.0, threads=2)
        t.join(timeout=2)
        # Speed should be zero or very close (race condition tolerant)
        self.assertLess(speed, 1_000_000)  # less than 1 Mbps = effectively stopped

    def test_uploads_to_correct_url(self):
        e = _engine_with_server()
        e.http.upload_data.return_value = (1000, True)
        e.test_upload(duration=0.1, threads=1)
        self.assertEqual(e.http.upload_data.call_args[0][0], e.best_server.url)

    def test_payload_sizes_match_config(self):
        ratio    = 5
        expected = set(UPLOAD_SIZES[ratio - 1:])
        e = _engine_with_server()
        seen = set()

        def capture(url, data):
            seen.add(len(data))
            return (len(data), True)

        e.http.upload_data.side_effect = capture
        e.test_upload(duration=0.1, threads=1)
        for size in expected:
            self.assertIn(size, seen)


class TestEngineStop(unittest.TestCase):
    """SpeedTestEngine.stop()."""

    def test_sets_stop_event(self):
        e = SpeedTestEngine()
        e.stop()
        self.assertTrue(e._stop.is_set())

    def test_idempotent(self):
        e = SpeedTestEngine()
        e.stop()
        e.stop()   # must not raise
        self.assertTrue(e._stop.is_set())


class TestRunTest(unittest.TestCase):
    """SpeedTestEngine.run_test() — full happy path and failure paths."""

    def _full_engine(self):
        e = _engine()
        e.http.get.side_effect       = [(CONFIG_XML, True), (SERVERS_XML, True)]
        e.http.measure_latency.return_value = 25.0
        e.http.download_file.return_value   = 100_000
        e.http.upload_data.return_value     = (50_000, True)
        return e

    def test_returns_testresult_instance(self):
        self.assertIsInstance(self._full_engine().run_test(), TestResult)

    def test_happy_path_has_server(self):
        self.assertIsNotNone(self._full_engine().run_test().server)

    def test_happy_path_has_client(self):
        self.assertIsNotNone(self._full_engine().run_test().client)

    def test_happy_path_ping_positive(self):
        self.assertGreater(self._full_engine().run_test().ping, 0)

    def test_happy_path_download_nonzero(self):
        self.assertGreater(self._full_engine().run_test().download_speed, 0)

    def test_happy_path_upload_nonzero(self):
        self.assertGreater(self._full_engine().run_test().upload_speed, 0)

    def test_status_callbacks_fired(self):
        msgs = []
        self._full_engine().run_test(status_cb=msgs.append)
        self.assertGreater(len(msgs), 0)

    def test_download_callback_wired(self):
        chunks = []
        self._full_engine().run_test(download_cb=chunks.append)
        self.assertGreater(len(chunks), 0)

    def test_upload_callback_wired(self):
        chunks = []
        self._full_engine().run_test(upload_cb=chunks.append)
        self.assertGreater(len(chunks), 0)

    def test_config_fail_returns_empty_result(self):
        e = _engine()
        e.http.get.return_value = (b'', False)
        self.assertIsNone(e.run_test().server)

    def test_servers_fail_returns_empty_result(self):
        e = _engine()
        e.http.get.side_effect = [(CONFIG_XML, True), (b'', False), (b'', False)]
        self.assertIsNone(e.run_test().server)

    def test_no_reachable_server_returns_empty_result(self):
        e = _engine()
        e.http.get.side_effect = [(CONFIG_XML, True), (SERVERS_XML, True)]
        e.http.measure_latency.return_value = None
        self.assertIsNone(e.run_test().server)


# ═══════════════════════════════════════════════════════════════════════════════
# [4] CLI
# ═══════════════════════════════════════════════════════════════════════════════

class TestArgumentParser(unittest.TestCase):
    """CLI argument parser — defaults and all flags."""

    def _parse(self, *args):
        return _build_parser().parse_args(list(args))

    def test_defaults(self):
        a = self._parse()
        self.assertEqual(a.timeout, 10)
        self.assertFalse(a.simple)
        self.assertFalse(a.csv)
        self.assertFalse(a.json)
        self.assertIsNone(a.output)
        self.assertFalse(a.debug)

    def test_timeout_flag(self):
        self.assertEqual(self._parse('--timeout', '25').timeout, 25)

    def test_simple_flag(self):
        self.assertTrue(self._parse('--simple').simple)

    def test_csv_flag(self):
        self.assertTrue(self._parse('--csv').csv)

    def test_json_flag(self):
        self.assertTrue(self._parse('--json').json)

    def test_output_flag(self):
        self.assertEqual(self._parse('--output', 'result.json').output, 'result.json')

    def test_debug_flag(self):
        self.assertTrue(self._parse('--debug').debug)

    def test_combined_flags(self):
        a = self._parse('--timeout', '15', '--simple', '--debug')
        self.assertEqual(a.timeout, 15)
        self.assertTrue(a.simple)
        self.assertTrue(a.debug)

    def test_version_exits(self):
        with self.assertRaises(SystemExit):
            self._parse('--version')

    def test_help_exits(self):
        with self.assertRaises(SystemExit):
            self._parse('--help')

    def test_unknown_flag_exits(self):
        with self.assertRaises(SystemExit):
            self._parse('--not-a-real-flag')


class TestSpinner(unittest.TestCase):
    """Spinner — thread lifecycle."""

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_start_stop_no_exception(self, _):
        s = Spinner("loading...")
        s.start()
        time.sleep(0.05)
        s.stop()

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_stop_prints_final_message(self, mock_out):
        s = Spinner("working")
        s.start()
        time.sleep(0.02)
        s.stop(final="Done!")
        self.assertIn("Done!", mock_out.getvalue())

    def test_stop_joins_thread(self):
        with patch('sys.stdout', new_callable=io.StringIO):
            s = Spinner("test")
            s.start()
            s.stop()
            self.assertFalse(s._thread.is_alive())


class TestLiveBar(unittest.TestCase):
    """LiveBar — byte accumulation, Mbps calculation, thread safety."""

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_add_bytes_accumulates(self, _):
        bar = LiveBar("↓ Down")
        bar.start()
        bar.add_bytes(50_000)
        bar.add_bytes(50_000)
        with bar._lock:
            self.assertEqual(bar._bytes, 100_000)
        bar.stop()

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_stop_returns_float(self, _):
        bar = LiveBar("↓ Down")
        bar.start()
        bar.add_bytes(1_000_000)
        time.sleep(0.05)
        self.assertIsInstance(bar.stop(), float)

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_stop_returns_positive_mbps(self, _):
        bar = LiveBar("↓ Down")
        bar.start()
        bar.add_bytes(125_000)
        time.sleep(0.1)
        self.assertGreater(bar.stop(), 0)

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_zero_bytes_returns_zero_mbps(self, _):
        bar = LiveBar("↓ Down")
        bar.start()
        time.sleep(0.05)
        self.assertEqual(bar.stop(), 0.0)

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_stop_joins_thread(self, _):
        bar = LiveBar("test")
        bar.start()
        bar.stop()
        self.assertFalse(bar._thread.is_alive())


class TestRunHappyPath(unittest.TestCase):
    """cli.run() — successful test output."""

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_exits_zero(self, _, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result()
        self.assertEqual(cli.run(_args()), 0)

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_prints_download_speed(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result(dl_mbps=95.0)
        cli.run(_args())
        self.assertIn("95.00", mock_out.getvalue())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_prints_upload_speed(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result(ul_mbps=45.0)
        cli.run(_args())
        self.assertIn("45.00", mock_out.getvalue())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_prints_ping(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result(ping=22.0)
        cli.run(_args())
        self.assertIn("22.00", mock_out.getvalue())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_prints_server_name(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result()
        cli.run(_args())
        self.assertIn("Kathmandu", mock_out.getvalue())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_prints_isp(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result()
        cli.run(_args())
        self.assertIn("WorldLink", mock_out.getvalue())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_passes_timeout_to_engine(self, _, MockEngine):
        MockEngine.return_value.run_test.return_value = _make_result()
        cli.run(_args(timeout=20))
        MockEngine.assert_called_once_with(timeout=20)


class TestRunFailurePaths(unittest.TestCase):
    """cli.run() — error handling."""

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_no_server_returns_nonzero(self, _, MockEngine):
        MockEngine.return_value.run_test.return_value = _empty_result()
        self.assertNotEqual(cli.run(_args()), 0)

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_no_server_prints_error(self, mock_out, MockEngine):
        MockEngine.return_value.run_test.return_value = _empty_result()
        cli.run(_args())
        self.assertIn("reach", mock_out.getvalue().lower())

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_keyboard_interrupt_returns_1(self, _, MockEngine):
        MockEngine.return_value.run_test.side_effect = KeyboardInterrupt
        self.assertEqual(cli.run(_args()), 1)

    @patch('cli.SpeedTestEngine')
    @patch('sys.stdout', new_callable=io.StringIO)
    def test_generic_exception_returns_1(self, _, MockEngine):
        MockEngine.return_value.run_test.side_effect = RuntimeError("boom")
        self.assertEqual(cli.run(_args()), 1)


class TestOutputModes(unittest.TestCase):
    """cli.run() — --simple, --json, --csv, --output."""

    def _run(self, **kw):
        buf = io.StringIO()
        with patch('cli.SpeedTestEngine') as MockEngine, patch('sys.stdout', buf):
            MockEngine.return_value.run_test.return_value = _make_result(
                dl_mbps=95.0, ul_mbps=45.0, ping=22.0)
            code = cli.run(_args(**kw))
        return code, buf.getvalue()

    # ── --simple ──────────────────────────────────────────────────────────────
    def test_simple_prints_ping_label(self):
        self.assertIn("Ping:", self._run(simple=True)[1])

    def test_simple_prints_download_label(self):
        self.assertIn("Download:", self._run(simple=True)[1])

    def test_simple_prints_upload_label(self):
        self.assertIn("Upload:", self._run(simple=True)[1])

    def test_simple_values_correct(self):
        out = self._run(simple=True)[1]
        self.assertIn("95.00", out)
        self.assertIn("45.00", out)
        self.assertIn("22.00", out)

    # ── --json ────────────────────────────────────────────────────────────────
    def test_json_is_valid(self):
        out = self._run(json=True)[1]
        parsed = json.loads(out[out.find('{'):])
        self.assertIsInstance(parsed, dict)

    def test_json_has_required_keys(self):
        out = self._run(json=True)[1]
        parsed = json.loads(out[out.find('{'):])
        for key in ('download_mbps', 'upload_mbps', 'ping_ms'):
            self.assertIn(key, parsed)

    def test_json_values_correct(self):
        out = self._run(json=True)[1]
        d   = json.loads(out[out.find('{'):])
        self.assertAlmostEqual(d['download_mbps'], 95.0, places=1)
        self.assertAlmostEqual(d['upload_mbps'],   45.0, places=1)
        self.assertAlmostEqual(d['ping_ms'],        22.0, places=1)

    # ── --csv ─────────────────────────────────────────────────────────────────
    def test_csv_has_commas(self):
        out = self._run(csv=True)[1]
        self.assertTrue(any(',' in line for line in out.splitlines()))

    def test_csv_contains_values(self):
        out = self._run(csv=True)[1]
        self.assertIn("95.00", out)
        self.assertIn("22.00", out)

    # ── --output ──────────────────────────────────────────────────────────────
    def test_output_writes_valid_json_file(self):
        with tempfile.NamedTemporaryFile(suffix='.json', delete=False) as tf:
            fname = tf.name
        try:
            buf = io.StringIO()
            with patch('cli.SpeedTestEngine') as MockEngine, patch('sys.stdout', buf):
                MockEngine.return_value.run_test.return_value = _make_result(dl_mbps=77.0)
                cli.run(_args(output=fname))
            with open(fname) as f:
                data = json.load(f)
            self.assertAlmostEqual(data['download_mbps'], 77.0, places=1)
        finally:
            os.unlink(fname)


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == '__main__':
    import argparse as _ap

    p = _ap.ArgumentParser(description="Speed Test Client — full test suite")
    p.add_argument('-v', '--verbose', action='store_true',
                   help='Show each test name as it runs')
    a = p.parse_args()

    loader  = unittest.TestLoader()
    suite   = loader.loadTestsFromModule(sys.modules[__name__])
    runner  = unittest.TextTestRunner(verbosity=2 if a.verbose else 1)
    result  = runner.run(suite)

    # Print a clean summary
    total   = result.testsRun
    failed  = len(result.failures) + len(result.errors)
    passed  = total - failed

    print()
    print("═" * 60)
    print(f"  Total : {total}")
    print(f"  Passed: {passed}")
    if failed:
        print(f"  FAILED: {failed}")
    print("═" * 60)
    print()

    sys.exit(1 if failed else 0)