import ast
import datetime as datetime_module
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import numpy as np

import scripts.run_pipeline as runner


class PipelineExportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.original_data_dir = runner.DATA_DIR
        self.original_payload_path = runner.PAYLOAD_PATH
        runner.DATA_DIR = Path(self.temp_dir.name)
        runner.PAYLOAD_PATH = runner.DATA_DIR / "dashboard_payload.json"

        self.global_names = (
            "now_npt", "purge_corrupted_10m_log_rows", "run_live_prediction",
            "grade_live_10m_logs", "build_reports_and_clusters", "best_wf",
            "macro_summary", "feat_df", "best_metrics", "usd_model_bundle",
            "model_bundle", "format_npr", "mode_tag",
        )
        self.missing = object()
        self.original_globals = {
            name: runner.__dict__.get(name, self.missing) for name in self.global_names
        }
        self.addCleanup(self.restore_runner_state)

    def restore_runner_state(self):
        runner.DATA_DIR = self.original_data_dir
        runner.PAYLOAD_PATH = self.original_payload_path
        for name, value in self.original_globals.items():
            if value is self.missing:
                runner.__dict__.pop(name, None)
            else:
                runner.__dict__[name] = value

    def macro_sync_function(self, downloader):
        source = runner.clean_engine_cell(runner.read_notebook_cells()[0], 1)
        module = ast.parse(source)
        function = next(
            node for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "sync_macro_drivers"
        )
        environment = {
            "pd": pd,
            "np": np,
            "os": os,
            "datetime": datetime_module,
            "REGIME_START_DATE": datetime_module.date(2023, 5, 29),
            "now_npt": lambda: datetime_module.datetime(2026, 12, 1),
            "PATHS": {"macro_daily": str(runner.DATA_DIR / "03_macro_drivers_daily.csv")},
            "yf": SimpleNamespace(download=downloader),
            "_flatten_yf": lambda frame: frame,
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]), "macro-sync-test", "exec"), environment)
        return environment["sync_macro_drivers"]

    def test_macro_sync_keeps_cached_history_when_yahoo_is_rate_limited(self):
        cache_path = runner.DATA_DIR / "03_macro_drivers_daily.csv"
        pd.DataFrame([{
            "date": "2026-01-01",
            "comex_daily": 2500,
            "india_gold": 55,
            "china_gold": 10,
            "fuel_crude": 75,
            "dxy_index": 102,
            "usd_inr": 83,
        }]).to_csv(cache_path, index=False)

        requests = []

        def rate_limited(ticker, **kwargs):
            requests.append(ticker)
            raise RuntimeError("429 Too Many Requests")

        result = self.macro_sync_function(rate_limited)()
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["india_gold"], 55)
        self.assertEqual(requests, ["GC=F"])

    def test_macro_sync_fails_clearly_without_data_or_cache(self):
        requests = []

        def rate_limited(ticker, **kwargs):
            requests.append(ticker)
            raise RuntimeError("429 Too Many Requests")

        with self.assertRaisesRegex(RuntimeError, "no macro history and no valid cache"):
            self.macro_sync_function(rate_limited)()
        self.assertEqual(requests, ["GC=F"])

    def test_macro_sync_stops_after_empty_comex_response(self):
        requests = []

        def empty_response(ticker, **kwargs):
            requests.append(ticker)
            return pd.DataFrame()

        with self.assertRaisesRegex(RuntimeError, "no macro history and no valid cache"):
            self.macro_sync_function(empty_response)()
        self.assertEqual(requests, ["GC=F"])

    def test_partial_macro_refresh_preserves_cached_driver_values(self):
        cache_path = runner.DATA_DIR / "03_macro_drivers_daily.csv"
        pd.DataFrame([{
            "date": "2024-01-01",
            "comex_daily": 2400,
            "india_gold": 55,
            "china_gold": 10,
            "fuel_crude": 75,
            "dxy_index": 102,
            "usd_inr": 83,
        }]).to_csv(cache_path, index=False)
        dates = pd.date_range("2024-01-01", periods=50, freq="D")
        comex = pd.DataFrame({
            "Close": [2500.0] * len(dates),
            "Low": [2490.0] * len(dates),
            "High": [2510.0] * len(dates),
        }, index=dates)

        def download(ticker, **kwargs):
            if ticker == "GC=F":
                return comex
            raise RuntimeError("429 Too Many Requests")

        result = self.macro_sync_function(download)()
        first_day = result.loc[result["date"] == pd.Timestamp("2024-01-01")].iloc[0]
        self.assertEqual(first_day["comex_daily"], 2500)
        self.assertEqual(first_day["india_gold"], 55)
        self.assertTrue((runner.DATA_DIR / "03_macro_drivers_daily.csv").is_file())

    def test_purge_saved_live_log_uses_notebook_bounds(self):
        cells = runner.read_notebook_cells()
        cell = ast.parse(runner.clean_engine_cell(cells[1], 2))
        assignment = next(
            node for node in cell.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "LIVE_10M_COLS"
                    for target in node.targets)
        )
        columns = ast.literal_eval(assignment.value)
        valid = dict.fromkeys(columns, None)
        valid.update({
            "global_xau_usd": 2500,
            "usd_inr_live": 83,
            "dxy_live": 102,
            "india_gold_live": 55,
            "china_gold_live": 10,
            "fuel_crude_live": 75,
            "predicted_nepal_tola": 150000,
        })
        invalid = dict(valid, china_gold_live=100)
        log_path = runner.DATA_DIR / "08_live_10min_predictions_master_log.csv"
        pd.DataFrame([valid, invalid], columns=columns).to_csv(log_path, index=False)

        self.assertEqual(runner.purge_saved_live_log(cells), 1)
        cleaned = pd.read_csv(log_path)
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(cleaned.iloc[0]["china_gold_live"], 10)

    def test_main_purges_persisted_log_before_engine_execution(self):
        events = []

        class WeekdayDateTime:
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 1, tzinfo=tz)

        with (
            patch.object(runner, "datetime", WeekdayDateTime),
            patch.object(runner, "read_notebook_cells", return_value=["cell1", "cell2", "cell3"]),
            patch.object(runner, "purge_saved_live_log", side_effect=lambda cells: events.append("purge") or 0),
            patch.object(runner, "checkpoint_hmac_key", return_value=b"x" * 32),
            patch.object(runner, "execute_engine", side_effect=lambda cells: events.append("engine")),
            patch.object(runner, "save_payload", side_effect=lambda: {
                "model_version": "fixture",
                "trained_until": "2026-12-01",
                "total_snapshots": 0,
            }),
            patch.object(sys, "argv", ["run_pipeline.py"]),
        ):
            runner.main()

        self.assertEqual(events, ["purge", "engine"])

    def test_checkpoint_signature_blocks_tampered_pickle_before_load(self):
        key = b"unit-test-checkpoint-hmac-key-32-bytes"
        checkpoint = runner.DATA_DIR / runner.CHECKPOINT_FILENAME
        checkpoint.write_bytes(b"trusted checkpoint bytes")
        runner.sign_checkpoint(checkpoint, key)
        runner.verify_checkpoint(checkpoint, key)

        calls = []
        joblib = SimpleNamespace(
            load=lambda *args, **kwargs: calls.append("load"),
            dump=lambda *args, **kwargs: calls.append("dump") or [str(checkpoint)],
        )
        runner.protect_joblib_checkpoint(joblib, key)
        joblib.load(checkpoint)
        self.assertEqual(calls, ["load"])

        checkpoint.write_bytes(b"tampered checkpoint bytes")
        with self.assertRaisesRegex(RuntimeError, "signature is invalid"):
            joblib.load(checkpoint)
        self.assertEqual(calls, ["load"])

    def test_checkpoint_hmac_key_must_be_configured(self):
        with patch.dict(runner.os.environ, {"CHECKPOINT_HMAC_KEY": "too-short"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "at least 32 characters"):
                runner.checkpoint_hmac_key()

    def test_joblib_checkpoint_dump_writes_hmac_sidecar(self):
        key = b"unit-test-checkpoint-hmac-key-32-bytes"
        checkpoint = runner.DATA_DIR / runner.CHECKPOINT_FILENAME
        joblib = SimpleNamespace(
            load=lambda *args, **kwargs: None,
            dump=lambda value, path, *args, **kwargs: (
                Path(path).write_bytes(value) and [str(path)]
            ),
        )
        runner.protect_joblib_checkpoint(joblib, key)

        joblib.dump(b"serialized fixture", checkpoint)

        expected = hmac.new(key, b"serialized fixture", hashlib.sha256).hexdigest()
        self.assertEqual(runner.checkpoint_signature_path(checkpoint).read_text(), expected)

    def test_payload_exports_nonempty_reports_and_macro_summary(self):
        events = []
        live_row = {
            "logged_at_npt": "2026-12-01 10:00 AM NPT",
            "target_fix_date": "2026-12-02",
            "time_slot_10m": "10:00 AM",
            "global_xau_usd": 2500,
            "nrb_usd_current": 83,
            "usd_predicted_next": 84,
            "india_gold_live": 55,
            "china_gold_live": 10,
            "fuel_crude_live": 75,
            "customs_pct": 15,
            "cost_without_customs_npr": 130000,
            "total_charges_npr": 1000,
            "predicted_nepal_tola": 150000,
            "ui_visibility": "PROBABILITY_ONLY",
            "actual_nepal_tola": None,
            "error_npr": None,
            "is_correct": None,
        }
        live_frame = pd.DataFrame([live_row])
        report_row = {
            "date": "2026-01-01",
            "w3_close": 2500,
            "usd_sell": 135,
            "customs_pct": 15,
            "cost_without_customs_npr": 130000,
            "total_charges_npr": 1000,
            "sl_pred": 150000,
            "actual_tola": 149000,
            "sl_err": 1000,
            "odds_favoring": "2:1",
            "odds_unfavoring": "1:2",
            "miss_reason": "Fixture",
        }
        pd.DataFrame([report_row]).to_csv(
            runner.DATA_DIR / "09_report_correct_predictions.csv", index=False
        )
        pd.DataFrame([report_row]).to_csv(
            runner.DATA_DIR / "10_report_wrong_predictions.csv", index=False
        )
        (runner.DATA_DIR / "12_model_versions_history.json").write_text("[]")

        def predict(mode, save_to_drive):
            events.append(f"predict:{mode}")
            return {"mode": mode, "target_fix_date": "2026-12-02"}

        def purge():
            events.append("purge")
            return 0

        def grade():
            events.append("grade")
            return live_frame, {}, set(), {}

        runner.now_npt = lambda: datetime(2026, 12, 1, tzinfo=ZoneInfo("Asia/Kathmandu"))
        runner.purge_corrupted_10m_log_rows = purge
        runner.run_live_prediction = predict
        runner.grade_live_10m_logs = grade
        runner.build_reports_and_clusters = lambda best_wf, live_df: pd.DataFrame([
            {"source": "fixture", "cluster_dimension": "slot"}
        ])
        runner.best_wf = pd.DataFrame({"is_correct": [1], "sl_err": [100]})
        runner.macro_summary = {"since_2024": {
            "global_share_pct": 70,
            "nonglobal_share_pct": 30,
            "factors": [{"name": "Global gold", "share_pct": 70}],
        }}
        runner.feat_df = pd.DataFrame({"date": [pd.Timestamp("2026-12-01")]})
        runner.best_metrics = {"sl_acc": 0.8, "sl_mae": 100}
        runner.usd_model_bundle = {
            "wf_usd_mae": 0.1, "wf_usd_dir_acc": 0.9,
        }
        runner.model_bundle = {
            "version": "fixture", "strategy": "fixture", "recent_vol_1h": 0.002,
        }
        runner.format_npr = lambda value, signed=False: (
            f"Rs {int(value)}" if pd.notna(value) else "—"
        )

        runner.save_payload()

        payload = json.loads(runner.PAYLOAD_PATH.read_text())
        self.assertEqual(payload["live_table"][0]["Pred Nepal Price"], "Rs 150000")
        self.assertEqual(len(payload["reports"]["correct_predictions"]), 1)
        self.assertEqual(
            payload["macro_attribution"]["since_2024"]["global_share_pct"], 70
        )
        self.assertLess(events.index("purge"), events.index("grade"))


if __name__ == "__main__":
    unittest.main()
