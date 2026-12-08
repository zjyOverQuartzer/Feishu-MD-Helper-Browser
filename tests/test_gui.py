"""Keep desktop checks isolated from other libraries' process-global state."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.gui import image_counts


def test_image_counts_keep_failures_and_uncertain_results_separate():
    images = [{"status": status} for status in
              ("DISPLAYED", "RELOADED", "VERIFIED", "PENDING", "INSERTING", "FAILED", "UNKNOWN")]
    assert image_counts(images) == {"total": 7, "displayed": 3, "pending": 1, "inserting": 1,
                                     "failed": 1, "unknown": 1}


DESKTOP_CASES = [
    "test_rows_keep_selection_show_full_details_and_separate_outcomes",
    "test_preview_reports_missing_local_file_without_starting_a_task",
    "test_scrollbars_hide_when_not_needed_and_support_drag_and_wheel",
    "test_combobox_arrow_opens_menu_and_allows_selection",
    "test_start_stop_and_worker_events_keep_original_contract",
    "test_manual_location_dialog_allows_browser_switch_and_skip",
    *[f"test_workbench_reflows_and_controls_fit_at_multiple_scales[{width}-{height}-{scale}]"
      for width, height in ((1180, 820), (720, 560)) for scale in (1.33, 1.66, 2.0)],
]


def test_all_desktop_cases_are_dispatched():
    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/gui_workbench_cases.py", "--collect-only", "-q"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert completed.returncode == 0, completed.stdout
    collected = {line.split("::", 1)[1] for line in completed.stdout.splitlines()
                 if line.startswith("tests/gui_workbench_cases.py::")}
    assert collected == set(DESKTOP_CASES)


@pytest.mark.parametrize("case", DESKTOP_CASES)
def test_desktop_workbench_in_fresh_process(case):
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", f"tests/gui_workbench_cases.py::{case}", "-q", "-rs"],
        cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace", timeout=120,
    )
    assert completed.returncode == 0, completed.stdout
    if "Tk display is unavailable:" in completed.stdout:
        pytest.skip("Tk display is unavailable for desktop interaction tests")
