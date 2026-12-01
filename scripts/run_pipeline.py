#!/usr/bin/env python3
"""Headless runner for the notebook's unchanged market and model logic."""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import joblib


ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = ROOT / "original.ipynb"
DATA_DIR = ROOT / "data"
PAYLOAD_PATH = DATA_DIR / "dashboard_payload.json"
NPT = ZoneInfo("Asia/Kathmandu")
LIVE_COLUMNS = [
    "Predicted At (NPT)", "Target Fix", "Global Gold ($)", "USD (Curr→Pred)",
    "India / China / Fuel", "Customs%", "No Customs Cost", "+Charges (Cust+Mrg)",
    "Pred Nepal Price", "Odds (Fav / Unfav)", "Actual Fix", "Error", "Result",
]
AUDIT_COLUMNS = [
    "Date", "COMEX W3 ($)", "NRB USD", "Customs%", "No Customs Cost",
    "+Charges", "Predicted", "Actual Fix", "Error", "Odds (Fav/Unfav)",
    "Cause / Outcome",
]
CHECKPOINT_FILENAME = "06_persistent_brain_checkpoint.pkl"


def checkpoint_hmac_key():
    key = os.environ.get("CHECKPOINT_HMAC_KEY")
    if not key or len(key.encode("utf-8")) < 32:
        raise RuntimeError(
            "CHECKPOINT_HMAC_KEY must be configured as a GitHub Actions secret "
            "with at least 32 characters before running the predictor."
        )
    return key.encode("utf-8")


def checkpoint_signature_path(checkpoint_path):
    return Path(f"{os.fspath(checkpoint_path)}.hmac")


def checkpoint_digest(checkpoint_path, key):
    digest = hmac.new(key, digestmod=hashlib.sha256)
    with open(checkpoint_path, "rb") as checkpoint:
        for chunk in iter(lambda: checkpoint.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sign_checkpoint(checkpoint_path, key):
    checkpoint_path = Path(checkpoint_path)
    signature_path = checkpoint_signature_path(checkpoint_path)
    temporary_path = signature_path.with_suffix(signature_path.suffix + ".tmp")
    temporary_path.write_text(checkpoint_digest(checkpoint_path, key), encoding="ascii")
    temporary_path.replace(signature_path)


def verify_checkpoint(checkpoint_path, key):
    signature_path = checkpoint_signature_path(checkpoint_path)
    try:
        expected = signature_path.read_text(encoding="ascii").strip()
        actual = checkpoint_digest(checkpoint_path, key)
    except OSError as error:
        raise RuntimeError("The persisted model checkpoint is unsigned or unavailable.") from error
    if not hmac.compare_digest(actual, expected):
        raise RuntimeError("The persisted model checkpoint signature is invalid.")


def protect_joblib_checkpoint(joblib_module, key):
    original_load = joblib_module.load
    original_dump = joblib_module.dump

    def protected_load(filename, *args, **kwargs):
        if Path(os.fspath(filename)).name == CHECKPOINT_FILENAME:
            verify_checkpoint(filename, key)
        return original_load(filename, *args, **kwargs)

    def signed_dump(value, filename, *args, **kwargs):
        result = original_dump(value, filename, *args, **kwargs)
        if Path(os.fspath(filename)).name == CHECKPOINT_FILENAME:
            sign_checkpoint(filename, key)
        return result

    joblib_module.load = protected_load
    joblib_module.dump = signed_dump


def json_safe(value):
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if hasattr(value, "to_dict") and not isinstance(value, pd.DataFrame):
        return json_safe(value.to_dict())
    if isinstance(value, pd.DataFrame):
        return json_safe(value.to_dict(orient="records"))
    if hasattr(value, "item"):
        value = value.item()
    if pd.isna(value):
        return None
    if isinstance(value, (datetime, pd.Timestamp)):
        return value.isoformat()
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value.isoformat()
    if isinstance(value, float) and (value != value or abs(value) == float("inf")):
        return None
    return value


def read_notebook_cells():
    if not NOTEBOOK.is_file():
        raise FileNotFoundError(f"Notebook source is missing: {NOTEBOOK}")
    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    cells = [
        "".join(cell.get("source", []))
        for cell in notebook.get("cells", [])
        if cell.get("cell_type") == "code"
    ]
    if len(cells) < 3:
        raise RuntimeError("The notebook must contain its three engine code cells.")
    return cells


def clean_engine_cell(source: str, cell_number: int) -> str:
    """Remove notebook-only setup and substitute the local persistent data folder."""
    clean_lines = []
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("!"):
            continue
        if stripped.startswith("from google.") or stripped.startswith("from IPython.display"):
            continue
        if stripped.startswith("from " + "tq"):
            continue
        if stripped.startswith("DRIVE_DIR ="):
            clean_lines.append('DRIVE_DIR = os.path.join(".", "data")')
            continue
        if stripped.startswith("drive.mount("):
            continue
        if "for f in " + "tq" + "dm(" in line:
            clean_lines.append(re.sub(r"for f in .*:", "for f in as_completed(futs):", line))
            continue
        clean_lines.append(line)
    source = "\n".join(clean_lines) + "\n"

    if cell_number == 1:
        macro_frame = """    df_m = pd.DataFrame(series_map).sort_index()
    df_m.index.name = "date"
    df_m = df_m.reset_index()"""
        guarded_macro_frame = """    df_m = pd.DataFrame(series_map).sort_index()
    if df_m.empty:
        macro_path = PATHS["macro_daily"]
        if os.path.exists(macro_path):
            cached = pd.read_csv(macro_path)
            if "date" in cached.columns:
                cached["date"] = pd.to_datetime(cached["date"], errors="coerce")
                cached = cached.dropna(subset=["date"]).sort_values("date")
                if not cached.empty:
                    print("Yahoo Finance returned no macro data; retaining cached history.")
                    return cached.reset_index(drop=True)
        raise RuntimeError(
            "Yahoo Finance returned no macro history and no valid cache exists; "
            "the request may be rate limited. Retry after the rate limit clears."
        )
    df_m.index.name = "date"
    df_m = df_m.reset_index()"""
        if macro_frame not in source:
            raise RuntimeError("Could not locate the notebook's macro data frame boundary.")
        source = source.replace(macro_frame, guarded_macro_frame, 1)

        macro_loop_end = """            except Exception:
                continue

    df_m = pd.DataFrame(series_map).sort_index()"""
        guarded_macro_loop_end = """            except Exception:
                continue

        if name == "comex_daily" and "comex_daily" not in series_map:
            print("Yahoo Finance returned no COMEX history; skipping remaining macro requests.")
            break

    df_m = pd.DataFrame(series_map).sort_index()"""
        if macro_loop_end not in source:
            raise RuntimeError("Could not locate the notebook's macro fetch loop boundary.")
        source = source.replace(macro_loop_end, guarded_macro_loop_end, 1)

        macro_write = """    df_m.assign(date=df_m["date"].dt.strftime("%Y-%m-%d")).to_csv(PATHS["macro_daily"], index=False)"""
        guarded_macro_write = """    macro_path = PATHS["macro_daily"]
    if os.path.exists(macro_path):
        cached = pd.read_csv(macro_path)
        if "date" in cached.columns:
            cached["date"] = pd.to_datetime(cached["date"], errors="coerce")
            cached = cached.dropna(subset=["date"]).drop_duplicates("date", keep="last")
            if not cached.empty:
                cached = cached.set_index("date")
                fresh = df_m.dropna(subset=["date"]).drop_duplicates("date", keep="last").set_index("date")
                df_m = fresh.combine_first(cached).reset_index().sort_values("date").reset_index(drop=True)
    df_m.assign(date=df_m["date"].dt.strftime("%Y-%m-%d")).to_csv(macro_path, index=False)"""
        if macro_write not in source:
            raise RuntimeError("Could not locate the notebook's macro cache write.")
        source = source.replace(macro_write, guarded_macro_write, 1)

    if cell_number == 2:
        source = source.replace(
            "FORCE_FULL_REBUILD = False",
            'FORCE_FULL_REBUILD = os.environ.get("FORCE_FULL_REBUILD", "false").lower() == "true"',
        )
    if cell_number == 3:
        marker = "# 5. Continuous 10-Minute Background Loop"
        if marker not in source:
            raise RuntimeError("Could not locate the notebook's live worker boundary.")
        source = source.split(marker, 1)[0]
    return source


def execute_engine(cells):
    os.chdir(ROOT)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    protect_joblib_checkpoint(joblib, checkpoint_hmac_key())
    environment = globals()
    for index in range(3):
        code = clean_engine_cell(cells[index], index + 1)
        compile(code, f"{NOTEBOOK.name}:cell-{index + 1}", "exec")
        exec(code, environment, environment)


def purge_saved_live_log(cells):
    log_path = DATA_DIR / "08_live_10min_predictions_master_log.csv"
    if not log_path.is_file():
        return 0

    def notebook_literal(cell_number, variable):
        module = ast.parse(clean_engine_cell(cells[cell_number - 1], cell_number))
        for node in module.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == variable
                for target in node.targets
            ):
                return ast.literal_eval(node.value)
        raise RuntimeError(f"Could not find notebook constant {variable}.")

    cell3 = ast.parse(clean_engine_cell(cells[2], 3))
    purge_function = next(
        (node for node in cell3.body if isinstance(node, ast.FunctionDef)
         and node.name == "purge_corrupted_10m_log_rows"),
        None,
    )
    if purge_function is None:
        raise RuntimeError("Could not find the notebook's live-log purge function.")

    purge_environment = {
        "os": os,
        "pd": pd,
        "PATHS": {"live_10m_log": str(log_path)},
        "LIVE_10M_COLS": notebook_literal(2, "LIVE_10M_COLS"),
        "SANITY_BOUNDS": notebook_literal(3, "SANITY_BOUNDS"),
        "LOG_WRITE_LOCK": threading.Lock(),
    }
    module = ast.Module(body=[purge_function], type_ignores=[])
    exec(compile(module, f"{NOTEBOOK.name}:live-log-purge", "exec"), purge_environment)
    return purge_environment["purge_corrupted_10m_log_rows"]()


def format_live_rows(frame, format_npr):
    rows = []
    if frame.empty:
        return rows
    for _, row in frame.iloc[::-1].iterrows():
        actual = row.get("actual_nepal_tola")
        error = row.get("error_npr")
        correct = row.get("is_correct")
        rows.append({
            LIVE_COLUMNS[0]: row.get("logged_at_npt"),
            LIVE_COLUMNS[1]: row.get("target_fix_date"),
            LIVE_COLUMNS[2]: f"${float(row['global_xau_usd']):,.2f}" if pd.notna(row.get("global_xau_usd")) else "—",
            LIVE_COLUMNS[3]: f"{float(row['nrb_usd_current']):.2f}→{float(row['usd_predicted_next']):.2f}" if pd.notna(row.get("nrb_usd_current")) else "—",
            LIVE_COLUMNS[4]: (
                f"₹{float(row['india_gold_live']):.1f} / ¥{float(row['china_gold_live']):.2f} / ${float(row['fuel_crude_live']):.1f}"
                if pd.notna(row.get("india_gold_live")) else "—"
            ),
            LIVE_COLUMNS[5]: f"{float(row['customs_pct']):.0f}%" if pd.notna(row.get("customs_pct")) else "—",
            LIVE_COLUMNS[6]: format_npr(row.get("cost_without_customs_npr")),
            LIVE_COLUMNS[7]: (
                "+" + format_npr(row.get("total_charges_npr"))
                if pd.notna(row.get("total_charges_npr")) else "—"
            ),
            LIVE_COLUMNS[8]: format_npr(row.get("predicted_nepal_tola")),
            LIVE_COLUMNS[9]: f"{row.get('odds_favoring', '—')} / {row.get('odds_unfavoring', '—')}",
            LIVE_COLUMNS[10]: format_npr(actual) if pd.notna(actual) else "Pending",
            LIVE_COLUMNS[11]: format_npr(error, True) if pd.notna(error) else "—",
            LIVE_COLUMNS[12]: "✓ Correct" if correct == 1 else ("✕ Wrong" if correct == 0 else "Pending"),
        })
    return rows


def format_audit_rows(frame, format_npr):
    rows = []
    if frame.empty:
        return rows
    for _, row in frame.iloc[::-1].iterrows():
        rows.append({
            AUDIT_COLUMNS[0]: row.get("date"),
            AUDIT_COLUMNS[1]: f"${float(row['w3_close']):,.1f}" if pd.notna(row.get("w3_close")) else "—",
            AUDIT_COLUMNS[2]: f"{float(row['usd_sell']):.2f}" if pd.notna(row.get("usd_sell")) else "—",
            AUDIT_COLUMNS[3]: f"{float(row['customs_pct']):.0f}%" if pd.notna(row.get("customs_pct")) else "—",
            AUDIT_COLUMNS[4]: format_npr(row.get("cost_without_customs_npr")),
            AUDIT_COLUMNS[5]: (
                "+" + format_npr(row.get("total_charges_npr"))
                if pd.notna(row.get("total_charges_npr")) else "—"
            ),
            AUDIT_COLUMNS[6]: format_npr(row.get("sl_pred")),
            AUDIT_COLUMNS[7]: format_npr(row.get("actual_tola")),
            AUDIT_COLUMNS[8]: format_npr(row.get("sl_err"), True),
            AUDIT_COLUMNS[9]: f"{row.get('odds_favoring', '—')} / {row.get('odds_unfavoring', '—')}",
            AUDIT_COLUMNS[10]: row.get("miss_reason"),
        })
    return rows


def save_payload():
    env = globals()
    if env.get("now_npt")().weekday() == 5:
        raise RuntimeError("Saturday NPT lockout: pipeline execution is disabled.")

    live_auto = env["run_live_prediction"](mode="auto", save_to_drive=True)
    live_today = env["run_live_prediction"](mode="today", save_to_drive=False)
    live_tomorrow = env["run_live_prediction"](mode="tomorrow", save_to_drive=False)
    purged = env["purge_corrupted_10m_log_rows"]()
    if purged:
        print(f"Purged {purged} corrupted out-of-bounds prediction rows.")
    live_df, live_stats, live_miss_dates, slot_calibration = env["grade_live_10m_logs"]()
    env["live_10m_df"] = live_df
    env["live_10m_stats"] = live_stats
    env["live_miss_dates"] = live_miss_dates
    env["time_slot_calibration"] = slot_calibration
    cluster_df = env["build_reports_and_clusters"](env["best_wf"], live_df)
    env["cluster_df"] = cluster_df

    data_dir = DATA_DIR
    correct = pd.read_csv(data_dir / "09_report_correct_predictions.csv")
    wrong = pd.read_csv(data_dir / "10_report_wrong_predictions.csv")
    versions = json.loads((data_dir / "12_model_versions_history.json").read_text(encoding="utf-8"))
    trained_until = env["feat_df"]["date"].max().strftime("%Y-%m-%d")
    macro = env["macro_summary"]["since_2024"]
    model = env["model_bundle"]

    graded = live_df.dropna(subset=["actual_nepal_tola", "error_npr"]) if not live_df.empty else live_df
    live_archive = []
    if not graded.empty:
        for _, row in graded.iloc[::-1].iterrows():
            live_archive.append(json_safe(row.to_dict()))

    status = {
        "model_version": model["version"],
        "strategy": model["strategy"],
        "last_sync_npt": env["now_npt"]().strftime("%Y-%m-%d %I:%M %p NPT"),
        "trained_until": trained_until,
        "total_snapshots": int(len(live_df)),
        "total_graded_snapshots": int(len(graded)),
        "model_metrics": {
            "walk_forward_accuracy_pct": round(float(env["best_metrics"]["sl_acc"]), 1),
            "walk_forward_mae_npr": round(float(env["best_metrics"]["sl_mae"]), 0),
            "usd_npr_mae": env["usd_model_bundle"]["wf_usd_mae"],
            "usd_npr_directional_accuracy_pct": env["usd_model_bundle"]["wf_usd_dir_acc"],
        },
        "global_share_pct": macro["global_share_pct"],
        "nonglobal_share_pct": macro["nonglobal_share_pct"],
        "recent_vol_1h": model["recent_vol_1h"],
        "latest_version": versions[-1] if versions else {},
        "pipeline_mode": env.get("mode_tag", "Scheduled headless run"),
    }

    payload = {
        "generated_at_npt": env["now_npt"]().isoformat(),
        "status": status,
        "predictions": {
            "auto_mode": json_safe(live_auto),
            "today": json_safe(live_today),
            "tomorrow": json_safe(live_tomorrow),
        },
        "live_snapshots": json_safe(live_df.to_dict(orient="records")),
        "live_table": format_live_rows(live_df, env["format_npr"]),
        "reports": {
            "wrong_predictions": format_audit_rows(wrong, env["format_npr"]),
            "correct_predictions": format_audit_rows(correct, env["format_npr"]),
            "live_graded": live_archive,
            "summary": {
                "correct_calls": int((env["best_wf"]["is_correct"] == 1).sum()),
                "wrong_calls": int((env["best_wf"]["is_correct"] == 0).sum()),
                "correct_rate_pct": round(float(env["best_wf"]["is_correct"].mean() * 100), 1),
                "correct_avg_error_npr": round(float(env["best_wf"].loc[env["best_wf"]["is_correct"] == 1, "sl_err"].abs().mean()), 0),
                "wrong_avg_error_npr": round(float(env["best_wf"].loc[env["best_wf"]["is_correct"] == 0, "sl_err"].abs().mean()), 0),
                "usd_npr_mae": env["usd_model_bundle"]["wf_usd_mae"],
                "usd_npr_directional_accuracy_pct": env["usd_model_bundle"]["wf_usd_dir_acc"],
            },
        },
        "clusters": json_safe(cluster_df.to_dict(orient="records")),
        "macro_attribution": {"since_2024": json_safe(macro)},
        "walk_forward_audit": json_safe(env["best_wf"].to_dict(orient="records")),
        "report_columns": {
            "live": LIVE_COLUMNS,
            "audit": AUDIT_COLUMNS,
        },
    }
    clean_payload = json_safe(payload)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "13_dashboard_state.json").write_text(
        json.dumps({"generated_at_npt": payload["generated_at_npt"], "status": status}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary_path = PAYLOAD_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(json.dumps(clean_payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary_path.replace(PAYLOAD_PATH)
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-source", action="store_true", help="Compile the extracted engine without running it.")
    args = parser.parse_args()
    if not args.check_source and datetime.now(NPT).weekday() == 5:
        print("Saturday NPT lockout: skipping predictor execution.")
        return
    cells = read_notebook_cells()
    if args.check_source:
        for index, source in enumerate(cells):
            compile(clean_engine_cell(source, index + 1), f"{NOTEBOOK.name}:cell-{index + 1}", "exec")
        return
    checkpoint_hmac_key()
    purged = purge_saved_live_log(cells)
    if purged:
        print(f"Purged {purged} corrupted out-of-bounds prediction rows before model training.")
    execute_engine(cells)
    status = save_payload()
    print(
        f"Dashboard payload exported: {PAYLOAD_PATH} "
        f"(model {status['model_version']}, trained through {status['trained_until']}, "
        f"{status['total_snapshots']} snapshots)"
    )


if __name__ == "__main__":
    main()
