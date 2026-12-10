import io
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import analyze
import materials as m


TAIPEI = {"cci_tpe_總指數": 117.91, "cci_tpe_材料類": 119.54, "cci_tpe_勞務類": 115.17}
TAIPEI_FULL = "月份,指數/總指數,指數/材料類指數,指數/勞務類指數\n115年11月,118,120,116"
TAIPEI_PARTIAL = "月份,指數/總指數,指數/材料類指數\n115年11月,118,無資料"
TAICHUNG = "臺中市政府主計處"
WB_FILE = "https://example.test/CMO-Historical-Data-Monthly.xlsx"
STALL = object()


def previous_item(key, city, name, value):
    return m.make_item(id=key, name=f"{city} · {name}", group="cci_local", unit="指數",
                       history=[("2026-09", value - 1), ("2026-10", value)],
                       source=city, source_url="https://example.test/", region=city, freq="月")


def taichung_row(name, value, month="2026-11"):
    return {"項目": "營造工程物價指數-物價指數", "資料時間日期": month + "-01",
            "欄位名稱": name, "數值": value}


class LocalCciRefreshTest(unittest.TestCase):
    def setUp(self):
        self.prev = {key: previous_item(key, "臺北市", key.split("_")[-1], value)
                     for key, value in TAIPEI.items()}
        for key, city, name in [
            ("cci_ntpc_total", "新北市", "總指數"),
            ("cci_txg_00", "臺中市", "總指數"),
            ("cci_txg_01", "臺中市", "材料類"),
        ]:
            self.prev[key] = previous_item(key, city, name, 100)

    @contextmanager
    def taichung_fixture(self, resources, *, metadata_stalls=False):
        requested = self.taichung_requests = []
        release = threading.Event()
        routes = {f"/resource/{i}": rows for i, rows in enumerate(resources)}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                payload = routes.get(self.path, STALL)
                if payload is STALL:
                    release.wait(10)
                    return
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            base = f"http://127.0.0.1:{server.server_port}"
            metadata = {"result": {"distribution": [
                {"resourceFormat": "JSON", "resourceDownloadUrl": base + route} for route in routes
            ]}}
            routes["/metadata"] = STALL if metadata_stalls else metadata
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            # The server stays alive for the entry-point invocation, including its spawned worker.
            try:
                yield base + "/metadata"
            finally:
                release.set()
                server.shutdown()
                thread.join()

    def request(self, session, url, **kwargs):
        self.provider_requests.append(url)
        if url == m.TAIPEI_CCI_URL:
            if isinstance(self.taipei, Exception):
                raise self.taipei
            return SimpleNamespace(content=self.taipei.encode("utf-8"))
        if url == m.NTPC_CCI_URL:
            return SimpleNamespace(content="115年11月,120".encode())
        if url == m.WB_LANDING:
            return SimpleNamespace(text=f'<a href="{WB_FILE}">Monthly</a>')
        if url == WB_FILE:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "Monthly Prices"
            sheet.append(["Month", "Crude oil, Brent"])
            sheet.append([None, "($/bbl)"])
            sheet.append(["2026M11", 75])
            with io.BytesIO() as buffer:
                workbook.save(buffer)
                return SimpleNamespace(content=buffer.getvalue())
        if url == m.TWSE_URL:
            return SimpleNamespace(json=lambda: [{"Code": "2002", "Date": "1151210", "ClosingPrice": "23"}])
        if url == m.GOOGLE_NEWS_RSS:
            return SimpleNamespace(text="<rss><item><title>鋼筋盤價 - 來源</title>"
                                        "<source>來源</source><link>https://example.test/news</link>"
                                        "<pubDate>Thu, 10 Dec 2026 01:00:00 GMT</pubDate></item></rss>")
        raise AssertionError(f"Unexpected fetch: {url}")

    def run_refresh(self, taipei, taichung=("材料類", "總指數"), *, resources=None,
                    metadata_stalls=False, previous=None, budget=3, request_timeout=0.3):
        self.taipei = taipei
        self.provider_requests = []
        if resources is None:
            resources = [[taichung_row(name, 110 + i) for i, name in enumerate(taichung)]]
        data = list(self.prev.values()) if previous is None else list(previous.values())
        with tempfile.TemporaryDirectory() as tmp, self.taichung_fixture(resources, metadata_stalls=metadata_stalls) as api:
            path = Path(tmp) / "materials.json"
            chart_path = Path(tmp) / "chart-data.json"
            path.write_text(json.dumps({"items": data}), encoding="utf-8")
            with (patch.object(m, "MATERIALS_PATH", path), patch.object(m, "CHART_PATH", chart_path),
                  patch.object(m, "_get", self.request), patch.object(m, "TAICHUNG_DATASET_API", api),
                  patch.object(m, "TAICHUNG_BUDGET_SECONDS", budget),
                  patch.object(m, "TAICHUNG_REQUEST_TIMEOUT", request_timeout),
                  patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}),
                  patch.object(m.requests.Session, "request",
                               side_effect=AssertionError("Unexpected live request")) as live_request,
                  patch.object(analyze, "fetch_exchange_rate", return_value={"usd_twd": 32, "fetched_at": "2026-12-10"}),
                  patch.object(m, "fetch_dgbas_cci", return_value=[]),
                  patch.object(m, "fetch_metaltrade", return_value=[]),
                  patch.object(m, "NEWS_QUERIES", ["鋼筋 價格"]),
                  patch.object(m, "log")):
                started = time.monotonic()
                m.main()
                self.refresh_elapsed = time.monotonic() - started
                live_request.assert_not_called()
            result = json.loads(path.read_text(encoding="utf-8"))
        self.news_feed = result["news_feed"]
        items = {i["id"]: i for i in result["items"]}
        self.assertEqual(len(items), len(result["items"]))
        return items, {s["source"]: s for s in result["sources_status"]}

    def test_taipei_failure_preserves_full_previous_rows_and_other_cities_update(self):
        items, status = self.run_refresh(TimeoutError("Taipei timeout"))
        for key in TAIPEI:
            self.assertEqual(items[key], dict(self.prev[key], stale=True))
        taipei = status["臺北市政府主計處"]
        self.assertFalse(taipei["ok"])
        self.assertEqual(taipei["stale_items"], 3)
        self.assertEqual(taipei["error"], "Taipei timeout")
        for key in ("cci_ntpc_total", "cci_txg_00", "cci_txg_01"):
            self.assertFalse(items[key]["stale"])
            self.assertEqual(items[key]["period"], "2026-11")
        self.assertEqual(items["cci_txg_00"]["name"], "臺中市 · 總指數")
        self.assertEqual(items["cci_txg_00"]["value"], 111)
        self.assertTrue(status["新北市政府主計處"]["ok"])
        self.assertTrue(status["臺中市政府主計處"]["ok"])

    def test_partial_taipei_preserves_missing_rows_and_recovers_on_next_run(self):
        items, status = self.run_refresh(TAIPEI_PARTIAL)
        self.assertEqual(items["cci_tpe_總指數"]["value"], 118)
        for key in ("cci_tpe_材料類", "cci_tpe_勞務類"):
            self.assertEqual(items[key], dict(self.prev[key], stale=True))
        self.assertFalse(status["臺北市政府主計處"]["ok"])
        self.assertEqual(status["臺北市政府主計處"]["fresh_items"], 1)
        recovered, status = self.run_refresh(TAIPEI_FULL, previous=items)
        self.assertTrue(status["臺北市政府主計處"]["ok"])
        for key in TAIPEI:
            self.assertFalse(recovered[key]["stale"])
            self.assertEqual(recovered[key]["period"], "2026-11")

    def test_partial_taichung_does_not_overwrite_a_different_series(self):
        items, status = self.run_refresh(TAIPEI_FULL, ("材料類", "新指數"))
        self.assertEqual(items["cci_txg_00"], dict(self.prev["cci_txg_00"], stale=True))
        self.assertEqual(items["cci_txg_01"]["name"], "臺中市 · 材料類")
        self.assertEqual(items["cci_txg_02"]["name"], "臺中市 · 新指數")
        self.assertFalse(status["臺中市政府主計處"]["ok"])

    def test_taichung_failure_leaves_taipei_fresh(self):
        items, status = self.run_refresh(TAIPEI_FULL, resources=[STALL])
        self.assertFalse(status["臺中市政府主計處"]["ok"])
        self.assertEqual(items["cci_txg_01"], dict(self.prev["cci_txg_01"], stale=True))
        self.assertTrue(status["臺北市政府主計處"]["ok"])

    def test_widespread_timeouts_stop_and_entry_point_refreshes_later_sources(self):
        for i in range(2, 15):
            key = f"cci_txg_{i:02d}"
            self.prev[key] = previous_item(key, "臺中市", f"指數 {i}", 100 + i)
        items, status = self.run_refresh(TAIPEI_FULL, resources=[STALL] * 18, budget=2.5)
        state = status[TAICHUNG]
        self.assertFalse(state["ok"])
        self.assertEqual((state["fresh_items"], state["stale_items"]), (0, 15))
        self.assertEqual(state["missing_series"], [f"cci_txg_{i:02d}" for i in range(15)])
        self.assertIn("source deadline exceeded", state["error"])
        self.assertIn("Read timed out", state["error"])
        for key in state["missing_series"]:
            self.assertEqual(items[key], dict(self.prev[key], stale=True))
        self.assertEqual(self.taichung_requests[0], "/metadata")
        attempts = self.taichung_requests[1:]
        self.assertGreater(len(attempts), 1)
        self.assertLess(len(attempts), 18)
        self.assertEqual(attempts, [f"/resource/{i}" for i in range(len(attempts))])
        self.assertLess(self.refresh_elapsed, 5)

        self.assertEqual(self.provider_requests, [m.TAIPEI_CCI_URL, m.NTPC_CCI_URL,
                                                  m.WB_LANDING, WB_FILE, m.TWSE_URL, m.GOOGLE_NEWS_RSS])
        for source in ("臺北市政府主計處", "新北市政府主計處", "World Bank", "臺灣證券交易所", "Google 新聞"):
            self.assertTrue(status[source]["ok"], source)
        self.assertEqual(items["wb_brent"]["value"], 75)
        self.assertEqual(items["twse_2002"]["period"], "2026-12-10")
        self.assertEqual(items["fx_usd_twd"]["value"], 32)
        self.assertEqual(self.news_feed[0]["title"], "鋼筋盤價")

    def test_metadata_is_covered_by_deadline(self):
        items, status = self.run_refresh(TAIPEI_FULL, metadata_stalls=True, budget=2, request_timeout=8)
        self.assertEqual(self.taichung_requests, ["/metadata"])
        self.assertIn("source deadline exceeded", status[TAICHUNG]["error"])
        for key in ("cci_txg_00", "cci_txg_01"):
            self.assertEqual(items[key], dict(self.prev[key], stale=True))
        self.assertLess(self.refresh_elapsed, 5)

    def test_worker_deadline_retains_completed_resource(self):
        resources = [[taichung_row("材料類", 112)], STALL, [taichung_row("總指數", 113)]]
        children_before = set(multiprocessing.active_children())
        items, status = self.run_refresh(TAIPEI_FULL, resources=resources, budget=2, request_timeout=8)
        self.assertEqual(set(multiprocessing.active_children()), children_before)
        self.assertEqual(self.taichung_requests, ["/metadata", "/resource/0", "/resource/1"])
        self.assertEqual((status[TAICHUNG]["fresh_items"], status[TAICHUNG]["stale_items"]), (1, 1))
        self.assertIn("source deadline exceeded", status[TAICHUNG]["error"])
        self.assertEqual(items["cci_txg_00"], dict(self.prev["cci_txg_00"], stale=True))
        self.assertFalse(items["cci_txg_01"]["stale"])
        self.assertEqual(items["cci_txg_01"]["history"], [["2026-09", 99], ["2026-10", 100], ["2026-11", 112]])

    def test_mixed_resources_keep_new_data_without_rolling_back_previous_periods(self):
        resources = [[taichung_row("總指數", 90, "2026-08")], STALL, {"invalid": True},
                     [taichung_row("材料類", 112), taichung_row("新指數", 114)]]
        items, status = self.run_refresh(TAIPEI_FULL, resources=resources)
        self.assertEqual(self.taichung_requests, ["/metadata", *(f"/resource/{i}" for i in range(4))])
        self.assertIn("2 Taichung fetch failure(s)", status[TAICHUNG]["error"])
        self.assertFalse(status[TAICHUNG]["ok"])
        self.assertEqual(status[TAICHUNG]["missing_series"], ["cci_txg_00"])
        self.assertEqual(items["cci_txg_00"], dict(self.prev["cci_txg_00"], stale=True))
        for key, value in (("cci_txg_01", 112), ("cci_txg_02", 114)):
            self.assertFalse(items[key]["stale"])
            self.assertEqual((items[key]["period"], items[key]["value"]), ("2026-11", value))

    def test_all_success_keeps_existing_ids_and_rebuilds_history_from_source(self):
        resources = [[taichung_row("材料類", 105, "2026-10"), taichung_row("總指數", 106, "2026-10")],
                     [taichung_row("總指數", 111), taichung_row("材料類", 110)]]
        items, status = self.run_refresh(TAIPEI_FULL, resources=resources)
        state = status[TAICHUNG]
        self.assertTrue(state["ok"])
        self.assertNotIn("error", state)
        self.assertEqual((state["fresh_items"], state["stale_items"]), (2, 0))
        for key, label, oct_value, nov_value in (("cci_txg_00", "總指數", 106, 111),
                                                ("cci_txg_01", "材料類", 105, 110)):
            expected = m.make_item(id=key, name=f"臺中市 · {label}", group="cci_local", unit="指數",
                                   history=[("2026-10", oct_value), ("2026-11", nov_value)], source=TAICHUNG,
                                   source_url="https://data.gov.tw/dataset/167838", region="臺中市", freq="月")
            self.assertEqual(items[key], expected)

    def test_unrecognized_taipei_response_without_backup_is_reported(self):
        items, status = self.run_refresh("<html>server error</html>", previous={})
        self.assertFalse(any(key.startswith("cci_tpe_") for key in items))
        self.assertFalse(status["臺北市政府主計處"]["ok"])
        self.assertEqual(status["臺北市政府主計處"]["missing_series"], sorted(TAIPEI))


if __name__ == "__main__":
    unittest.main()
