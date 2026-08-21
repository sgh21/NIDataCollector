from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from nidata_collector.core.storage import TagWindowStorage


class TagWindowStorageTests(unittest.TestCase):
    def test_workflow_context_is_written_to_tag_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            run_storage = SimpleNamespace(
                run_dir=Path(temporary_dir),
                run_id="run_test",
            )
            storage = TagWindowStorage(
                run_storage,
                tag_index=1,
                requested_duration_s=60.0,
                started_at_monotonic=110.0,
                recording_started_at_monotonic=100.0,
                workflow_context={
                    "stage_index": 2,
                    "target_rpm": 3000,
                    "slope_deg_c_per_min": 0.12,
                },
            )

            manifest = json.loads(storage.manifest_path.read_text(encoding="utf-8"))

            self.assertEqual(manifest["workflow_context"]["stage_index"], 2)
            self.assertEqual(manifest["workflow_context"]["target_rpm"], 3000)
            self.assertAlmostEqual(
                manifest["workflow_context"]["slope_deg_c_per_min"],
                0.12,
            )


if __name__ == "__main__":
    unittest.main()
